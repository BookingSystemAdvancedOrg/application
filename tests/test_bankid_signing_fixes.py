"""Direct BankID: the fixes from the BankID end-to-end review. BankID's RP API
is never called: _call or urlopen is replaced with docs-shaped answers
(developers.bankid.com collect, errors)."""

import io
import json
import logging
import urllib.error

import boto3
import pytest

from error_body import err
from shared import bankid, signing
from shared import catering as c
from shared import catering_signing as sign
from test_catering import BUCKET, COMPANY, LOC_A, REGION, body_of, env, guest, staff  # noqa: F401 - env fixture
from test_catering_v2 import cf, customer_signs, locked  # noqa: F401 - cf fixture

COMPLETE = {"status": "complete", "completionData": {
    "user": {"personalNumber": "199001011234", "name": "Anna Svensson", "givenName": "Anna", "surname": "Svensson"},
    "device": {"ipAddress": "203.0.113.9", "uhi": "OZeJr+6R6Q8Q4o4zB7ZnPZvcXg8="},
    "bankIdIssueDate": "2024-01-01", "signature": "PFNpZz4=", "ocspResponse": "MII="}}


def use_bankid(env, collects=(), on_sign=None):
    """Direct BankID with a fake RP API: sign answers ref-1, ref-2, ...;
    collect pops `collects` (an Exception is raised), then pending."""
    boto3.client("secretsmanager", region_name=REGION).put_secret_value(
        SecretId="signing", SecretString=json.dumps({"provider": "bankid_direct", "environment": "test"}))
    bankid.reset_cache()
    calls, queue, n = [], list(collects), [0]

    def fake(path, body, **kw):
        calls.append((path, body))
        if path == "sign":
            if on_sign:
                on_sign()
            n[0] += 1
            return {"orderRef": f"ref-{n[0]}", "autoStartToken": f"ast-{n[0]}", "qrStartToken": "qst",
                    "qrStartSecret": "qss"}
        if path == "collect":
            answer = queue.pop(0) if queue else {"orderRef": body["orderRef"], "status": "pending",
                                                 "hintCode": "outstandingTransaction"}
            if isinstance(answer, Exception):
                raise answer
            return answer
        return {}
    env.monkeypatch.setattr(bankid, "_call", fake)
    env.monkeypatch.setattr(sign.time, "sleep", lambda s: None)
    return calls


def _session(rid, role="customer"):
    return ((c.load(LOC_A, rid)["signing"]["order"].get("sessions") or {}).get(role)) or {}


def _evidence(rid, role="customer"):
    item = c.load(LOC_A, rid)
    key = item["signing"]["signatures"][role]["evidenceKey"]
    return json.loads(boto3.client("s3", region_name=REGION).get_object(Bucket=BUCKET, Key=key)["Body"].read())


# --- _call: what is the user's, what alarms --------------------------------------------------

class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http_error(status, body):
    return urllib.error.HTTPError("https://appapi2.test.bankid.com/rp/v6.0/sign", status, "x", {},
                                  io.BytesIO(json.dumps(body).encode() if body is not None else b""))


@pytest.fixture
def rp(monkeypatch):
    """bankid_direct test config without Secrets Manager; urlopen scripted."""
    monkeypatch.setattr(bankid, "_config", lambda: {"provider": "bankid_direct", "environment": "test"})
    monkeypatch.setattr(bankid, "_context", lambda config: None)
    monkeypatch.setattr(bankid.time, "sleep", lambda s: None)
    seen, answers = [], []

    def urlopen(request, timeout=None, context=None):
        seen.append((request.full_url.rsplit("/", 1)[1], timeout, json.loads(request.data)))
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return _Response(json.dumps(answer).encode())
    monkeypatch.setattr(bankid.urllib.request, "urlopen", urlopen)
    return seen, answers


@pytest.mark.parametrize("status, body", [
    (401, {"errorCode": "unauthorized", "details": "RP certificate not allowed"}),
    (403, None), (403, {"errorCode": "unauthorized"}), (404, {"errorCode": "notFound"}),
    (405, {"errorCode": "methodNotAllowed"}), (415, {"errorCode": "unsupportedMediaType"}),
    (429, {"errorCode": "tooManyRequests"}), (500, {"errorCode": "internalError"}),
    (504, {"errorCode": "requestTimeout"})])
def test_errors_that_are_not_the_users_are_unavailable(rp, status, body, caplog):
    _, answers = rp
    answers.append(_http_error(status, body))
    with caplog.at_level(logging.WARNING), pytest.raises(bankid.SigningUnavailable) as exc:
        bankid._call("sign", {})
    assert not isinstance(exc.value, bankid.SigningNotConfigured)
    assert str(status) in str(exc.value) and "BANKID_UNAVAILABLE" in caplog.text


@pytest.mark.parametrize("code", ["alreadyInProgress", "invalidParameters"])
def test_a_400_is_rejected_with_its_code_and_logged(rp, code, caplog):
    _, answers = rp
    answers.append(_http_error(400, {"errorCode": code, "details": "At (1, 11): bad"}))
    with caplog.at_level(logging.WARNING), pytest.raises(bankid.SigningRejected) as exc:
        bankid._call("sign", {})
    assert exc.value.code == code
    assert "BANKID_REJECTED" in caplog.text and "At (1, 11): bad" in caplog.text


def test_maintenance_is_retried_once_without_telling_the_user(rp):
    seen, answers = rp
    answers += [_http_error(503, {"errorCode": "maintenance"}), {"orderRef": "r"}]
    assert bankid._call("collect", {"orderRef": "r"}) == {"orderRef": "r"}
    answers += [_http_error(503, {"errorCode": "maintenance"}), _http_error(503, {"errorCode": "maintenance"})]
    with pytest.raises(bankid.SigningUnavailable):
        bankid._call("collect", {"orderRef": "r"})
    assert len(seen) == 4


def test_a_restart_stays_inside_the_lambda_budget_when_bankid_hangs(rp):
    seen, answers = rp
    answers += [TimeoutError("timed out")] * 3
    order = {"provider": "bankid_direct", "ref": "r-v0001-x", "pdfSha256": "a" * 64, "summary": "",
             "parties": [{"role": "customer"}],
             "sessions": {"customer": {"kind": "bankid", "orderRef": "old", "startedAt": 1}}}
    with pytest.raises(bankid.SigningUnavailable):
        signing.start(order, "customer", "192.0.2.1")
    # The old order: collected (short), cancelled (best effort, short), then a new sign.
    assert [(path, timeout) for path, timeout, _ in seen] == [("collect", 4), ("cancel", 3), ("sign", 8)]
    assert sum(t for _, t, _ in seen) < 20  # the Lambda has 28 s, the HTTP API 30 s
    answers += [_http_error(400, {"errorCode": "invalidParameters"})]
    seen.clear()
    bankid.cancel({"orderRef": "x"})
    assert seen[0][:2] == ("cancel", 3)


# --- what BankID accepts in userVisibleData and web --------------------------------------------

def test_plain_drops_what_simple_markdown_v1_refuses():
    assert signing.plain("A\x7fB\x01C￾D\U0001F355E\x85F") == "A B C D E F"
    assert signing.plain("Åsa Öberg-Ähl, Café ½") == "Åsa Öberg-Ähl, Café ½"


def test_web_info_keeps_only_what_bankid_accepts():
    assert bankid.web_info("https://Test.Booqy.se:5173/catering", "Mozilla/5.0  (iPhone)") == {
        "referringDomain": "test.booqy.se", "userAgent": "Mozilla/5.0 (iPhone)"}
    assert bankid.web_info("https://räksmörgås.se", "x" * 600) == {
        "referringDomain": "xn--rksmrgs-5wao1o.se", "userAgent": "x" * 512}
    assert bankid.web_info(None, None) is None
    assert bankid.web_info("not a url", "") is None


def test_the_web_object_goes_to_bankid(cf):
    calls = use_bankid(cf)
    rid, token = locked(cf)
    event = {"routeKey": "POST /locations/{locationId}/catering/requests/{requestId}/customer/sign",
             "pathParameters": {"locationId": LOC_A, "requestId": rid},
             "headers": {"X-Order-Token": token, "origin": "https://roma.example.se", "user-agent": "E2E-Agent/1"},
             "requestContext": {"http": {"sourceIp": "203.0.113.9"}}}
    assert cf.m["customer"].handler(event, None)["statusCode"] == 200
    assert calls[0][1]["web"] == {"referringDomain": "roma.example.se", "userAgent": "E2E-Agent/1"}


# --- two starts at once -----------------------------------------------------------------------

def test_a_second_start_on_the_same_read_cancels_its_own_order_and_answers_in_progress(cf):
    calls = use_bankid(cf)
    rid, _ = locked(cf)
    item = c.load(LOC_A, rid)
    sign.begin(item, sign.CUSTOMER, "203.0.113.9")
    with pytest.raises(sign.NotReady) as exc:
        sign.begin(item, sign.CUSTOMER, "203.0.113.9")
    assert exc.value.code == "signing_in_progress"
    assert [p for p, _ in calls] == ["sign", "sign", "cancel"] and calls[2][1] == {"orderRef": "ref-2"}
    assert _session(rid)["orderRef"] == "ref-1"


def test_the_guest_gets_409_signing_in_progress(cf):
    other = {}

    def race():  # another tab stores its order while this one is talking to BankID
        if not other:
            other["done"] = True
            sign.begin(c.load(LOC_A, rid), sign.CUSTOMER, "203.0.113.9")
    use_bankid(cf, on_sign=race)
    rid, token = locked(cf)
    response = guest(cf, "POST", "/sign", rid, token)
    assert response["statusCode"] == 409 and body_of(response) == err("signing_in_progress")


def test_a_stale_failed_poll_keeps_the_newer_session(cf):
    use_bankid(cf, [{"orderRef": "ref-1", "status": "failed", "hintCode": "userCancel"}])
    rid, token = locked(cf)
    assert guest(cf, "POST", "/sign", rid, token)["statusCode"] == 200
    stale = c.load(LOC_A, rid)  # a poll read ref-1 ...
    sign.begin(c.load(LOC_A, rid), sign.CUSTOMER, "203.0.113.9")  # ... another tab started ref-2 ...
    result = sign.poll(stale, sign.CUSTOMER, "203.0.113.9")  # ... then ref-1's failure came back
    assert result["state"] == "pending"
    assert _session(rid)["orderRef"] == "ref-2"


# --- a signature made in the app is never thrown away --------------------------------------

def test_starting_again_records_an_old_order_signed_in_the_app(cf):
    calls = use_bankid(cf, [{"orderRef": "ref-1", **COMPLETE}])
    rid, token = locked(cf)
    assert guest(cf, "POST", "/sign", rid, token)["statusCode"] == 200
    # The tab was discarded while the guest signed in the BankID app; they press Signera again.
    response = body_of(guest(cf, "POST", "/sign", rid, token))
    assert response["status"] == "complete" and response["request"]["customerSigned"] is True
    assert [p for p, _ in calls] == ["sign", "collect"]  # collected, not cancelled, no new order
    assert c.load(LOC_A, rid)["status"] == c.CUSTOMER_SIGNED
    assert _evidence(rid)["bankidOrderRef"] == "ref-1"


def test_the_restaurant_starting_again_records_its_old_order_too(cf):
    use_bankid(cf, [COMPLETE, {"orderRef": "ref-2", **COMPLETE}])
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    assert body_of(guest(cf, "POST", "/sign/status", rid, token))["status"] == "complete"
    assert staff(cf, "POST", "/restaurant-sign", request_id=rid)["statusCode"] == 200
    done = body_of(staff(cf, "POST", "/restaurant-sign", request_id=rid))
    assert done["state"] == "signed" and done["request"]["status"] == c.SIGNED


def test_starting_again_cancels_a_running_order(cf):
    calls = use_bankid(cf)
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    guest(cf, "POST", "/sign", rid, token)
    assert [p for p, _ in calls] == ["sign", "collect", "cancel", "sign"]
    assert calls[2][1] == {"orderRef": "ref-1"} and _session(rid)["orderRef"] == "ref-2"


@pytest.mark.parametrize("hint", ["userCancel", "expiredTransaction", "startFailed", "certificateErr", "cancelled"])
def test_a_failed_bankid_order_frees_the_guest_to_start_again(cf, hint):
    calls = use_bankid(cf, [{"orderRef": "ref-1", "status": "failed", "hintCode": hint}, COMPLETE])
    rid, token = locked(cf)
    assert guest(cf, "POST", "/sign", rid, token)["statusCode"] == 200
    assert body_of(guest(cf, "POST", "/sign/status", rid, token)) == {"status": "failed", "hintCode": hint}
    assert "customer" not in c.load(LOC_A, rid)["signing"]["order"]["sessions"]
    assert body_of(guest(cf, "POST", "/sign/status", rid, token))["status"] == "none"
    assert guest(cf, "POST", "/sign", rid, token)["statusCode"] == 200
    assert [p for p, _ in calls] == ["sign", "collect", "sign"]
    assert body_of(guest(cf, "POST", "/sign/status", rid, token))["status"] == "complete"


def test_guest_already_in_progress_is_a_409_the_site_explains(cf):
    use_bankid(cf)
    rid, token = locked(cf)

    def busy(path, body, **kw):
        raise bankid.SigningRejected("alreadyInProgress")
    cf.monkeypatch.setattr(bankid, "_call", busy)
    response = guest(cf, "POST", "/sign", rid, token)
    assert response["statusCode"] == 409 and body_of(response) == err("signing_alreadyInProgress")


def test_a_refused_rp_certificate_is_a_503_that_alarms(cf, caplog):
    use_bankid(cf)
    rid, token = locked(cf)

    def refused(path, body, **kw):
        raise bankid.SigningUnavailable("403 unauthorized")
    cf.monkeypatch.setattr(bankid, "_call", refused)
    with caplog.at_level(logging.INFO):
        response = guest(cf, "POST", "/sign", rid, token)
    assert response["statusCode"] == 503 and body_of(response) == err("signing_unavailable")
    assert "SIGNING_UNAVAILABLE" in caplog.text


# --- an order BankID no longer knows -------------------------------------------------------

def test_an_order_past_its_collect_window_ends_as_expired_not_a_409_forever(cf):
    use_bankid(cf, [bankid.SigningRejected("invalidParameters")])
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    assert body_of(guest(cf, "POST", "/sign/status", rid, token)) == {"status": "failed",
                                                                       "hintCode": "expiredTransaction"}
    assert "customer" not in c.load(LOC_A, rid)["signing"]["order"]["sessions"]
    assert body_of(guest(cf, "POST", "/sign/status", rid, token))["status"] == "none"


def test_a_second_poll_of_a_completed_order_answers_signed(cf):
    use_bankid(cf, [COMPLETE, bankid.SigningRejected("invalidParameters")])
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    stale = c.load(LOC_A, rid)  # tab B reads the request while tab A collects
    assert sign.poll(c.load(LOC_A, rid), sign.CUSTOMER, "203.0.113.9") == {"state": "signed"}
    assert sign.poll(stale, sign.CUSTOMER, "203.0.113.9") == {"state": "signed"}


def test_a_completion_survives_a_failed_record(cf):
    use_bankid(cf, [COMPLETE, bankid.SigningRejected("invalidParameters")])
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    real = sign.record
    broken = {"n": 0}

    def record_once(*a, **kw):
        broken["n"] += 1
        if broken["n"] == 1:
            raise c.Unavailable("s3_down")
        return real(*a, **kw)
    cf.monkeypatch.setattr(sign, "record", record_once)
    assert guest(cf, "POST", "/sign/status", rid, token)["statusCode"] == 503
    assert _session(rid)["signedAt"] and _session(rid)["evidenceKeys"]
    # BankID would now answer invalidParameters: the saved completion is used, BankID is not asked.
    assert body_of(guest(cf, "POST", "/sign/status", rid, token))["status"] == "complete"
    assert c.load(LOC_A, rid)["status"] == c.CUSTOMER_SIGNED
    evidence = _evidence(rid)
    assert evidence["signature"] == "PFNpZz4=" and evidence["bankidOrderRef"] == "ref-1"


def test_a_head_change_between_collect_and_record_still_records(cf):
    use_bankid(cf, [COMPLETE])
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    real = sign.record
    bumped = {"n": 0}

    def bump_then_record(item, *a, **kw):
        if not bumped["n"]:  # a reminder lands in between and bumps the head version
            bumped["n"] = 1
            c.transact([c.head_update(c.load(LOC_A, rid), sets=["updatedAt = :u"], values={":u": "x"})])
        return real(item, *a, **kw)
    cf.monkeypatch.setattr(sign, "record", bump_then_record)
    assert body_of(guest(cf, "POST", "/sign/status", rid, token))["status"] == "complete"
    assert c.load(LOC_A, rid)["status"] == c.CUSTOMER_SIGNED


# --- evidence -------------------------------------------------------------------------------

def test_the_evidence_names_bankids_order_ref_and_keeps_secrets_out(cf):
    use_bankid(cf, [COMPLETE])
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    assert body_of(guest(cf, "POST", "/sign/status", rid, token))["status"] == "complete"
    evidence = _evidence(rid)
    assert evidence["bankidOrderRef"] == "ref-1" and evidence["signingRef"].startswith(rid)
    assert "orderRef" not in evidence and isinstance(evidence["collectedAt"], int)
    raw = json.dumps(evidence)
    assert "qss" not in raw and "ast-1" not in raw and "qrStartSecret" not in raw


def test_a_signature_from_another_device_ip_is_noted(cf):
    use_bankid(cf, [{**COMPLETE, "completionData": {**COMPLETE["completionData"], "device": {"ipAddress": "198.51.100.7"}}}])
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    guest(cf, "POST", "/sign/status", rid, token)
    (entry,) = [h for h in c.history(rid) if h["action"] == "signing_ip_mismatch_customer"]
    assert entry["ip"] == "203.0.113.9" and entry["deviceIp"] == "198.51.100.7"


# --- what staff see before countersigning --------------------------------------------------

def test_staff_see_who_signed_for_the_company_before_countersigning(cf):
    use_bankid(cf, [COMPLETE])
    rid, token = locked(cf, **COMPANY)
    guest(cf, "POST", "/sign", rid, token)
    guest(cf, "POST", "/sign/status", rid, token)
    item = c.load(LOC_A, rid)
    assert item["status"] == c.CUSTOMER_SIGNED
    assert c.staff_view(item)["signing"]["customer"]["name"] == "Anna Svensson"
    assert c.staff_view(item)["signing"]["customer"]["personalNumberMasked"] == "19900101-****"
    assert "signing" not in body_of(guest(cf, "GET", "", rid, token))


def test_an_open_order_tells_the_page_to_poll_once(cf):
    use_bankid(cf)
    rid, token = locked(cf)
    assert body_of(guest(cf, "GET", "", rid, token))["signingOpen"] is False
    guest(cf, "POST", "/sign", rid, token)
    item = c.load(LOC_A, rid)
    assert c.signing_open(item, "customer") and body_of(guest(cf, "GET", "", rid, token))["signingOpen"] is True
    started = int(item["signing"]["order"]["sessions"]["customer"]["startedAt"])
    assert not c.signing_open(item, "customer", now=started + c.SIGNING_OPEN_SECONDS + 1)
    assert not c.signing_open(item, "restaurant")


# --- "Signerad offert (PDF)" shows the signatures -------------------------------------------

def test_the_signed_pdf_gets_a_signature_page_and_offer_pdf_stays_as_signed(cf):
    pytest.importorskip("pypdf")
    from pypdf import PdfReader, PdfWriter
    document = cf.m["document"]

    def blank_pdf(text):
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer.add_metadata({"/Title": text})
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()
    pages = {}

    def render(page_html):
        pages["html"] = page_html
        return blank_pdf("Signaturer")
    cf.monkeypatch.setattr(document, "HTML_RENDER", render)
    offer_pdf = blank_pdf("Offert")
    cf.monkeypatch.setattr(document, "render_pdf", lambda page: offer_pdf)

    class FakeLambda:
        def invoke(self, FunctionName, Payload):
            return {"Payload": io.BytesIO(json.dumps(document.handler(json.loads(Payload), None)).encode())}
    real_client = boto3.client
    cf.monkeypatch.setattr(sign.boto3, "client",
                           lambda name, **kw: FakeLambda() if name == "lambda" else real_client(name, **kw))
    cf.monkeypatch.setenv("CATERING_DOCUMENT_FUNCTION_NAME", "catering-document:live")
    use_bankid(cf, [COMPLETE, {**COMPLETE, "completionData": {**COMPLETE["completionData"],
                                                              "user": {"personalNumber": "198001019876",
                                                                       "name": "Karl Ek"}}}])
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    guest(cf, "POST", "/sign/status", rid, token)
    staff(cf, "POST", "/restaurant-sign", request_id=rid)
    assert body_of(staff(cf, "POST", "/restaurant-sign/status", request_id=rid))["state"] == "signed"
    item = c.load(LOC_A, rid)
    assert item["signedPdfKey"].endswith("/signed.pdf")
    s3 = boto3.client("s3", region_name=REGION)
    shown = s3.get_object(Bucket=BUCKET, Key=item["signedPdfKey"])["Body"].read()
    exact = s3.get_object(Bucket=BUCKET, Key=item["signedPdfKey"].replace("signed.pdf", "offer.pdf"))["Body"].read()
    assert exact == offer_pdf and len(PdfReader(io.BytesIO(shown)).pages) == 2
    assert "Anna Svensson" in pages["html"] and "Karl Ek" in pages["html"]
    # The guest is served signed.pdf: no personal number (the masked one still shows a birth date).
    assert "-****" not in pages["html"] and "Personnummer" not in pages["html"]
    assert "ref-1" in pages["html"] and item["signing"]["pdfSha256"] in pages["html"]
    manifest = json.loads(s3.get_object(Bucket=BUCKET, Key=item["signedPdfKey"].replace("signed.pdf", "manifest.json"))
                          ["Body"].read())
    assert set(manifest["files"]) >= {"offer.pdf", "signed.pdf"}


def test_without_the_document_function_the_offer_pdf_is_served(cf):
    rid, token = locked(cf)
    customer_signs(cf, rid, token)
    staff(cf, "POST", "/restaurant-sign", request_id=rid)
    staff(cf, "POST", "/restaurant-sign/status", request_id=rid)
    assert body_of(staff(cf, "POST", "/restaurant-sign/status", request_id=rid))["state"] == "signed"
    assert c.load(LOC_A, rid)["signedPdfKey"].endswith("/offer.pdf")


def test_the_appendix_page_is_swedish_and_has_no_page_counter(cf):
    html = cf.m["document"].render_appendix_html("abc123", {
        "offerVersion": 2, "pdfSha256": "f" * 64,
        "signatures": [{"role": "customer", "name": "Anna <b>", "method": "simple_acceptance",
                        "signedAt": "2026-12-09T13:05:00Z"}]})
    assert "Signaturer" in html and "Enkelt godkännande" in html and "Anna &lt;b&gt;" in html
    assert "9 december 2026 kl. 14:05:00" in html and "counter(pages)" not in html
    assert "\u2014" not in html and "\u2013" not in html


def test_the_appendix_only_claims_bankid_when_every_row_used_bankid(cf):
    render = cf.m["document"].render_appendix_html
    mixed = render("abc123", {"offerVersion": 1, "pdfSha256": "a" * 64, "signatures": [
        {"role": "customer", "name": "Anna", "method": "simple_acceptance", "signedAt": "2026-12-09T13:05:00Z"},
        {"role": "restaurant", "name": "Bo", "method": "bankid", "signedAt": "2026-12-19T13:05:00Z"}]})
    assert "Signeras med BankID via Booqy" not in mixed
    assert "Enkelt godkännande" in mixed and "BankID via Booqy" in mixed
    both = render("abc123", {"offerVersion": 1, "pdfSha256": "a" * 64, "signatures": [
        {"role": "customer", "name": "Anna", "method": "bankid", "signedAt": "2026-12-09T13:05:00Z"},
        {"role": "restaurant", "name": "Bo", "method": "bankid", "signedAt": "2026-12-19T13:05:00Z"}]})
    assert "Signeras med BankID via Booqy (IT Hjälparna Nordic AB)" in both
