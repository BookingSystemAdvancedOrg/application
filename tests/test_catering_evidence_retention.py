"""The BankID evidence of a binding catering contract: locked as long as the
documented bookkeeping period, and the personal number never leaves the
locked evidence (logs, notices, the guest's view, the guest's links)."""

import json
import logging
from datetime import datetime, timezone

import boto3

from shared import catering as c
from shared import catering_signing as sign
from test_catering import BUCKET, LOC_A, REGION, body_of, env, guest, staff  # noqa: F401 - env
from test_catering_signing import guest_document
from test_catering_v2 import cf, customer_signs, locked, restaurant_countersigns  # noqa: F401 - cf fixture

FULL = "190000000000"  # the simulator's personal number (shared/signing.py)
MASKED = "19000000-****"


def test_prod_lock_ends_with_the_bookkeeping_period_of_the_later_year(monkeypatch):
    monkeypatch.setenv("DOCUMENT_LOCK_DAYS", "2557")
    monkeypatch.setenv("DOCUMENT_LOCK_YEAR_END", "true")
    signed_at = datetime(2026, 12, 9, 10, tzinfo=timezone.utc)
    end = datetime(2033, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
    assert sign.retain_until(signed_at, {"deliveryDate": "2026-12-20"}) == end
    assert sign.retain_until(signed_at, {}) == end
    # Signed in December for a January delivery: the sale belongs to 2027, as the request's own records.
    assert sign.retain_until(signed_at, {"deliveryDate": "2027-01-15"}) == datetime(2034, 12, 31, 23, 59, 59,
                                                                                    tzinfo=timezone.utc)
    from shared import retention
    assert sign.retain_until(signed_at, {"deliveryDate": "2027-01-15"}).date() == retention.accounting_end(
        datetime(2027, 1, 15).date(), retention.policy().accounting_years)
    # 31 December: never a year too long (2557 days from there land in the year after).
    assert sign.retain_until(datetime(2026, 12, 31, 22, tzinfo=timezone.utc), {}) == end


def test_dev_lock_is_days_from_now(monkeypatch):
    monkeypatch.setenv("DOCUMENT_LOCK_DAYS", "1")
    monkeypatch.delenv("DOCUMENT_LOCK_YEAR_END", raising=False)
    now = datetime(2026, 12, 9, 10, tzinfo=timezone.utc)
    assert sign.retain_until(now, {"deliveryDate": "2027-06-01"}) == datetime(2026, 12, 10, 10, tzinfo=timezone.utc)


def test_the_lock_is_recorded_and_no_personal_number_leaves_the_evidence(cf, caplog):  # noqa: F811
    caplog.set_level(logging.INFO)  # what the Lambdas log (botocore debug is off there)
    rid, token = locked(cf)
    customer_signs(cf, rid, token)
    restaurant_countersigns(cf, rid)
    item = c.load(LOC_A, rid)
    s3 = boto3.client("s3", region_name=REGION)
    prefix = item["signedPdfKey"].rsplit("/", 1)[0] + "/"
    manifest = json.loads(s3.get_object(Bucket=BUCKET, Key=prefix + "manifest.json")["Body"].read())
    locked_until = item["signing"]["lockedUntil"]
    assert manifest["lockedUntil"] == locked_until
    for name in manifest["files"]:
        head = s3.head_object(Bucket=BUCKET, Key=prefix + name)
        assert c.iso(head["ObjectLockRetainUntilDate"]) == locked_until, name
    # The full number is only in the locked evidence ...
    evidence = json.loads(s3.get_object(Bucket=BUCKET, Key=prefix + "customer-bankid.json")["Body"].read())
    assert evidence["user"]["personalNumber"] == FULL
    # ... never in a log line, a notice, the guest's view or the guest-facing PDF.
    assert FULL not in caplog.text and MASKED not in caplog.text
    assert FULL not in json.dumps(item["notice"], default=str) and MASKED not in json.dumps(item["notice"], default=str)
    view = json.dumps(body_of(guest(cf, "GET", "", rid, token)))
    assert FULL not in view and MASKED not in view
    assert FULL not in json.dumps(item, default=str)  # the request row holds the masked one only (staff)
    # The raw evidence is staff only: the guest's link token can be forwarded.
    assert guest_document(cf, rid, token, "signature")["statusCode"] == 404
    assert guest_document(cf, rid, token, "signed")["statusCode"] == 200
    assert staff(cf, "GET", "/documents/{docId}", request_id=rid,
                 extra_params={"docId": "signature"})["statusCode"] == 200


def test_the_privacy_notice_template_tells_the_guest_about_bankid():
    from shared import privacy_notice
    text = privacy_notice.template({"name": "Roma"})
    assert "BankID" in text and "personnummer" in text and "Personnumret visas aldrig" in text
    assert "31 december 7 år efter leveransåret" in text and "inte heller om du ber oss radera" in text


def test_unlocked_copies_of_the_evidence_are_listed_on_the_row(cf):  # noqa: F811
    """The offers/ copies with the full number stay until the 13-month lifecycle
    rule (deleting them at binding needs s3:DeleteObjectVersion, not granted):
    the row lists every one, so the guest export and an erasure find them."""
    rid, token = locked(cf)
    customer_signs(cf, rid, token)
    restaurant_countersigns(cf, rid)
    item = c.load(LOC_A, rid)
    s3 = boto3.client("s3", region_name=REGION)
    offers = f"{item['tenantId']}/offers/{rid}/"
    holding = sorted(o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET, Prefix=offers).get("Contents") or []
                     if FULL in s3.get_object(Bucket=BUCKET, Key=o["Key"])["Body"].read().decode("utf-8", "ignore"))
    assert holding  # the customer's (and the restaurant signer's) evidence as first written
    assert set(holding) <= set(item["signing"]["pendingEvidenceKept"])
    assert any(k.endswith("-customer-bankid.json") for k in item["signing"]["pendingEvidenceKept"])
