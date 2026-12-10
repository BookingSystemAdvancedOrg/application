"""Direct BankID, review round 2: a saved but unrecorded completion is
finished by starting again, the binding package is finalized by one request
at a time, and every BankID call and the appendix fit in the Lambda's time."""

import io
import json
import time
from types import SimpleNamespace

import boto3
import pytest

from shared import bankid
from shared import catering as c
from shared import catering_signing as sign
from test_bankid_signing_fixes import COMPLETE, _http_error, _Response, _session, rp, use_bankid  # noqa: F401
from test_catering import BUCKET, LOC_A, REGION, body_of, env, guest, staff  # noqa: F401 - env fixture
from test_catering_v2 import cf, locked  # noqa: F401 - cf fixture

KARL = {**COMPLETE, "completionData": {**COMPLETE["completionData"],
                                       "user": {"personalNumber": "198001019876", "name": "Karl Ek"}}}


def _break_record_once(cf):
    """record() fails once (S3 or DynamoDB down), then works."""
    real = sign.record
    broken = {"n": 0}

    def record_once(*a, **kw):
        broken["n"] += 1
        if broken["n"] == 1:
            raise c.Unavailable("s3_down")
        return real(*a, **kw)
    cf.monkeypatch.setattr(sign, "record", record_once)


def _locked_keys(rid):
    listed = boto3.client("s3", region_name=REGION).list_object_versions(Bucket=BUCKET, Prefix="")
    return [v["Key"] for v in listed.get("Versions") or [] if f"/signed/{rid}/" in v["Key"]]


# --- a completion saved but not recorded: starting again finishes it ------------------------

def test_the_guest_starting_again_after_a_failed_record_gets_complete(cf):
    calls = use_bankid(cf, [COMPLETE])
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    _break_record_once(cf)
    assert guest(cf, "POST", "/sign/status", rid, token)["statusCode"] == 503
    assert _session(rid)["signedAt"] and c.load(LOC_A, rid)["status"] == c.OFFER_SENT
    # The page polls again on load: the saved completion is not lost while unrecorded.
    assert body_of(guest(cf, "GET", "", rid, token))["signingOpen"] is True
    response = guest(cf, "POST", "/sign", rid, token)
    assert response["statusCode"] == 200
    done = body_of(response)
    assert done["status"] == "complete" and done["request"]["customerSigned"] is True
    assert [p for p, _ in calls] == ["sign", "collect"]  # no new order, nothing cancelled
    item = c.load(LOC_A, rid)
    assert item["status"] == c.CUSTOMER_SIGNED
    assert item["signing"]["signatures"]["customer"]["name"] == "Anna Svensson"
    assert body_of(guest(cf, "GET", "", rid, token))["signingOpen"] is False


def test_the_restaurant_starting_again_after_a_failed_record_gets_signed(cf):
    calls = use_bankid(cf, [COMPLETE, KARL])
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    assert body_of(guest(cf, "POST", "/sign/status", rid, token))["status"] == "complete"
    staff(cf, "POST", "/restaurant-sign", request_id=rid)
    _break_record_once(cf)
    assert staff(cf, "POST", "/restaurant-sign/status", request_id=rid)["statusCode"] == 503
    assert _session(rid, "restaurant")["signedAt"]
    assert c.staff_view(c.load(LOC_A, rid)).get("signingOpen") is True
    response = staff(cf, "POST", "/restaurant-sign", request_id=rid)
    assert response["statusCode"] == 200
    done = body_of(response)
    assert done["state"] == "signed" and done["request"]["status"] == c.SIGNED
    assert [p for p, _ in calls] == ["sign", "collect", "sign", "collect"]
    assert c.load(LOC_A, rid)["signing"]["signatures"]["restaurant"]["name"] == "Karl Ek"


# --- finalizing the binding package: one request at a time ----------------------------------

def _customer_signed_and_restaurant_started(cf):
    use_bankid(cf, [COMPLETE, KARL])
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    guest(cf, "POST", "/sign/status", rid, token)
    staff(cf, "POST", "/restaurant-sign", request_id=rid)
    return rid


def _claim(rid, ref, at):
    c.dynamo.table(c.requests_table()).update_item(
        Key=c.request_key(LOC_A, rid), UpdateExpression="SET signing.finalizing = :f",
        ExpressionAttributeValues={":f": {"ref": ref, "at": at}})


def test_a_poll_while_another_request_finalizes_writes_nothing_and_stays_pending(cf):
    rid = _customer_signed_and_restaurant_started(cf)
    real = sign.record
    seen = {}

    def other_finalizes_first(item, *a, **kw):
        if not seen:  # a second tab took the claim a moment before this poll
            seen["claimed"] = True
            _claim(rid, "other-tab", c.iso(c.now_utc()))
        return real(item, *a, **kw)
    cf.monkeypatch.setattr(sign, "record", other_finalizes_first)
    result = body_of(staff(cf, "POST", "/restaurant-sign/status", request_id=rid))
    assert result["state"] == "pending" and result["qrData"] is None
    assert _locked_keys(rid) == []  # no second locked package
    item = c.load(LOC_A, rid)
    assert item["status"] == c.CUSTOMER_SIGNED and _session(rid, "restaurant")["signedAt"]
    # The other request died (Lambda timeout): its claim goes stale and the next poll finishes it.
    _claim(rid, "other-tab", "2000-01-01T00:00:00Z")
    assert body_of(staff(cf, "POST", "/restaurant-sign/status", request_id=rid))["state"] == "signed"
    item = c.load(LOC_A, rid)
    assert item["status"] == c.SIGNED and "finalizing" not in item["signing"]
    assert item["signing"]["manifestVersionId"]


def test_a_start_while_another_request_finalizes_is_signing_in_progress(cf):
    rid = _customer_signed_and_restaurant_started(cf)
    _break_record_once(cf)
    staff(cf, "POST", "/restaurant-sign/status", request_id=rid)  # saved, not recorded
    _claim(rid, "other-tab", c.iso(c.now_utc()))
    response = staff(cf, "POST", "/restaurant-sign", request_id=rid)
    assert response["statusCode"] == 409 and body_of(response)["error"] == "signing_in_progress"
    assert _locked_keys(rid) == []


def test_two_polls_of_the_same_completion_write_one_locked_package(cf):
    rid = _customer_signed_and_restaurant_started(cf)
    first = c.load(LOC_A, rid)
    staff(cf, "POST", "/restaurant-sign/status", request_id=rid)
    written = sorted(_locked_keys(rid))
    assert c.load(LOC_A, rid)["status"] == c.SIGNED
    # A second tab read the request before the first finished: it finds it recorded.
    with_saved = {**first, "signing": {**first["signing"], "order": c.load(LOC_A, rid)["signing"]["order"]}}
    assert sign.poll(with_saved, sign.RESTAURANT, "203.0.113.9") == {"state": "signed"}
    assert sorted(_locked_keys(rid)) == written
    assert len(written) == len(set(written))  # one version per object


def test_a_retry_after_the_head_moved_reuses_the_package(cf):
    rid = _customer_signed_and_restaurant_started(cf)
    real = sign._finalize
    runs = {"n": 0}

    def finalize_then_reminder(item, *a, **kw):
        runs["n"] += 1
        out = real(item, *a, **kw)
        if runs["n"] == 1:  # a reminder lands while the package is written: head version bumped
            c.transact([c.head_update(c.load(LOC_A, rid), sets=["updatedAt = :u"], values={":u": "x"})])
        return out
    cf.monkeypatch.setattr(sign, "_finalize", finalize_then_reminder)
    assert body_of(staff(cf, "POST", "/restaurant-sign/status", request_id=rid))["state"] == "signed"
    assert runs["n"] == 1
    keys = _locked_keys(rid)
    assert len(keys) == len(set(keys))
    item = c.load(LOC_A, rid)
    manifest = boto3.client("s3", region_name=REGION).get_object(
        Bucket=BUCKET, Key=item["signedPdfKey"].rsplit("/", 1)[0] + "/manifest.json",
        VersionId=item["signing"]["manifestVersionId"])
    body = json.loads(manifest["Body"].read())
    assert body["signatures"]["restaurant"]["signedAt"] == item["signing"]["signatures"]["restaurant"]["signedAt"]


# --- the Lambda's time: BankID and the appendix fit in what is left --------------------------

def _left(monkeypatch, seconds):
    monkeypatch.setitem(bankid._deadline, "at", time.monotonic() + seconds)


def test_set_deadline_reads_the_lambda_context():
    bankid.set_deadline(SimpleNamespace(get_remaining_time_in_millis=lambda: 20000))
    assert 19 < bankid.time_left() <= 20
    bankid.set_deadline(None)
    assert bankid.time_left() is None


def test_bankid_calls_are_cut_to_the_time_left(rp, monkeypatch):
    seen, answers = rp
    _left(monkeypatch, 7)
    answers.append({"orderRef": "r"})
    bankid._call("sign", {})
    assert 3 < seen[0][1] <= 4  # 7 s left, 3 kept for the writes after it
    _left(monkeypatch, 3.5)
    with pytest.raises(bankid.SigningUnavailable):
        bankid._call("collect", {"orderRef": "r"})
    assert len(seen) == 1  # not even tried


def test_the_maintenance_retry_needs_time_left(rp, monkeypatch):
    seen, answers = rp
    _left(monkeypatch, 9)
    answers += [_http_error(503, {"errorCode": "maintenance"}), {"orderRef": "r"}]
    with pytest.raises(bankid.SigningUnavailable):
        bankid._call("collect", {"orderRef": "r"})
    assert len(seen) == 1


def test_the_appendix_fits_in_the_time_left(env, monkeypatch):
    monkeypatch.setenv("CATERING_DOCUMENT_FUNCTION_NAME", "catering-document:live")
    configs = []

    class FakeLambda:
        def invoke(self, FunctionName, Payload):
            return {"Payload": io.BytesIO(json.dumps({"appendix": False}).encode())}

    def client(name, config=None, **kw):
        configs.append(config)
        return FakeLambda()
    monkeypatch.setattr(sign.boto3, "client", client)
    item = {"requestId": "r1"}
    s = {"offerVersion": 1, "pdfSha256": "a" * 64}
    sigs = {"customer": {"name": "Anna", "personalNumberMasked": "19900101-****", "method": "bankid",
                         "signedAt": "2026-12-09T10:00:00Z"}}
    _left(monkeypatch, 4)
    assert sign._with_signature_page(item, s, b"%PDF", sigs, {}) is None
    assert configs == []  # skipped: offer.pdf is served
    _left(monkeypatch, 9)
    sign._with_signature_page(item, s, b"%PDF", sigs, {})
    assert configs and configs[0].read_timeout <= 6


def test_the_appendix_never_gets_a_personal_number(env, monkeypatch):
    monkeypatch.setenv("CATERING_DOCUMENT_FUNCTION_NAME", "catering-document:live")
    sent = []

    class FakeLambda:
        def invoke(self, FunctionName, Payload):
            sent.append(json.loads(Payload))
            return {"Payload": io.BytesIO(json.dumps({"appendix": False}).encode())}
    monkeypatch.setattr(sign.boto3, "client", lambda name, **kw: FakeLambda())
    monkeypatch.setitem(bankid._deadline, "at", None)
    sigs = {role: {"name": n, "personalNumberMasked": p, "method": "bankid", "signedAt": "2026-12-09T10:00:00Z"}
            for role, n, p in (("customer", "Anna", "19900101-****"), ("restaurant", "Karl", "19800101-****"))}
    sign._with_signature_page({"requestId": "r1"}, {"offerVersion": 1, "pdfSha256": "a" * 64}, b"%PDF", sigs, {})
    assert "****" not in json.dumps(sent) and "personalNumber" not in json.dumps(sent)
