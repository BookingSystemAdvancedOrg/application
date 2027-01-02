"""Gift cards (feature E, ADR-E, CONTRACTS.md 6.E, 9.2): routes E1-E13, the
stripe.event / checkout.giftcard / accounting.events /
privacy / purge hooks, the nightly expiry and the two-tenant isolation
suite. Stripe is a fake; nothing leaves the test."""

import importlib.util
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from shared import accounting, events, orders
from shared import stripe_client as stripe
from shared import tenant as shared_tenant
from shared.features import gift_cards as gc
from tenant_support import (LOC_A, LOC_A2, LOC_B, REGION, TENANT_A, TENANT_B, TENANT_TABLE, features_on, location_row,
                            seed_tenancy, tenant_row, with_tenant_claims)

ROOT = Path(__file__).parents[1] / "functions"
TABLE = "test-gift-cards"
NOW = datetime(2026, 11, 4, 12, 0, tzinfo=timezone.utc)
ACCT_A, ACCT_B = "acct_aaaaaaaaaaaaaa", "acct_bbbbbbbbbbbbbb"
P1, P2 = "01PURCHASEAAAAAAAAAAAAAAAA", "01PURCHASEBBBBBBBBBBBBBBBB"


def load(name):
    spec = importlib.util.spec_from_file_location(f"gc_{name.replace('-', '_')}", ROOT / name / "app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeStripe:
    def __init__(self):
        self.calls = []
        self.fail = False

    def __call__(self, method, path, params=None, *, account=None, idempotency_key=None):
        self.calls.append({"method": method, "path": path, "params": params, "account": account,
                           "key": idempotency_key})
        if self.fail:
            raise stripe.StripeUnavailable("down")
        offers = {"payment_method_types": list(self.offers)} if getattr(self, "offers", None) is not None else {}
        if path == "/v1/payment_intents":
            pid = f"pi_{idempotency_key[-10:]}"
            return {"id": pid, "client_secret": f"{pid}_secret", "amount": params["amount"], **offers}
        if method == "GET" and path.startswith("/v1/payment_intents/"):
            pid = path.rsplit("/", 1)[-1]
            return {"id": pid, "client_secret": f"{pid}_secret", "status": "requires_payment_method", **offers}
        return {"id": f"re_{len(self.calls)}", "status": "succeeded"}


class FakeLambda:
    def __init__(self):
        self.calls = []

    def invoke(self, **kwargs):
        self.calls.append(json.loads(kwargs["Payload"]))
        return {"StatusCode": 202}


@pytest.fixture
def env(monkeypatch):
    with mock_aws():
        monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
        monkeypatch.setenv("ENVIRONMENT", "dev")
        monkeypatch.setenv("GIFT_CARDS_TABLE_NAME", TABLE)
        monkeypatch.setenv("NOTIFICATION_FUNCTION_NAME", "dev-notification:live")
        monkeypatch.setenv("USER_TABLE_NAME", "test-user")
        secret = boto3.client("secretsmanager", region_name=REGION).create_secret(Name="pepper", SecretString="p" * 48)
        monkeypatch.setenv("GIFT_CARD_PEPPER_SECRET_ARN", secret["ARN"])
        on = features_on("giftCards")
        seed_tenancy(monkeypatch,
                     tenant_a=tenant_row(TENANT_A, features=on, stripe={"accountId": ACCT_A, "chargesEnabled": True}),
                     tenant_b=tenant_row(TENANT_B, features=on, stripe={"accountId": ACCT_B, "chargesEnabled": True}),
                     locations_a=[location_row(TENANT_A, LOC_A, timezone="Europe/Stockholm"),
                                  location_row(TENANT_A, LOC_A2)],
                     locations_b=[location_row(TENANT_B, LOC_B)])
        boto3.client("dynamodb", region_name=REGION).create_table(
            TableName=TABLE, BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"}
                                  for a in ("PK", "SK", "GSI1PK", "GSI1SK", "GSI2PK", "GSI2SK")],
            GlobalSecondaryIndexes=[
                {"IndexName": "byLocationDay", "Projection": {"ProjectionType": "ALL"},
                 "KeySchema": [{"AttributeName": "GSI1PK", "KeyType": "HASH"},
                               {"AttributeName": "GSI1SK", "KeyType": "RANGE"}]},
                {"IndexName": "byExpiry", "Projection": {"ProjectionType": "KEYS_ONLY"},
                 "KeySchema": [{"AttributeName": "GSI2PK", "KeyType": "HASH"},
                               {"AttributeName": "GSI2SK", "KeyType": "RANGE"}]}])
        from shared import dynamo
        dynamo._resource = None
        dynamo._client = None
        gc.reset_pepper()
        fake = FakeStripe()
        monkeypatch.setattr(stripe, "request", fake)
        clock = SimpleNamespace(value=NOW)
        monkeypatch.setattr(gc, "now", lambda: clock.value)
        published = []
        monkeypatch.setattr(events, "publish", lambda f, t, d: published.append((t, d)) or "id")
        api = load("gift-cards")
        mail = FakeLambda()
        api._clients["lambda"] = mail
        yield SimpleNamespace(api=api, stripe=fake, mail=mail, clock=clock, published=published,
                              res=boto3.resource("dynamodb", region_name=REGION))
        dynamo._resource = None
        dynamo._client = None


# --- helpers -----------------------------------------------------------------------------------

def http_call(e, method, template, *, params=None, body=None, query=None, claims=None):
    event = {"routeKey": f"{method} {template}", "pathParameters": dict(params or {}), "queryStringParameters": query,
             "headers": {}, "requestContext": {"http": {"method": method, "sourceIp": "203.0.113.5"}},
             "body": json.dumps(body) if body is not None else None}
    if claims:
        with_tenant_claims(event, *claims)
    response = e.api.handler(event, None)
    return response["statusCode"], (json.loads(response["body"]) if response.get("body") else None)


OWNER_A, OWNER_B, STAFF_A = (TENANT_A, "owner_user"), (TENANT_B, "owner_user"), (TENANT_A, "staff_user")


def enable(e, claims=OWNER_A, **over):
    body = {"enabled": True, "amountsSek": [250, 500, 1000], "customMinSek": 100, "customMaxSek": 5000,
            "validityMonths": 24, "version": 0, **over}
    return http_call(e, "PUT", "/tenant/gift-cards/settings", body=body, claims=claims)


def buy(e, purchase_id=P1, loc=LOC_A, amount=500, **over):
    body = {"purchaseId": purchase_id, "amountSek": amount, "buyerEmail": "Kopare@Example.se",
            "recipientName": "Sara", "recipientEmail": "sara@example.se", "message": "Grattis!", **over}
    return http_call(e, "POST", "/public/locations/{locationId}/gift-cards/checkout", params={"locationId": loc},
                     body=body)


def succeed(e, purchase_id=P1, tenant=TENANT_A, account=ACCT_A, amount=50000, meta_tenant=None):
    pid = f"pi_{('giftcard-' + purchase_id)[-10:]}"
    return e.api.handler({"hook": "stripe.event", "hookVersion": 1, "tenantId": tenant,
                          "type": "payment_intent.succeeded", "account": account,
                          "object": {"id": pid, "amount": amount, "metadata": {
                              "kind": "giftcard", "tenantId": meta_tenant or tenant, "purchaseId": purchase_id}}})


def issued_code(e):
    text = e.mail.calls[-1]["notice"]["text"]
    return re.search(r"Kod: ([0-9A-Z-]{19})", text).group(1)


def issue(e, purchase_id=P1, loc=LOC_A, claims=OWNER_A, amount=500):
    tenant_id = claims[0]
    if not e.res.Table(TABLE).get_item(Key=gc.settings_key(tenant_id)).get("Item"):
        enable(e, claims=claims)
    assert buy(e, purchase_id, loc=loc, amount=amount)[0] == 200
    assert succeed(e, purchase_id, tenant=tenant_id, account=ACCT_A if tenant_id == TENANT_A else ACCT_B,
                   amount=amount * 100)["result"] == "issued"
    return issued_code(e), gc.card_id_for(purchase_id)


def hook(e, name, **fields):
    return e.api.handler({"hook": name, "hookVersion": 1, **fields})


# --- E4/E5 settings and E1 offer ----------------------------------------------------------------

def test_settings_owner_only_validation_and_version(env):
    status, body = http_call(env, "GET", "/tenant/gift-cards/settings", claims=OWNER_A)
    assert status == 200 and body["enabled"] is False and body["validityMonths"] == 24
    assert enable(env, validityMonths=6)[1]["code"] == "invalid_validity"
    assert enable(env, amountsSek=[50])[1]["code"] == "invalid_amount"
    assert enable(env, claims=STAFF_A)[1]["error"] == "no_access"
    assert enable(env)[1]["version"] == 1
    assert enable(env)[1]["code"] == "changed_retry"


OFFER = "/public/locations/{locationId}/gift-cards/offer"


def test_offer_public_and_off(env):
    assert http_call(env, "GET", OFFER, params={"locationId": LOC_A})[0] == 404
    enable(env)
    status, body = http_call(env, "GET", OFFER, params={"locationId": LOC_A})
    assert status == 200 and body == {"amountsSek": [250, 500, 1000], "customMinSek": 100, "customMaxSek": 5000,
                                      "validityMonths": 24}
    shared_tenant.reset_caches()
    env.res.Table(TENANT_TABLE).put_item(Item=tenant_row(TENANT_A, features=features_on("marketing")))
    shared_tenant.reset_caches()
    assert http_call(env, "GET", OFFER, params={"locationId": LOC_A})[0] == 404


# --- E2 checkout and the webhook issue -------------------------------------------------------------

def test_checkout_validation_and_idempotent(env):
    enable(env)
    assert buy(env, amount=50)[1]["code"] == "invalid_amount"
    assert buy(env, buyerEmail="nope")[1]["code"] == "invalid_email"
    assert buy(env, message="x" * 301)[1]["code"] == "message_too_long"
    status, first = buy(env)
    assert status == 200 and first["amountSek"] == 500 and first["clientSecret"].endswith("_secret")
    assert first["expiresAt"].startswith("2028-11-04")
    again = buy(env)[1]
    assert again["clientSecret"] == first["clientSecret"]
    # the retry reads the stored PaymentIntent (no second create, valid after Stripe's 24 h key window)
    assert [(c["method"], c["path"]) for c in env.stripe.calls] == [
        ("POST", "/v1/payment_intents"), ("GET", f"/v1/payment_intents/{first['clientSecret'][:-7]}")]
    assert env.stripe.calls[1]["account"] == ACCT_A
    assert {c["key"] for c in env.stripe.calls if c["method"] == "POST"} == {f"giftcard-{P1}"}
    assert env.stripe.calls[0]["account"] == ACCT_A
    assert env.stripe.calls[0]["params"]["metadata"]["kind"] == "giftcard"
    assert buy(env, amount=1000)[1]["code"] == "changed_retry"
    env.stripe.fail = True
    assert buy(env, P2)[1]["code"] == "stripe_unavailable"


def test_webhook_issues_once_and_never_stores_the_code(env):
    code, card_id = issue(env)
    assert succeed(env)["result"] == "already_issued"  # replay
    assert len(env.mail.calls) == 1
    notice = env.mail.calls[0]["notice"]
    assert notice["kind"] == "gift-cards.code" and notice["to"] == "sara@example.se"
    raw = code.replace("-", "")
    rows = json.dumps([{k: str(v) for k, v in i.items()} for i in env.res.Table(TABLE).scan()["Items"]])
    assert raw not in rows and code not in rows
    assert all(raw not in json.dumps(d) for _, d in env.published)
    card = gc.get_card(TENANT_A, card_id)
    assert card["last4"] == raw[-4:] and int(card["balanceOre"]) == 50000
    assert ("GiftCard.Sold", {"tenantId": TENANT_A, "cardId": card_id, "locationId": LOC_A, "amountOre": 50000,
                              "expiresAt": card["expiresAt"]}) in env.published


def test_same_event_from_a_foreign_account_changes_nothing(env):
    enable(env)
    buy(env)
    assert succeed(env, account=ACCT_B)["result"] == "ignored:account_mismatch"
    assert succeed(env, tenant=TENANT_B, account=ACCT_B, meta_tenant=TENANT_B)["result"] == "ignored:unknown_purchase"
    assert gc.get_card(TENANT_A, gc.card_id_for(P1)) is None and env.mail.calls == []


def failed(e, purchase_id=P1):
    pid = f"pi_{('giftcard-' + purchase_id)[-10:]}"
    return e.api.handler({"hook": "stripe.event", "hookVersion": 1, "tenantId": TENANT_A,
                          "type": "payment_intent.payment_failed", "account": ACCT_A,
                          "object": {"id": pid, "amount": 50000, "metadata": {
                              "kind": "giftcard", "tenantId": TENANT_A, "purchaseId": purchase_id}}})


def test_failed_then_succeeded_issues_once(env):
    enable(env)
    buy(env)
    assert failed(env)["result"] == "failed"  # card declined; the guest retries on the same PaymentIntent
    purchase = env.res.Table(TABLE).get_item(Key=gc.purchase_key(TENANT_A, P1))["Item"]
    assert purchase["status"] == "failed"
    assert succeed(env)["result"] == "issued"
    assert succeed(env)["result"] == "already_issued"
    assert failed(env)["result"] == "failed"  # a late failure event changes nothing
    purchase = env.res.Table(TABLE).get_item(Key=gc.purchase_key(TENANT_A, P1))["Item"]
    assert purchase["status"] == "issued" and "ttl" not in purchase
    assert len(env.mail.calls) == 1
    assert gc.get_card(TENANT_A, gc.card_id_for(P1))["status"] == "active"
    issues = [t for t in gc.transactions(TENANT_A, gc.card_id_for(P1)) if t["kind"] == "issue"]
    assert len(issues) == 1


def test_webhook_amount_mismatch_ignored(env):
    enable(env)
    buy(env)
    assert succeed(env, amount=100)["result"] == "ignored:mismatch"


# --- E3 balance ----------------------------------------------------------------------------

def test_balance(env):
    code, card_id = issue(env)
    path = "/public/locations/{locationId}/gift-cards/balance"
    status, body = http_call(env, "POST", path, params={"locationId": LOC_A}, body={"code": code.lower()})
    assert status == 200 and body["balanceSek"] == 500 and body["status"] == "active"
    assert http_call(env, "POST", path, params={"locationId": LOC_A}, body={"code": "AAAA-BBBB"})[0] == 404
    assert http_call(env, "POST", path, params={"locationId": LOC_B}, body={"code": code})[0] == 404  # B's site
    assert gc.find_card_by_code(TENANT_A, code)["cardId"] == card_id


# --- redemptions (balance changes) ----------------------------------------------------------------

def redeem(e, code, tx="01PAYMENTAAAAAAAAAAAAAAAAA", amount=12000, loc=LOC_A):
    """A redemption as the online checkout makes it, straight on the card."""
    card = gc.find_card_by_code(TENANT_A, code)
    try:
        _, txr, _ = gc.change_balance(TENANT_A, card["cardId"], tx, -amount, "redeem", "online", loc)
    except gc.GiftCardError as exc:
        return exc.status, {"code": exc.code}
    return 200, {"balanceAfterSek": int(txr["balanceAfterOre"]) // 100}


def test_concurrent_redemptions_never_go_negative(env):
    code, card_id = issue(env, amount=250)
    real = gc.get_card
    stale = {}

    def racing(tenant_id, cid):  # both writers read the same version first
        if cid not in stale:
            stale[cid] = real(tenant_id, cid)
            return stale[cid]
        return real(tenant_id, cid)
    gc.get_card = racing
    try:
        first = redeem(env, code, tx="01PAYMENTXXXXXXXXXXXXXXXXXX", amount=20000)
        second = redeem(env, code, tx="01PAYMENTYYYYYYYYYYYYYYYYYY", amount=20000)
    finally:
        gc.get_card = real
    assert first[0] == 200 and second[1]["code"] == "insufficient_balance"
    assert int(gc.get_card(TENANT_A, card_id)["balanceOre"]) == 5000


# --- checkout.giftcard (online) -------------------------------------------------------------------

def test_online_reserve_reverse_and_refund_once(env):
    code, card_id = issue(env, amount=250)
    reserve = hook(env, "checkout.giftcard", tenantId=TENANT_A, op="reserve", locationId=LOC_A, orderId="ord1",
                   code=code, totalOre=40000)
    assert reserve == {"ok": True, "debitedOre": 25000, "cardId": card_id, "cardLast4": code[-4:]}
    again = hook(env, "checkout.giftcard", tenantId=TENANT_A, op="reserve", locationId=LOC_A, orderId="ord1",
                 code=code, totalOre=40000)
    assert again["debitedOre"] == 25000
    assert gc.get_card(TENANT_A, card_id)["status"] == "used"
    rev = hook(env, "checkout.giftcard", tenantId=TENANT_A, op="reverse", locationId=LOC_A, orderId="ord1")
    assert rev == {"ok": True, "reversedOre": 25000}
    assert hook(env, "checkout.giftcard", tenantId=TENANT_A, op="reverse", locationId=LOC_A,
                orderId="ord1")["reversedOre"] == 25000
    assert hook(env, "checkout.giftcard", tenantId=TENANT_A, op="refund", locationId=LOC_A,
                orderId="ord1")["reversedOre"] == 0  # one credit per order
    assert int(gc.get_card(TENANT_A, card_id)["balanceOre"]) == 25000
    miss = hook(env, "checkout.giftcard", tenantId=TENANT_B, op="reserve", locationId=LOC_B, orderId="o2", code=code,
                totalOre=100)
    assert miss["code"] == "gift_card_not_found"  # A's code at B


def test_an_order_is_refunded_in_parts_never_more_than_it_took(env):
    code, card_id = issue(env, amount=250)
    order = {"tenantId": TENANT_A, "locationId": LOC_A, "orderId": "ord1"}
    hook(env, "checkout.giftcard", **order, op="reserve", code=code, totalOre=20000)

    def part(n, amount):
        return hook(env, "checkout.giftcard", **order, op="refundPart", n=n, amountOre=amount)
    assert part(1, 5000) == {"ok": True, "reversedOre": 5000, "creditedOre": 5000}
    assert part(1, 5000) == {"ok": True, "reversedOre": 5000, "creditedOre": 5000}  # sent again: once
    assert hook(env, "checkout.giftcard", **order, op="reserve", code=code, totalOre=20000)["code"] == "changed_retry"
    assert part(2, 99999)["reversedOre"] == 15000
    assert part(3, 1) == {"ok": True, "reversedOre": 0, "creditedOre": 20000}
    assert int(gc.get_card(TENANT_A, card_id)["balanceOre"]) == 25000
    for bad in ({"n": 0, "amountOre": 1}, {"n": 1, "amountOre": -1}, {"n": True, "amountOre": 1}, {"n": 1}):
        assert hook(env, "checkout.giftcard", **order, op="refundPart", **bad)["status"] == 400
    assert hook(env, "checkout.giftcard", **{**order, "orderId": "other"}, op="refundPart", n=1,
                amountOre=100) == {"ok": True, "reversedOre": 0, "creditedOre": 0}


def test_a_full_refund_after_a_part_credits_only_the_rest(env):
    code, card_id = issue(env, amount=250)
    order = {"tenantId": TENANT_A, "locationId": LOC_A, "orderId": "ord1"}
    hook(env, "checkout.giftcard", **order, op="reserve", code=code, totalOre=20000)
    hook(env, "checkout.giftcard", **order, op="refundPart", n=1, amountOre=5000)
    assert hook(env, "checkout.giftcard", **order, op="refund")["reversedOre"] == 15000
    assert int(gc.get_card(TENANT_A, card_id)["balanceOre"]) == 25000


# --- E6-E10 owner ---------------------------------------------------------------------------------

def test_list_detail_and_liability(env):
    issue(env)
    issue(env, P2, amount=250)
    status, body = http_call(env, "GET", "/tenant/gift-cards", claims=OWNER_A)
    assert status == 200 and body["liabilitySek"] == 750 and len(body["cards"]) == 2
    status, err = http_call(env, "GET", "/tenant/gift-cards", query={"status": "nope"}, claims=OWNER_A)
    assert status == 400 and err["code"] == "invalid_status" and err["field"] == "status"
    status, err = http_call(env, "GET", "/tenant/gift-cards", query={"x": "1"}, claims=OWNER_A)
    assert err["code"] == "unsupported_query"
    assert http_call(env, "GET", "/tenant/gift-cards", claims=STAFF_A)[1]["error"] == "no_access"
    card_id = gc.card_id_for(P1)
    status, card = http_call(env, "GET", "/tenant/gift-cards/{cardId}", params={"cardId": card_id}, claims=OWNER_A)
    assert status == 200 and [t["kind"] for t in card["transactions"]] == ["issue"]
    assert http_call(env, "GET", "/tenant/gift-cards/{cardId}", params={"cardId": card_id}, claims=OWNER_B)[0] == 404


def test_list_searches_by_the_last_four_code_characters(env):
    code1, _ = issue(env)
    code2, _ = issue(env, P2, amount=250)
    while code1[-4:] == code2[-4:]:  # two random codes: make the tails differ
        code2, _ = issue(env, P2 + "x", amount=250)
    tail1, tail2 = code1[-4:], code2[-4:]

    def found(q, **extra):
        status, body = http_call(env, "GET", "/tenant/gift-cards", query={"q": q, **extra}, claims=OWNER_A)
        assert status == 200
        return [c["last4"] for c in body["cards"]], body

    assert found(tail1)[0] == [tail1]
    assert found(tail2.lower())[0] == [tail2]  # case
    assert found(f"  {tail1[:2]}-{tail1[2:]} ")[0] == [tail1]  # dash and spaces
    assert found(code1)[0] == [tail1]  # the whole code as printed
    assert tail1 in found(tail1[-2:])[0]  # shorter text matches the end ...
    assert tail1 in found(tail1[0])[0] and tail1 in found(tail1[:3])[0]  # ... and the start: filters as you type
    assert tail1 in found(tail1[1:3])[0]  # anywhere in the last four
    assert found(f"****{tail1}")[0] == [tail1]  # a copied mask
    assert found("zzzz!")[0] == []  # not a code character: nothing, not everything
    assert sorted(found("")[0]) == sorted([tail1, tail2])  # empty q = no filter
    names, body = found(tail1)
    assert body["liabilitySek"] == 750  # the liability stays the whole tenant's
    assert found(tail1, status="used")[0] == []  # status and search combine
    assert found(tail1, status="active")[0] == [tail1]
    assert http_call(env, "GET", "/tenant/gift-cards", query={"q": tail1}, claims=STAFF_A)[1]["error"] == "no_access"


def test_list_searches_by_buyer_and_recipient(env):
    code1, _ = issue(env)  # buyer Kopare@Example.se, recipient Sara, sara@example.se
    assert buy(env, P2, amount=250, buyerEmail="olle@foretag.se", recipientName="Anna  Svensson",
               recipientEmail="")[0] == 200
    assert succeed(env, P2, amount=25000)["result"] == "issued"

    def found(q):
        status, body = http_call(env, "GET", "/tenant/gift-cards", query={"q": q}, claims=OWNER_A)
        assert status == 200
        return sorted(c["initialSek"] for c in body["cards"])

    assert found("kopare@example.se") == [500]  # buyer email, any case
    assert found("KOPARE") == [500]  # part of it
    assert found("sara@") == [500]  # recipient email
    assert found("olle@") == [250]
    assert found("anna svensson") == [250]  # recipient name, spaces folded
    assert found(" Svensson ") == [250]
    assert found("example.se") == [500]
    assert found("se") == [250, 500]  # two characters is enough
    assert found("nobody@x.se") == []
    assert found("x" * 81) == []  # too long: nothing, not everything
    assert found(code1[-4:]) == [500]  # the code still works
    _, body = http_call(env, "GET", "/tenant/gift-cards", query={"q": "olle"}, claims=OWNER_A)
    row = body["cards"][0]
    assert row["buyerEmail"] == "olle@foretag.se" and row["recipientName"] == "Anna  Svensson"
    assert "recipientEmail" not in row and "message" not in row
    assert found("Åsa") == [] and gc.search_matches({"recipientName": "Åsa"}, "Åsa")  # NFD name, NFC query
    assert not gc.search_matches({"last4": "X01Z", "recipientName": "Bo"}, "olle@")  # a name is not read as a code
    assert http_call(env, "GET", "/tenant/gift-cards", query={"q": "olle"}, claims=STAFF_A)[1]["error"] == "no_access"
    olle = next(c for c in gc.all_cards(TENANT_A) if c.get("buyerEmail") == "olle@foretag.se")
    env.res.Table(TABLE).update_item(Key=gc.card_key(TENANT_A, olle["cardId"]), UpdateExpression="SET balanceOre = :z",
                                     ExpressionAttributeValues={":z": 0})  # used up
    hook(env, "privacy.erase", tenantId=TENANT_A, email="olle@foretag.se")  # GDPR erase: no longer found or shown
    assert found("olle@") == [] and found("svensson") == []
    _, body = http_call(env, "GET", "/tenant/gift-cards", claims=OWNER_A)
    gone = next(c for c in body["cards"] if c["initialSek"] == 250)
    assert "buyerEmail" not in gone and "recipientName" not in gone


def test_search_tail_normalises_like_the_guest_code():
    assert gc.search_tail("ab-cd") == "ABCD"
    assert gc.search_tail("o0il") == "0011"
    assert gc.search_tail("1234-5678-9ABC-DEF0") == "DEF0"
    assert gc.search_tail("") == "" and gc.search_tail(None) == "" and gc.search_tail("U!") == ""


def test_adjust_extends_once(env):
    _, card_id = issue(env)
    path = "/tenant/gift-cards/{cardId}/adjust"
    body = {"txId": "01ADJUSTAAAAAAAAAAAAAAAAAA", "expiresAt": "2029-12-31T23:00:00Z", "reason": "Kundtjänst"}
    assert http_call(env, "POST", path, params={"cardId": card_id}, claims=OWNER_A,
                     body={**body, "expiresAt": "2027-01-01T00:00:00Z"})[0] == 400  # shorter
    status, card = http_call(env, "POST", path, params={"cardId": card_id}, claims=OWNER_A, body=body)
    assert status == 200 and card["expiresAt"] == "2029-12-31T23:00:00Z"
    http_call(env, "POST", path, params={"cardId": card_id}, claims=OWNER_A, body=body)
    assert [t["kind"] for t in gc.transactions(TENANT_A, card_id)].count("adjust") == 1
    assert http_call(env, "POST", path, params={"cardId": card_id}, claims=OWNER_B, body=body)[0] == 404


def test_refund_stripe_first_once_and_window(env):
    _, card_id = issue(env)
    path = "/tenant/gift-cards/{cardId}/refund"
    body = {"txId": "01REFUNDAAAAAAAAAAAAAAAAAA", "reason": "Ångerrätt"}
    status, card = http_call(env, "POST", path, params={"cardId": card_id}, claims=OWNER_A, body=body)
    assert status == 200 and card["status"] == "void" and card["balanceSek"] == 0
    http_call(env, "POST", path, params={"cardId": card_id}, claims=OWNER_A, body=body)
    refunds = [c for c in env.stripe.calls if c["path"] == "/v1/refunds"]
    assert len(refunds) == 1 and refunds[0]["key"] == "giftcard-refund-01REFUNDAAAAAAAAAAAAAAAAAA"
    assert refunds[0]["params"]["amount"] == 50000 and refunds[0]["account"] == ACCT_A
    _, other = issue(env, P2)
    env.clock.value = NOW + timedelta(days=15)
    assert http_call(env, "POST", path, params={"cardId": other}, claims=OWNER_A,
                     body={**body, "txId": "01REFUNDBBBBBBBBBBBBBBBBBB"})[1]["code"] == "refund_window_passed"


def test_refund_race_with_a_redemption_refunds_only_what_the_card_held(env, monkeypatch):
    _, card_id = issue(env)
    path = "/tenant/gift-cards/{cardId}/refund"
    body = {"txId": "01REFUNDAAAAAAAAAAAAAAAAAA", "reason": "Ångerrätt"}
    real_change = gc.change_balance

    def redeem_in_between(*args, **kwargs):
        if kwargs.get("expect_version") is not None and args[4] == "refund":
            real_change(TENANT_A, card_id, "01REDEEMAAAAAAAAAAAAAAAAAA", -10000, "redeem", "online", LOC_A)
        return real_change(*args, **kwargs)

    monkeypatch.setattr(gc, "change_balance", redeem_in_between)
    status, err = http_call(env, "POST", path, params={"cardId": card_id}, claims=OWNER_A, body=body)
    assert status == 409 and err["code"] == "changed_retry"
    assert [c for c in env.stripe.calls if c["path"] == "/v1/refunds"] == []  # Stripe only after the card
    monkeypatch.setattr(gc, "change_balance", real_change)
    body = {**body, "txId": "01REFUNDBBBBBBBBBBBBBBBBBB"}
    status, card = http_call(env, "POST", path, params={"cardId": card_id}, claims=OWNER_A, body=body)
    assert status == 200 and card["status"] == "void"
    refunds = [c for c in env.stripe.calls if c["path"] == "/v1/refunds"]
    assert len(refunds) == 1 and refunds[0]["params"]["amount"] == 40000


def test_refund_stripe_down_finishes_on_retry_with_the_same_tx(env):
    _, card_id = issue(env)
    path = "/tenant/gift-cards/{cardId}/refund"
    body = {"txId": "01REFUNDAAAAAAAAAAAAAAAAAA", "reason": "Ångerrätt"}
    env.stripe.fail = True
    assert http_call(env, "POST", path, params={"cardId": card_id}, claims=OWNER_A, body=body)[1]["code"] == \
        "stripe_unavailable"
    assert gc.get_card(TENANT_A, card_id)["status"] == "void"  # nothing left to redeem while Stripe is down
    env.stripe.fail = False
    status, card = http_call(env, "POST", path, params={"cardId": card_id}, claims=OWNER_A, body=body)
    assert status == 200 and card["status"] == "void"
    http_call(env, "POST", path, params={"cardId": card_id}, claims=OWNER_A, body=body)
    refunds = [c for c in env.stripe.calls if c["path"] == "/v1/refunds" and c["method"] == "POST"]
    assert len(refunds) == 2 and {c["key"] for c in refunds} == {"giftcard-refund-01REFUNDAAAAAAAAAAAAAAAAAA"}
    assert all(c["params"]["amount"] == 50000 for c in refunds)
    tx = gc.get_tx(TENANT_A, card_id, body["txId"])
    assert tx["stripeRefundId"].startswith("re_")
    assert [t["kind"] for t in gc.transactions(TENANT_A, card_id)].count("refund") == 1


def refunded(e, amount_refunded, amount=50000, purchase_id=P1, charge="ch_1"):
    pid = f"pi_{('giftcard-' + purchase_id)[-10:]}"
    return e.api.handler({"hook": "stripe.event", "hookVersion": 1, "tenantId": TENANT_A, "type": "charge.refunded",
                          "account": ACCT_A, "object": {"id": charge, "payment_intent": pid, "amount": amount,
                                                        "amount_refunded": amount_refunded,
                                                        "metadata": {"kind": "giftcard", "tenantId": TENANT_A,
                                                                     "purchaseId": purchase_id}}})


def test_charge_refunded_voids_only_a_full_refund(env):
    _, card_id = issue(env)
    assert refunded(env, 20000)["result"] == "flagged:partial_refund"
    card = gc.get_card(TENANT_A, card_id)
    assert card["status"] == "active" and int(card["balanceOre"]) == 50000
    assert int(card["partialRefundOre"]) == 20000
    assert refunded(env, 50000)["result"] == "voided"
    assert gc.get_card(TENANT_A, card_id)["status"] == "void"
    assert refunded(env, 50000)["result"] == "already_void"


@pytest.mark.parametrize("delta,kind", [(-10000, "redeem"), (10000, "reverse")])
def test_a_card_that_changes_while_it_is_voided_ends_empty(env, monkeypatch, delta, kind):
    _, card_id = issue(env)
    real, between = gc.change_balance, [1]

    def change(*args, **kwargs):
        if between and args[4] == "void":
            between.pop()
            real(TENANT_A, card_id, "01BETWEENAAAAAAAAAAAAAAAAA", delta, kind, "online", LOC_A)
        return real(*args, **kwargs)
    monkeypatch.setattr(gc, "change_balance", change)
    assert refunded(env, 50000)["result"] == "voided"
    card = gc.get_card(TENANT_A, card_id)
    assert int(card["balanceOre"]) == 0 and card["status"] == "void"
    voids = [t for t in gc.transactions(TENANT_A, card_id) if t["kind"] == "void"]
    assert [(t["txId"], int(t["amountOre"])) for t in voids] == [("void-ch_1", -50000 - delta)]
    assert refunded(env, 50000)["result"] == "already_void"


def test_a_card_that_keeps_changing_fails_the_hook_so_stripe_sends_it_again(env, monkeypatch):
    _, card_id = issue(env)
    real, n = gc.change_balance, []

    def change(*args, **kwargs):
        if args[4] == "void":
            n.append(1)
            real(TENANT_A, card_id, f"01BETWEEN{len(n)}AAAAAAAAAAAAAAAA", -1000, "redeem", "online", LOC_A)
        return real(*args, **kwargs)
    monkeypatch.setattr(gc, "change_balance", change)
    with pytest.raises(RuntimeError):
        refunded(env, 50000)
    assert len(n) == 3
    monkeypatch.setattr(gc, "change_balance", real)
    assert refunded(env, 50000)["result"] == "voided" and int(gc.get_card(TENANT_A, card_id)["balanceOre"]) == 0


def test_a_card_voided_by_another_delivery_meanwhile_is_already_void(env, monkeypatch):
    _, card_id = issue(env)
    real, first = gc.change_balance, [1]

    def change(*args, **kwargs):
        if first:
            first.pop()
            real(*args, **kwargs)
        return real(*args, **kwargs)
    monkeypatch.setattr(gc, "change_balance", change)
    assert refunded(env, 50000)["result"] == "already_void"


def test_code_email_resent_on_replay_when_the_first_send_failed(env):
    enable(env)
    assert buy(env)[0] == 200

    def broken(**kwargs):
        raise RuntimeError("throttled")

    env.api._clients["lambda"] = SimpleNamespace(invoke=broken)
    with pytest.raises(RuntimeError):
        succeed(env)
    card_id = gc.card_id_for(P1)
    assert "codeSentAt" not in gc.get_card(TENANT_A, card_id)
    env.api._clients["lambda"] = env.mail
    assert succeed(env)["result"] == "already_issued"  # within the grace: the first may still be sending
    assert env.mail.calls == []
    env.clock.value = NOW + timedelta(minutes=5)
    assert succeed(env)["result"] == "code_resent"
    code = issued_code(env)
    assert env.mail.calls[-1]["notice"]["to"] == "sara@example.se"
    assert gc.find_card_by_code(TENANT_A, code)["cardId"] == card_id
    assert gc.get_card(TENANT_A, card_id)["codeSentAt"]
    assert succeed(env)["result"] == "already_issued"
    assert len(env.mail.calls) == 1


def test_code_sent_at_stamped_after_the_invoke(env):
    _, card_id = issue(env)
    assert gc.get_card(TENANT_A, card_id)["codeSentAt"] == gc.iso(NOW)


def test_resend_rotates_the_code(env):
    old, card_id = issue(env)
    path = "/tenant/gift-cards/{cardId}/resend"
    assert http_call(env, "POST", path, params={"cardId": card_id}, claims=OWNER_A, body={"to": "fax"})[0] == 400
    assert http_call(env, "POST", path, params={"cardId": card_id}, claims=OWNER_A, body={"to": "buyer"})[0] == 202
    new = issued_code(env)
    assert env.mail.calls[-1]["notice"]["to"] == "kopare@example.se" and new != old
    assert gc.find_card_by_code(TENANT_A, old) is None
    assert gc.find_card_by_code(TENANT_A, new)["cardId"] == card_id


def _invoke_not_accepted(**kwargs):
    return {"StatusCode": 500}


def _invoke_throttled(**kwargs):
    from botocore.exceptions import ClientError
    raise ClientError({"Error": {"Code": "TooManyRequestsException"}}, "Invoke")


@pytest.mark.parametrize("broken", [_invoke_not_accepted, _invoke_throttled])
def test_resend_answers_502_when_notification_is_down_and_a_retry_works(env, broken):
    old, card_id = issue(env)
    path = "/tenant/gift-cards/{cardId}/resend"
    env.api._clients["lambda"] = SimpleNamespace(invoke=broken)
    status, body = http_call(env, "POST", path, params={"cardId": card_id}, claims=OWNER_A, body={"to": "buyer"})
    assert status == 502 and body == {"error": "notification_unavailable", "code": "notification_unavailable"}
    assert gc.find_card_by_code(TENANT_A, old) is None  # rotated before the send, so the old code is dead
    env.api._clients["lambda"] = env.mail
    assert http_call(env, "POST", path, params={"cardId": card_id}, claims=OWNER_A, body={"to": "buyer"})[0] == 202
    assert gc.find_card_by_code(TENANT_A, issued_code(env))["cardId"] == card_id


# --- nightly expiry, accounting, privacy, purge ----------------------------------------------------

def test_nightly_expiry_idempotent_and_resumable(env):
    _, card_id = issue(env)
    env.clock.value = NOW + timedelta(days=24 * 31 + 3)
    assert env.api.handler({"job": "nightly"})["expired"] == 1
    assert env.api.handler({"job": "nightly"})["expired"] == 0  # resumes after the last finished day
    card = gc.get_card(TENANT_A, card_id)
    assert card["status"] == "expired" and int(card["balanceOre"]) == 0
    env.res.Table(TABLE).put_item(Item={"PK": "JOB", "SK": "NIGHTLY", "lastDay": "2028-11-01"})
    assert env.api.handler({"job": "nightly"})["expired"] == 0  # run twice: one expire TX
    assert [t["kind"] for t in gc.transactions(TENANT_A, card_id)].count("expire") == 1


def test_nightly_counts_failures_per_day_and_resumes_at_the_first_failed_day(env):
    _, card_a = issue(env)
    _, card_b = issue(env, P2)
    # card A expires two days before card B
    env.res.Table(TABLE).update_item(Key=gc.card_key(TENANT_A, card_a),
                                     UpdateExpression="SET expiresAt = :e, GSI2PK = :p",
                                     ExpressionAttributeValues={":e": "2026-11-10T10:00:00Z",
                                                                ":p": "EXPIRY#2026-11-10"})
    env.res.Table(TABLE).update_item(Key=gc.card_key(TENANT_A, card_b),
                                     UpdateExpression="SET expiresAt = :e, GSI2PK = :p",
                                     ExpressionAttributeValues={":e": "2026-11-12T10:00:00Z",
                                                                ":p": "EXPIRY#2026-11-12"})
    env.clock.value = datetime(2026, 11, 14, 2, 0, tzinfo=timezone.utc)
    real = env.api._expire

    def flaky(tenant_id, card_id):
        if card_id == card_b:
            raise gc.GiftCardError(409, "changed_retry")
        return real(tenant_id, card_id)
    env.api._expire = flaky
    try:
        counts = env.api.handler({"job": "nightly"})
    finally:
        env.api._expire = real
    assert counts["expired"] == 1 and counts["failed"] == 1 and counts["failedDays"] == ["2026-11-12"]
    state = env.res.Table(TABLE).get_item(Key={"PK": "JOB", "SK": "NIGHTLY"})["Item"]
    assert state["lastDay"] == "2026-11-11"  # 2026-11-10 and -11 finished; -12 and -13 are retried
    counts = env.api.handler({"job": "nightly"})
    assert counts["expired"] == 1 and counts["failed"] == 0 and counts["failedDays"] == []
    assert env.res.Table(TABLE).get_item(Key={"PK": "JOB", "SK": "NIGHTLY"})["Item"]["lastDay"] == "2026-11-13"
    assert gc.get_card(TENANT_A, card_b)["status"] == "expired"


# --- nightly: debits whose order never came through ------------------------------------------------

@pytest.fixture
def order_rows(env, monkeypatch):
    """shared.orders.load by order id: the status, None for an order that does not exist, or an exception."""
    monkeypatch.setenv("ORDER_TABLE_NAME", "test-order")
    rows = {}

    def load(location_id, order_id):
        status = rows.get((location_id, order_id))
        if isinstance(status, Exception):
            raise status
        if status is None:
            raise orders.NotFound
        return {"status": status}
    monkeypatch.setattr(orders, "load", load)
    return rows


def debit(e, code, order_id="ord1", total=10000):
    assert hook(e, "checkout.giftcard", tenantId=TENANT_A, op="reserve", locationId=LOC_A, orderId=order_id,
                code=code, totalOre=total)["ok"]


def nightly(e, hours=0):
    e.clock.value += timedelta(hours=hours)
    counts = e.api.handler({"job": "nightly"})
    return counts["debitsReturned"], counts["debitsStuck"]


def followed(order_id="ord1"):
    row = gc.table().get_item(Key=gc.txref_key(TENANT_A, f"order-{order_id}"))["Item"]
    return "GSI2PK" in row


def stuck(caplog):
    return [json.loads(r.getMessage()) for r in caplog.records if "GIFT_CARD_DEBIT_STUCK" in r.getMessage()]


@pytest.mark.parametrize("status", [None, "failed"])
def test_nightly_returns_the_debit_of_an_order_that_never_came_through_once(env, order_rows, caplog, status):
    code, card_id = issue(env, amount=250)
    order_rows[(LOC_A, "ord1")] = status
    debit(env, code)
    assert nightly(env, hours=1) == (0, 0) and followed()  # the checkout may still be writing the order
    assert nightly(env, hours=2) == (1, 0)
    card = gc.get_card(TENANT_A, card_id)
    assert int(card["balanceOre"]) == 25000 and card["status"] == "active" and not followed()
    assert nightly(env, hours=24) == (0, 0)
    # the order's own credit, late: the same id, so nothing more
    hook(env, "checkout.giftcard", tenantId=TENANT_A, op="reverse", locationId=LOC_A, orderId="ord1")
    assert int(gc.get_card(TENANT_A, card_id)["balanceOre"]) == 25000 and stuck(caplog) == []


@pytest.mark.parametrize("status", ["confirmed", "completed", "cancelled"])
def test_nightly_leaves_the_debit_of_an_order_that_came_through(env, order_rows, status):
    code, card_id = issue(env, amount=250)
    order_rows[(LOC_A, "ord1")] = status
    debit(env, code)
    assert nightly(env, hours=3) == (0, 0) and not followed()
    assert int(gc.get_card(TENANT_A, card_id)["balanceOre"]) == 15000


def test_nightly_waits_for_an_unpaid_order_and_alarms_after_a_week(env, order_rows, caplog):
    code, card_id = issue(env, amount=250)
    order_rows[(LOC_A, "ord1")] = "pending_payment"
    debit(env, code)
    assert nightly(env, hours=48) == (0, 0) and followed() and stuck(caplog) == []
    assert nightly(env, hours=24 * 6) == (0, 1) and stuck(caplog)[0]["reason"] == "order_pending"
    order_rows[(LOC_A, "ord1")] = None  # deleted by its ttl
    assert nightly(env, hours=24) == (1, 0) and int(gc.get_card(TENANT_A, card_id)["balanceOre"]) == 25000


def test_nightly_already_credited_debits_are_only_unmarked(env, order_rows):
    code, card_id = issue(env, amount=250)
    debit(env, code)
    hook(env, "checkout.giftcard", tenantId=TENANT_A, op="refund", locationId=LOC_A, orderId="ord1")
    assert nightly(env, hours=3) == (0, 0) and not followed()
    assert int(gc.get_card(TENANT_A, card_id)["balanceOre"]) == 25000


def test_a_credit_that_keeps_failing_alarms_from_the_second_day_and_stops_no_other(env, order_rows, caplog):
    code, card_id = issue(env, amount=250)
    debit(env, code, "ord1", 5000)
    debit(env, code, "ord2", 5000)
    order_rows[(LOC_A, "ord1")] = ClientError({"Error": {"Code": "InternalServerError"}}, "GetItem")
    assert nightly(env, hours=3) == (1, 0) and followed("ord1") and not followed("ord2")
    assert nightly(env, hours=48) == (0, 1)
    assert stuck(caplog) == [{"alert": "GIFT_CARD_DEBIT_STUCK", "tenantId": TENANT_A, "txId": "order-ord1",
                              "reason": "credit_failed"}]


def test_a_debit_on_a_refunded_card_is_alarmed_once_and_a_voided_one_is_not(env, order_rows, caplog):
    code, card_id = issue(env, amount=250)
    debit(env, code)
    assert refund_card(env, card_id)[0] == 200  # the owner paid the unused part back
    assert nightly(env, hours=3) == (0, 1) and stuck(caplog)[0]["reason"] == "card_void" and not followed()
    assert nightly(env, hours=24) == (0, 0)

    caplog.clear()
    code, card_id = issue(env, purchase_id=P2, amount=250)
    debit(env, code, "ord2")
    refunded(env, 25000, amount=25000, purchase_id=P2)  # the whole purchase back in Stripe
    assert gc.get_card(TENANT_A, card_id)["status"] == "void"
    assert nightly(env, hours=3) == (0, 0) and stuck(caplog) == [] and not followed("ord2")


def test_debits_are_left_alone_without_the_orders_table(env, monkeypatch):
    monkeypatch.delenv("ORDER_TABLE_NAME", raising=False)
    code, card_id = issue(env, amount=250)
    debit(env, code)
    assert nightly(env, hours=3) == (0, 0) and followed()


def test_a_purged_tenants_debits_are_never_returned(env, order_rows):
    code, _ = issue(env, amount=250)
    debit(env, code)
    hook(env, "tenant.purge", tenantId=TENANT_A)
    assert nightly(env, hours=3) == (0, 0) and not followed()


def test_accounting_events_balanced_sale_online_breakage(env):
    code, card_id = issue(env)
    hook(env, "checkout.giftcard", tenantId=TENANT_A, op="reserve", locationId=LOC_A, orderId="ord9", code=code,
         totalOre=20000)
    answer = hook(env, "accounting.events", tenantId=TENANT_A, locationId=LOC_A, first="2026-11-04", last="2026-11-04")
    assert answer["ok"] and len(answer["events"]) == 1
    postings = answer["events"][0]["postings"]
    assert sum(p["amount"] for p in postings) == 0 and all(p["role"] in accounting.ROLES for p in postings)
    by_role = {}
    for p in postings:
        by_role[p["role"]] = by_role.get(p["role"], 0) + p["amount"]
    assert by_role == {"stripe": 50000 - 20000, "giftCardLiability": -50000 + 20000}
    empty = hook(env, "accounting.events", tenantId=TENANT_A, locationId=LOC_A2, first="2026-11-04", last="2026-11-04")
    assert empty == {"ok": True, "events": []}  # days without gift cards: unchanged totals
    other = hook(env, "accounting.events", tenantId=TENANT_B, locationId=LOC_B, first="2026-11-04", last="2026-11-04")
    assert other["events"] == []  # A's TX rows never in B's Bokföring


def test_accounting_events_a_checkout_abandoned_over_midnight_is_reversed_the_next_day(env):
    """500 kr card, 200 kr used on the evening of 4 Nov, credited back after
    midnight, while another order that day uses 50 kr: the reversal is never
    lost, nor netted away."""
    code, card_id = issue(env)
    order = {"tenantId": TENANT_A, "locationId": LOC_A}
    env.clock.value = datetime(2026, 11, 4, 22, 45, tzinfo=timezone.utc)  # 23:45 in Sweden
    hook(env, "checkout.giftcard", **order, op="reserve", orderId="ord9", code=code, totalOre=20000)
    env.clock.value = datetime(2026, 11, 4, 23, 16, tzinfo=timezone.utc)  # 00:16 on 5 Nov
    assert hook(env, "checkout.giftcard", **order, op="reverse", orderId="ord9")["reversedOre"] == 20000
    assert int(gc.get_card(TENANT_A, card_id)["balanceOre"]) == 50000

    def by_day():
        days = {}
        for e in hook(env, "accounting.events", **order, first="2026-11-04", last="2026-11-05")["events"]:
            assert sum(p["amount"] for p in e["postings"]) == 0
            roles = days.setdefault(e["day"], {})
            for p in e["postings"]:
                roles[p["role"]] = roles.get(p["role"], 0) + p["amount"]
        return days
    assert by_day() == {"2026-11-04": {"stripe": 50000 - 20000, "giftCardLiability": -50000 + 20000},
                        "2026-11-05": {"stripe": 20000, "giftCardLiability": -20000}}
    hook(env, "checkout.giftcard", **order, op="reserve", orderId="ord10", code=code, totalOre=5000)
    days = by_day()
    assert days["2026-11-05"] == {"stripe": 15000, "giftCardLiability": -15000}
    # the liability is what is left on the card
    assert -sum(d["giftCardLiability"] for d in days.values()) == int(gc.get_card(TENANT_A, card_id)["balanceOre"])


def test_accounting_events_a_part_refunded_order_moves_stripe_to_the_liability(env):
    code, _ = issue(env)
    order = {"tenantId": TENANT_A, "locationId": LOC_A, "orderId": "ord9"}
    hook(env, "checkout.giftcard", **order, op="reserve", code=code, totalOre=20000)
    hook(env, "checkout.giftcard", **order, op="refundPart", n=1, amountOre=5000)
    (event,) = hook(env, "accounting.events", tenantId=TENANT_A, locationId=LOC_A, first="2026-11-04",
                    last="2026-11-04")["events"]
    roles = {}
    for p in event["postings"]:
        roles[p["role"]] = roles.get(p["role"], 0) + p["amount"]
    assert roles == {"stripe": 50000 - 15000, "giftCardLiability": -50000 + 15000} and event["warnings"] == []


def _purchase(env):
    return env.res.Table(TABLE).get_item(Key=gc.purchase_key(TENANT_A, P1))["Item"]


def test_privacy_export_shows_only_the_askers_side(env):
    _, card_id = issue(env)
    card = gc.get_card(TENANT_A, card_id)
    (got,) = hook(env, "privacy.export", tenantId=TENANT_A, email="sara@example.se")["items"]
    assert got["role"] == "recipient" and got["recipientEmail"] == "sara@example.se" and "buyerEmail" not in got
    assert got["recipientName"] == card["recipientName"] and got["message"] == card["message"]
    (bought,) = hook(env, "privacy.export", tenantId=TENANT_A, email="kopare@example.se")["items"]
    assert bought["role"] == "buyer" and bought["buyerEmail"] == "kopare@example.se"
    assert bought["message"] == card["message"] and "recipientEmail" not in bought and "recipientName" not in bought
    assert hook(env, "privacy.export", tenantId=TENANT_B, email="sara@example.se")["items"] == []


def test_privacy_erase_takes_one_side_and_keeps_a_usable_card_reachable(env):
    _, card_id = issue(env)
    erased = hook(env, "privacy.erase", tenantId=TENANT_A, email="sara@example.se")
    assert erased["erased"] == {"giftCardContacts": 1} and erased["keptItems"] == []
    for row in (gc.get_card(TENANT_A, card_id), _purchase(env)):
        assert row["buyerEmail"] == "kopare@example.se"
        assert not {"recipientEmail", "recipientEmailHash", "recipientName", "message"} & set(row)
    assert hook(env, "privacy.export", tenantId=TENANT_A, email="sara@example.se")["items"] == []
    # The buyer is now the only way to send a lost code again: kept and listed while the card can be used.
    kept = hook(env, "privacy.erase", tenantId=TENANT_A, email="kopare@example.se")
    assert kept["erased"] == {"giftCardContacts": 0}
    (item,) = kept["keptItems"]
    assert (item["kind"], item["id"], item["status"], item["locationId"]) == ("giftCard", card_id, "active", LOC_A)
    assert gc.get_card(TENANT_A, card_id)["buyerEmail"] == "kopare@example.se"
    env.res.Table(TABLE).update_item(Key=gc.card_key(TENANT_A, card_id), UpdateExpression="SET balanceOre = :z",
                                     ExpressionAttributeValues={":z": 0})
    done = hook(env, "privacy.erase", tenantId=TENANT_A, email="kopare@example.se")
    assert done["erased"] == {"giftCardContacts": 1} and done["keptItems"] == []
    card = gc.get_card(TENANT_A, card_id)
    assert "buyerEmail" not in card and "buyerEmailHash" not in card and card["status"] == "active"
    assert "buyerEmail" not in _purchase(env)


def test_privacy_erase_of_the_buyer_leaves_the_recipient(env):
    _, card_id = issue(env)
    hook(env, "privacy.erase", tenantId=TENANT_A, email="kopare@example.se")
    card = gc.get_card(TENANT_A, card_id)
    assert "buyerEmail" not in card and "buyerEmailHash" not in card
    assert card["recipientEmail"] == "sara@example.se" and card["recipientEmailHash"]


def test_purge_keeps_bookkeeping_rows_with_ttl(env):
    _, card_id = issue(env)
    issue(env, P2, loc=LOC_B, claims=OWNER_B)
    answer = hook(env, "tenant.purge", tenantId=TENANT_A, locationIds=[LOC_A, LOC_A2], round=1)
    assert answer["ok"] and answer["done"]
    rows = [i for i in env.res.Table(TABLE).scan()["Items"] if i["PK"] == f"TENANT#{TENANT_A}"]
    assert not [r for r in rows if r["SK"] in ("SETTINGS",) or r["SK"].startswith("PURCHASE#")]
    assert rows and all(r.get("ttl") for r in rows)
    card = gc.get_card(TENANT_A, card_id)
    assert "buyerEmail" not in card
    assert gc.get_card(TENANT_B, gc.card_id_for(P2))["buyerEmail"] == "kopare@example.se"


def test_unknown_hook_and_routes(env):
    assert hook(env, "nope", tenantId=TENANT_A)["code"] == "unknown_hook"
    assert env.api.handler({"x": 1})["code"] == "unknown_event"
    assert http_call(env, "GET", "/nope")[0] == 404


def test_code_format():
    code = gc.new_code()
    assert len(code) == 16 and set(code) <= set(gc.ALPHABET)
    assert gc.normalize_code(gc.display_code(code).lower()) == code
    assert gc.normalize_code("O0IL-1111-2222-3333") == "0011111122223333"
    assert gc.normalize_code("short") is None


# --- dev twin seed calls (shared/console_invoke.py, booqy-console devtwin.py) ----------------------

def seed_call(method, path, body=None, tenant_id=TENANT_A, route=None):
    call = {"operator": "devtwin", "tenantId": tenant_id, "method": method, "path": path}
    if route is not None:
        call["route"] = route
    if body is not None:
        call["body"] = body
    return {"booqyConsole": call}


TWIN_SETTINGS = {"enabled": True, "amountsSek": [200, 500, 1000], "customMinSek": 200, "customMaxSek": 5000,
                 "validityMonths": 12, "version": 0}


def test_dev_twin_seed_sets_gift_cards_up_in_dev_and_is_refused_in_prod(env, monkeypatch):
    seed = seed_call("PUT", "/tenant/gift-cards/settings", TWIN_SETTINGS)
    monkeypatch.setenv("ENVIRONMENT", "prod")
    refused = env.api.handler(seed, None)
    assert refused["statusCode"] == 400 and json.loads(refused["body"])["error"] == "console_refused"
    assert not env.res.Table(TABLE).get_item(Key=gc.settings_key(TENANT_A)).get("Item")
    # Scheduler and hook invokes carry no console call and pass in prod as before.
    assert env.api.handler({"job": "something else"}, None)["code"] == "unknown_event"
    monkeypatch.setenv("ENVIRONMENT", "dev")

    current = env.api.handler(seed_call("GET", "/tenant/gift-cards/settings"), None)
    assert current["statusCode"] == 200 and json.loads(current["body"])["version"] == 0
    saved = env.api.handler(seed, None)
    assert saved["statusCode"] == 200, saved
    assert json.loads(saved["body"]) == {**TWIN_SETTINGS, "version": 1}
    row = env.res.Table(TABLE).get_item(Key=gc.settings_key(TENANT_A))["Item"]
    assert row["updatedBy"] == "operator:devtwin" and row["tenantId"] == TENANT_A
    status, offer = http_call(env, "GET", OFFER, params={"locationId": LOC_A})
    assert status == 200 and offer["amountsSek"] == [200, 500, 1000] and offer["validityMonths"] == 12
    # the seed writes only its own tenant
    assert not env.res.Table(TABLE).get_item(Key=gc.settings_key(TENANT_B)).get("Item")


def test_ordinary_jwt_calls_are_unchanged_by_the_dev_twin_entry(env):
    assert enable(env)[0] == 200
    status, body = http_call(env, "GET", "/tenant/gift-cards/settings", claims=OWNER_A)
    assert status == 200 and body["version"] == 1
    assert http_call(env, "GET", "/tenant/gift-cards/settings", claims=STAFF_A)[1]["error"] == "no_access"
    assert http_call(env, "GET", "/tenant/gift-cards/settings")[0] == 401


def test_dev_twin_entry_refuses_routes_the_seed_does_not_use(env, monkeypatch):
    """Refund, adjust and resend (Stripe refunds, a new code emailed to the
    buyer) stay out of the console's reach, also in dev."""
    _, card_id = issue(env)
    mails, stripe_calls = len(env.mail.calls), len(env.stripe.calls)
    monkeypatch.setenv("ENVIRONMENT", "dev")
    for action, body in (("refund", {"txId": "01REFUNDAAAAAAAAAAAAAAAAAA", "reason": "Test"}),
                         ("adjust", {"txId": "01ADJUSTAAAAAAAAAAAAAAAAAA", "deltaSek": -100, "reason": "Test"}),
                         ("resend", {"to": "buyer"})):
        refused = env.api.handler(seed_call("POST", f"/tenant/gift-cards/{card_id}/{action}", body,
                                            route="/tenant/gift-cards/{cardId}/" + action), None)
        assert refused["statusCode"] == 400 and json.loads(refused["body"])["error"] == "console_refused", action
    refused = env.api.handler(seed_call("POST", "/public/locations/loc/gift-cards/checkout", {"amountSek": 500},
                                        route="/public/locations/{locationId}/gift-cards/checkout"), None)
    assert json.loads(refused["body"])["error"] == "console_refused"
    card = gc.get_card(TENANT_A, card_id)
    assert card["status"] == "active" and int(card["balanceOre"]) == 50000
    assert len(env.mail.calls) == mails and len(env.stripe.calls) == stripe_calls


def test_hooks_and_jobs_still_run_in_prod_with_the_dev_twin_entry(env, monkeypatch):
    _, card_id = issue(env)
    monkeypatch.setenv("ENVIRONMENT", "prod")
    env.clock.value = NOW + timedelta(days=24 * 31 + 3)
    assert env.api.handler({"job": "nightly"})["expired"] == 1
    assert gc.get_card(TENANT_A, card_id)["status"] == "expired"
    answer = hook(env, "tenant.purge", tenantId=TENANT_A, locationIds=[LOC_A, LOC_A2], round=1)
    assert answer["ok"] and answer["done"]
    assert not env.res.Table(TABLE).get_item(Key=gc.settings_key(TENANT_A)).get("Item")


def test_gift_card_checkout_offers_only_card_swish_and_klarna(env, monkeypatch):
    """Owner 2026-11-24: allowed_payment_method_types, never automatic methods;
    the retry names the same methods."""
    monkeypatch.setenv("STRIPE_API_VERSION", "2026-07-29.dahlia")
    env.stripe.offers = ["card", "klarna"]
    enable(env)
    status, first = buy(env)
    assert status == 200 and first["methods"] == ["card", "klarna"]
    params = env.stripe.calls[0]["params"]
    assert params["allowed_payment_method_types"] == ["card", "swish", "klarna"]
    assert "automatic_payment_methods" not in params
    assert buy(env)[1]["methods"] == ["card", "klarna"]


# --- a refund that Stripe did not take, and Dashboard refunds ---------------------------------------

REFUND = "/tenant/gift-cards/{cardId}/refund"
R1, R2, R3 = "01REFUNDAAAAAAAAAAAAAAAAAA", "01REFUNDBBBBBBBBBBBBBBBBBB", "01REFUNDCCCCCCCCCCCCCCCCCC"


def refund_card(e, card_id, tx=R1):
    return http_call(e, "POST", REFUND, params={"cardId": card_id}, claims=OWNER_A,
                     body={"txId": tx, "reason": "Ångerrätt"})


def detail(e, card_id):
    return http_call(e, "GET", "/tenant/gift-cards/{cardId}", params={"cardId": card_id}, claims=OWNER_A)[1]


def money(e):
    return [(c["params"]["amount"], c["key"]) for c in e.stripe.calls
            if c["path"] == "/v1/refunds" and c["method"] == "POST"]


def stripe_refunds(e, monkeypatch, rows=(), error=None):
    """Stripe lists `rows` for the payment; a new refund raises `error`."""
    def request(method, path, params=None, **kw):
        if path == "/v1/refunds" and method == "GET":
            e.stripe(method, path, params, **kw)
            return {"data": list(rows)}
        answer = e.stripe(method, path, params, **kw)
        if path == "/v1/refunds" and error:
            raise error
        return answer
    monkeypatch.setattr(stripe, "request", request)


def test_failed_refund_is_finished_by_any_later_attempt_even_after_the_window(env):
    _, card_id = issue(env)
    assert detail(env, card_id)["refundPending"] is False and detail(env, card_id)["refundAmountOre"] == 50000
    env.stripe.fail = True
    assert refund_card(env, card_id)[0] == 502
    card = detail(env, card_id)
    assert card["status"] == "void" and card["refundPending"] is True and card["refundAmountOre"] == 50000
    env.stripe.fail = False
    env.clock.value = NOW + timedelta(days=20)
    status, card = refund_card(env, card_id, R2)  # the admin makes a new txId per click
    assert status == 200 and card["refundPending"] is False and card["refundAmountOre"] == 0
    assert money(env) == [(50000, f"giftcard-refund-{R1}")] * 2  # the first never reached Stripe: same key
    assert [t["kind"] for t in gc.transactions(TENANT_A, card_id)].count("refund") == 1
    assert refund_card(env, card_id, R3)[1]["code"] == "card_void" and len(money(env)) == 2


def test_retry_finds_the_refund_whose_answer_was_lost(env, monkeypatch):
    _, card_id = issue(env)
    env.stripe.fail = True
    refund_card(env, card_id)
    env.stripe.fail = False
    stripe_refunds(env, monkeypatch, [{"id": "re_lost", "amount": 50000, "status": "succeeded",
                                       "metadata": {"kind": "giftcard", "cardId": card_id}}])
    assert refund_card(env, card_id, R2)[0] == 200
    assert len(money(env)) == 1 and gc.get_tx(TENANT_A, card_id, R1)["stripeRefundId"] == "re_lost"


def test_a_refused_refund_is_tried_again_with_a_new_key(env, monkeypatch):
    _, card_id = issue(env)
    stripe_refunds(env, monkeypatch, error=stripe.StripeError(400, {"code": "balance_insufficient"}))
    assert refund_card(env, card_id)[1]["code"] == "stripe_unavailable"
    failed = {"id": "re_f", "amount": 50000, "status": "failed", "metadata": {"kind": "giftcard", "cardId": card_id}}
    stripe_refunds(env, monkeypatch, [failed])
    assert refund_card(env, card_id, R2)[0] == 200
    assert money(env) == [(50000, f"giftcard-refund-{R1}"), (50000, f"giftcard-refund-{R1}-r1")]


def test_refund_sends_the_balance_less_what_the_dashboard_refunded(env):
    _, card_id = issue(env)
    refunded(env, 20000)
    card = detail(env, card_id)
    assert card["partialRefundOre"] == 20000 and card["refundAmountOre"] == 30000 and card["balanceOre"] == 50000
    status, card = refund_card(env, card_id)
    assert status == 200 and card["balanceOre"] == 0 and card["status"] == "void"
    assert [amount for amount, _ in money(env)] == [30000]
    assert int(gc.get_tx(TENANT_A, card_id, R1)["amountOre"]) == -50000  # the whole balance leaves the card


def test_refund_already_made_in_the_dashboard_needs_no_stripe_refund(env):
    code, card_id = issue(env)
    hook(env, "checkout.giftcard", tenantId=TENANT_A, op="reserve", locationId=LOC_A, orderId="o1", code=code,
         totalOre=30000)
    refunded(env, 20000)
    assert detail(env, card_id)["refundAmountOre"] == 0
    status, card = refund_card(env, card_id)
    assert status == 200 and card["status"] == "void" and card["refundPending"] is False and money(env) == []


def test_dashboard_refund_after_the_failure_is_not_paid_twice(env, monkeypatch):
    _, card_id = issue(env)
    env.stripe.fail = True
    refund_card(env, card_id)
    env.stripe.fail = False
    assert refunded(env, 20000)["result"] == "flagged:partial_refund"
    assert detail(env, card_id)["refundAmountOre"] == 30000
    stripe_refunds(env, monkeypatch, [{"id": "re_d", "amount": 20000, "status": "succeeded", "metadata": {}}])
    assert refund_card(env, card_id, R2)[0] == 200
    assert money(env)[-1] == (30000, f"giftcard-refund-{R1}-30000")


def test_full_dashboard_refund_finishes_a_pending_refund(env):
    _, card_id = issue(env)
    env.stripe.fail = True
    refund_card(env, card_id)
    env.stripe.fail = False
    assert refunded(env, 50000)["result"] == "refund_finished"
    assert detail(env, card_id)["refundPending"] is False
    assert refunded(env, 50000)["result"] == "already_void"


def test_a_payment_without_its_purchase_is_alarmed(env, caplog):
    enable(env)
    assert buy(env)[0] == 200
    assert succeed(env, amount=100)["result"] == "ignored:mismatch"
    env.res.Table(TABLE).delete_item(Key=gc.purchase_key(TENANT_A, P1))
    assert succeed(env)["result"] == "ignored:unknown_purchase"
    lines = [json.loads(r.getMessage()) for r in caplog.records if "PAID_GIFT_CARD_MISSING" in r.getMessage()]
    assert [(ln["reason"], ln["orderId"], ln["tenantId"], ln["amount"]) for ln in lines] == [
        ("mismatch", P1, TENANT_A, 100), ("no_purchase", P1, TENANT_A, 50000)]
    assert all(ln["paymentIntent"].startswith("pi_") for ln in lines)


def refund_failed(e, refund_id, account=ACCT_A, created=NOW, **meta):
    return e.api.handler({"hook": "stripe.event", "hookVersion": 1, "tenantId": TENANT_A, "type": "refund.failed",
                          "account": account, "object": {
                              "id": refund_id, "amount": 50000, "status": "failed",
                              "created": int(created.timestamp()),
                              "metadata": {"kind": "giftcard", "tenantId": TENANT_A, **meta}}})


def failure_mails(e):
    return [c["notice"] for c in e.mail.calls if c["notice"]["kind"] == "gift-cards.refund-failed"]


def location_mail():
    env_table = boto3.resource("dynamodb", region_name=REGION).Table("test-location")
    env_table.put_item(Item=location_row(TENANT_A, LOC_A, timezone="Europe/Stockholm", email="kassan@resta.example"))
    shared_tenant.reset_caches()


def test_a_refund_that_came_back_is_flagged_and_mailed_once(env, caplog):
    location_mail()
    _, card_id = issue(env)
    assert refund_card(env, card_id)[0] == 200 and "refundFailed" not in detail(env, card_id)
    refund_id = gc.get_tx(TENANT_A, card_id, R1)["stripeRefundId"]
    meta = {"cardId": card_id, "txId": R1}
    assert refund_failed(env, refund_id, account=ACCT_B, **meta)["result"] == "ignored:account_mismatch"
    assert refund_failed(env, refund_id, **meta)["result"] == "flagged:refund_failed"
    assert refund_failed(env, refund_id, **meta)["result"] == "already_flagged"
    (mail,) = failure_mails(env)
    assert mail["to"] == "kassan@resta.example" and "500 kr" in mail["text"] and "Swish" in mail["text"]
    card = detail(env, card_id)
    assert card["refundFailed"] == {"refundId": refund_id, "amountOre": 50000, "at": gc.iso(NOW)}
    assert card["status"] == "void" and card["balanceOre"] == 0  # never credited again
    assert any(r.levelname == "ERROR" and "giftcard.refund_failed" in r.getMessage() for r in caplog.records)


def test_a_dashboard_refund_that_came_back_is_found_by_the_purchase(env):
    location_mail()
    _, card_id = issue(env)
    refunded(env, 50000)
    assert refund_failed(env, "re_dash", purchaseId=P1)["result"] == "flagged:refund_failed"
    assert len(failure_mails(env)) == 1 and detail(env, card_id)["refundFailed"]["refundId"] == "re_dash"
    assert refund_failed(env, "re_x", purchaseId=P2)["result"] == "ignored:unknown_card"


def test_a_refund_stripe_answers_as_failed_stays_owed_and_is_not_mailed(env, monkeypatch):
    location_mail()
    _, card_id = issue(env)
    monkeypatch.setattr(stripe, "request", lambda *a, **kw: {**env.stripe(*a, **kw), "id": "re_no", "status": "failed"})
    assert refund_card(env, card_id)[0] == 502
    assert refund_failed(env, "re_no", cardId=card_id, txId=R1)["result"] == "ignored:still_owed"
    monkeypatch.setattr(stripe, "request", env.stripe)
    assert detail(env, card_id)["refundPending"] is True and failure_mails(env) == []
    assert refund_card(env, card_id, R2)[0] == 200
    assert [key for _, key in money(env)] == [f"giftcard-refund-{R1}", f"giftcard-refund-{R1}-r1"]
    assert refund_failed(env, "re_older", cardId=card_id, txId=R1)["result"] == "ignored:replaced"


def test_a_refund_that_fails_before_we_recorded_it_is_delivered_again(env):
    _, card_id = issue(env)
    env.stripe.fail = True
    refund_card(env, card_id)
    with pytest.raises(RuntimeError):
        refund_failed(env, "re_fast", cardId=card_id, txId=R1)
    env.clock.value = NOW + timedelta(hours=1)  # the answer was lost: the owner still sees refundPending
    assert refund_failed(env, "re_fast", cardId=card_id, txId=R1)["result"] == "ignored:still_owed"
    assert refund_failed(env, "re_fast", cardId=card_id, txId=R1)["result"] == "ignored:still_owed"
    # the old key would repeat Stripe's first answer ("pending") for a refund that has failed since
    env.stripe.fail = False
    assert refund_card(env, card_id, R2)[0] == 200
    assert [key for _, key in money(env)][-1] == f"giftcard-refund-{R1}-r1"


# --- the same purchaseId with other content ---------------------------------------------------------

@pytest.mark.parametrize("change", [{"buyerEmail": "annan@example.se"}, {"recipientName": "Sanna"},
                                    {"recipientEmail": "ny@example.se"}, {"message": "Hej"}, {"recipientEmail": ""}])
def test_edited_purchase_is_changed_retry_never_the_old_recipient(env, change):
    enable(env)
    assert buy(env)[0] == 200
    status, err = buy(env, **change)
    assert status == 409 and err["error"] == "changed_retry"
    assert buy(env, buyerEmail=" kopare@example.se ", recipientName="Sara ")[0] == 200  # the same once normalised
    assert buy(env, P2, **change)[0] == 200


def test_parallel_post_with_another_recipient_is_changed_retry(env, monkeypatch):
    enable(env)
    real, posts = env.stripe, []

    def request(method, path, params=None, **kw):
        if path == "/v1/payment_intents" and not posts:
            posts.append(None)
            posts[0] = buy(env, recipientEmail="ny@example.se")
        return real(method, path, params, **kw)
    monkeypatch.setattr(stripe, "request", request)
    assert buy(env)[1]["error"] == "changed_retry" and posts[0][0] == 200


def test_reserve_after_the_debit_was_given_back_is_refused(env):
    """A repeated order (same id) must not be paid with money that is already back on the card."""
    code, _ = issue(env)
    order = {"tenantId": TENANT_A, "locationId": LOC_A, "orderId": "ord1"}
    assert hook(env, "checkout.giftcard", op="reserve", code=code, totalOre=10000, **order)["ok"]
    hook(env, "checkout.giftcard", op="reverse", **order)
    assert hook(env, "checkout.giftcard", op="reserve", code=code, totalOre=10000, **order) == {
        "ok": False, "status": 409, "code": "changed_retry"}


def test_the_code_mail_names_the_restaurant_and_the_location(env):
    env.res.Table(TENANT_TABLE).update_item(
        Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"}, UpdateExpression="SET #n = :n",
        ExpressionAttributeNames={"#n": "name"}, ExpressionAttributeValues={":n": "Bistro Linnea"})
    shared_tenant.reset_caches()
    issue(env)
    location = shared_tenant.get_location(TENANT_A, LOC_A)["name"]
    notice = env.mail.calls[-1]["notice"]
    assert notice["subject"] == f"Presentkort till Bistro Linnea {location}"
    assert f"presentkort till Bistro Linnea {location}." in notice["text"]
