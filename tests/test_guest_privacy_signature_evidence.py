"""guest-privacy and the BankID evidence of a catering contract (GDPR): the
export lists it, an erasure keeps the locked contract evidence (contract and
bookkeeping), says why, and erases everything else."""

import json
from datetime import datetime, timezone

import boto3
import pytest

from test_guest_privacy import ANNA, call, env, guest  # noqa: F401 - fixtures
from tenant_support import LOC_A, REGION, TENANT_A

PK = f"LOCATION#{LOC_A}"
SIGNED = f"{TENANT_A}/signed/q1/v0001/"
OFFERS = f"{TENANT_A}/offers/q1/"
LOCKED_UNTIL = "2032-12-31T23:59:59Z"


def signed_with_bankid(guest, **extra):  # noqa: F811
    customer = {"name": "Anna Gäst", "personalNumberMasked": "19800101-****", "method": "bankid",
                "signedAt": "2025-01-03T10:00:00Z", "evidenceKey": SIGNED + "customer-bankid.json"}
    guest["catering"].put_item(Item={
        "PK": PK, "SK": "REQUEST#q1", "requestId": "q1", "status": "closed", "customerType": "private",
        "signedOfferVersion": 1, "signedPdfKey": SIGNED + "signed.pdf", "invoiceNumber": "F-1",
        "signatory": {"name": "Anna Gäst", "role": "Beställare"},
        "signature": {k: customer[k] for k in ("name", "personalNumberMasked", "method", "signedAt", "evidenceKey")},
        "signing": {"offerVersion": 1, "pdfKey": OFFERS + "v0001.pdf", "pdfSha256": "a" * 64,
                    "lockedUntil": LOCKED_UNTIL,
                    "order": {"provider": "bankid_direct", "ref": "q1-v0001-abc", "pdfSha256": "a" * 64,
                              "summary": "## Bistro Linnea\n\nKund: Anna Gäst",
                              "parties": [{"role": "customer", "name": "Anna Gäst", "email": "anna@example.se"}],
                              "sessions": {"customer": {"signer": {"name": "Anna Gäst"}, "signedAt": 1}}},
                    "signatures": {"customer": customer,
                                   "restaurant": {"name": "Karl Kock", "personalNumberMasked": "19700101-****",
                                                  "method": "bankid", "evidenceKey": SIGNED + "restaurant-bankid.json"}}},
        **ANNA, "customerEmail": "anna@example.se", **extra})


def test_export_lists_the_bankid_evidence_never_its_contents(env, guest):  # noqa: F811
    signed_with_bankid(guest)
    (req,) = call(env, "GET", "/privacy/guests", query={"email": "anna@example.se"})[1]["cateringRequests"]
    assert req["signatureEvidence"] == [{
        "file": "customer-bankid.json", "method": "bankid", "signedAt": "2025-01-03T10:00:00Z",
        "contains": ["namn", "personnummer", "IP-adress och enhet", "den signerade texten", "BankID-signatur",
                     "OCSP-svar"],
        "locked": True, "alsoIn": ["manifest.json", "signed.pdf"], "legalBasis": "avtal och bokföringslagen 7 kap. 2 §",
        "lockedUntil": LOCKED_UNTIL}]
    assert "evidenceKey" not in json.dumps(req)  # no bucket keys in the guest's hands


def test_export_marks_a_first_signature_of_an_unbound_offer_unlocked(env, guest):  # noqa: F811
    guest["catering"].put_item(Item={
        "PK": PK, "SK": "REQUEST#q1", "requestId": "q1", "status": "expired",
        "signing": {"offerVersion": 1, "order": {"provider": "bankid_direct"}, "signatures": {"customer": {
            "name": "Anna Gäst", "method": "simple_acceptance", "signedAt": "2025-01-03T10:00:00Z",
            "evidenceKey": OFFERS + "v0001-customer-acceptance.json"}}},
        **ANNA, "customerEmail": "anna@example.se"})
    (req,) = call(env, "GET", "/privacy/guests", query={"email": "anna@example.se"})[1]["cateringRequests"]
    (evidence,) = req["signatureEvidence"]
    assert evidence["locked"] is False and evidence["file"] == "v0001-customer-acceptance.json"
    assert "personnummer" not in evidence["contains"] and "lockedUntil" not in evidence


def test_erase_keeps_the_locked_evidence_says_why_and_erases_the_rest(env, guest):  # noqa: F811
    signed_with_bankid(guest)
    status, body = call(env, "POST", "/privacy/guests/erase", {"email": "anna@example.se"})
    assert status == 200
    note = {"legalBasis": "avtal och bokföringslagen 7 kap. 2 §",
            "kept": [{"file": "customer-bankid.json", "alsoIn": ["manifest.json", "signed.pdf"],
                      "lockedUntil": LOCKED_UNTIL}]}
    (kept,) = body["keptEvidence"]
    assert kept["id"] == "q1" and kept["locationId"] == LOC_A and {k: kept[k] for k in note} == note
    req = guest["catering"].get_item(Key={"PK": PK, "SK": "REQUEST#q1"})["Item"]
    assert {k: req["privacyErasure"][k] for k in note} == note and req["privacyErasure"]["at"]
    assert req["customerName"] == "Anonymiserad" and "signatory" not in req and "customerEmail" not in req
    assert req["signature"] == {"method": "bankid", "signedAt": "2025-01-03T10:00:00Z",
                                "evidenceKey": SIGNED + "customer-bankid.json"}
    customer = req["signing"]["signatures"]["customer"]
    assert "name" not in customer and "personalNumberMasked" not in customer
    assert customer["evidenceKey"] == SIGNED + "customer-bankid.json"
    assert req["signing"]["signatures"]["restaurant"]["name"] == "Karl Kock"  # staff, not the guest
    assert req["signing"]["order"] == {"provider": "bankid_direct", "ref": "q1-v0001-abc", "pdfSha256": "a" * 64}
    assert "Anna" not in json.dumps(req, default=str)
    # Again: the row is anonymised already, the kept evidence is still reported.
    again = call(env, "POST", "/privacy/guests/erase", {"email": "anna@example.se"})[1]
    assert again["anonymised"] == 0


def test_erase_deletes_the_unlocked_offer_files_when_it_has_the_bucket(env, guest, monkeypatch):  # noqa: F811
    s3 = boto3.client("s3", region_name=REGION)
    s3.create_bucket(Bucket="docs", CreateBucketConfiguration={"LocationConstraint": REGION})
    s3.put_bucket_versioning(Bucket="docs", VersioningConfiguration={"Status": "Enabled"})
    for key in (OFFERS + "v0001.pdf", OFFERS + "v0002.pdf", OFFERS + "v0002.pdf", OFFERS + "v0001-customer-bankid.json",
                SIGNED + "customer-bankid.json", f"{TENANT_A}/offers/q2/v0001.pdf"):
        s3.put_object(Bucket="docs", Key=key, Body=b"x")
    signed_with_bankid(guest)
    call(env, "POST", "/privacy/guests/erase", {"email": "anna@example.se"})  # without the bucket: S3 untouched
    assert len(s3.list_object_versions(Bucket="docs")["Versions"]) == 6
    guest["catering"].delete_item(Key={"PK": PK, "SK": "REQUEST#q1"})
    signed_with_bankid(guest)
    monkeypatch.setenv("CATERING_DOCUMENTS_BUCKET_NAME", "docs")
    body = call(env, "POST", "/privacy/guests/erase", {"email": "anna@example.se"})[1]
    assert body["documentsDeleted"] == 3  # both versions of v0002.pdf and the pending evidence copy
    left = sorted(v["Key"] for v in s3.list_object_versions(Bucket="docs")["Versions"])
    # The signed version's offer PDF, the locked package and another request stay.
    assert left == sorted([OFFERS + "v0001.pdf", SIGNED + "customer-bankid.json", f"{TENANT_A}/offers/q2/v0001.pdf"])


LATER, EARLIER = datetime(2099, 1, 1, tzinfo=timezone.utc), datetime(2020, 1, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize("message, until, status", [
    ("Access Denied because object protected by object lock.", None, 200), ("Access Denied", None, 503),
    ("Access Denied", LATER, 200), ("Access Denied", EARLIER, 503)])
def test_a_locked_offer_file_stays_and_is_counted(env, guest, monkeypatch, message, until, status):  # noqa: F811
    """S3 answers 200 and lists what it did not delete: a lock is reported, anything else fails the erasure."""
    s3 = boto3.client("s3", region_name=REGION)
    s3.create_bucket(Bucket="docs", CreateBucketConfiguration={"LocationConstraint": REGION})
    for key in (OFFERS + "v0002.pdf", OFFERS + "v0003.pdf"):
        s3.put_object(Bucket="docs", Key=key, Body=b"x")
    signed_with_bankid(guest)
    monkeypatch.setenv("CATERING_DOCUMENTS_BUCKET_NAME", "docs")
    real = boto3.client

    def client(name, *args, **kwargs):
        made = real(name, *args, **kwargs)
        if name == "s3":
            made.delete_objects = lambda **_: {"Errors": [
                {"Key": OFFERS + "v0002.pdf", "VersionId": "v", "Code": "AccessDenied", "Message": message}]}
            if until:
                made.get_object_retention = lambda **_: {"Retention": {"Mode": "COMPLIANCE", "RetainUntilDate": until}}
        return made

    monkeypatch.setattr(boto3, "client", client)
    answer, body = call(env, "POST", "/privacy/guests/erase", {"email": "anna@example.se"})
    assert answer == status
    if status == 200:
        assert (body["documentsDeleted"], body["documentsLocked"]) == (1, 1)
