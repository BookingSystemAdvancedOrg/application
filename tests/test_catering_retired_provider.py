"""Offers in flight from a signing provider that is no longer active: the
guest page, the admin page, status polls, the webhook and the lifecycle
never dead-end on it. The stale order is dropped and the party simply
starts again with BankID; signatures already recorded stay valid."""

import json
from types import SimpleNamespace

import boto3

from shared import catering as c
from shared import signing
from test_catering import (BUCKET, LOC_A, REGION, body_of, env, guest, sent_offer, staff,  # noqa: F401 - env
                           stream_record)
from test_catering_signing import webhook
from test_catering_v2 import cf, customer_signs, locked, restaurant_countersigns  # noqa: F401 - cf fixture

OLD = "retired-esign"  # a provider name this code does not run


def retire(rid, **sessions):
    """Stores the request's order as the retired provider left it."""
    item = c.load(LOC_A, rid)
    order = {**item["signing"]["order"], "provider": OLD, "documentId": "doc-123", "sessions": sessions}
    c.dynamo.table(c.requests_table()).update_item(
        Key=c.request_key(LOC_A, rid), UpdateExpression="SET signing.#o = :o",
        ExpressionAttributeNames={"#o": "order"}, ExpressionAttributeValues={":o": order})
    return order


def history(rid):
    return [e for e in c.history(rid) if e.get("action")]


def test_renew_keeps_the_document_and_drops_everything_of_the_old_provider(env):  # noqa: F811
    old = {"provider": OLD, "ref": "r1-v0002-abcdefgh", "pdfSha256": "f" * 64, "summary": "## Roma",
           "parties": [{"role": "customer", "name": "Anna", "email": "a@x.se", "providerId": "p1"},
                       {"role": "restaurant", "name": "Roma"}],
           "callbackToken": "old-token", "documentId": "doc-123", "sessions": {"customer": {"signedAt": 1}}}
    assert signing.retired(old) and not signing.retired({"provider": "bankid_direct"}) and not signing.retired(None)
    fresh = signing.renew(old, "r1", 2, "https://api.example.se/cb?l=a&r=r1")
    assert fresh["provider"] == signing.provider() and not signing.retired(fresh)
    assert fresh["pdfSha256"] == old["pdfSha256"] and fresh["summary"] == "## Roma" and fresh["sessions"] == {}
    assert fresh["parties"] == [{"role": "customer", "name": "Anna", "email": "a@x.se"},
                                {"role": "restaurant", "name": "Roma", "email": None}]
    assert fresh["ref"].startswith("r1-v0002-") and fresh["callbackToken"] != "old-token"
    assert fresh["callbackUrl"] == f"https://api.example.se/cb?l=a&r=r1&t={fresh['callbackToken']}"
    assert "documentId" not in fresh


def test_guest_with_an_open_old_session_starts_again_with_bankid(cf):  # noqa: F811
    rid, token = locked(cf)
    old = retire(rid, customer={"kind": "redirect", "startedAt": 1, "signedAt": 2})  # never recorded: no evidence
    view = body_of(guest(cf, "GET", "", rid, token))
    assert view["canSign"] is True and not view.get("signingOpen")  # no auto-poll on a stale order
    start = body_of(guest(cf, "POST", "/sign", rid, token))
    assert start["kind"] == "bankid" and start["autoStartToken"]
    order = c.load(LOC_A, rid)["signing"]["order"]
    assert order["provider"] == "simulator" and order["ref"] != old["ref"] and set(order["sessions"]) == {"customer"}
    assert order["pdfSha256"] == old["pdfSha256"] and order["callbackToken"] != old["callbackToken"]
    started = [e for e in history(rid) if e["action"] == "signing_started_customer"]
    assert started and started[-1]["replaced"] == "provider_retired"
    assert body_of(guest(cf, "POST", "/sign/status", rid, token))["status"] == "pending"
    assert body_of(guest(cf, "POST", "/sign/status", rid, token))["status"] == "complete"
    assert c.load(LOC_A, rid)["status"] == c.CUSTOMER_SIGNED
    assert restaurant_countersigns(cf, rid)["status"] == c.SIGNED


def test_a_status_poll_on_the_old_session_drops_it_instead_of_a_409(cf):  # noqa: F811
    rid, token = locked(cf)
    retire(rid, customer={"kind": "redirect", "startedAt": 1})
    assert body_of(guest(cf, "POST", "/sign/status", rid, token)) == {"status": "failed", "hintCode": "cancelled"}
    order = c.load(LOC_A, rid)["signing"]["order"]
    assert order["provider"] == "simulator" and order["sessions"] == {}
    failed = [e for e in history(rid) if e["action"] == "signing_failed_customer"]
    assert failed[-1]["hint"] == "provider_retired"
    customer_signs(cf, rid, token)  # the button simply works again
    assert c.load(LOC_A, rid)["status"] == c.CUSTOMER_SIGNED


def test_the_restaurant_countersigns_with_bankid_after_the_guest_signed_with_the_old_provider(cf):  # noqa: F811
    rid, token = locked(cf)
    customer_signs(cf, rid, token)  # recorded with its evidence under offers/, as the old provider's was
    retire(rid, customer={"signedAt": 5}, restaurant={"kind": "redirect", "startedAt": 1})
    view = body_of(staff(cf, "GET", request_id=rid))
    assert not view.get("signingOpen")
    # A status poll first (the admin page was open): failed, then a fresh start.
    assert body_of(staff(cf, "POST", "/restaurant-sign/status", request_id=rid)) == {"state": "failed",
                                                                                   "hint": "cancelled"}
    request = restaurant_countersigns(cf, rid)
    assert request["status"] == c.SIGNED
    item = c.load(LOC_A, rid)
    assert item["signing"]["order"]["provider"] == "simulator"
    manifest = json.loads(boto3.client("s3", region_name=REGION).get_object(
        Bucket=BUCKET, Key=item["signedPdfKey"].rsplit("/", 1)[0] + "/manifest.json")["Body"].read())
    assert {"customer-bankid.json", "restaurant-bankid.json"} <= set(manifest["files"])


def test_legacy_restaurant_first_starts_again_too(env):  # noqa: F811
    rid, token = sent_offer(env, sign=False)
    retire(rid)
    assert staff(env, "POST", "/restaurant-sign", request_id=rid)["statusCode"] == 200
    assert body_of(staff(env, "POST", "/restaurant-sign/status", request_id=rid))["state"] == "pending"
    assert body_of(staff(env, "POST", "/restaurant-sign/status", request_id=rid))["state"] == "signed"


def test_the_old_providers_callback_records_nothing_and_raises_no_alarm(cf):  # noqa: F811
    rid, token = locked(cf)
    old = retire(rid, customer={"signedAt": 5, "method": "provider", "signer": {"name": "X"}})
    response = webhook(cf, rid, old["callbackToken"])
    assert response["statusCode"] == 200 and json.loads(response["body"]) == {"result": "handled", "recorded": []}
    item = c.load(LOC_A, rid)
    assert item["status"] == c.OFFER_SENT and not (item["signing"].get("signatures") or {}).get("customer")


def test_expiry_never_keeps_an_old_order_as_stale(cf, monkeypatch):  # noqa: F811
    rid, _ = locked(cf)
    retire(rid, customer={"kind": "redirect", "startedAt": 1})
    monkeypatch.delenv("SIGNING_PROVIDER_SECRET_ARN")  # no secret: a live order would be kept for the webhook
    ctx = SimpleNamespace(invoked_function_arn="arn:fn")
    assert cf.m["lifecycle"].handler({"action": "expire", "kind": "offer", "locationId": LOC_A, "requestId": rid},
                                     ctx) == {"result": "expired"}
    item = c.load(LOC_A, rid)
    assert item["status"] == c.EXPIRED and "staleSigningOrder" not in item

