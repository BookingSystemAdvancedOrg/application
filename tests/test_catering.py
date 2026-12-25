"""Catering end to end: settings and discount tiers, the guest's request
(server-side pricing and rules), the owner's offer versions with capacity,
BankID signing (simulator provider), Stripe Checkout / invoicing, the
lifecycle (company invoice, expiry timers), the Stripe webhook and the
notifications. DynamoDB, S3 and Secrets Manager are moto; Stripe, SES, SNS
and EventBridge Scheduler are recording fakes."""

from error_body import err
import base64
import hashlib
import hmac
import importlib.util
import json
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError
from moto import mock_aws

from shared import bankid, catering as c, catering_stripe, manage_link, payment_domains, stripe_client
from shared import dynamo as shared_dynamo
from shared import tenant as shared_tenant
from tenant_support import (LOC_A, LOC_A2, REGION, STAFF_A_SUB, TENANT_A, TENANT_B, TENANT_TABLE, create_tables,
                            tenant_row, with_tenant_claims)

ROOT = Path(__file__).parents[1] / "functions"
LOCATION_TABLE = "test-location"
REQ_TABLE = "test-catering-requests"
HIST_TABLE = "test-catering-history"
TIERS_TABLE = "test-catering-tiers"
MENU_TABLE = "test-menu"
CATERING_MENU_TABLE = "test-catering-menu"
BUCKET = "test-catering-docs"
NOW = datetime(2026, 10, 1, 10, 0, tzinfo=timezone.utc)
DAY = "2026-10-20"
ACCOUNT = "acct_roma"
WHSEC = "whsec_catering"
WEEK = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
SETTINGS = {"enabled": True, "minPortions": 10, "maxPortions": 300, "advanceDays": 5, "maxPortionsPerDay": 100,
            "pickup": True, "delivery": True, "deliveryArea": "Stockholm", "maxDistanceKm": 25,
            "priceWithinLimit": 395, "priceBeyondLimit": 795, "allowOutsideArea": True, "offerValidDays": 7,
            "paymentTermsDays": 30, "requestExpiryHours": 72, "terms": "Avbokning endast av restaurangen.",
            "notifyEmail": "agare@roma.se", "notifyPhone": "+46709999999"}
_ser = TypeSerializer()


def _table(res, name, *, hash_only=False):
    keys = [{"AttributeName": "PK", "KeyType": "HASH"}] + ([] if hash_only else [{"AttributeName": "SK", "KeyType": "RANGE"}])
    attrs = [{"AttributeName": "PK", "AttributeType": "S"}] + ([] if hash_only else [{"AttributeName": "SK", "AttributeType": "S"}])
    res.create_table(TableName=name, KeySchema=keys, AttributeDefinitions=attrs, BillingMode="PAY_PER_REQUEST")


def location_item(tenant_id, location_id, **extra):
    item = {"PK": f"TENANT#{tenant_id}", "SK": f"LOCATION#{location_id}", "tenantId": tenant_id,
            "locationId": location_id, "name": "Södermalm", "address": "Götgatan 1", "email": "soder@roma.se",
            "phoneNumber": "+46812345678", "timezone": "Europe/Stockholm",
            "businessHours": {d: [{"opensAt": "10:00", "closesAt": "22:00"}] for d in WEEK},
            "bookingDurationHours": Decimal("2"), "gracePeriodHours": Decimal("0.25"), "createdBy": "x",
            "createdAt": "2026-08-01T00:00:00Z", "cateringSettings": dict(SETTINGS)}
    item.update(extra)
    return {k: v for k, v in item.items() if v is not None}


def menu_item(item_id, name, price, **extra):
    return {"PK": f"LOCATION#{LOC_A}", "SK": f"MENU#{item_id}", "menuItemId": item_id, "name": name,
            "description": "", "price": Decimal(price), "category": "mains", "imageKey": "k", "active": True,
            **extra}


def load(name, module_name):
    spec = importlib.util.spec_from_file_location(module_name, ROOT / name / "app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeStripe:
    def __init__(self):
        self.calls = []
        self.invoice_status = "open"
        self.session_status = "open"
        self.out_of_band = False
        self.offers = None  # the created session's payment_method_types; None = Stripe did not say

    def __call__(self, method, path, params=None, *, account=None, idempotency_key=None, timeout=None):
        self.calls.append({"method": method, "path": path, "params": params or {}, "account": account,
                           "key": idempotency_key})
        if path == "/v1/tax_rates" and method == "GET":
            return {"data": []}
        if path == "/v1/tax_rates":
            return {"id": "txr_12"}
        if path == "/v1/coupons":
            return {"id": "co_1"}
        if path == "/v1/checkout/sessions":
            n = sum(1 for x in self.calls if x["path"] == "/v1/checkout/sessions")
            return {"id": f"cs_cat_{n}", "url": f"https://checkout.stripe.com/c/cs_cat_{n}",
                    "client_secret": f"cs_cat_{n}_secret_x",
                    **({"payment_method_types": list(self.offers)} if self.offers is not None else {})}
        if path.startswith("/v1/checkout/sessions/") and path.endswith("/expire"):
            if self.session_status != "open":
                raise stripe_client.StripeError(400, {"code": "checkout_session_not_open"})
            return {"id": path.split("/")[4], "status": "expired"}
        if path.startswith("/v1/checkout/sessions/"):
            return {"id": path.split("/")[4], "status": self.session_status}
        if path == "/v1/customers":
            return {"id": "cus_1"}
        if path == "/v1/invoices":
            return {"id": "in_1"}
        if path == "/v1/invoiceitems":
            return {"id": "ii"}
        if path.endswith("/finalize"):
            return {"id": "in_1", "number": "ROMA-0001", "status": "open",
                    "hosted_invoice_url": "https://invoice.stripe.com/i/in_1"}
        if path.endswith("/send") or path.endswith("/void") or path.endswith("/pay"):
            return {"id": "in_1"}
        if path.startswith("/v1/invoices/"):
            if self.out_of_band:
                return {"id": "in_1", "status": self.invoice_status, "paid_out_of_band": True}
            return {"id": "in_1", "status": self.invoice_status, "payment_intent": "pi_inv"}
        if path == "/v1/refunds":
            return {"id": "re_1", "amount": (params or {}).get("amount")}
        if path == "/v1/payment_method_domains":
            return {"data": []} if method == "GET" else {"id": "pmd_1"}
        if path == "/v1/invoice_payments":
            return {"data": [{"payment": {"payment_intent": "pi_inv"}}]} if not self.out_of_band else {"data": []}
        if path.startswith("/v1/payment_intents/") and method == "GET":
            details = getattr(self, "details", None) or {"type": "card", "card": {"brand": "visa", "last4": "4242"}}
            return {"id": path.rsplit("/", 1)[1], "metadata": getattr(self, "intent_metadata", {}),
                    "latest_charge": {"id": "ch_1", "payment_method_details": details}}
        raise AssertionError(path)


class FakeClient:
    def __init__(self):
        self.calls = []

    def send_email(self, **kw):
        self.calls.append(kw)

    def publish(self, **kw):
        self.calls.append(kw)

    def create_schedule(self, **kw):
        self.calls.append(("create", kw))

    def delete_schedule(self, **kw):
        self.calls.append(("delete", kw))


@pytest.fixture
def env(monkeypatch):
    for key, value in {
        "ENVIRONMENT": "dev", "AWS_ACCESS_KEY_ID": "t", "AWS_SECRET_ACCESS_KEY": "t", "AWS_SESSION_TOKEN": "t",
        "AWS_DEFAULT_REGION": REGION, "CATERING_REQUESTS_TABLE_NAME": REQ_TABLE,
        "CATERING_REQUEST_HISTORY_TABLE_NAME": HIST_TABLE, "CATERING_DISCOUNT_TIERS_TABLE_NAME": TIERS_TABLE,
        "MENU_TABLE_NAME": MENU_TABLE, "CATERING_MENU_TABLE_NAME": CATERING_MENU_TABLE, "CATERING_DOCUMENTS_BUCKET_NAME": BUCKET, "USER_TABLE_NAME": "test-user",
        "CUSTOMER_SITE_URL": "https://dev123.cloudfront.net", "ADMIN_DASHBOARD_URL": "https://admin.example.se",
        "NO_REPLY_EMAIL_ADDRESS": "no-reply@mail.example.se", "SCHEDULE_GROUP_NAME": "dev-catering",
        "SCHEDULER_INVOKE_ROLE_ARN": "arn:aws:iam::1:role/sched", "SCHEDULER_DLQ_ARN": "arn:aws:sqs:x:1:dlq",
        "DOCUMENT_LOCK_MODE": "GOVERNANCE", "DOCUMENT_LOCK_DAYS": "1",
        "SIGNING_WEBHOOK_URL": "https://api.example.se/webhooks/signing/catering",
        "STRIPE_SECRET_ARN": "arn:aws:secretsmanager:eu-north-1:1:secret:stripe",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("REQUEST_GUARD_TABLE_NAME", raising=False)
    monkeypatch.delenv("BOT_CHECK_ENFORCED", raising=False)
    # These tests drive the legacy order (restaurant first), which versions locked
    # before the phase D flip still finish in. Customer first (the shipped
    # NEW_SIGN_ORDER) is pinned by test_catering_v2.py's cf fixture.
    from shared import catering_signing
    monkeypatch.setattr(catering_signing, "NEW_SIGN_ORDER", c.RESTAURANT_FIRST)
    with mock_aws():
        shared_dynamo._resource = None
        shared_dynamo._client = None
        c.reset_cache()
        bankid.reset_cache()
        manage_link.reset_cache()
        payment_domains.reset_cache()
        catering_stripe._tax_cache.clear()
        sm = boto3.client("secretsmanager", region_name=REGION)
        monkeypatch.setenv("LINK_SIGNING_KEY_SECRET_ARN", sm.create_secret(Name="cat-link", SecretString="c" * 64)["ARN"])
        monkeypatch.setenv("CATERING_LINK_SIGNING_KEY_SECRET_ARN", sm.create_secret(Name="cat-link2", SecretString="c" * 64)["ARN"])
        monkeypatch.setenv("RESERVATION_LINK_KEY_SECRET_ARN", sm.create_secret(Name="res-link", SecretString="r" * 64)["ARN"])
        monkeypatch.setenv("SIGNING_PROVIDER_SECRET_ARN",
                           sm.create_secret(Name="signing", SecretString=json.dumps({"provider": "simulator"}))["ARN"])
        monkeypatch.setenv("CATERING_STRIPE_WEBHOOK_SECRET_ARN", sm.create_secret(Name="whsec", SecretString=WHSEC)["ARN"])
        res = boto3.resource("dynamodb", region_name=REGION)
        for name in (REQ_TABLE, HIST_TABLE, TIERS_TABLE, MENU_TABLE, CATERING_MENU_TABLE):
            _table(res, name)
        boto3.client("s3", region_name=REGION).create_bucket(
            Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION}, ObjectLockEnabledForBucket=True)
        create_tables(monkeypatch, location_table=LOCATION_TABLE)
        res.Table(TENANT_TABLE).put_item(Item=tenant_row(
            TENANT_A, name="Roma", slug="roma", legalName="Roma AB", orgNumber="556000-0000",
            stripe={"accountId": ACCOUNT, "chargesEnabled": True}))
        res.Table(TENANT_TABLE).put_item(Item=tenant_row(TENANT_B, slug="other"))
        res.Table(LOCATION_TABLE).put_item(Item=location_item(TENANT_A, LOC_A))
        res.Table(LOCATION_TABLE).put_item(Item=location_item(TENANT_A, LOC_A2))
        res.Table("test-user").put_item(Item={"PK": f"USER#{STAFF_A_SUB}", "SK": "PROFILE", "tenantId": TENANT_A,
                                              "locationId": LOC_A, "status": "active"})
        for item in (menu_item("lax", "Laxtallrik", "145"), menu_item("veg", "Vegetarisk buffé", "120"),
                     menu_item("vin", "Vin", "95", alcohol=True), menu_item("old", "Gammal", "10", active=False)):
            res.Table(MENU_TABLE).put_item(Item=item)
        tiers = res.Table(TIERS_TABLE)
        tiers.put_item(Item={"PK": f"LOCATION#{LOC_A}", "SK": "TIER#" + "1" * 32, "name": "Nivå 1",
                             "fromPortions": 30, "toPortions": 59, "discountPercent": 5, "active": True})
        tiers.put_item(Item={"PK": f"LOCATION#{LOC_A}", "SK": "TIER#" + "2" * 32, "name": "Nivå 2",
                             "fromPortions": 60, "toPortions": None, "discountPercent": 10, "active": True})
        fake = FakeStripe()
        monkeypatch.setattr(stripe_client, "request", fake)
        monkeypatch.setattr(c, "now_utc", lambda: NOW)
        distance = {"km": 10.0}
        monkeypatch.setattr(c.geo, "distance_km", lambda origin, destination, *a: distance["km"])
        monkeypatch.setattr(c.geo, "position", lambda text, store=False: None if "okänd" in text else [18.07, 59.31])
        mods = {name: load(f"catering-{name}", f"cat_{name.replace('-', '_')}") for name in
                ("settings", "discount-tiers", "requests", "offer", "customer", "stripe-webhook", "lifecycle",
                 "document", "signing-webhook")}
        # The PDF: catering-document's real handler and S3 write; only WeasyPrint is replaced.
        mods["document"].render_pdf = lambda page: b"%PDF-1.7 " + page.encode("utf-8")
        import base64 as _b64

        def render(ctx, item, version, document):
            out = mods["document"].handler({"tenantId": ctx.tenant_id, "requestId": item["requestId"],
                                            "version": version, "document": c.plain(document),
                                            "restaurant": {"name": "Södermalm"}}, None)
            return {"key": out["key"], "versionId": out["versionId"], "sha256": out["sha256"],
                    "bytes": _b64.b64decode(out["pdf"])}
        mods["offer"]._render_pdf = render
        sched = FakeClient()
        mods["lifecycle"]._clients["scheduler"] = sched
        yield SimpleNamespace(m=mods, res=res, stripe=fake, sched=sched, monkeypatch=monkeypatch, distance=distance)
        shared_dynamo._resource = None
        shared_dynamo._client = None
        shared_tenant.reset_caches()


# --- helpers ---------------------------------------------------------------------------------

def body_of(response):
    return json.loads(response["body"]) if response.get("body") else None


def request_body(**extra):
    data = {"items": [{"menuItemId": "lax", "quantity": 20}, {"menuItemId": "veg", "quantity": 15}],
            "customerType": "private", "name": "Anna Svensson", "email": "anna@example.se", "phone": "0701234567",
            "deliveryDate": DAY, "deliveryTime": "12:00", "fulfilment": "delivery", "deliveryZone": "within",
            "deliveryAddress": {"street": "Storgatan 1", "postalCode": "111 22", "city": "Stockholm"},
            "guests": 35, "acceptTerms": True}
    data.update(extra)
    return {k: v for k, v in data.items() if v is not None}


def create(env, **extra):
    event = {"routeKey": "POST /locations/{locationId}/catering/requests", "pathParameters": {"locationId": LOC_A},
             "body": json.dumps(request_body(**extra)), "requestContext": {"http": {"sourceIp": "203.0.113.9"}}}
    return env.m["requests"].handler(event, None)


def staff(env, method, suffix="", *, body=None, role="owner_user", tenant_id=TENANT_A, location_id=LOC_A,
          request_id=None, extra_params=None):
    path = "/locations/{locationId}/catering/requests/{requestId}" + suffix
    params = {"locationId": location_id, "requestId": request_id, **(extra_params or {})}
    event = {"routeKey": f"{method} {path}", "pathParameters": params}
    if body is not None:
        event["body"] = json.dumps(body)
    return env.m["offer"].handler(with_tenant_claims(event, tenant_id, role), None)


def guest(env, method, suffix, request_id, token, body=None):
    event = {"routeKey": f"{method} /locations/{{locationId}}/catering/requests/{{requestId}}/customer{suffix}",
             "pathParameters": {"locationId": LOC_A, "requestId": request_id},
             "headers": {"X-Order-Token": token}, "requestContext": {"http": {"sourceIp": "203.0.113.9"}}}
    if body is not None:
        event["body"] = json.dumps(body)
    return env.m["customer"].handler(event, None)


OFFER = {"lines": [{"name": "Laxtallrik", "unitPrice": 140, "quantity": 20, "menuItemId": "lax"},
                   {"name": "Vegetarisk buffé", "unitPrice": 120, "quantity": 15, "menuItemId": "veg"},
                   {"name": "Serveringspersonal", "unitPrice": 450, "quantity": 2}],
         "discountPercent": 5, "deliveryFee": 395, "message": "Välkomna!"}


def restaurant_signs(env, rid):
    assert staff(env, "POST", "/restaurant-sign", request_id=rid)["statusCode"] == 200
    assert body_of(staff(env, "POST", "/restaurant-sign/status", request_id=rid))["state"] == "pending"
    assert body_of(staff(env, "POST", "/restaurant-sign/status", request_id=rid))["state"] == "signed"
    sends_to_customer(env, rid)


def sends_to_customer(env, rid):
    """Step 3: the signed version goes to the guest."""
    version = int(c.load(LOC_A, rid)["currentOfferVersion"])
    response = staff(env, "POST", "/offer/send", body={"version": version}, request_id=rid)
    assert response["statusCode"] == 200, response["body"]
    return body_of(response)


def sent_offer(env, sign=True, **extra):
    created = body_of(create(env, **extra))
    rid = created["requestId"]
    assert staff(env, "POST", "/offer/version", body=OFFER, request_id=rid)["statusCode"] == 200
    if sign:
        restaurant_signs(env, rid)
    return rid, created["token"]


def signed(env, **extra):
    rid, token = sent_offer(env, **extra)
    assert guest(env, "POST", "/sign", rid, token)["statusCode"] == 200
    guest(env, "POST", "/sign/status", rid, token)
    done = body_of(guest(env, "POST", "/sign/status", rid, token))
    assert done["status"] == "complete", done
    return rid, token


def stream_record(item, old=None, arn_table=REQ_TABLE):
    data = {"NewImage": {k: _ser.serialize(v) for k, v in item.items()}, "SequenceNumber": "1"}
    if old is not None:
        data["OldImage"] = {k: _ser.serialize(v) for k, v in old.items()}
    return {"eventName": "MODIFY", "eventSourceARN": f"arn:aws:dynamodb:{REGION}:1:table/{arn_table}/stream/x",
            "dynamodb": data}


def webhook(env, kind, obj):
    payload = json.dumps({"id": f"evt_{kind}_{time.time_ns()}", "type": kind, "account": ACCOUNT, "livemode": False,
                          "data": {"object": obj}})
    ts = int(time.time())
    sig = hmac.new(WHSEC.encode(), f"{ts}.{payload}".encode(), hashlib.sha256).hexdigest()
    return env.m["stripe-webhook"].handler({"body": payload, "headers": {"Stripe-Signature": f"t={ts},v1={sig}"},
                                            "requestContext": {"http": {"method": "POST"}}}, None)


# --- settings and tiers -------------------------------------------------------------------------

def test_settings_public_and_owner_update(env):
    get = env.m["settings"].handler({"routeKey": "GET /locations/{locationId}/catering/settings",
                                     "pathParameters": {"locationId": LOC_A}}, None)
    body = body_of(get)
    assert body["enabled"] is True and body["minPortions"] == 10 and "notifyPhone" not in body
    put = {"routeKey": "PUT /locations/{locationId}/catering/settings", "pathParameters": {"locationId": LOC_A},
           "body": json.dumps({"minPortions": 20, "notifyPhone": "070-111 22 33"})}
    saved = body_of(env.m["settings"].handler(with_tenant_claims(put), None))
    assert saved["minPortions"] == 20 and saved["notifyPhone"] == "+46701112233" and saved["maxPortions"] == 300
    staff_put = with_tenant_claims(dict(put), role="staff_user")
    assert env.m["settings"].handler(staff_put, None)["statusCode"] == 403
    bad = dict(put, body=json.dumps({"minPortions": 500, "maxPortions": 100}))
    assert env.m["settings"].handler(with_tenant_claims(bad), None)["statusCode"] == 400


def test_tiers_crud(env):
    def call(method, suffix="", body=None, tier=None):
        path = "/locations/{locationId}/catering/discount-tiers" + suffix
        ev = {"routeKey": f"{method} {path}", "pathParameters": {"locationId": LOC_A, "tierId": tier}}
        if body is not None:
            ev["body"] = json.dumps(body)
        return env.m["discount-tiers"].handler(with_tenant_claims(ev) if method != "GET" else ev, None)
    created = body_of(call("POST", body={"name": "Stor", "fromPortions": 100, "toPortions": None, "discountPercent": 15}))
    assert created["discountPercent"] == 15
    tiers = body_of(call("GET"))["tiers"]
    assert [t["name"] for t in tiers] == ["Nivå 1", "Nivå 2", "Stor"]
    updated = call("PUT", "/{tierId}", {"name": "Stor", "fromPortions": 100, "discountPercent": 12, "active": False},
                   tier=created["tierId"])
    assert body_of(updated)["active"] is False
    assert call("DELETE", "/{tierId}", tier=created["tierId"])["statusCode"] == 204
    assert call("POST", body={"name": "x", "fromPortions": 10, "toPortions": 5})["statusCode"] == 400


# --- the guest's request ---------------------------------------------------------------------------

@pytest.mark.parametrize("totals_only", [False, True])
def test_request_is_priced_on_the_server(env, monkeypatch, totals_only):
    monkeypatch.setattr(c, "GUEST_TOTALS_ONLY", totals_only)
    response = create(env)
    assert response["statusCode"] == 201, response
    body = body_of(response)
    priced = body["request"]
    # 20 x 145 + 15 x 120 = 4700 kr; 35 portions -> Nivå 1 (5 %) = 235 kr; delivery 395 kr
    assert priced["discountPercent"] == 5 and priced["deliveryFee"] == 39500
    assert priced["total"] == 486000 and priced["tierName"] == "Nivå 1" and priced["portions"] == 35
    assert priced["totalExVat"] == priced["total"] - priced["vat"]
    if totals_only:
        assert "subtotal" not in priced and "discount" not in priced
        assert all("unitPrice" not in line for line in priced["lines"])
    else:  # the rollback switch: the old site-kit's fields
        assert priced["subtotal"] == 470000 and priced["discount"] == 23500
        assert [line["unitPrice"] for line in priced["lines"]] == [14500, 12000]
    item = c.load(LOC_A, body["requestId"])
    # the stored snapshot keeps the prices (staff only)
    assert item["request"]["subtotal"] == 470000 and item["request"]["discount"] == 23500
    assert item["status"] == "requested" and item["notice"]["type"] == "catering_request_received"
    assert item["customerPhone"] == "+46701234567" and item["expiresAt"] == "2026-10-04T10:00:00Z"
    assert c.token_matches(item, body["token"])


@pytest.mark.parametrize("change, status, error", [
    ({"deliveryDate": "2026-10-04"}, 409, "catering_too_soon"),
    ({"guests": 10}, 400, "at least 15 guests"),
    ({"guests": None}, 400, "guests is required"),
    ({"items": [{"menuItemId": "vin", "quantity": 20}]}, 400, "menu_item_unavailable"),
    ({"items": [{"menuItemId": "old", "quantity": 20}]}, 400, "menu_item_unavailable"),
    ({"customerType": "company"}, 400, "orgNumber is required"),
    ({"fulfilment": "delivery", "deliveryAddress": None}, 400, "deliveryAddress needs street, postalCode and city"),
    ({"acceptTerms": None}, 400, "acceptTerms must be true"),
    ({"items": [{"menuItemId": "lax", "quantity": 120}]}, 409, "catering_day_full"),
])
def test_request_rules(env, change, status, error):
    response = create(env, **change)
    assert response["statusCode"] == status and error in body_of(response)["error"]


def test_company_request_and_pickup(env):
    no_signatory = create(env, customerType="company", companyName="Acme AB", orgNumber="5560001234")
    assert body_of(no_signatory) == err("signatoryAuthority must be true")
    body = body_of(create(env, customerType="company", companyName="Acme AB", orgNumber="5560001234",
                          invoiceReference="Kalle", fulfilment="pickup", deliveryAddress=None,
                          signatoryName="Karl Ek", signatoryRole="VD", signatoryAuthority=True))
    item = c.load(LOC_A, body["requestId"])
    assert item["orgNumber"] == "556000-1234" and item["request"]["deliveryFee"] == 0
    assert item["signatory"] == {"name": "Karl Ek", "role": "VD", "authorityConfirmed": True}
    assert "deliveryAddress" not in item


def test_catering_off_or_not_in_plan(env):
    env.res.Table(LOCATION_TABLE).put_item(Item=location_item(TENANT_A, LOC_A, cateringSettings={**SETTINGS, "enabled": False}))
    assert body_of(create(env)) == err("catering_disabled")
    env.res.Table(TENANT_TABLE).put_item(Item=tenant_row(TENANT_A, slug="roma", features={"reservations": True}))
    shared_tenant.reset_caches()
    assert create(env)["statusCode"] == 404


def test_staff_list(env):
    create(env)
    event = {"routeKey": "GET /locations/{locationId}/catering/requests", "pathParameters": {"locationId": LOC_A}}
    rows = body_of(env.m["requests"].handler(with_tenant_claims(event), None))["requests"]
    assert rows[0]["status"] == "requested" and rows[0]["portions"] == 35 and rows[0]["total"] == 486000
    assert env.m["requests"].handler(with_tenant_claims(dict(event), TENANT_B), None)["statusCode"] == 404


def test_staff_list_has_the_reply_deadline_of_the_detail(env):
    rid = body_of(create(env))["requestId"]
    event = {"routeKey": "GET /locations/{locationId}/catering/requests", "pathParameters": {"locationId": LOC_A}}
    listed = lambda: body_of(env.m["requests"].handler(with_tenant_claims(dict(event)), None))["requests"][0]
    assert listed()["expiresAt"] == body_of(staff(env, "GET", request_id=rid))["expiresAt"] == "2026-10-04T10:00:00Z"
    env.res.Table(c.requests_table()).update_item(
        Key={"PK": f"LOCATION#{LOC_A}", "SK": f"REQUEST#{rid}"}, UpdateExpression="REMOVE expiresAt")
    assert "expiresAt" not in listed()


# --- the owner's offer -----------------------------------------------------------------------------

def test_send_offer_versions_and_capacity(env):
    rid = body_of(create(env))["requestId"]
    view = body_of(staff(env, "GET", request_id=rid))
    assert view["status"] == "requested" and view["capacityLeft"] == 100
    assert staff(env, "PUT", "/offer", body=OFFER, request_id=rid)["statusCode"] == 200
    assert c.load(LOC_A, rid)["draft"]["totals"]["total"] == 20 * 14000 + 15 * 12000 + 2 * 45000 \
        - round((20 * 14000 + 15 * 12000 + 2 * 45000) * 0.05) + 39500
    sent = body_of(staff(env, "POST", "/offer/version", request_id=rid))
    assert sent["status"] == "offer_sent" and sent["currentOfferVersion"] == 1 and "draft" not in sent
    assert c.capacity_left(LOC_A, c.settings_of(location_item(TENANT_A, LOC_A)), DAY) == 65
    item = c.load(LOC_A, rid)
    # the guest hears about it only once the restaurant has signed
    assert item["notice"]["type"] == "catering_request_received" and len(item["offer"]["documentHash"]) == 64
    assert item["signing"]["pdfKey"] == f"{TENANT_A}/offers/{rid}/v0001.pdf" and len(item["signing"]["pdfSha256"]) == 64
    restaurant_signs(env, rid)
    item = c.load(LOC_A, rid)
    assert item["notice"]["type"] == "catering_offer_sent" and item["restaurantSignedAt"] and item["sentToCustomerAt"]
    smaller = {**OFFER, "lines": [{"name": "Laxtallrik", "unitPrice": 140, "quantity": 20, "menuItemId": "lax"}]}
    assert body_of(staff(env, "POST", "/offer/version", body=smaller, request_id=rid))["currentOfferVersion"] == 2
    assert c.capacity_left(LOC_A, c.settings_of(location_item(TENANT_A, LOC_A)), DAY) == 80
    view = body_of(staff(env, "GET", request_id=rid))
    assert [o["version"] for o in view["offers"]] == [1, 2]
    assert [h["action"] for h in view["history"]][:4] == ["offer_version", "offer_sent_to_customer", "signed_restaurant",
                                                          "signing_started_restaurant"]
    assert "sentToCustomerAt" not in view and "restaurantSignedAt" not in view
    assert "restaurant" not in view["signing"] and view["signing"]["offerVersion"] == 2


def test_offer_capacity_full_and_validation(env):
    rid = body_of(create(env))["requestId"]
    big = {**OFFER, "lines": [{"name": "Lax", "unitPrice": 140, "quantity": 101, "menuItemId": "lax"}]}
    assert body_of(staff(env, "POST", "/offer/version", body=big, request_id=rid)) == err("capacity_full")
    pricey = {**OFFER, "lines": [{"name": "Lax", "unitPrice": 10000.01, "quantity": 1}]}
    assert body_of(staff(env, "PUT", "/offer", body=pricey, request_id=rid)) == err("price may be at most 10000 kr")
    at_limit = {**OFFER, "lines": [{"name": "Tårta", "unitPrice": 10000, "quantity": 1}]}
    assert staff(env, "PUT", "/offer", body=at_limit, request_id=rid)["statusCode"] == 200
    late = {**OFFER, "validUntil": "2026-10-25"}
    refused = body_of(staff(env, "POST", "/offer/version", body=late, request_id=rid))
    # restaurant-first versions (phase A, older admins) may still end on the delivery day
    assert refused == err("validUntil must not be after the delivery date") and refused["field"] == "validUntil"
    assert staff(env, "PUT", "/offer", body={**OFFER, "validUntil": DAY}, request_id=rid)["statusCode"] == 200
    assert staff(env, "POST", "/offer/version", body=OFFER, request_id=rid, role="staff_user")["statusCode"] == 403


@pytest.mark.parametrize("delivery, expected", [
    ("2026-12-20", "2026-12-08"),  # today + 7
    ("2026-12-06", "2026-12-04"),  # never later than 2 days before Leverans
    ("2026-12-03", "2026-12-02"),  # Leverans close: the day before it
    ("2026-12-02", "2026-12-01"),  # the day before = today
    ("2026-12-01", "2026-12-01"),  # Leverans today
    (None, "2026-12-08"),
])
def test_default_valid_until_table(delivery, expected):
    """Sista dag att signera (D2.2); admin defaultValidUntil uses the same table."""
    assert c.default_valid_until(date(2026, 12, 1), 7, delivery) == expected
    assert load("catering-offer", "cat_offer_default").default_valid_until(date(2026, 12, 1), 7, delivery) == expected


def test_check_valid_until_rules():
    today = date(2026, 12, 1)
    assert c.check_valid_until("2026-12-01", "2026-12-05", today) == today
    with pytest.raises(ValueError, match="must not be in the past"):
        c.check_valid_until("2026-11-30", "2026-12-05", today)
    with pytest.raises(ValueError, match="must be before the delivery date"):
        c.check_valid_until("2026-12-05", "2026-12-05", today)
    assert c.check_valid_until("2026-12-01", "2026-12-01", today) == today  # Leverans today
    assert c.check_valid_until("2026-12-05", "2026-12-05", today, legacy=True) == date(2026, 12, 5)
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        c.check_valid_until("snart", "2026-12-05", today)


def test_decline_releases_capacity_and_tells_the_guest(env):
    rid, _ = sent_offer(env)
    body = body_of(staff(env, "POST", "/decline", body={"reason": "Fullbokat"}, request_id=rid))
    assert body["status"] == "declined"
    assert c.load(LOC_A, rid)["notice"]["type"] == "catering_declined"
    assert c.capacity_left(LOC_A, c.settings_of(location_item(TENANT_A, LOC_A)), DAY) == 100


def test_other_tenant_cannot_see_the_request(env):
    rid = body_of(create(env))["requestId"]
    assert staff(env, "GET", request_id=rid, tenant_id=TENANT_B)["statusCode"] == 404


# --- the guest's side ------------------------------------------------------------------------------

@pytest.mark.parametrize("totals_only", [False, True])
def test_guest_view_needs_the_token(env, monkeypatch, totals_only):
    monkeypatch.setattr(c, "GUEST_TOTALS_ONLY", totals_only)
    rid, token = sent_offer(env)
    body = body_of(guest(env, "GET", "", rid, token))
    assert body["status"] == "offer_sent" and body["canSign"] is True and body["offer"]["version"] == 1
    assert body["offer"]["total"] > 0 and "customerPhone" not in body
    if totals_only:
        assert "totals" not in body["offer"] and "subtotal" not in body["request"]
    else:  # the rollback switch: the old site-kit reads offer.totals and the unit prices
        stored = c.load_offer(rid, 1)
        assert body["offer"]["totals"] == json.loads(json.dumps(stored["totals"], default=int))
        assert [line["unitPrice"] for line in body["offer"]["lines"]] == [14000, 12000, 45000]
        assert body["request"]["subtotal"] == c.load(LOC_A, rid)["request"]["subtotal"]
    assert guest(env, "GET", "", rid, "wrong")["statusCode"] == 404


def test_bankid_signing_with_the_simulator(env):
    rid, token = sent_offer(env)
    start = body_of(guest(env, "POST", "/sign", rid, token))
    assert start["status"] == "pending" and start["qrData"].startswith("bankid.sim-")
    assert body_of(guest(env, "POST", "/sign/status", rid, token))["status"] == "pending"
    done = body_of(guest(env, "POST", "/sign/status", rid, token))
    assert done["status"] == "complete" and done["request"]["status"] == "signed"
    assert done["request"]["canPay"] is True and done["request"]["signedBy"] == "Test Testsson"
    assert done["request"]["documents"] == ["offer", "signed"]
    item = c.load(LOC_A, rid)
    assert item["signature"]["personalNumberMasked"] == "19000000-****" and item["notice"]["type"] == "catering_signed"
    s3 = boto3.client("s3", region_name=REGION)
    prefix = f"{TENANT_A}/signed/{rid}/v0001/"
    keys = sorted(o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET, Prefix=prefix)["Contents"])
    assert keys == [prefix + n for n in ("customer-bankid.json", "manifest.json", "offer.pdf", "restaurant-bankid.json")]
    evidence = json.loads(s3.get_object(Bucket=BUCKET, Key=item["signature"]["evidenceKey"])["Body"].read())
    assert evidence["pdfSha256"] == item["signing"]["pdfSha256"] and evidence["user"]["personalNumber"] == "190000000000"
    pdf = s3.get_object(Bucket=BUCKET, Key=item["signedPdfKey"])["Body"].read()
    assert hashlib.sha256(pdf).hexdigest() == item["signing"]["pdfSha256"]
    manifest = json.loads(s3.get_object(Bucket=BUCKET, Key=prefix + "manifest.json")["Body"].read())
    assert manifest["files"]["offer.pdf"] == item["signing"]["pdfSha256"]
    assert set(manifest["signatures"]) == {"restaurant", "customer"}
    # every evidence object carries its own lock (no bucket default, C7)
    assert s3.head_object(Bucket=BUCKET, Key=item["signedPdfKey"])["ObjectLockMode"] == "GOVERNANCE"
    assert "ObjectLockMode" not in s3.head_object(Bucket=BUCKET, Key=item["signing"]["pdfKey"])
    assert s3.get_object_tagging(Bucket=BUCKET, Key=item["signing"]["pdfKey"])["TagSet"] == \
        [{"Key": "retention", "Value": "offer"}]


def test_simulator_is_refused_in_prod(env):
    env.monkeypatch.setenv("ENVIRONMENT", "prod")
    bankid.reset_cache()
    rid = body_of(create(env))["requestId"]
    assert body_of(staff(env, "POST", "/offer/version", body=OFFER, request_id=rid)) == err("signing_unavailable")
    assert c.load(LOC_A, rid)["status"] == "requested"


def test_a_new_offer_version_during_signing_is_not_signed(env):
    rid, token = sent_offer(env)
    guest(env, "POST", "/sign", rid, token)
    staff(env, "POST", "/offer/version", body=OFFER, request_id=rid)
    assert body_of(guest(env, "POST", "/sign/status", rid, token))["status"] == "none"
    assert c.load(LOC_A, rid)["status"] == "offer_sent"
    # v2 needs the restaurant's signature again before the guest can sign
    assert body_of(guest(env, "GET", "", rid, token))["canSign"] is False
    assert body_of(guest(env, "POST", "/sign", rid, token)) == err("awaiting_restaurant")


def test_bankid_qr_code_format():
    order = {"qrStartToken": "67df3917-fa0d-44e5-b327-edcc928297f8", "qrStartSecret": "d28db9a7-4cde-429e-a983-359be676944c",
             "startedAt": 1000}
    expected = hmac.new(b"d28db9a7-4cde-429e-a983-359be676944c", b"0", hashlib.sha256).hexdigest()
    assert bankid.qr_data(order, now=1000) == f"bankid.67df3917-fa0d-44e5-b327-edcc928297f8.0.{expected}"
    assert bankid.qr_data(order, now=1001.4).split(".")[2] == "1"


def test_private_guest_pays_with_checkout(env):
    rid, token = signed(env)
    body = body_of(guest(env, "POST", "/checkout", rid, token))
    assert body["checkoutUrl"].startswith("https://checkout.stripe.com/")
    call = next(x for x in env.stripe.calls if x["path"] == "/v1/checkout/sessions")
    assert call["account"] == ACCOUNT and call["key"] == f"checkout-{rid}-1"
    params = call["params"]
    assert "discounts" not in params and params["invoice_creation"]["enabled"] is True
    assert not any(x["path"] == "/v1/coupons" for x in env.stripe.calls)
    assert params["wallet_options"] == {"link": {"display": "never"}}
    # S6: one food line after the discount, then delivery; no per-dish prices on Stripe's page
    assert [(li["price_data"]["product_data"]["name"], li["quantity"]) for li in params["line_items"]] == \
        [("Catering enligt offert v1", 1), ("Leverans", 1)]
    offer = c.load(LOC_A, rid)["offer"]["totals"]
    assert sum(li["price_data"]["unit_amount"] for li in params["line_items"]) == int(offer["total"])
    assert params["line_items"][0]["tax_rates"] == ["txr_12"]
    assert params["success_url"].endswith(f"/catering/{LOC_A}/{rid}?restaurang=roma&betalning=klar")
    session = {"id": "cs_cat_1", "payment_status": "paid", "payment_intent": "pi_cat",
               "metadata": {"locationId": LOC_A, "requestId": rid}}
    assert body_of(webhook(env, "checkout.session.completed", session))["result"] == "confirmed"
    item = c.load(LOC_A, rid)
    assert item["status"] == "confirmed" and item["paid"] is True and item["notice"]["type"] == "catering_confirmed"
    assert body_of(webhook(env, "checkout.session.completed", session))["result"] == "already_settled"


def test_failed_payment_keeps_the_signature(env):
    rid, token = signed(env)
    guest(env, "POST", "/checkout", rid, token)
    expired = {"id": "cs_cat_1", "payment_status": "unpaid", "metadata": {"locationId": LOC_A, "requestId": rid}}
    webhook(env, "checkout.session.expired", expired)
    assert c.load(LOC_A, rid)["status"] == "signed"
    guest(env, "POST", "/checkout", rid, token)
    keys = [x["key"] for x in env.stripe.calls if x["path"] == "/v1/checkout/sessions"]
    assert keys == [f"checkout-{rid}-1", f"checkout-{rid}-2"]


def test_private_guest_pays_on_the_site_with_the_payment_element(env):
    rid, token = signed(env)
    body = body_of(guest(env, "POST", "/checkout", rid, token, {"embedded": True}))
    assert body == {"clientSecret": "cs_cat_1_secret_x", "stripeAccount": ACCOUNT}
    params = next(x for x in env.stripe.calls if x["path"] == "/v1/checkout/sessions")["params"]
    assert params["ui_mode"] == "elements" and params["invoice_creation"]["enabled"] is True
    assert params["return_url"].endswith(f"/catering/{LOC_A}/{rid}?restaurang=roma&betalning=klar")
    assert not {"success_url", "cancel_url", "locale"} & set(params)
    (domain,) = [x for x in env.stripe.calls if x["path"] == "/v1/payment_method_domains" and x["method"] == "POST"]
    assert domain["account"] == ACCOUNT and domain["params"] == {"domain_name": "dev123.cloudfront.net"}
    session = {"id": "cs_cat_1", "payment_status": "paid", "payment_intent": "pi_cat",
               "metadata": {"locationId": LOC_A, "requestId": rid}}
    assert body_of(webhook(env, "checkout.session.completed", session))["result"] == "confirmed"


def test_a_new_attempt_expires_the_open_session_first(env):
    rid, token = signed(env)
    guest(env, "POST", "/checkout", rid, token, {"embedded": True})
    body = body_of(guest(env, "POST", "/checkout", rid, token, {"embedded": True}))
    assert body["clientSecret"] == "cs_cat_2_secret_x"
    paths = [x["path"] for x in env.stripe.calls if "/checkout/sessions" in x["path"]]
    assert paths == ["/v1/checkout/sessions", "/v1/checkout/sessions/cs_cat_1/expire", "/v1/checkout/sessions"]
    assert c.load(LOC_A, rid)["checkoutSessionId"] == "cs_cat_2"
    # The first session is no longer the request's: its events are ignored.
    late = {"id": "cs_cat_1", "payment_status": "paid", "metadata": {"locationId": LOC_A, "requestId": rid}}
    assert body_of(webhook(env, "checkout.session.completed", late))["result"] != "confirmed"


def test_no_new_attempt_while_a_completed_session_settles(env):
    rid, token = signed(env)
    guest(env, "POST", "/checkout", rid, token, {"embedded": True})
    env.stripe.session_status = "complete"
    response = guest(env, "POST", "/checkout", rid, token, {"embedded": True})
    assert response["statusCode"] == 409 and body_of(response) == err("payment_in_progress")


def test_checkout_rejects_unknown_fields(env):
    rid, token = signed(env)
    response = guest(env, "POST", "/checkout", rid, token, {"embedded": "ja"})
    assert response["statusCode"] == 400


def test_guest_asks_for_changes_and_owner_sends_a_new_version(env):
    rid, token = sent_offer(env)
    body = body_of(guest(env, "POST", "/change", rid, token, {"message": "Kan ni lägga till dessert?"}))
    assert body["status"] == "change_requested" and body["canSign"] is False
    assert c.load(LOC_A, rid)["notice"]["type"] == "catering_change_requested"
    assert body_of(staff(env, "POST", "/offer/version", body=OFFER, request_id=rid))["currentOfferVersion"] == 2
    assert body_of(guest(env, "GET", "", rid, token))["canSign"] is False
    restaurant_signs(env, rid)
    assert body_of(guest(env, "GET", "", rid, token))["canSign"] is True


def test_guest_rejects_the_offer(env):
    rid, token = sent_offer(env)
    assert body_of(guest(env, "POST", "/reject", rid, token, {"reason": "För dyrt"}))["status"] == "rejected"
    assert c.capacity_left(LOC_A, c.settings_of(location_item(TENANT_A, LOC_A)), DAY) == 100
    assert body_of(guest(env, "POST", "/sign", rid, token)) == err("not_signable")


# --- company: lifecycle invoices ------------------------------------------------------------------------

COMPANY = dict(customerType="company", companyName="Acme AB", orgNumber="556000-1234", invoiceReference="Kalle",
               signatoryName="Karl Ek", signatoryRole="VD", signatoryAuthority=True)


def test_company_is_invoiced_by_the_lifecycle(env):
    rid, token = signed(env, **COMPANY)
    item = c.load(LOC_A, rid)
    result = env.m["lifecycle"].handler({"Records": [stream_record(item, old={**item, "status": "offer_sent"})]},
                                        SimpleNamespace(invoked_function_arn="arn:fn"))
    assert result == {"batchItemFailures": []}
    item = c.load(LOC_A, rid)
    assert item["status"] == "confirmed" and item["stripeInvoiceId"] == "in_1" and item["invoiceNumber"] == "ROMA-0001"
    invoice = next(x for x in env.stripe.calls if x["path"] == "/v1/invoices")
    # Fakturan ska vara betald senast: Leverans 2026-10-20 + 30 days, end of that day in Stockholm
    assert c.load_offer(rid, 1)["invoiceDueDate"] == "2026-11-19"
    assert invoice["params"]["due_date"] == int(datetime(2026, 11, 19, 22, 59, 59, tzinfo=timezone.utc).timestamp())
    assert "days_until_due" not in invoice["params"] and invoice["params"]["collection_method"] == "send_invoice"
    assert {"name": "Org.nr", "value": "556000-1234"} in invoice["params"]["custom_fields"]
    items = [x["params"] for x in env.stripe.calls if x["path"] == "/v1/invoiceitems"]
    assert all(i["unit_amount"] > 0 for i in items) and all(i["tax_rates"] == ["txr_12"] for i in items)
    assert [i["description"] for i in items] == ["Catering enligt offert v1", "Leverans"]
    assert body_of(guest(env, "GET", "", rid, token))["invoiceUrl"] == "https://invoice.stripe.com/i/in_1"
    # paid by Bankgiro: the owner marks it, Stripe's invoice.paid settles it
    ev = {"routeKey": "POST /locations/{locationId}/catering/invoices/{invoiceId}/mark-paid",
          "pathParameters": {"locationId": LOC_A, "invoiceId": "in_1"}}
    assert env.m["offer"].handler(with_tenant_claims(ev), None)["statusCode"] == 202
    staff(env, "POST", "/delivered", request_id=rid)
    assert c.load(LOC_A, rid)["status"] == "delivered"
    paid = {"id": "in_1", "status": "paid", "metadata": {"locationId": LOC_A, "requestId": rid}}
    assert body_of(webhook(env, "invoice.paid", paid))["result"] == "paid"
    item = c.load(LOC_A, rid)
    assert item["status"] == "closed" and item["paid"] is True


def test_lifecycle_timers_and_expiry(env):
    rid = body_of(create(env))["requestId"]
    item = c.load(LOC_A, rid)
    ctx = SimpleNamespace(invoked_function_arn="arn:fn:live")
    env.m["lifecycle"].handler({"Records": [stream_record(item, old={})]}, ctx)
    created = {x[1]["Name"]: x[1] for x in env.sched.calls if x[0] == "create"}
    assert set(created) == {f"request-expiry-{rid}", f"owner-reminder-{rid}"}
    call = created[f"request-expiry-{rid}"]
    assert call["ScheduleExpression"] == "at(2026-10-04T10:00:00)"
    # default ownerReminderHours 24
    assert created[f"owner-reminder-{rid}"]["ScheduleExpression"] == "at(2026-10-02T10:00:00)"
    assert json.loads(call["Target"]["Input"]) == {"action": "expire", "kind": "request", "locationId": LOC_A,
                                                    "requestId": rid}
    assert env.m["lifecycle"].handler({"action": "expire", "kind": "offer", "locationId": LOC_A, "requestId": rid},
                                      ctx) == {"result": "moved_on"}
    assert env.m["lifecycle"].handler({"action": "expire", "kind": "request", "locationId": LOC_A, "requestId": rid},
                                      ctx) == {"result": "expired"}
    assert c.load(LOC_A, rid)["notice"]["type"] == "catering_expired"


def test_offer_expiry_releases_capacity(env):
    rid, _ = sent_offer(env)
    ctx = SimpleNamespace(invoked_function_arn="arn:fn")
    item = c.load(LOC_A, rid)
    env.m["lifecycle"].handler({"Records": [stream_record(item, old={**item, "status": "requested"})]}, ctx)
    created = [x[1] for x in env.sched.calls if x[0] == "create"]
    assert created[-1]["Name"] == f"offer-expiry-{rid}" and created[-1]["ScheduleExpression"] == "at(2026-10-08T21:59:00)"
    assert env.m["lifecycle"].handler({"action": "expire", "kind": "offer", "locationId": LOC_A, "requestId": rid},
                                      ctx) == {"result": "expired"}
    assert c.capacity_left(LOC_A, c.settings_of(location_item(TENANT_A, LOC_A)), DAY) == 100


# --- cancellation ----------------------------------------------------------------------------------------

def test_cancel_refunds_a_paid_private_order(env):
    rid, token = signed(env)
    guest(env, "POST", "/checkout", rid, token)
    webhook(env, "checkout.session.completed", {"id": "cs_cat_1", "payment_status": "paid", "payment_intent": "pi_cat",
                                                "metadata": {"locationId": LOC_A, "requestId": rid}})
    assert staff(env, "POST", "/cancel", body={}, request_id=rid)["statusCode"] == 400
    body = body_of(staff(env, "POST", "/cancel", body={"reason": "Sjukdom"}, request_id=rid))
    assert body["status"] == "cancelled" and body["refundNote"] == "refunded"
    refund = next(x for x in env.stripe.calls if x["path"] == "/v1/refunds")
    assert refund["params"]["payment_intent"] == "pi_cat" and refund["account"] == ACCOUNT


def test_cancel_voids_an_open_company_invoice(env):
    rid, _ = signed(env, **COMPANY)
    item = c.load(LOC_A, rid)
    env.m["lifecycle"].handler({"Records": [stream_record(item, old={**item, "status": "offer_sent"})]},
                               SimpleNamespace(invoked_function_arn="arn:fn"))
    body = body_of(staff(env, "POST", "/cancel", body={"reason": "Force majeure"}, request_id=rid))
    assert body["refundNote"] == "invoice_voided"
    assert any(x["path"] == "/v1/invoices/in_1/void" for x in env.stripe.calls)


# --- notifications ----------------------------------------------------------------------------------------

@pytest.fixture
def notify(env):
    module = load("notification", "cat_notify")
    ses, sns = FakeClient(), FakeClient()
    module._clients.update(ses=ses, sns=sns)
    module._now = lambda: NOW
    env.monkeypatch.setenv("CATERING_REQUESTS_TABLE_NAME", REQ_TABLE)
    return module, ses, sns


def test_owner_gets_sms_and_email_and_guest_a_confirmation(env, notify):
    module, ses, sns = notify
    rid = body_of(create(env))["requestId"]
    item = c.load(LOC_A, rid)
    assert module.handler({"Records": [stream_record(item, old={})]}, None) == {"batchItemFailures": []}
    owner_mail, guest_mail = ses.calls  # owner first: a transient owner failure retries the record
    assert guest_mail["Destination"] == {"ToAddresses": ["anna@example.se"]}
    assert f"/catering/{LOC_A}/{rid}?restaurang=roma#t=" in guest_mail["Message"]["Body"]["Text"]["Data"]
    assert owner_mail["Destination"] == {"ToAddresses": ["agare@roma.se"]}
    assert f"https://admin.example.se/catering/{LOC_A}/{rid}" in owner_mail["Message"]["Body"]["Text"]["Data"]
    (sms,) = sns.calls
    assert sms["PhoneNumber"] == "+46709999999" and "Ny cateringförfrågan från Anna Svensson" in sms["Message"]


def test_offer_reaches_the_guest_by_email_and_sms(env, notify):
    module, ses, sns = notify
    rid, _ = sent_offer(env)
    item = c.load(LOC_A, rid)
    module.handler({"Records": [stream_record(item, old={**item, "notice": {"id": "old"}})]}, None)
    (mail,) = ses.calls
    assert mail["Message"]["Subject"]["Data"] == "Din cateringoffert från Roma Södermalm"
    (sms,) = sns.calls
    assert sms["PhoneNumber"] == "+46701234567" and "Signera med BankID" in sms["Message"]


def test_bankid_rp_api_calls(env, monkeypatch):
    sm = boto3.client("secretsmanager", region_name=REGION)
    sm.put_secret_value(SecretId="signing",
                        SecretString=json.dumps({"provider": "bankid", "environment": "test",
                                                 "certPem": "x", "keyPem": "y", "caPem": "z"}))
    bankid.reset_cache()
    calls = []

    def fake_call(path, body, **_):
        calls.append((path, body))
        if path == "sign":
            return {"orderRef": "ref-1", "autoStartToken": "ast", "qrStartToken": "qst", "qrStartSecret": "qss"}
        return {"status": "complete", "completionData": {
            "user": {"personalNumber": "199001011234", "name": "Anna Svensson"},
            "signature": "PFNpZz4=", "ocspResponse": "MII=", "bankIdIssueDate": "2024-01-01"}}

    monkeypatch.setattr(bankid, "_call", fake_call)
    rid, token = sent_offer(env, sign=False)
    assert staff(env, "POST", "/restaurant-sign", request_id=rid)["statusCode"] == 200
    assert body_of(staff(env, "POST", "/restaurant-sign/status", request_id=rid))["state"] == "signed"
    restaurant_text = base64.b64decode(calls[0][1]["userVisibleData"]).decode()
    assert "Restaurangen godkänner offerten och signerar via Booqy." in restaurant_text
    sends_to_customer(env, rid)
    calls.clear()
    start = body_of(guest(env, "POST", "/sign", rid, token))
    assert start["autoStartToken"] == "ast" and start["qrData"].startswith("bankid.qst.")
    path, body = calls[0]
    assert path == "sign" and body["endUserIp"] == "203.0.113.9" and body["userVisibleDataFormat"] == "simpleMarkdownV1"
    visible = base64.b64decode(body["userVisibleData"]).decode()
    assert "Säljare: Roma AB" in visible and "Offertversion: 1" in visible and "Jag godkänner" in visible
    item = c.load(LOC_A, rid)
    assert base64.b64decode(body["userNonVisibleData"]).decode() == f"sha256:{item['signing']['pdfSha256']}"
    done = body_of(guest(env, "POST", "/sign/status", rid, token))
    assert done["status"] == "complete" and done["request"]["signedBy"] == "Anna Svensson"
    assert c.load(LOC_A, rid)["signature"]["personalNumberMasked"] == "19900101-****"


def test_catering_opt_in_subscribes_and_counts_for_marketing_restaurants(env):
    from shared import marketing as mk
    env.monkeypatch.setenv("MARKETING_TABLE_NAME", "test-marketing")
    env.res.create_table(
        TableName="test-marketing",
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"}, {"AttributeName": "SK", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST")
    table = env.res.Table("test-marketing")
    sid = mk.subscriber_id(TENANT_A, "anna@example.se")
    # Without marketing in the plan nothing is written.
    assert create(env, marketingOptIn=True)["statusCode"] == 201
    assert table.scan()["Items"] == []
    env.res.Table(TENANT_TABLE).put_item(Item=tenant_row(
        TENANT_A, name="Roma", slug="roma", stripe={"accountId": ACCOUNT, "chargesEnabled": True},
        features={"catering": True, "marketing": True}))
    shared_tenant.reset_caches()
    assert create(env, marketingOptIn=True, email="anna@example.se")["statusCode"] == 201
    sub = table.get_item(Key=mk.sub_key(TENANT_A, sid))["Item"]
    assert sub["status"] == "subscribed" and sub["consentSource"] == "catering"
    stats = [i for i in table.scan()["Items"] if i["SK"].startswith("DAY#")]
    assert len(stats) == 1 and stats[0]["catering"] == 1
    assert create(env, marketingOptIn="yes")["statusCode"] == 400


# --- equipment return and cleaning fee ---------------------------------------------------------

def set_cleaning_fee(env, kronor, key="cleaningFeePerTray"):
    put = {"routeKey": "PUT /locations/{locationId}/catering/settings", "pathParameters": {"locationId": LOC_A},
           "body": json.dumps({key: kronor})}
    response = env.m["settings"].handler(with_tenant_claims(put), None)
    assert response["statusCode"] == 200, response
    shared_tenant.reset_caches()
    return body_of(response)


def test_cleaning_fee_setting(env):
    assert c.settings_of({})["cleaningFeePerTray"] == 99  # D1: 99 kr per bleck
    assert set_cleaning_fee(env, 120)["cleaningFeePerTray"] == 120
    get = env.m["settings"].handler({"routeKey": "GET /locations/{locationId}/catering/settings",
                                     "pathParameters": {"locationId": LOC_A}}, None)
    public = body_of(get)
    assert public["cleaningFeePerTray"] == 120 and "cleaningFee" not in public
    for bad in (-1, 12.5, "99", 10001):
        put = {"routeKey": "PUT /locations/{locationId}/catering/settings", "pathParameters": {"locationId": LOC_A},
               "body": json.dumps({"cleaningFeePerTray": bad})}
        assert env.m["settings"].handler(with_tenant_claims(put), None)["statusCode"] == 400
    # the legacy fixed fee: still accepted and stored (older admins send it back), not public
    assert set_cleaning_fee(env, 300, key="cleaningFee")["cleaningFee"] == 300
    assert c.settings_of({})["cleaningFee"] == 0
    with pytest.raises(ValueError, match="unsupported catering settings"):
        c.validate_settings({"cleaningFeePerBleck": 1})


@pytest.mark.parametrize("lines, trays", [
    ([], 0),
    ([{"dishId": "d", "quantity": 1}], 1),
    ([{"dishId": "d", "quantity": 14}], 1),
    ([{"dishId": "d", "quantity": 15}], 2),
    ([{"dishId": "d", "quantity": 28}], 2),
    ([{"dishId": "d", "quantity": 20}, {"menuItemId": "m", "quantity": 9}], 3),
    ([{"packageId": "p", "quantity": 40}], 3),
    ([{"dishId": "d", "quantity": 14}, {"name": "Personal", "quantity": 30}], 1),  # custom lines are no food
    ([{"name": "Smörgåstårta", "quantity": 15}], 2),  # only custom lines: all of them
])
def test_estimate_trays(lines, trays):
    assert c.estimate_trays(lines) == trays


def test_not_cleaned_adds_trays_times_the_price_per_tray(env):
    priced = body_of(create(env, equipmentReturn="not_cleaned"))["request"]
    # 4700 kr dishes - 5 % (dishes only) + 395 kr delivery + 3 bleck (35 portions / 14) x 99 kr
    assert priced["equipmentReturn"] == "not_cleaned" and priced["cleaningTrays"] == 3
    assert priced["cleaningFeePerTray"] == 9900 and priced["cleaningFee"] == 29700
    assert priced["total"] == 486000 + 29700
    assert priced["vat"] == c.vat_of(486000 + 29700)
    cleaned = body_of(create(env, equipmentReturn="cleaned", phone="0701234568", email="b@example.se"))["request"]
    assert cleaned["cleaningFee"] == 0 and cleaned["total"] == 486000
    # an older site without the field: cleaned, no fee
    older = body_of(create(env, phone="0701234569", email="c@example.se"))
    assert older["request"]["cleaningFee"] == 0
    assert c.load(LOC_A, older["requestId"])["equipmentReturn"] == "cleaned"
    bad = create(env, equipmentReturn="dirty", phone="0701234560", email="d@example.se")
    assert bad["statusCode"] == 400 and "equipmentReturn" in body_of(bad)["error"]


def test_vat_on_the_cleaning_fee():
    lines = [{"unitPrice": 100000, "quantity": 1}]
    t = c.totals(lines, 0, 0, 30000)
    assert t["total"] == 130000 and t["cleaningFee"] == 30000 and t["vat"] == 13929 and t["vatRate"] == 12
    # the discount is on the dishes only
    t = c.totals(lines, 10, 39500, 30000)
    assert t["discount"] == 10000 and t["total"] == 159500 and t["vat"] == c.vat_of(159500) == 17089
    assert c.totals(lines, 0, 0)["cleaningFee"] == 0


def test_offer_cleaning_trays(env):
    rid = body_of(create(env, equipmentReturn="not_cleaned"))["requestId"]
    rows_event = {"routeKey": "GET /locations/{locationId}/catering/requests", "pathParameters": {"locationId": LOC_A}}
    row = body_of(env.m["requests"].handler(with_tenant_claims(rows_event), None))["requests"][0]
    assert row["equipmentReturn"] == "not_cleaned"
    assert body_of(staff(env, "GET", request_id=rid))["cleaningTraysEstimate"] == 3
    # no trays in the body: the estimate (35 portions -> 3) x the price in force when the owner sends
    sent = body_of(staff(env, "POST", "/offer/version", body=OFFER, request_id=rid))
    assert sent["offer"]["totals"]["cleaningFee"] == 29700 and sent["offer"]["equipmentReturn"] == "not_cleaned"
    assert sent["offer"]["cleaningTrays"] == 3 and sent["offer"]["cleaningFeePerTray"] == 9900
    # the owner sets the count, waives it (0), or switches to cleaned (trays kept, no fee)
    v2 = body_of(staff(env, "POST", "/offer/version", body={**OFFER, "cleaningTrays": 5}, request_id=rid))
    assert v2["offer"]["totals"]["cleaningFee"] == 49500
    v3 = body_of(staff(env, "POST", "/offer/version", body={**OFFER, "cleaningTrays": 0}, request_id=rid))
    assert v3["offer"]["totals"]["cleaningFee"] == 0
    v4 = body_of(staff(env, "POST", "/offer/version", body={**OFFER, "equipmentReturn": "cleaned", "cleaningTrays": 4},
                       request_id=rid))
    assert v4["offer"]["totals"]["cleaningFee"] == 0 and v4["equipmentReturn"] == "cleaned"
    assert v4["offer"]["cleaningTrays"] == 4
    for bad in (-1, 201, 2.5, "3"):
        response = staff(env, "PUT", "/offer", body={**OFFER, "cleaningTrays": bad}, request_id=rid)
        assert response["statusCode"] == 400 and body_of(response)["field"] == "cleaningTrays"
    both = staff(env, "PUT", "/offer", body={**OFFER, "cleaningTrays": 1, "cleaningFee": 100}, request_id=rid)
    assert body_of(both) == err("send cleaningTrays or cleaningFee, not both")
    assert staff(env, "PUT", "/offer", body={**OFFER, "equipmentReturn": "x"}, request_id=rid)["statusCode"] == 400
    view = body_of(staff(env, "GET", request_id=rid))
    assert [(o["equipmentReturn"], o["totals"]["cleaningFee"], o.get("cleaningTrays")) for o in view["offers"]] == \
        [("not_cleaned", 29700, 3), ("not_cleaned", 49500, 5), ("not_cleaned", 0, 0), ("cleaned", 0, 4)]


def test_an_older_admin_sends_a_fixed_cleaning_fee(env):
    rid = body_of(create(env, equipmentReturn="not_cleaned"))["requestId"]
    v1 = body_of(staff(env, "POST", "/offer/version", body={**OFFER, "cleaningFee": 250}, request_id=rid))
    assert v1["offer"]["totals"]["cleaningFee"] == 25000 and "cleaningTrays" not in v1["offer"]
    document = c.load_offer(rid, 1)["document"]
    assert document["cleaningFee"] == 25000 and "cleaningTrays" not in document
    view = body_of(staff(env, "GET", request_id=rid))
    assert view["settings"]["cleaningFee"] == 0  # the legacy fee still reaches older admins


def test_signed_offer_keeps_its_price_after_a_fee_change(env):
    rid, token = signed(env, equipmentReturn="not_cleaned")
    item = c.load(LOC_A, rid)
    signed_total = int(item["offer"]["totals"]["total"])
    offer = c.load_offer(rid, 1)
    assert offer["document"]["cleaningFee"] == 29700 and offer["document"]["equipmentReturn"] == "not_cleaned"
    assert offer["document"]["cleaningTrays"] == 3 and offer["document"]["cleaningFeePerTray"] == 9900
    assert c.document_hash(offer["document"]) == item["signature"]["documentHash"]

    set_cleaning_fee(env, 150)
    view = body_of(guest(env, "GET", "", rid, token))
    assert view["offer"]["cleaningFee"] == 29700 and view["offer"]["total"] == signed_total
    assert view["offer"]["cleaningTrays"] == 3 and view["offer"]["cleaningFeePerTray"] == 9900
    assert view["offer"]["equipmentReturn"] == "not_cleaned"
    guest(env, "POST", "/checkout", rid, token)
    params = next(x for x in env.stripe.calls if x["path"] == "/v1/checkout/sessions")["params"]
    names = [(li["price_data"]["product_data"]["name"], li["price_data"]["unit_amount"]) for li in params["line_items"]]
    assert names[-1] == ("Rengöringsavgift", 29700)
    charged = sum(li["price_data"]["unit_amount"] * li["quantity"] for li in params["line_items"])
    assert charged == signed_total
    # a new request or an unsigned offer sent now gets the new fee
    assert body_of(create(env, equipmentReturn="not_cleaned", phone="0701234568",
                          email="b@example.se"))["request"]["cleaningFee"] == 3 * 15000


def test_company_invoice_has_the_cleaning_line(env):
    rid, _ = signed(env, equipmentReturn="not_cleaned", **COMPANY)
    item = c.load(LOC_A, rid)
    env.m["lifecycle"].handler({"Records": [stream_record(item, old={**item, "status": "offer_sent"})]},
                               SimpleNamespace(invoked_function_arn="arn:fn"))
    items = [x["params"] for x in env.stripe.calls if x["path"] == "/v1/invoiceitems"]
    assert {"description": "Rengöringsavgift", "unit_amount": 29700} in \
        [{k: i[k] for k in ("description", "unit_amount")} for i in items]
    assert sum(i["unit_amount"] * i["quantity"] for i in items) == int(item["offer"]["totals"]["total"])


def test_offers_sent_before_the_choice_hash_as_before():
    item = {"requestId": "r", "customerType": "private"}
    old = {"version": 1, "lines": [{"name": "A", "unitPrice": 100, "quantity": 1}], "validUntil": "2026-10-10",
           "totals": {"subtotal": 100, "discount": 0, "deliveryFee": 0, "total": 100, "vat": 11}}
    document = c.offer_document(item, old, {}, {}, {})
    assert "cleaningFee" not in document and "equipmentReturn" not in document
    assert "priceView" not in document and "signOrder" not in document and "cleaningTrays" not in document
    # the stored document of an old version hashes exactly as it was signed
    stored = {"type": "catering-offer", "requestId": "r", "version": 1,
              "seller": {"name": None, "orgNumber": None, "location": None},
              "customer": {"type": "private", "name": None, "companyName": None, "orgNumber": None, "email": None},
              "delivery": {"date": None, "time": None, "fulfilment": None, "address": None},
              "lines": [{"name": "A", "unitPrice": 100, "quantity": 1}],
              "totals": {"subtotal": 100, "discount": 0, "deliveryFee": 0, "total": 100, "vat": 11},
              "currency": "sek", "validUntil": "2026-10-10", "paymentTermsDays": 0, "terms": "", "message": ""}
    assert c.document_hash(document) == c.document_hash(stored)


# --- how the guest paid ---------------------------------------------------------------------------

def test_private_guest_paying_with_swish_is_shown_to_both_sides(env):
    rid, token = signed(env)
    guest(env, "POST", "/checkout", rid, token)
    env.stripe.details = {"type": "swish"}
    session = {"id": "cs_cat_1", "payment_status": "paid", "payment_intent": "pi_cat",
               "metadata": {"locationId": LOC_A, "requestId": rid}}
    assert body_of(webhook(env, "checkout.session.completed", session))["result"] == "confirmed"
    assert c.load(LOC_A, rid)["paidWith"] == {"method": "swish"}
    assert body_of(guest(env, "GET", "", rid, token))["paidWith"] == {"method": "swish"}
    assert body_of(staff(env, "GET", "", request_id=rid))["paidWith"] == {"method": "swish"}


def test_company_invoice_offers_card_only_and_a_card_payment_is_named(env):
    rid, _token = signed(env, **COMPANY)
    item = c.load(LOC_A, rid)
    env.m["lifecycle"].handler({"Records": [stream_record(item, old={**item, "status": "offer_sent"})]},
                               SimpleNamespace(invoked_function_arn="arn:fn"))
    invoice = next(x for x in env.stripe.calls if x["path"] == "/v1/invoices")
    assert invoice["params"]["payment_settings"] == {"payment_method_types": ["card"]}
    env.stripe.details = {"type": "card", "card": {"brand": "visa", "last4": "4242", "wallet": {"type": "google_pay"}}}
    paid = {"id": "in_1", "status": "paid", "payment_intent": "pi_inv",
            "metadata": {"locationId": LOC_A, "requestId": rid}}
    assert body_of(webhook(env, "invoice.paid", paid))["result"] == "paid"
    assert c.load(LOC_A, rid)["paidWith"] == {"method": "google_pay", "brand": "visa", "last4": "4242"}


def test_bankgiro_payment_names_no_stripe_method(env):
    rid, _token = signed(env, **COMPANY)
    item = c.load(LOC_A, rid)
    env.m["lifecycle"].handler({"Records": [stream_record(item, old={**item, "status": "offer_sent"})]},
                               SimpleNamespace(invoked_function_arn="arn:fn"))
    paid = {"id": "in_1", "status": "paid", "paid_out_of_band": True,
            "metadata": {"locationId": LOC_A, "requestId": rid}}
    assert body_of(webhook(env, "invoice.paid", paid))["result"] == "paid"
    assert "paidWith" not in c.load(LOC_A, rid)


def test_failed_refund_is_listed_once_on_the_request(env):
    rid, token = signed(env)
    guest(env, "POST", "/checkout", rid, token)
    env.stripe.details = {"type": "swish"}
    webhook(env, "checkout.session.completed", {"id": "cs_cat_1", "payment_status": "paid", "payment_intent": "pi_cat",
                                                "metadata": {"locationId": LOC_A, "requestId": rid}})
    refund = {"id": "re_7", "amount": 50000, "payment_intent": "pi_cat", "status": "failed",
              "failure_reason": "declined", "metadata": {"locationId": LOC_A, "requestId": rid}}
    assert body_of(webhook(env, "refund.failed", refund))["result"] == "refund_failed"
    assert body_of(webhook(env, "refund.failed", refund))["result"] == "already_recorded"
    item = c.load(LOC_A, rid)
    assert [(e["refundId"], e["amount"], e["method"]) for e in item["refundFailed"]] == [("re_7", 50000, "swish")]
    assert body_of(staff(env, "GET", "", request_id=rid))["refundFailed"][0]["amount"] == 50000
    env.stripe.intent_metadata = {"locationId": LOC_A, "requestId": rid}
    dashboard = dict(refund, id="re_8", metadata={})
    assert body_of(webhook(env, "refund.failed", dashboard))["result"] == "refund_failed"
    assert len(c.load(LOC_A, rid)["refundFailed"]) == 2


def test_a_failed_late_payment_refund_finds_its_request_through_the_payment(env):
    rid, token = signed(env)
    guest(env, "POST", "/checkout", rid, token)
    env.stripe.details = {"type": "swish"}
    webhook(env, "checkout.session.completed", {"id": "cs_cat_1", "payment_status": "paid", "payment_intent": "pi_cat",
                                                "metadata": {"locationId": LOC_A, "requestId": rid}})
    env.stripe.intent_metadata = {"locationId": LOC_A, "requestId": rid}
    old_style = {"id": "re_9", "amount": 1000, "payment_intent": "pi_cat", "status": "failed",
                 "metadata": {"requestId": rid}}  # a refund from before refunds carried locationId
    assert body_of(webhook(env, "refund.failed", old_style))["result"] == "refund_failed"


def test_catering_refunds_carry_the_location():
    from shared import catering_stripe as cs_mod
    seen = []
    import shared.stripe_client as sc
    original = sc.request
    sc.request = lambda method, path, params=None, **kw: seen.append(params) or {"id": "re_1"}
    try:
        cs_mod.refund_late_payment("acct_x", "pi_1", "req_1", "loc_1")
    finally:
        sc.request = original
    assert seen[0]["metadata"] == {"requestId": "req_1", "locationId": "loc_1"}


@pytest.mark.parametrize("embedded", [False, True])
def test_catering_checkout_offers_only_card_swish_and_klarna(env, embedded):
    """Owner 2026-11-24: Amazon Pay or anything else the account has on never shows."""
    env.monkeypatch.setenv("STRIPE_API_VERSION", "2026-07-29.dahlia")
    env.stripe.offers = ["card", "swish", "klarna"]
    rid, token = signed(env)
    body = body_of(guest(env, "POST", "/checkout", rid, token, {"embedded": True} if embedded else None))
    call = next(x for x in env.stripe.calls if x["path"] == "/v1/checkout/sessions")
    assert call["key"] == f"checkout-{rid}-1"
    assert "amazon_pay" in call["params"]["excluded_payment_method_types"]
    assert not {"card", "swish", "klarna"} & set(call["params"]["excluded_payment_method_types"])
    assert body["methods"] == ["card", "swish", "klarna"]


# --- the guest hears about the offer by e-mail AND SMS (the e-mail may land in spam) -----------------

def test_catering_request_accepts_landline_and_foreign_numbers(env):
    landline = create(env, phone="08-123 45 67", email="line@example.se")  # e-mail only later, never a lost lead
    assert landline["statusCode"] in (200, 201)
    assert create(env, phone="", email="none@example.se")["statusCode"] == 400  # required
    foreign = create(env, phone="+44 7700 900123", email="uk@example.se")  # e-mail only later, not refused
    assert foreign["statusCode"] in (200, 201)


def test_offer_to_a_landline_or_foreign_number_is_email_only(env, notify):
    module, ses, sns = notify
    rid, _ = sent_offer(env)
    item = c.load(LOC_A, rid)
    for phone in ("+4681234567", "+442071234567"):  # a Swedish landline (old request) and a UK number
        ses.calls.clear()
        sns.calls.clear()
        other = {**item, "customerPhone": phone, "notice": {**item["notice"], "id": f"n{phone}"}}
        module.handler({"Records": [stream_record(other, old={**item, "notice": {"id": "old"}})]}, None)
        assert len(ses.calls) == 1 and sns.calls == []


def test_a_second_version_notifies_again_by_email_and_sms(env, notify):
    module, ses, sns = notify
    rid, _ = sent_offer(env)
    item = c.load(LOC_A, rid)
    module.handler({"Records": [stream_record(item, old={**item, "notice": {"id": "old"}})]}, None)
    second = {**item, "notice": {**item["notice"], "id": "second", "version": 2, "revised": True}}
    module.handler({"Records": [stream_record(second, old=item)]}, None)
    assert len(ses.calls) == 2 and len(sns.calls) == 2
    assert "uppdaterad" in sns.calls[1]["Message"]


def test_staff_sees_which_channels_the_offer_went_out_on(env):
    rid, _ = sent_offer(env)
    view = body_of(staff(env, "GET", request_id=rid))
    assert view["guestChannels"] == ["email", "sms"]
    sent = next(h for h in view["history"] if h["action"] == "offer_sent_to_customer")
    assert sent["channels"] == ["email", "sms"]
    item = c.load(LOC_A, rid)
    assert c.guest_channels({**item, "customerPhone": "+4681234567"}) == ["email"]
    assert c.guest_channels({**item, "customerPhone": None}) == ["email"]


# --- review follow-ups: retries, 400 bodies, 405 and 503 ---------------------------------------

def _lost_races(env):
    """Every conditional write of the webhook loses its race."""
    def lose(*args, **kwargs):
        raise c.InvalidState("changed")
    env.monkeypatch.setattr(c, "transact", lose)


def _assert_retry(response):
    assert response["statusCode"] == 500 and json.loads(response["body"]) == {"error": "retry"}


def test_a_payment_that_keeps_losing_the_race_is_redelivered(env, caplog):
    rid, token = signed(env)
    guest(env, "POST", "/checkout", rid, token)
    _lost_races(env)
    with caplog.at_level("ERROR"):
        response = webhook(env, "checkout.session.completed", {
            "id": "cs_cat_1", "payment_status": "paid", "payment_intent": "pi_cat",
            "metadata": {"locationId": LOC_A, "requestId": rid}})
    _assert_retry(response)
    assert "failed transiently" in caplog.text
    assert c.load(LOC_A, rid)["status"] == "signed"


def test_an_invoice_that_keeps_losing_the_race_is_redelivered(env):
    rid, _ = signed(env, **COMPANY)
    item = c.load(LOC_A, rid)
    env.m["lifecycle"].handler({"Records": [stream_record(item, old={**item, "status": "offer_sent"})]},
                               SimpleNamespace(invoked_function_arn="arn:fn"))
    _lost_races(env)
    paid = {"id": "in_1", "status": "open", "metadata": {"locationId": LOC_A, "requestId": rid}}
    _assert_retry(webhook(env, "invoice.finalized", paid))


def test_a_failed_refund_that_keeps_losing_the_race_is_redelivered(env):
    rid, token = signed(env)
    guest(env, "POST", "/checkout", rid, token)
    webhook(env, "checkout.session.completed", {"id": "cs_cat_1", "payment_status": "paid", "payment_intent": "pi_cat",
                                                "metadata": {"locationId": LOC_A, "requestId": rid}})
    _lost_races(env)
    refund = {"id": "re_race", "amount": 50000, "payment_intent": "pi_cat", "status": "failed",
              "metadata": {"locationId": LOC_A, "requestId": rid}}
    _assert_retry(webhook(env, "refund.failed", refund))


def _settings_put(env, body):
    put = {"routeKey": "PUT /locations/{locationId}/catering/settings", "pathParameters": {"locationId": LOC_A},
           "body": json.dumps(body)}
    return env.m["settings"].handler(with_tenant_claims(put), None)


def test_settings_400_names_the_error_and_a_code(env):
    response = _settings_put(env, {"minPortions": 500, "maxPortions": 100})
    body = body_of(response)
    assert response["statusCode"] == 400
    assert set(body) <= {"error", "code", "field"} and body["error"] and body["code"]


def test_a_python_error_text_never_reaches_the_settings_400(env):
    def boom(*args, **kwargs):
        raise ValueError("invalid literal for int() with base 10: 'x'")
    env.monkeypatch.setattr(c, "validate_settings", boom)
    response = _settings_put(env, {"minPortions": 5})
    assert response["statusCode"] == 400
    assert body_of(response)["error"] == "invalid value"
    assert "literal" not in response["body"]


def test_a_field_error_names_its_field_in_the_400(env):
    def bad(*args, **kwargs):
        raise c.FieldError("minPortions must be at least 1", "minPortions")
    env.monkeypatch.setattr(c, "validate_settings", bad)
    assert body_of(_settings_put(env, {"minPortions": 0}))["field"] == "minPortions"


def test_tiers_400_is_sanitised_too(env):
    ev = {"routeKey": "POST /locations/{locationId}/catering/discount-tiers", "pathParameters": {"locationId": LOC_A},
          "body": json.dumps({"name": "x", "fromPortions": 10, "toPortions": 5})}
    response = env.m["discount-tiers"].handler(with_tenant_claims(ev), None)
    body = body_of(response)
    assert response["statusCode"] == 400 and set(body) <= {"error", "code", "field"} and body["code"]
    env.monkeypatch.setattr(c, "validate_tier", lambda data: (_ for _ in ()).throw(ValueError("NoneType has no x")))
    assert body_of(env.m["discount-tiers"].handler(with_tenant_claims(ev), None))["error"] == "invalid value"


@pytest.mark.parametrize("method, suffix, allow", [
    ("PUT", "", "GET, POST"), ("DELETE", "", "GET, POST"),
    ("POST", "/{tierId}", "PUT, DELETE"), ("GET", "/{tierId}", "PUT, DELETE"),
])
def test_tiers_405_says_which_methods_work(env, method, suffix, allow):
    path = "/locations/{locationId}/catering/discount-tiers" + suffix
    ev = {"routeKey": f"{method} {path}", "pathParameters": {"locationId": LOC_A, "tierId": "1" * 32}}
    response = env.m["discount-tiers"].handler(with_tenant_claims(ev), None)
    assert response["statusCode"] == 405 and response["headers"]["Allow"] == allow


def test_an_aws_failure_is_logged_before_the_503(env, caplog):
    def down(*args, **kwargs):
        raise ClientError({"Error": {"Code": "InternalServerError", "Message": "x"}}, "PutItem")
    env.monkeypatch.setattr(c, "validate_settings", down)
    with caplog.at_level("ERROR"):
        response = _settings_put(env, {"minPortions": 5})
    assert response["statusCode"] == 503 and "catering service unavailable" in caplog.text
    ev = {"routeKey": "POST /locations/{locationId}/catering/discount-tiers", "pathParameters": {"locationId": LOC_A},
          "body": "{}"}
    env.monkeypatch.setattr(c, "validate_tier", down)
    caplog.clear()
    with caplog.at_level("ERROR"):
        assert env.m["discount-tiers"].handler(with_tenant_claims(ev), None)["statusCode"] == 503
    assert "catering service unavailable" in caplog.text



def test_a_catering_notice_of_an_inactive_tenant_is_skipped_and_says_why(env, notify, caplog):
    module, ses, sns = notify
    rid = body_of(create(env))["requestId"]
    item = c.load(LOC_A, rid)
    env.res.Table(TENANT_TABLE).update_item(
        Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"}, UpdateExpression="SET #s = :s",
        ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":s": "suspended"})
    shared_tenant.reset_caches()
    with caplog.at_level("WARNING"):
        assert module.handler({"Records": [stream_record(item, old={})]}, None) == {"batchItemFailures": []}
    assert ses.calls == [] and sns.calls == []
    assert '"reason": "inactive"' in caplog.text and '"kind": "' in caplog.text


def test_a_stale_catering_notice_logs_the_same_keys_as_the_other_paths(env, notify, caplog):
    module, ses, _ = notify
    rid = body_of(create(env))["requestId"]
    item = c.load(LOC_A, rid)
    item["notice"] = {**item["notice"], "at": "2026-09-01T00:00:00Z"}
    with caplog.at_level("WARNING"):
        module.handler({"Records": [stream_record(item, old={})]}, None)
    assert ses.calls == []
    assert '"skip": "stale_notice"' in caplog.text and '"id": "' in caplog.text and '"tenantId"' in caplog.text


# --- the same request sent again (requestId) ---------------------------------------------------

def _all_requests():
    return c.list_requests(LOC_A)


def test_repeated_request_returns_the_first_answer(env):
    first = create(env, requestId="a1" * 16)
    assert first["statusCode"] == 201
    env.monkeypatch.setattr(c, "now_utc", lambda: NOW + timedelta(days=60))  # past the lead time by now
    again = create(env, requestId="a1" * 16)
    assert again["statusCode"] == 201 and body_of(again) == body_of(first) and len(_all_requests()) == 1
    assert "requestHash" not in c.staff_view(_all_requests()[0])


@pytest.mark.parametrize("change", [{"guests": 36}, {"notes": "Nötallergi"}, {"email": "ny@example.se"}])
def test_other_content_under_the_same_request_id_is_changed_retry(env, change):
    create(env, requestId="a1" * 16)
    response = create(env, requestId="a1" * 16, **change)
    assert response["statusCode"] == 409 and body_of(response) == {"error": "changed_retry"}
    assert create(env, requestId="b2" * 16, **change)["statusCode"] == 201 and len(_all_requests()) == 2


def test_two_posts_at_once_make_one_request(env):
    real, inner = c.transact, []

    def racing(items):
        if not inner:
            inner.append(None)
            inner[0] = create(env, requestId="a1" * 16)
        return real(items)
    env.monkeypatch.setattr(c, "transact", racing)
    outer = create(env, requestId="a1" * 16)
    assert outer["statusCode"] == inner[0]["statusCode"] == 201 and body_of(outer) == body_of(inner[0])
    assert len(_all_requests()) == 1


@pytest.mark.parametrize("bad", ["", "A1" * 16, "a1", 7])
def test_request_id_must_be_32_hex(env, bad):
    assert create(env, requestId=bad)["statusCode"] == 400


# --- the alert poll reads at half the price ----------------------------------------------------------

@pytest.mark.parametrize("query, consistent", [({"status": "requested,change_requested"}, False), ({}, True)])
def test_only_the_filtered_poll_may_read_a_moment_old(env, query, consistent):
    rid = body_of(create(env))["requestId"]
    table, reads = c.dynamo.table(c.requests_table()), []

    class Recording:
        def query(self, **kwargs):
            reads.append(kwargs["ConsistentRead"])
            return table.query(**kwargs)
    env.monkeypatch.setattr(c.dynamo, "table", lambda name: Recording() if name == c.requests_table() else None)
    env.monkeypatch.setattr(env.m["requests"].tenant, "for_jwt", lambda *a, **k: None)
    event = {"routeKey": "GET /locations/{locationId}/catering/requests", "pathParameters": {"locationId": LOC_A},
             "queryStringParameters": query}
    response = env.m["requests"].handler(with_tenant_claims(event, TENANT_A, "owner_user"), None)
    assert [x["requestId"] for x in body_of(response)["requests"]] == [rid]
    assert reads == [consistent]
