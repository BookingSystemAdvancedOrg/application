"""Catering v2 (D1 to D6): the percent split, Leverans (date and time) and
the three dates, the tray cleaning fee on the offer, no per-dish prices for
the guest anywhere, and the customer-first signing order next to the legacy
restaurant-first one (offers in flight finish in their own order)."""

import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import boto3
import pytest

from error_body import err
from shared import catering as c
from shared import catering_signing as sign
from shared import signing
from test_catering import (BUCKET, COMPANY, DAY, LOC_A, LOCATION_TABLE, NOW, OFFER, REGION, SETTINGS, TENANT_A,
                           body_of, create, env, guest, location_item, restaurant_signs, sent_offer, staff,
                           stream_record)  # noqa: F401 - env fixture


@pytest.fixture
def cf(env, monkeypatch):  # noqa: F811
    """New versions are locked customer first (phase D, pinned here so the
    tests do not depend on the shipped constant)."""
    monkeypatch.setattr(sign, "NEW_SIGN_ORDER", c.CUSTOMER_FIRST)
    return env


def set_settings(env, **changes):  # noqa: F811
    env.res.Table(LOCATION_TABLE).put_item(Item=location_item(TENANT_A, LOC_A, cateringSettings={**SETTINGS, **changes}))
    from shared import tenant
    tenant.reset_caches()


def locked(env, **extra):  # noqa: F811
    created = body_of(create(env, **extra))
    rid = created["requestId"]
    response = staff(env, "POST", "/offer/version", body=OFFER, request_id=rid)
    assert response["statusCode"] == 200, response["body"]
    return rid, created["token"]


def customer_signs(env, rid, token):  # noqa: F811
    assert guest(env, "POST", "/sign", rid, token)["statusCode"] == 200
    assert body_of(guest(env, "POST", "/sign/status", rid, token))["status"] == "pending"
    assert body_of(guest(env, "POST", "/sign/status", rid, token))["status"] == "complete"


def restaurant_countersigns(env, rid):  # noqa: F811
    assert staff(env, "POST", "/restaurant-sign", request_id=rid)["statusCode"] == 200
    assert body_of(staff(env, "POST", "/restaurant-sign/status", request_id=rid))["state"] == "pending"
    done = body_of(staff(env, "POST", "/restaurant-sign/status", request_id=rid))
    assert done["state"] == "signed", done
    return done["request"]


def _s3():
    return boto3.client("s3", region_name=REGION)


# --- D5: the percent split ------------------------------------------------------------------------

def test_split_portions_by_largest_remainder():
    assert c.split_portions(50, [40, 20, 40]) == [20, 10, 20]
    assert sum(c.split_portions(7, [33, 33, 34])) == 7 and c.split_portions(7, [33, 33, 34]) == [2, 2, 3]
    assert c.split_portions(15, [98, 1, 1]) == [13, 1, 1]  # each line at least one portion
    assert c.split_portions(2, [50, 25, 25]) == [1, 1, 1]  # more lines than guests: one each
    assert sum(c.split_portions(33, [10, 20, 30, 40])) == 33


@pytest.mark.parametrize("entries, split, error", [
    ([{"dishId": "a", "percent": 40}, {"dishId": "b", "percent": 59}], True, "percents must add up to 100"),
    ([{"dishId": "a", "percent": 40}, {"dishId": "b", "percent": 61}], True, "percents must add up to 100"),
    ([{"dishId": "a", "percent": 50.5}, {"dishId": "b", "percent": 49.5}], True,
     "percent must be a whole number between 1 and 100"),
    ([{"dishId": "a", "percent": 0}, {"dishId": "b", "percent": 100}], True,
     "percent must be a whole number between 1 and 100"),
    ([{"dishId": "a", "percent": 100, "quantity": 10}], True, "quantity is set from percent when split is on"),
    ([{"dishId": "a", "percent": 100}], False, "percent needs split"),
])
def test_split_validation(entries, split, error):
    with pytest.raises(ValueError, match=error) as caught:
        c.validate_selection({"dishes": entries}, 50, split)
    if "percent" in error and "whole" not in error or "quantity" in error:
        assert caught.value.field == "split"


def test_split_leaves_packages_alone():
    out = c.validate_selection({"packages": [{"packageId": "p"}], "dishes": [{"dishId": "a", "percent": 60},
                                                                           {"dishId": "b", "percent": 40}]}, 50, True)
    assert out["packages"] == [("p", 50, None)] and out["dishes"] == [("a", 30, 60), ("b", 20, 40)]
    with pytest.raises(ValueError, match="percent is only for dishes"):
        c.validate_selection({"packages": [{"packageId": "p", "percent": 100}]}, 50, True)
    with pytest.raises(ValueError, match="split needs at least one dish"):
        c.validate_selection({"packages": [{"packageId": "p"}]}, 50, True)
    with pytest.raises(ValueError, match="split must be true or false"):
        c.validate_selection({"packages": [{"packageId": "p"}]}, 50, "yes")


def test_request_with_a_split_stores_percent_and_portions(env):  # noqa: F811
    body = {"split": True, "items": [{"menuItemId": "lax", "percent": 40}, {"menuItemId": "veg", "percent": 60}],
            "guests": 50}
    created = body_of(create(env, **body))
    assert [(l["menuItemId"], l["quantity"], l["percent"]) for l in created["request"]["lines"]] == \
        [("lax", 20, 40), ("veg", 30, 60)]
    assert created["request"]["split"] is True and created["request"]["portions"] == 50
    item = c.load(LOC_A, created["requestId"])
    assert item["split"] is True and item["request"]["lines"][0]["unitPrice"] == 14500  # staff keeps prices
    view = body_of(staff(env, "GET", request_id=created["requestId"]))
    assert view["split"] is True and view["request"]["lines"][1]["percent"] == 60
    bad = create(env, split=True, items=[{"menuItemId": "lax", "percent": 40}], phone="0701234568",
                 email="b@example.se")
    assert bad["statusCode"] == 400 and body_of(bad) == err("percents must add up to 100")
    assert body_of(bad)["field"] == "split"
    plain = body_of(create(env, phone="0701234569", email="c@example.se"))
    assert plain["request"]["split"] is False and "split" not in c.load(LOC_A, plain["requestId"])


# --- D2: Leverans and the three dates -------------------------------------------------------------

def test_leverans_needs_a_date_and_a_time(env):  # noqa: F811
    assert body_of(create(env, deliveryDate=None)) == err("deliveryDate is required")
    assert body_of(create(env, deliveryTime=None)) == err("deliveryTime must be HH:MM")
    too_soon = create(env, deliveryDate="2026-10-03")
    assert too_soon["statusCode"] == 409 and body_of(too_soon) == {"error": "catering_too_soon",
                                                                   "field": "deliveryDate"}


def test_check_time_needs_an_hour_on_the_same_day():
    location = {"timezone": "Europe/Stockholm"}
    now = datetime(2026, 10, 1, 10, 0, tzinfo=timezone.utc)  # 12:00 in Stockholm
    c.check_time(location, date(2026, 10, 1), "13:00", now)
    with pytest.raises(c.Unavailable) as caught:
        c.check_time(location, date(2026, 10, 1), "12:59", now)
    assert caught.value.code == "catering_too_soon" and caught.value.field == "deliveryTime"
    c.check_time(location, date(2026, 10, 2), "06:00", now)


def test_a_delivery_today_with_no_lead_time(env):  # noqa: F811
    set_settings(env, advanceDays=0)
    late = create(env, deliveryDate="2026-10-01", deliveryTime="12:30")  # NOW is 12:00 local
    assert body_of(late) == {"error": "catering_too_soon", "field": "deliveryTime"}
    assert create(env, deliveryDate="2026-10-01", deliveryTime="13:30", phone="0701234568",
                  email="b@example.se")["statusCode"] == 201


def test_invoice_due_date_default_range_and_private(env):  # noqa: F811
    rid = body_of(create(env, **COMPANY))["requestId"]
    draft = body_of(staff(env, "PUT", "/offer", body=OFFER, request_id=rid))["draft"]
    assert draft["invoiceDueDate"] == "2026-11-19" and draft["validUntil"] == "2026-10-08"
    for value, error in (("2026-09-30", "invoiceDueDate must not be before today"),
                         ("2027-02-18", "invoiceDueDate must be at most 120 days after the delivery date"),
                         ("snart", "invoiceDueDate must be YYYY-MM-DD"),
                         # legacy: the customer's signature binds it, so after validUntil 2026-10-08
                         ("2026-10-01", "invoiceDueDate must be after 2026-10-08, the last day to sign"),
                         ("2026-10-08", "invoiceDueDate must be after 2026-10-08, the last day to sign")):
        response = staff(env, "PUT", "/offer", body={**OFFER, "invoiceDueDate": value}, request_id=rid)
        assert body_of(response) == err(error) and body_of(response)["field"] == "invoiceDueDate"
    ok = body_of(staff(env, "PUT", "/offer", body={**OFFER, "invoiceDueDate": "2026-10-09"}, request_id=rid))
    assert ok["draft"]["invoiceDueDate"] == "2026-10-09"
    private = body_of(create(env, phone="0701234568", email="b@example.se"))["requestId"]
    refused = staff(env, "PUT", "/offer", body={**OFFER, "invoiceDueDate": "2026-11-19"}, request_id=private)
    assert body_of(refused) == err("invoiceDueDate is only for company customers")
    assert "invoiceDueDate" not in body_of(staff(env, "PUT", "/offer", body=OFFER, request_id=private))["draft"]


def test_the_owner_moves_leverans_and_capacity_moves_with_it(env):  # noqa: F811
    rid, _ = locked(env)
    table = env.res.Table("test-catering-requests")
    held = lambda day: int((table.get_item(Key=c.capacity_key(LOC_A, day)).get("Item") or {}).get(  # noqa: E731
        "heldPortions") or 0)
    assert held(DAY) == 35
    moved = staff(env, "POST", "/offer/version", body={**OFFER, "deliveryDate": "2026-10-22", "deliveryTime": "17:30"},
                  request_id=rid)
    assert moved["statusCode"] == 200, moved["body"]
    assert held(DAY) == 0 and held("2026-10-22") == 35
    item = c.load(LOC_A, rid)
    assert (item["deliveryDate"], item["deliveryTime"]) == ("2026-10-22", "17:30")
    offer = c.load_offer(rid, 2)
    assert offer["document"]["delivery"]["date"] == "2026-10-22" and offer["deliveryTime"] == "17:30"
    changed = [h for h in c.history(rid) if h["action"] == "delivery_changed"]
    assert changed and changed[0]["from"] == f"{DAY} 12:00" and changed[0]["to"] == "2026-10-22 17:30"
    # the owner is not bound by the lead time, but by the past, a year and closed days
    assert body_of(staff(env, "PUT", "/offer", body={**OFFER, "deliveryDate": "2026-09-30"}, request_id=rid)) == \
        err("deliveryDate must not be in the past")
    early = body_of(staff(env, "PUT", "/offer", body={**OFFER, "deliveryDate": "2026-10-02"}, request_id=rid))
    assert early["draft"]["deliveryDate"] == "2026-10-02" and early["draft"]["validUntil"] == "2026-10-01"
    env.res.Table(LOCATION_TABLE).put_item(Item=location_item(TENANT_A, LOC_A, specialDays=[
        {"date": "2026-10-23", "kind": "closed"}]))
    from shared import tenant
    tenant.reset_caches()
    closed = staff(env, "PUT", "/offer", body={**OFFER, "deliveryDate": "2026-10-23"}, request_id=rid)
    assert closed["statusCode"] == 409 and body_of(closed) == {"error": "catering_closed_day", "field": "deliveryDate"}
    soon = staff(env, "PUT", "/offer", body={**OFFER, "deliveryDate": "2026-10-01", "deliveryTime": "12:30"},
                 request_id=rid)
    assert body_of(soon) == err("deliveryTime must be at least an hour from now")


def test_customer_first_sign_by_must_be_before_leverans(cf):
    rid = body_of(create(cf))["requestId"]
    for value in (DAY, "2026-10-25"):
        refused = body_of(staff(cf, "PUT", "/offer", body={**OFFER, "validUntil": value}, request_id=rid))
        assert refused == err("validUntil must be before the delivery date") and refused["field"] == "validUntil"
    assert body_of(staff(cf, "PUT", "/offer", body={**OFFER, "validUntil": "2026-09-30"}, request_id=rid)) == \
        err("validUntil must not be in the past")
    assert staff(cf, "PUT", "/offer", body={**OFFER, "validUntil": "2026-10-19"}, request_id=rid)["statusCode"] == 200


def test_countersign_and_pay_by_dates():
    lock = date(2026, 10, 1)
    assert c.countersign_by("2026-10-08", "2026-10-20", lock) == "2026-10-19"
    assert c.countersign_by("2026-10-08", "2027-06-01", lock) == "2026-12-30"  # lock + 90
    assert c.countersign_by("2026-10-01", "2026-10-02", lock) == "2026-10-01"
    assert c.countersign_by("2026-10-01", "2026-10-01", lock) == "2026-10-01"  # Leverans on the lock day
    assert c.pay_by(date(2026, 10, 10), "2026-10-20") == "2026-10-19"
    assert c.pay_by(date(2026, 10, 20), "2026-10-20") == "2026-10-20"
    assert c.default_invoice_due("2026-10-20", 30, date(2026, 10, 1)) == "2026-11-19"


# --- D4: the guest never sees a per-dish price ----------------------------------------------------

def _price_keys(value, path="$"):
    found = []
    if isinstance(value, dict):
        for key, inner in value.items():
            if key in c.PRICE_FIELDS:
                found.append(f"{path}.{key}")
            found += _price_keys(inner, f"{path}.{key}")
    elif isinstance(value, list):
        for n, inner in enumerate(value):
            found += _price_keys(inner, f"{path}[{n}]")
    return found


def quote(env, **body):  # noqa: F811
    data = {"guests": 35, "items": [{"menuItemId": "lax", "quantity": 20}], "fulfilment": "pickup", **body}
    event = {"routeKey": "POST /locations/{locationId}/catering/quote", "pathParameters": {"locationId": LOC_A},
             "body": json.dumps(data), "requestContext": {"http": {"sourceIp": "203.0.113.9"}}}
    return env.m["requests"].handler(event, None)


@pytest.fixture
def totals_only(monkeypatch):
    """Guests read totals only (shared/catering.py GUEST_TOTALS_ONLY, on since phase D)."""
    monkeypatch.setattr(c, "GUEST_TOTALS_ONLY", True)


def test_guest_responses_have_no_unit_prices(cf, totals_only):
    responses = [quote(cf), quote(cf, split=True, items=[{"menuItemId": "lax", "percent": 100}])]
    created = create(cf, equipmentReturn="not_cleaned")
    responses.append(created)
    rid, token = body_of(created)["requestId"], body_of(created)["token"]
    responses.append(guest(cf, "GET", "", rid, token))  # requested
    staff(cf, "POST", "/offer/version", body=OFFER, request_id=rid)
    responses.append(guest(cf, "GET", "", rid, token))  # offer_sent
    responses += [guest(cf, "POST", "/sign", rid, token), guest(cf, "POST", "/sign/status", rid, token),
                  guest(cf, "POST", "/sign/status", rid, token)]
    responses.append(guest(cf, "GET", "", rid, token))  # customer_signed
    restaurant_countersigns(cf, rid)
    responses.append(guest(cf, "GET", "", rid, token))  # signed
    responses.append(guest(cf, "POST", "/sign/status", rid, token))
    menu = cf.m["settings"].handler({"routeKey": "GET /locations/{locationId}/catering/menu",
                                     "pathParameters": {"locationId": LOC_A}}, None)
    responses.append(menu)
    from test_catering_signing import allow_acceptance
    allow_acceptance(cf)
    other, other_token = locked(cf, phone="0701234568", email="b@example.se")
    responses.append(guest(cf, "POST", "/accept", other, other_token, {"name": "Bo", "acceptTerms": True}))
    for response in responses:
        assert response["statusCode"] in (200, 201), response["body"]
        assert _price_keys(body_of(response)) == [], response["body"]
    view = body_of(guest(cf, "GET", "", rid, token))
    assert set(view["offer"]) >= {"totalExVat", "vat", "total", "lines", "cleaningTrays", "cleaningFeePerTray",
                                  "validUntil", "deliveryDate", "deliveryTime"}
    assert view["offer"]["lines"][0] == {"name": "Laxtallrik", "quantity": 20, "kind": "menu"}
    assert view["offer"]["lines"][2] == {"name": "Serveringspersonal", "quantity": 2, "kind": "custom"}
    # staff still sees and edits per-row prices
    staff_view = body_of(staff(cf, "GET", request_id=rid))
    assert staff_view["offers"][0]["lines"][0]["unitPrice"] == 14000 and staff_view["request"]["subtotal"]


def test_customer_first_and_totals_only_are_on():
    """Since 2026-11-30 (every live site on site-kit 0.8.2): new versions are
    locked customer first and guests read totals only, flipped together."""
    assert sign.NEW_SIGN_ORDER == c.CUSTOMER_FIRST and sign.new_versions_customer_first()
    assert c.GUEST_TOTALS_ONLY is True


def test_rollback_switch_gives_back_what_the_old_site_kit_reads(env, monkeypatch):  # noqa: F811
    """The phase A values (GUEST_TOTALS_ONLY False, restaurant first) are the
    rollback switch: site-kit 0.7.x reads the menu prices, line unitPrice,
    subtotal, discount and offer.totals; they come back, with dev's values,
    next to the new fields."""
    monkeypatch.setattr(c, "GUEST_TOTALS_ONLY", False)
    monkeypatch.setattr(sign, "NEW_SIGN_ORDER", c.RESTAURANT_FIRST)
    q = body_of(quote(env, equipmentReturn="not_cleaned"))
    assert q["lines"] == [{"kind": "menu", "menuItemId": "lax", "name": "Laxtallrik", "quantity": 20,
                           "unitPrice": 14500}]
    assert q["subtotal"] == 290000 and q["discount"] == 0 and q["discountPercent"] == 0
    assert {"split", "totalExVat", "cleaningTrays", "cleaningFeePerTray", "cleaningFee", "vat", "total"} <= set(q)
    split = body_of(quote(env, split=True, items=[{"menuItemId": "lax", "percent": 100}]))
    assert split["lines"][0]["percent"] == 100 and split["lines"][0]["unitPrice"] == 14500
    created = body_of(create(env, equipmentReturn="not_cleaned"))
    assert created["request"]["subtotal"] == 470000 and created["request"]["discount"] == 23500
    assert all(line["unitPrice"] > 0 for line in created["request"]["lines"])
    rid, token = created["requestId"], created["token"]
    view = body_of(guest(env, "GET", "", rid, token))
    assert view["request"]["subtotal"] == 470000 and "offer" not in view
    staff(env, "POST", "/offer/version", body=OFFER, request_id=rid)
    restaurant_signs(env, rid)
    stored = c.load_offer(rid, 1)
    for response in (guest(env, "GET", "", rid, token), guest(env, "POST", "/sign", rid, token)):
        assert response["statusCode"] == 200, response["body"]
    guest(env, "POST", "/sign/status", rid, token)
    done = body_of(guest(env, "POST", "/sign/status", rid, token))
    assert done["status"] == "complete"
    for offer in (body_of(guest(env, "GET", "", rid, token))["offer"], done["request"]["offer"]):
        totals = offer["totals"]
        assert totals == json.loads(json.dumps(stored["totals"], default=int))
        assert {"subtotal", "discount", "discountPercent", "deliveryFee", "total", "vat", "vatRate"} <= set(totals)
        assert [(line["name"], line["unitPrice"], line["quantity"]) for line in offer["lines"]] == \
            [(line["name"], int(line["unitPrice"]), int(line["quantity"])) for line in stored["lines"]]
        assert offer["total"] == totals["total"] and offer["totalExVat"] == totals["total"] - totals["vat"]
    # the menu prices: tests/test_catering_menu.py test_public_menu_shows_only_what_a_guest_may_order


# --- D3: the customer signs first -----------------------------------------------------------------

def test_lock_sends_the_offer_and_the_customer_signs_first(cf):
    rid, token = locked(cf)
    item = c.load(LOC_A, rid)
    assert item["status"] == "offer_sent" and item["sentToCustomerAt"] and item["notice"]["type"] == "catering_offer_sent"
    assert item["signing"]["signOrder"] == "customer_first" and "sendRequired" not in item["signing"]
    assert item["countersignBy"] == "2026-10-19" and item["validUntil"] == "2026-10-08"
    assert [p["role"] for p in item["signing"]["order"]["parties"]] == ["customer", "restaurant"]
    assert c.load_offer(rid, 1)["document"]["signOrder"] == "customer_first"
    # the restaurant before the customer: refused
    early = staff(cf, "POST", "/restaurant-sign", request_id=rid)
    assert early["statusCode"] == 409 and body_of(early) == err("awaiting_customer")
    # /offer/send is idempotent for customer-first versions
    assert staff(cf, "POST", "/offer/send", body={"version": 1}, request_id=rid)["statusCode"] == 200
    view = body_of(guest(cf, "GET", "", rid, token))
    assert view["canSign"] is True and view["signOrder"] == "customer_first" and view["customerSigned"] is False
    assert view["documents"] == ["offer"]
    customer_signs(cf, rid, token)
    item = c.load(LOC_A, rid)
    assert item["status"] == "customer_signed" and item["customerSignedAt"]
    assert item["notice"]["type"] == "catering_customer_signed"
    key = item["signing"]["signatures"]["customer"]["evidenceKey"]
    assert key == f"{TENANT_A}/offers/{rid}/v0001-customer-bankid.json"
    assert "ObjectLockMode" not in _s3().head_object(Bucket=BUCKET, Key=key)
    assert any(h["action"] == "signed_customer_pending" for h in c.history(rid))
    view = body_of(guest(cf, "GET", "", rid, token))
    assert view["status"] == "customer_signed" and view["customerSigned"] is True and view["canSign"] is False
    assert view["canPay"] is False and "countersignBy" not in view and view["documents"] == ["offer"]
    assert body_of(guest(cf, "POST", "/sign", rid, token)) == err("already_signed")
    assert body_of(guest(cf, "POST", "/change", rid, token, {"message": "Mer lax"})) == err("already_signed")
    assert body_of(guest(cf, "POST", "/reject", rid, token, {})) == err("already_signed")
    listed = body_of(cf.m["requests"].handler(
        __import__("tenant_support").with_tenant_claims({"routeKey": "GET /locations/{locationId}/catering/requests",
                                                         "pathParameters": {"locationId": LOC_A},
                                                         "queryStringParameters": {"status": "customer_signed"}}),
        None))["requests"]
    assert [r["requestId"] for r in listed] == [rid] and listed[0]["signOrder"] == "customer_first"
    assert listed[0]["customerSignedAt"]
    # the restaurant signs: binding
    signed_view = restaurant_countersigns(cf, rid)
    assert signed_view["status"] == "signed" and signed_view["signOrder"] == "customer_first"
    item = c.load(LOC_A, rid)
    assert item["notice"]["type"] == "catering_signed" and item["restaurantSignedAt"] and item["signedAt"]
    assert item["signature"]["name"] == "Test Testsson" and item["payBy"] == "2026-10-19"
    prefix = f"{TENANT_A}/signed/{rid}/v0001/"
    sigs = item["signing"]["signatures"]
    assert sigs["customer"]["evidenceKey"] == prefix + "customer-bankid.json"
    assert sigs["restaurant"]["evidenceKey"] == prefix + "restaurant-bankid.json"
    for key in (prefix + "customer-bankid.json", prefix + "restaurant-bankid.json", prefix + "offer.pdf"):
        assert _s3().head_object(Bucket=BUCKET, Key=key)["ObjectLockMode"] == "GOVERNANCE"
    manifest = json.loads(_s3().get_object(Bucket=BUCKET, Key=prefix + "manifest.json")["Body"].read())
    assert {"offer.pdf", "customer-bankid.json", "restaurant-bankid.json"} <= set(manifest["files"])
    assert manifest["signOrder"] == "customer_first" and set(manifest["signatures"]) == {"customer", "restaurant"}
    view = body_of(guest(cf, "GET", "", rid, token))
    assert view["canPay"] is True and view["payBy"] == "2026-10-19" and view["documents"] == ["offer", "signed"]


def test_customer_first_checkout_follows_pay_by(cf):
    rid, token = locked(cf)
    customer_signs(cf, rid, token)
    restaurant_countersigns(cf, rid)
    # after the guest's own deadline the guest can still pay until payBy
    cf.monkeypatch.setattr(c, "now_utc", lambda: NOW + timedelta(days=10))
    assert guest(cf, "POST", "/checkout", rid, token)["statusCode"] == 200
    cf.monkeypatch.setattr(c, "now_utc", lambda: NOW + timedelta(days=19))
    assert body_of(guest(cf, "POST", "/checkout", rid, token)) == err("offer_expired")


def test_company_customer_first_and_the_invoice_date(cf):
    rid, token = locked(cf, **COMPANY)
    item = c.load(LOC_A, rid)
    assert item["invoiceDueDate"] == "2026-11-19" and item["offer"]["invoiceDueDate"] == "2026-11-19"
    view = body_of(guest(cf, "GET", "", rid, token))
    assert view["invoiceDueDate"] == "2026-11-19" and view["offer"]["invoiceDueDate"] == "2026-11-19"
    customer_signs(cf, rid, token)
    cf.res.Table("test-catering-requests").update_item(
        Key=c.request_key(LOC_A, rid), UpdateExpression="SET invoiceDueDate = :d",
        ExpressionAttributeValues={":d": "2026-10-01"})
    passed = staff(cf, "POST", "/restaurant-sign", request_id=rid)
    assert passed["statusCode"] == 409 and body_of(passed) == err("invoice_due_passed")
    assert c.load(LOC_A, rid)["status"] == "customer_signed"


def test_restaurant_cannot_countersign_after_countersign_by(cf):
    rid, token = locked(cf)
    customer_signs(cf, rid, token)
    cf.monkeypatch.setattr(c, "now_utc", lambda: NOW + timedelta(days=19))  # 2026-10-20
    response = staff(cf, "POST", "/restaurant-sign", request_id=rid)
    assert response["statusCode"] == 409 and body_of(response) == err("countersign_expired")


def test_a_new_version_voids_the_customer_signature(cf):
    cancelled = []
    real_cancel = signing.cancel
    cf.monkeypatch.setattr(signing, "cancel", lambda order: cancelled.append(order and order["ref"]) or
                           real_cancel(order))
    rid, token = locked(cf)
    customer_signs(cf, rid, token)
    first = c.load(LOC_A, rid)["signing"]["order"]["ref"]
    v2 = body_of(staff(cf, "POST", "/offer/version", body=OFFER, request_id=rid))
    assert v2["status"] == "offer_sent" and v2["currentOfferVersion"] == 2 and "customerSignedAt" not in v2
    assert "customer" not in v2["signing"] and cancelled[-1] == first
    item = c.load(LOC_A, rid)
    assert item["notice"]["type"] == "catering_offer_sent" and item["notice"]["version"] == 2
    assert any(h["action"] == "customer_signature_voided" for h in c.history(rid))
    assert body_of(guest(cf, "GET", "", rid, token))["canSign"] is True


def test_decline_from_customer_signed(cf):
    rid, token = locked(cf)
    customer_signs(cf, rid, token)
    declined = body_of(staff(cf, "POST", "/decline", body={"reason": "Fullt"}, request_id=rid))
    assert declined["status"] == "declined" and c.load(LOC_A, rid)["notice"]["type"] == "catering_declined"
    assert body_of(staff(cf, "POST", "/cancel", body={"reason": "x"}, request_id=rid)) == err("not_cancellable")


def test_simple_acceptance_customer_first(cf):
    from test_catering_signing import allow_acceptance
    allow_acceptance(cf)
    rid, token = locked(cf)
    view = body_of(guest(cf, "POST", "/accept", rid, token, {"name": "Anna Svensson", "acceptTerms": True}))
    assert view["status"] == "customer_signed" and view["customerSigned"] is True
    item = c.load(LOC_A, rid)
    assert item["signing"]["signatures"]["customer"]["method"] == "simple_acceptance"
    assert item["signing"]["signatures"]["customer"]["evidenceKey"].endswith("/v0001-customer-acceptance.json")
    assert body_of(guest(cf, "POST", "/accept", rid, token, {"name": "Anna", "acceptTerms": True})) == \
        err("already_signed")
    restaurant_countersigns(cf, rid)
    item = c.load(LOC_A, rid)
    assert item["status"] == "signed" and item["signature"]["method"] == "simple_acceptance"
    assert item["signature"]["evidenceKey"] == f"{TENANT_A}/signed/{rid}/v0001/customer-acceptance.json"


def test_webhook_records_the_customer_then_the_restaurant_from_one_callback(cf):
    from test_catering_signing import use_redirect_provider, webhook
    use_redirect_provider(cf)
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    order = c.load(LOC_A, rid)["signing"]["order"]
    real_status = signing.status
    cf.monkeypatch.setattr(signing, "status", lambda o: {**real_status(o), "parties": [
        {**p, "signedAt": 1} for p in real_status(o)["parties"]]})
    real_collect = signing.collect

    def collect(o, role):  # the restaurant signed on the provider's page too
        sessions = dict(o.get("sessions") or {})
        sessions.setdefault(role, {"kind": "redirect", "startedAt": 1})
        return real_collect({**o, "sessions": sessions}, role)
    cf.monkeypatch.setattr(signing, "collect", collect)
    assert body_of(webhook(cf, rid, order["callbackToken"])) == {"result": "handled",
                                                                  "recorded": ["customer", "restaurant"]}
    item = c.load(LOC_A, rid)
    assert item["status"] == "signed" and item["signature"]["name"] == "Test Testsson"


def test_an_offer_in_flight_under_the_old_order_completes_after_the_flip(env, monkeypatch):  # noqa: F811
    rid, token = sent_offer(env)  # restaurant signed and sent, legacy
    monkeypatch.setattr(sign, "NEW_SIGN_ORDER", c.CUSTOMER_FIRST)  # phase D
    view = body_of(guest(env, "GET", "", rid, token))
    assert view["canSign"] is True and "signOrder" not in view
    customer_signs(env, rid, token)
    item = c.load(LOC_A, rid)
    assert item["status"] == "signed" and item["notice"]["type"] == "catering_signed"
    assert item["signing"]["signatures"]["restaurant"]["evidenceKey"] == \
        f"{TENANT_A}/signed/{rid}/v0001/restaurant-bankid.json"
    assert "payBy" not in item


def test_legacy_customer_sign_refuses_a_passed_invoice_date(env):  # noqa: F811
    rid, token = sent_offer(env, **COMPANY)
    env.res.Table("test-catering-requests").update_item(
        Key=c.request_key(LOC_A, rid), UpdateExpression="SET invoiceDueDate = :d",
        ExpressionAttributeValues={":d": "2026-10-01"})
    assert body_of(guest(env, "POST", "/sign", rid, token)) == err("invoice_due_passed")


@pytest.mark.parametrize("order", [c.CUSTOMER_FIRST, c.RESTAURANT_FIRST])
def test_staff_views_say_which_order_the_next_version_gets(env, monkeypatch, order):  # noqa: F811
    """A new request has no signOrder yet: nextSignOrder tells the admin which steps to show."""
    monkeypatch.setattr(sign, "NEW_SIGN_ORDER", order)
    rid = body_of(create(env))["requestId"]
    view = body_of(staff(env, "GET", request_id=rid))
    assert view["nextSignOrder"] == order and "signOrder" not in view
    saved = staff(env, "PUT", "/offer", body=OFFER, request_id=rid)
    assert saved["statusCode"] == 200, saved["body"]
    assert body_of(saved)["nextSignOrder"] == order
    rid2, token = locked(env)
    assert body_of(guest(env, "GET", "", rid2, token)).get("nextSignOrder") is None


def test_legacy_lock_keeps_the_old_order(env):  # noqa: F811
    rid, token = locked(env)
    item = c.load(LOC_A, rid)
    assert item["signing"]["sendRequired"] is True and "signOrder" not in item["signing"]
    assert "sentToCustomerAt" not in item and "countersignBy" not in item
    assert [p["role"] for p in item["signing"]["order"]["parties"]] == ["restaurant", "customer"]
    # every new version prints totals only, also under the old order
    document = c.load_offer(rid, 1)["document"]
    assert document["priceView"] == "totals" and document["signOrder"] == "restaurant_first"
    assert body_of(guest(env, "POST", "/sign", rid, token)) == err("awaiting_restaurant")
    restaurant_signs(env, rid)
    assert body_of(guest(env, "GET", "", rid, token))["canSign"] is True


# --- lifecycle ------------------------------------------------------------------------------------

def _lifecycle(env, item, old):  # noqa: F811
    return env.m["lifecycle"].handler({"Records": [stream_record(item, old=old)]},
                                      SimpleNamespace(invoked_function_arn="arn:fn"))


def _created(env):  # noqa: F811
    return {x[1]["Name"]: x[1] for x in env.sched.calls if x[0] == "create"}


def test_lifecycle_customer_first_timers_and_reminders(cf):
    rid, token = locked(cf)
    before = body_of(create(cf, phone="0701234568", email="b@example.se"))  # noqa: F841 - another request
    sent = c.load(LOC_A, rid)
    _lifecycle(cf, sent, {**sent, "status": "requested", "sentToCustomerAt": None, "currentOfferVersion": 0})
    created = _created(cf)
    # the sign reminder is scheduled at lock: 2 days before validUntil 2026-10-08, 10:00 Stockholm
    assert created[f"sign-reminder-{rid}"]["ScheduleExpression"] == "at(2026-10-06T08:00:00)"
    assert created[f"offer-expiry-{rid}"]["ScheduleExpression"] == "at(2026-10-08T21:59:00)"
    customer_signs(cf, rid, token)
    signed_by_customer = c.load(LOC_A, rid)
    assert _lifecycle(cf, signed_by_customer, sent) == {"batchItemFailures": []}
    created = _created(cf)
    # the timer moves to the restaurant's deadline, countersignBy 2026-10-19
    assert created[f"offer-expiry-{rid}"]["ScheduleExpression"] == "at(2026-10-19T21:59:00)"
    # NOW + ownerReminderHours (24)
    assert created[f"countersign-reminder-{rid}"]["ScheduleExpression"] == "at(2026-10-02T10:00:00)"
    assert ("delete", {"Name": f"sign-reminder-{rid}", "GroupName": "dev-catering"}) in cf.sched.calls
    remind = {"action": "remind", "kind": "countersign", "locationId": LOC_A, "requestId": rid}
    assert cf.m["lifecycle"].handler(remind, None) == {"result": "reminded"}
    assert c.load(LOC_A, rid)["notice"]["type"] == "catering_countersign_reminder"
    restaurant_countersigns(cf, rid)
    signed = c.load(LOC_A, rid)
    _lifecycle(cf, signed, signed_by_customer)
    assert _created(cf)[f"offer-expiry-{rid}"]["ScheduleExpression"] == "at(2026-10-19T21:59:00)"  # payBy
    assert ("delete", {"Name": f"countersign-reminder-{rid}", "GroupName": "dev-catering"}) in cf.sched.calls
    assert cf.m["lifecycle"].handler(remind, None) == {"result": "moved_on"}


def _remind_all(cf, rid):
    return [cf.m["lifecycle"].handler({"action": "remind", "kind": k, "locationId": LOC_A, "requestId": rid}, None)
            for k in ("sign", "countersign", "countersign_last", "owner", "day")]


def test_a_declined_offer_stops_every_reminder_and_timer(cf):
    """The restaurant declines an offer the guest has not signed: no due-date reminder or expiry is left."""
    rid, token = locked(cf)
    sent = c.load(LOC_A, rid)
    _lifecycle(cf, sent, {**sent, "status": "requested", "sentToCustomerAt": None, "currentOfferVersion": 0})
    body_of(staff(cf, "POST", "/decline", body={"reason": "Fullt"}, request_id=rid))
    declined = c.load(LOC_A, rid)
    _lifecycle(cf, declined, sent)
    deleted = {x[1]["Name"] for x in cf.sched.calls if x[0] == "delete"}
    assert {f"sign-reminder-{rid}", f"offer-expiry-{rid}"} <= deleted
    assert _remind_all(cf, rid) == [{"result": "moved_on"}] * 5


def test_a_declined_offer_the_guest_signed_stops_the_countersign_reminders(cf):
    rid, token = locked(cf)
    sent = c.load(LOC_A, rid)
    customer_signs(cf, rid, token)
    signed_by_customer = c.load(LOC_A, rid)
    _lifecycle(cf, signed_by_customer, sent)
    body_of(staff(cf, "POST", "/decline", body={"reason": "Fullt"}, request_id=rid))
    declined = c.load(LOC_A, rid)
    _lifecycle(cf, declined, signed_by_customer)
    deleted = {x[1]["Name"] for x in cf.sched.calls if x[0] == "delete"}
    assert {f"countersign-reminder-{rid}", f"countersign-lastday-{rid}", f"offer-expiry-{rid}"} <= deleted
    assert _remind_all(cf, rid) == [{"result": "moved_on"}] * 5


def test_expiry_from_customer_signed_is_a_countersign_expiry(cf):
    rid, token = locked(cf)
    customer_signs(cf, rid, token)
    result = cf.m["lifecycle"].handler({"action": "expire", "kind": "offer", "locationId": LOC_A, "requestId": rid},
                                       None)
    assert result == {"result": "expired"}
    item = c.load(LOC_A, rid)
    assert item["status"] == "expired" and item["notice"] == {**item["notice"], "type": "catering_expired",
                                                              "what": "countersign"}
    assert int(item["capacityHeld"]) == 0


# --- messages -------------------------------------------------------------------------------------

def test_customer_first_messages():
    from shared import catering_messages as m
    base = {"customerName": "Anna Svensson", "deliveryDate": "2026-10-20", "deliveryTime": "12:00", "guests": 40,
            "validUntil": "2026-10-08", "countersignBy": "2026-10-19", "offer": {"totals": {"total": 1000000},
                                                                                 "validUntil": "2026-10-08"},
            "signing": {"signOrder": "customer_first"}}
    tenant_row, location = {"name": "Roma"}, {"name": "Södermalm"}
    offer_sent = m.guest_email("catering_offer_sent", base, tenant_row, location, "L")[1]
    assert "Sista dag att signera är 8 oktober 2026" in offer_sent and "Restaurangen signerar efter dig" in offer_sent
    legacy = m.guest_email("catering_offer_sent", {**base, "signing": {}}, tenant_row, location, "L")[1]
    assert "Restaurangen har signerat den" in legacy and "gäller till och med" not in legacy
    reminder = m.guest_email("catering_sign_reminder", base, tenant_row, location, "L")[1]
    assert "Sista dag att signera är 8 oktober 2026" in reminder
    company = m.guest_email("catering_signed", {**base, "customerType": "company", "companyName": "Acme",
                                                "invoiceDueDate": "2026-11-19"}, tenant_row, location, "L")[1]
    assert "Fakturan ska vara betald senast 19 november 2026" in company
    private = m.guest_email("catering_signed", base, tenant_row, location, "L")[1]
    assert "Sista steget är betalningen" in private
    expired = m.guest_email("catering_expired", {**base, "notice": {"what": "countersign"}}, tenant_row, location, "L")
    assert expired[0] == "Din cateringoffert - Södermalm" or expired[0].startswith("Din cateringoffert - ")
    assert "Restaurangen hann inte signera" in expired[1]
    owner = m.owner_email("catering_customer_signed", base, tenant_row, location, "A")
    assert owner[0] == "Kunden har signerat, signera nu - Anna Svensson" and "senast 19 oktober 2026" in owner[1]
    assert "Signera i Booqy" in owner[1]
    assert m.owner_sms("catering_customer_signed", base, tenant_row, location, "A").endswith(": A")
    assert "annars går den ut" in m.owner_email("catering_countersign_reminder", base, tenant_row, location, "A")[1]
    assert m.owner_sms("catering_countersign_reminder", base, tenant_row, location, "A").startswith("Booqy: påminnelse")
    assert "är bindande" in m.owner_email("catering_signed", base, tenant_row, location, "A")[1]
    texts = [offer_sent, legacy, reminder, company, private, *expired[:2], *owner[:2],
             m.owner_sms("catering_customer_signed", base, tenant_row, location, "A"),
             *m.owner_email("catering_countersign_reminder", base, tenant_row, location, "A")[:2],
             *m.owner_email("catering_expired", {**base, "notice": {"what": "countersign"}}, tenant_row, location,
                            "A")[:2]]
    for text in texts:
        assert chr(0x2013) not in text and chr(0x2014) not in text
    assert set(m.ROUTING) == set(c.NOTICE_TYPES)


# --- the PDF ------------------------------------------------------------------------------------

def test_offer_pdf_v2_shows_totals_and_the_three_dates(cf):
    rid, _ = locked(cf, equipmentReturn="not_cleaned", **COMPANY)
    document = c.plain(c.load_offer(rid, 1)["document"])
    page = cf.m["document"].render_html(document, {"address": "Götgatan 1"})
    assert "À-pris" not in page and "Summa" not in page and "Giltig till och med" not in page
    for text in ("Pris exkl. moms", "Moms 12 %", "Totalt inkl. moms", "Datum", "Leverans", "tis 20 okt 2026 kl 12:00",
                 "Sista dag att signera", "8 okt 2026", "Fakturan ska vara betald senast", "19 nov 2026",
                 "Mängdrabatt 5 % på maten ingår", "Laxtallrik", "Rengöringsavgift om utrustningen lämnas tillbaka orengjord: "
                 "3 bleck x 99 kr", "297 kr", "Kunden signerar först. Sedan signerar restaurangen."):
        assert text in page, text
    assert page.index("Kunden<br>") < page.index("Restaurangen<br>")
    assert "140 kr" not in page  # the unit price of the lax
    for value in (chr(0x2013), chr(0x2014)):
        assert value not in page
    private = dict(document, customer={**document["customer"], "type": "private"})
    private.pop("invoiceDueDate")
    assert "Betalning" in cf.m["document"].render_html(private, {}) and "Online när båda har signerat" in \
        cf.m["document"].render_html(private, {})


def test_bankid_summary_names_the_dates(cf):
    rid, _ = locked(cf, **COMPANY)
    summary = c.load(LOC_A, rid)["signing"]["order"]["summary"]
    assert "Sista dag att signera: 2026-10-08" in summary
    assert "Fakturan ska vara betald senast: 2026-11-19" in summary


def test_a_binding_company_contract_never_expires(cf):
    rid, token = locked(cf, **COMPANY)
    customer_signs(cf, rid, token)
    restaurant_countersigns(cf, rid)
    signed = c.load(LOC_A, rid)
    cf.monkeypatch.setattr(cf.m["lifecycle"], "_invoice_company", lambda item: "in_1")
    _lifecycle(cf, signed, {**signed, "status": "customer_signed"})
    assert ("delete", {"Name": f"offer-expiry-{rid}", "GroupName": "dev-catering"}) in cf.sched.calls
    result = cf.m["lifecycle"].handler({"action": "expire", "kind": "offer", "locationId": LOC_A, "requestId": rid},
                                       None)
    assert result == {"result": "invoiced"} and c.load(LOC_A, rid)["status"] == "signed"


# --- review fixes ---------------------------------------------------------------------------------

def test_pay_by_leaves_a_day_after_a_late_countersign():
    assert c.pay_by(date(2026, 12, 19), "2026-12-20") == "2026-12-20"  # countersigned on countersignBy
    assert c.pay_by(date(2026, 12, 10), "2026-12-20") == "2026-12-19"
    assert c.pay_by(date(2026, 12, 20), "2026-12-20") == "2026-12-20"  # Leverans on the binding day
    assert c.pay_by(date(2026, 12, 10), None) == "2026-12-11"


def test_countersign_on_countersign_by_gives_the_guest_time_to_pay(cf):
    rid, token = locked(cf)
    customer_signs(cf, rid, token)
    signed_by_customer = c.load(LOC_A, rid)
    late = datetime(2026, 10, 19, 21, 30, tzinfo=timezone.utc)  # 23:30 Stockholm on countersignBy
    cf.monkeypatch.setattr(c, "now_utc", lambda: late)
    restaurant_countersigns(cf, rid)
    signed = c.load(LOC_A, rid)
    assert signed["payBy"] == "2026-10-20" and signed["signing"]["timezone"] == "Europe/Stockholm"
    _lifecycle(cf, signed, signed_by_customer)
    assert _created(cf)[f"offer-expiry-{rid}"]["ScheduleExpression"] == "at(2026-10-20T21:59:00)"
    assert guest(cf, "POST", "/checkout", rid, token)["statusCode"] == 200


def test_sign_by_is_at_most_90_days_ahead(cf):
    assert c.default_valid_until(date(2026, 10, 1), 200, "2027-09-01") == "2026-12-30"
    rid = body_of(create(cf))["requestId"]
    refused = body_of(staff(cf, "PUT", "/offer", body={**OFFER, "validUntil": "2026-12-31",
                                                         "deliveryDate": "2027-06-01"}, request_id=rid))
    assert refused == err("validUntil must be at most 90 days from today") and refused["field"] == "validUntil"
    ok = staff(cf, "PUT", "/offer", body={**OFFER, "validUntil": "2026-12-30", "deliveryDate": "2027-06-01"},
               request_id=rid)
    assert ok["statusCode"] == 200, ok["body"]


def test_customer_first_invoice_date_must_be_after_countersign_by(cf):
    rid, token = locked(cf, **COMPANY)  # validUntil 2026-10-08, countersignBy 2026-10-19
    early = body_of(staff(cf, "POST", "/offer/version", body={**OFFER, "invoiceDueDate": "2026-10-12"},
                          request_id=rid))
    assert early == err("invoiceDueDate must be after 2026-10-19, the last day to sign")
    assert early["field"] == "invoiceDueDate"
    ok = body_of(staff(cf, "POST", "/offer/version", body={**OFFER, "invoiceDueDate": "2026-10-20"}, request_id=rid))
    assert ok["invoiceDueDate"] == "2026-10-20"
    customer_signs(cf, rid, token)
    cf.monkeypatch.setattr(c, "now_utc", lambda: datetime(2026, 10, 19, 12, tzinfo=timezone.utc))
    assert restaurant_countersigns(cf, rid)["status"] == "signed"


def test_customer_first_late_restaurant_poll_after_countersign_is_signed(cf):
    """Back from the provider's page: the admin polls once more after the
    callback already made the request signed; that is a success, not 409."""
    rid, token = locked(cf)
    customer_signs(cf, rid, token)
    restaurant_countersigns(cf, rid)
    again = staff(cf, "POST", "/restaurant-sign/status", request_id=rid)
    assert again["statusCode"] == 200, again["body"]
    body = body_of(again)
    assert body["state"] == "signed" and body["request"]["status"] == "signed"


def test_customer_first_customer_sign_refuses_a_passed_invoice_date(cf):
    rid, token = locked(cf, **COMPANY)
    cf.res.Table("test-catering-requests").update_item(
        Key=c.request_key(LOC_A, rid), UpdateExpression="SET invoiceDueDate = :d",
        ExpressionAttributeValues={":d": "2026-10-01"})
    assert body_of(guest(cf, "POST", "/sign", rid, token)) == err("invoice_due_passed")


def test_acceptance_evidence_says_when_it_becomes_binding(cf, monkeypatch):
    from test_catering_signing import allow_acceptance
    allow_acceptance(cf)

    def text(rid):
        key = c.load(LOC_A, rid)["signing"]["signatures"]["customer"]["evidenceKey"]
        return json.loads(_s3().get_object(Bucket=BUCKET, Key=key)["Body"].read())["text"]
    rid, token = locked(cf)
    guest(cf, "POST", "/accept", rid, token, {"name": "Anna", "acceptTerms": True})
    assert text(rid) == sign.ACCEPT_TEXT_CUSTOMER_FIRST
    assert "när restaurangen också har signerat" in sign.ACCEPT_TEXT_CUSTOMER_FIRST
    monkeypatch.setattr(sign, "NEW_SIGN_ORDER", c.RESTAURANT_FIRST)
    legacy, legacy_token = sent_offer(cf, phone="0701234568", email="b@example.se")
    guest(cf, "POST", "/accept", legacy, legacy_token, {"name": "Bo", "acceptTerms": True})
    item = c.load(LOC_A, legacy)
    evidence = json.loads(_s3().get_object(Bucket=BUCKET, Key=item["signature"]["evidenceKey"])["Body"].read())
    assert evidence["text"] == sign.ACCEPT_TEXT_LEGACY


def _cancels(env):
    cancelled = []
    env.monkeypatch.setattr(signing, "cancel", lambda order: cancelled.append((order or {}).get("ref")))
    return cancelled


def test_customer_cannot_finish_signing_after_sign_by(cf):
    rid, token = locked(cf)
    cancelled = _cancels(cf)
    assert guest(cf, "POST", "/sign", rid, token)["statusCode"] == 200
    assert body_of(guest(cf, "POST", "/sign/status", rid, token))["status"] == "pending"
    cf.monkeypatch.setattr(c, "now_utc", lambda: NOW + timedelta(days=8))  # 2026-10-09, validUntil 10-08
    late = guest(cf, "POST", "/sign/status", rid, token)
    assert late["statusCode"] == 409 and body_of(late) == err("offer_expired")
    item = c.load(LOC_A, rid)
    assert item["status"] == "offer_sent" and not item["signing"]["signatures"]
    assert cancelled == [item["signing"]["order"]["ref"]]


def test_webhook_never_records_a_customer_signature_after_sign_by(cf):
    from test_catering_signing import use_redirect_provider, webhook
    use_redirect_provider(cf)
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    order = c.load(LOC_A, rid)["signing"]["order"]
    real_status = signing.status
    cf.monkeypatch.setattr(signing, "status", lambda o: {**real_status(o), "parties": [
        {**p, "signedAt": 1} for p in real_status(o)["parties"]]})
    cancelled = _cancels(cf)
    cf.monkeypatch.setattr(c, "now_utc", lambda: NOW + timedelta(days=8))
    assert body_of(webhook(cf, rid, order["callbackToken"])) == {"result": "handled", "recorded": []}
    assert c.load(LOC_A, rid)["status"] == "offer_sent" and cancelled == [order["ref"]]


def test_expiry_from_offer_sent_cancels_the_provider_document(cf):
    rid, _ = locked(cf)
    ref = c.load(LOC_A, rid)["signing"]["order"]["ref"]
    cf.res.Table("test-catering-requests").update_item(  # a provider with a document open somewhere
        Key=c.request_key(LOC_A, rid), UpdateExpression="SET signing.#o.provider = :p",
        ExpressionAttributeNames={"#o": "order"}, ExpressionAttributeValues={":p": "bankid_direct"})
    cancelled = _cancels(cf)
    expire = {"action": "expire", "kind": "offer", "locationId": LOC_A, "requestId": rid}
    assert cf.m["lifecycle"].handler(expire, None) == {"result": "expired"}
    item = c.load(LOC_A, rid)
    assert cancelled == [ref] and "staleSigningOrder" not in item and "signing" not in item


def test_expiry_without_the_secret_leaves_the_cancel_to_the_webhook(cf):
    from test_catering_signing import webhook
    rid, token = locked(cf)
    cf.res.Table("test-catering-requests").update_item(
        Key=c.request_key(LOC_A, rid), UpdateExpression="SET signing.#o.provider = :p",
        ExpressionAttributeNames={"#o": "order"}, ExpressionAttributeValues={":p": "bankid_direct"})
    order = c.load(LOC_A, rid)["signing"]["order"]
    cancelled = _cancels(cf)
    cf.monkeypatch.delenv("SIGNING_PROVIDER_SECRET_ARN")
    expire = {"action": "expire", "kind": "offer", "locationId": LOC_A, "requestId": rid}
    assert cf.m["lifecycle"].handler(expire, None) == {"result": "expired"}
    item = c.load(LOC_A, rid)
    assert cancelled == [] and item["staleSigningOrder"]["ref"] == order["ref"]
    assert "staleSigningOrder" not in body_of(staff(cf, "GET", request_id=rid))
    assert "staleSigningOrder" not in body_of(guest(cf, "GET", "", rid, token))
    assert webhook(cf, rid, "wrong")["statusCode"] == 401
    assert body_of(webhook(cf, rid, order["callbackToken"])) == {"result": "cancelled"}
    item = c.load(LOC_A, rid)
    assert cancelled == [order["ref"]] and "staleSigningOrder" not in item and item["status"] == "expired"
    assert any(h["action"] == "signing_order_cancelled" for h in c.history(rid))
    assert webhook(cf, rid, order["callbackToken"])["statusCode"] == 401  # nothing left to verify against


def test_offer_pdf_v2_names_the_place_and_the_fee_apart_from_leverans(cf):
    rid, _ = locked(cf, equipmentReturn="not_cleaned")
    document = c.plain(c.load_offer(rid, 1)["document"])
    page = cf.m["document"].render_html(document, {"address": "Götgatan 1"})
    assert "<h2>Leverans</h2>" not in page and "<td>Leverans</td>" not in page
    assert "<h2>Leveransadress</h2>\n<p>Storgatan 1, 11122 Stockholm</p>" in page and "<td>Leveransavgift</td>" in page
    assert "Laxtallrik</td><td class='num'>20 portioner" in page
    assert "Serveringspersonal</td><td class='num'>2</td>" in page
    content, prices = page.split("<h2>Pris</h2>")
    assert "kr" not in content.split("<h2>Innehåll</h2>")[1]  # no amount under Antal
    assert "Belopp" in prices and "395 kr" in prices and "Totalt inkl. moms" in prices
    pickup = dict(document, delivery={**document["delivery"], "fulfilment": "pickup", "address": None})
    assert "<h2>Hämtas hos</h2>\n<p>Götgatan 1</p>" in cf.m["document"].render_html(pickup, {"address": "Götgatan 1"})


# What each function writes to the catering-documents bucket, per sign order. The
# functions' IAM roles (infrastructure security/iam/<function>) must allow exactly
# these: PutObject + PutObjectTagging on */offers/* and PutObject +
# PutObjectRetention on */signed/*. moto does not enforce IAM, so this map is the guard.
S3_WRITES = {  # the second signer saves its BankID completion under offers/ first, then locks signed/
    "customer": {c.CUSTOMER_FIRST: {"offers"}, c.RESTAURANT_FIRST: {"offers", "signed"}},
    "offer": {c.CUSTOMER_FIRST: {"offers", "signed"}, c.RESTAURANT_FIRST: {"offers"}},
}
IAM_S3_WRITE = {  # mirrors infrastructure/security/iam (after the customer-first change)
    "customer": {"offers", "signed"},
    "offer": {"offers", "signed"},
    "signing-webhook": {"offers", "signed"},
}


def _writes(env):
    seen = []
    real = sign._s3

    class Recorder:
        def __init__(self, client):
            self._client = client

        def put_object(self, **kw):
            seen.append(kw["Key"].split("/")[1])
            return self._client.put_object(**kw)

        def __getattr__(self, name):
            return getattr(self._client, name)
    env.monkeypatch.setattr(sign, "_s3", lambda: Recorder(real()))
    return seen


@pytest.mark.parametrize("order", [c.CUSTOMER_FIRST, c.RESTAURANT_FIRST])
def test_each_function_writes_only_where_its_role_allows(env, monkeypatch, order):  # noqa: F811
    monkeypatch.setattr(sign, "NEW_SIGN_ORDER", order)
    seen = _writes(env)
    rid, token = locked(env)
    first, second = ("customer", "offer") if order == c.CUSTOMER_FIRST else ("offer", "customer")
    observed = {}
    for function in (first, second):
        seen.clear()
        if function == "customer":
            customer_signs(env, rid, token)
        else:
            restaurant_countersigns(env, rid) if order == c.CUSTOMER_FIRST else restaurant_signs(env, rid)
        observed[function] = set(seen)
    for function, prefixes in observed.items():
        assert prefixes == S3_WRITES[function][order], (function, prefixes)
        assert prefixes <= IAM_S3_WRITE[function], f"{function} writes {prefixes}: update its IAM role first"
