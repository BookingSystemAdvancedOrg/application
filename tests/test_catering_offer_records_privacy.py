"""The guest's name, e-mail and private delivery address in the offer
documents of the catering history (OFFER#vNNNN) go when the request is
anonymised (data-retention or an erasure); a signed contract's row lives as
long as its locked package; the unlocked offers/ evidence copies of a
binding contract are listed in the guest export and cleared by an erasure."""

from datetime import date

import boto3

from shared import retention as r
from test_data_retention import PK as DR_PK, Context, env as dr_env  # noqa: F401 - fixture
from test_guest_privacy import call, env, guest  # noqa: F401 - fixtures
from test_guest_privacy_signature_evidence import OFFERS, PK, signed_with_bankid
from test_retention_rules import P, TODAY
from tenant_support import REGION


def offer_row(rid, version=1, customer_type="private"):
    return {"PK": f"REQUEST#{rid}", "SK": f"OFFER#v{version:04d}", "version": version, "documentHash": "h" * 64,
            "document": {"type": "catering-offer", "requestId": rid, "version": version,
                         "customer": {"type": customer_type, "name": "Anna Gäst", "email": "anna@example.se",
                                      "companyName": None},
                         "delivery": {"date": "2024-09-01", "address": {"street": "Hemvägen 1"}},
                         "totals": {"total": 100000}}}


# --- shared/retention.py


def test_offer_row_update_strips_name_email_and_a_private_address():
    expr, names, values = r.offer_row_anonymise_update(offer_row("q"), {"customerType": "private"}, "now")
    assert "REMOVE" in expr and values[":cn"] == r.ANONYMISED_NAME and values[":da"] == "now"
    assert set(names.values()) >= {"document", "customer", "name", "email", "delivery", "address"}


def test_offer_row_update_keeps_a_company_address_and_is_none_when_done():
    row = offer_row("q", customer_type="company")
    expr, names, _ = r.offer_row_anonymise_update(row, {"customerType": "company"}, "now")
    assert "address" not in names.values()
    done = {**row, "document": {**row["document"], "customer": {"name": r.ANONYMISED_NAME},
                                "delivery": {"address": {"street": "Kontoret 1"}}}}
    assert r.offer_row_anonymise_update(done, {"customerType": "company"}, "now") is None


def test_a_signed_contract_without_payment_lives_as_long_as_its_lock():
    signed = {"status": "delivered", "signedOfferVersion": 1, "signedAt": "2024-08-20T10:00:00Z",
              "deliveryDate": "2024-09-01", "signing": {"lockedUntil": "2031-12-31T23:59:59Z"}}
    assert r.catering_action(signed, TODAY, P) == "anonymise"  # not deleted after 24 months
    assert r.catering_action({**signed, "anonymisedAt": "x"}, TODAY, P) is None
    assert r.catering_action(signed, date(2032, 1, 1), P) == "delete"
    # Signed in a later year than the delivery: the lock ends with the signing year.
    late = {**signed, "anonymisedAt": "x", "signedAt": "2025-01-05T10:00:00Z", "deliveryDate": "2024-12-30"}
    assert r.catering_action(late, date(2032, 6, 1), P) is None
    assert r.catering_action(late, date(2033, 1, 1), P) == "delete"


# --- data-retention


def test_data_retention_strips_the_offer_documents_once(dr_env):  # noqa: F811
    t = dr_env["t"]
    t["catering"].update_item(Key={"PK": DR_PK, "SK": "REQUEST#invoiced"}, UpdateExpression="SET customerType = :p",
                              ExpressionAttributeValues={":p": "private"})
    t["history"].put_item(Item=offer_row("invoiced"))
    # Anonymised earlier by an erasure: picked up by the missing offersAnonymisedAt.
    t["catering"].put_item(Item={"PK": DR_PK, "SK": "REQUEST#erased", "requestId": "erased", "status": "closed",
                                 "deliveryDate": "2026-09-01", "anonymisedAt": "2026-10-01T00:00:00Z",
                                 "customerType": "private", "customerName": r.ANONYMISED_NAME})
    t["history"].put_item(Item=offer_row("erased"))
    summary = dr_env["app"].handler({}, Context())
    assert summary["counts"]["cateringOffersAnonymised"] == 2
    for rid in ("invoiced", "erased"):
        row = t["history"].get_item(Key={"PK": f"REQUEST#{rid}", "SK": "OFFER#v0001"})["Item"]
        assert row["document"]["customer"] == {"type": "private", "name": r.ANONYMISED_NAME, "companyName": None}
        assert "address" not in row["document"]["delivery"] and row["documentHash"] == "h" * 64
        request = t["catering"].get_item(Key={"PK": DR_PK, "SK": f"REQUEST#{rid}"})["Item"]
        assert request["offersAnonymisedAt"]
    assert "Anna" not in str(t["history"].scan()["Items"])
    assert dr_env["app"].handler({}, Context())["counts"] == {}


# --- guest-privacy


def test_erasure_strips_the_offer_documents(env, guest):  # noqa: F811
    signed_with_bankid(guest)
    guest["history"].put_item(Item=offer_row("q1"))
    body = call(env, "POST", "/privacy/guests/erase", {"email": "anna@example.se"})[1]
    assert body["offerRecordsAnonymised"] == 1
    row = guest["history"].get_item(Key={"PK": "REQUEST#q1", "SK": "OFFER#v0001"})["Item"]
    assert row["document"]["customer"]["name"] == r.ANONYMISED_NAME and "email" not in row["document"]["customer"]
    assert "address" not in row["document"]["delivery"]
    assert guest["catering"].get_item(Key={"PK": PK, "SK": "REQUEST#q1"})["Item"]["offersAnonymisedAt"]


def test_export_lists_the_unlocked_copy_and_erasure_clears_it(env, guest, monkeypatch):  # noqa: F811
    copies = [OFFERS + "v0001-customer-bankid.json", OFFERS + "v0001-restaurant-bankid.json"]
    signed_with_bankid(guest)
    guest["catering"].update_item(Key={"PK": PK, "SK": "REQUEST#q1"},
                                  UpdateExpression="SET signing.pendingEvidenceKept = :k",
                                  ExpressionAttributeValues={":k": copies})
    (req,) = call(env, "GET", "/privacy/guests", query={"email": "anna@example.se"})[1]["cateringRequests"]
    locked, copy = req["signatureEvidence"]
    assert locked["locked"] is True
    assert copy == {"file": "v0001-customer-bankid.json", "method": "bankid", "signedAt": locked["signedAt"],
                    "contains": locked["contains"], "locked": False, "copyOf": "customer-bankid.json"}
    s3 = boto3.client("s3", region_name=REGION)
    s3.create_bucket(Bucket="docs", CreateBucketConfiguration={"LocationConstraint": REGION})
    for key in copies:
        s3.put_object(Bucket="docs", Key=key, Body=b"x")
    monkeypatch.setenv("CATERING_DOCUMENTS_BUCKET_NAME", "docs")
    body = call(env, "POST", "/privacy/guests/erase", {"email": "anna@example.se"})[1]
    assert body["documentsDeleted"] == 2
    assert [k["file"] for k in body["keptEvidence"][0]["kept"]] == ["customer-bankid.json"]
    item = guest["catering"].get_item(Key={"PK": PK, "SK": "REQUEST#q1"})["Item"]
    assert "pendingEvidenceKept" not in item["signing"]
