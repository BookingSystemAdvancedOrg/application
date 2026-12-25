"""Audit findings for catering payments: a Checkout payment that lands
after the request was cancelled or expired is refunded (#20), a stale
draft cannot be sent already expired (#57), and company invoices follow
the signed payment terms (#49)."""

from datetime import timedelta
from types import SimpleNamespace

from test_catering import (COMPANY, LOC_A, LOCATION_TABLE, NOW, OFFER, TENANT_A, body_of, c, env,  # noqa: F401
                           location_item, signed, staff, stream_record, webhook, guest, create)
from shared import stripe_client
from shared import tenant as shared_tenant


def _paid(rid, session="cs_cat_1", intent="pi_late"):
    return {"id": session, "payment_status": "paid", "payment_intent": intent,
            "metadata": {"locationId": LOC_A, "requestId": rid}}


def _refunds(env):
    return [x for x in env.stripe.calls if x["path"] == "/v1/refunds"]


# --- #20 late Checkout payment ---------------------------------------------------------------

def test_cancel_expires_the_open_checkout_session(env):
    rid, token = signed(env)
    guest(env, "POST", "/checkout", rid, token)
    body = body_of(staff(env, "POST", "/cancel", body={"reason": "Sjukdom"}, request_id=rid))
    assert body["status"] == "cancelled"
    assert any(x["path"] == "/v1/checkout/sessions/cs_cat_1/expire" for x in env.stripe.calls)


def test_payment_after_cancel_is_refunded(env):
    rid, token = signed(env)
    guest(env, "POST", "/checkout", rid, token)
    env.stripe.session_status = "complete"  # the guest is paying right now: expiring fails
    assert staff(env, "POST", "/cancel", body={"reason": "Sjukdom"}, request_id=rid)["statusCode"] == 200
    result = body_of(webhook(env, "checkout.session.completed", _paid(rid)))["result"]
    assert result == "refunded_late_payment"
    (refund,) = _refunds(env)
    assert refund["params"]["payment_intent"] == "pi_late" and refund["key"] == "cat-refund-late-pi_late"
    item = c.load(LOC_A, rid)
    assert item["status"] == "cancelled" and not item.get("paid")
    # a redelivery refunds nothing new (same idempotency key), still reported
    webhook(env, "checkout.session.completed", _paid(rid))
    assert {x["key"] for x in _refunds(env)} == {"cat-refund-late-pi_late"}


def test_payment_after_offer_expiry_is_refunded(env):
    rid, token = signed(env)
    guest(env, "POST", "/checkout", rid, token)
    ctx = SimpleNamespace(invoked_function_arn="arn:fn")
    assert env.m["lifecycle"].handler({"action": "expire", "kind": "offer", "locationId": LOC_A,
                                       "requestId": rid}, ctx) == {"result": "expired"}
    assert any(x["path"] == "/v1/checkout/sessions/cs_cat_1/expire" for x in env.stripe.calls)
    assert body_of(webhook(env, "checkout.session.completed", _paid(rid)))["result"] == "refunded_late_payment"
    assert len(_refunds(env)) == 1


def test_expiry_is_kept_when_the_session_cannot_be_expired(env):
    rid, token = signed(env)
    guest(env, "POST", "/checkout", rid, token)
    env.stripe.session_status = "complete"
    ctx = SimpleNamespace(invoked_function_arn="arn:fn")
    assert env.m["lifecycle"].handler({"action": "expire", "kind": "offer", "locationId": LOC_A,
                                       "requestId": rid}, ctx) == {"result": "expired"}


def test_redelivered_payment_of_a_confirmed_request_is_not_refunded(env):
    rid, token = signed(env)
    guest(env, "POST", "/checkout", rid, token)
    assert body_of(webhook(env, "checkout.session.completed", _paid(rid, intent="pi_cat")))["result"] == "confirmed"
    again = body_of(webhook(env, "checkout.session.async_payment_succeeded", _paid(rid, intent="pi_cat")))
    assert again["result"] == "already_settled" and not _refunds(env)


def test_payment_that_loses_the_race_to_cancel_is_refunded(env):
    rid, token = signed(env)
    guest(env, "POST", "/checkout", rid, token)
    hook = env.m["stripe-webhook"]
    real = hook._update
    state = {"first": True}

    def racing(item, **kw):
        if state["first"]:
            state["first"] = False
            env.res.Table("test-catering-requests").update_item(
                Key={"PK": item["PK"], "SK": item["SK"]}, UpdateExpression="SET #s = :s, version = version + :one",
                ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":s": "cancelled", ":one": 1})
            return False
        return real(item, **kw)

    env.monkeypatch.setattr(hook, "_update", racing)
    assert body_of(webhook(env, "checkout.session.completed", _paid(rid)))["result"] == "refunded_late_payment"
    assert len(_refunds(env)) == 1


def test_payment_that_loses_a_harmless_race_still_confirms(env):
    rid, token = signed(env)
    guest(env, "POST", "/checkout", rid, token)
    hook = env.m["stripe-webhook"]
    real = hook._update
    state = {"first": True}

    def racing(item, **kw):
        if state["first"]:
            state["first"] = False
            env.res.Table("test-catering-requests").update_item(
                Key={"PK": item["PK"], "SK": item["SK"]}, UpdateExpression="SET version = version + :one",
                ExpressionAttributeValues={":one": 1})
            return False
        return real(item, **kw)

    env.monkeypatch.setattr(hook, "_update", racing)
    assert body_of(webhook(env, "checkout.session.completed", _paid(rid)))["result"] == "confirmed"
    assert c.load(LOC_A, rid)["paid"] is True and not _refunds(env)


# --- #57 stale draft ---------------------------------------------------------------------------

def test_a_stale_draft_is_not_sent_expired(env):
    rid = body_of(create(env))["requestId"]
    assert staff(env, "PUT", "/offer", body=OFFER, request_id=rid)["statusCode"] == 200
    assert c.load(LOC_A, rid)["draft"]["validUntil"] == "2026-10-08"
    env.monkeypatch.setattr(c, "now_utc", lambda: NOW + timedelta(days=10))
    response = staff(env, "POST", "/offer/version", request_id=rid)
    assert response["statusCode"] == 400
    assert c.load(LOC_A, rid)["status"] == "requested"


def test_a_fresh_draft_is_sent(env):
    rid = body_of(create(env))["requestId"]
    staff(env, "PUT", "/offer", body=OFFER, request_id=rid)
    assert staff(env, "POST", "/offer/version", request_id=rid)["statusCode"] == 200


# --- #49 payment terms ----------------------------------------------------------------------------

def _set_terms(env, days):
    loc = location_item(TENANT_A, LOC_A)
    loc["cateringSettings"]["paymentTermsDays"] = days
    env.res.Table(LOCATION_TABLE).put_item(Item=loc)
    shared_tenant.reset_caches()
    c.reset_cache()


def _invoice_params(env, rid):
    item = c.load(LOC_A, rid)
    env.m["lifecycle"].handler({"Records": [stream_record(item, old={**item, "status": "offer_sent"})]},
                               SimpleNamespace(invoked_function_arn="arn:fn"))
    return next(x for x in env.stripe.calls if x["path"] == "/v1/invoices")["params"]


def _end_of_day(day):
    from datetime import date as date_, datetime as datetime_, time as time_
    from zoneinfo import ZoneInfo
    return int(datetime_.combine(date_.fromisoformat(day), time_(23, 59, 59),
                                 tzinfo=ZoneInfo("Europe/Stockholm")).timestamp())


def test_invoice_follows_the_signed_due_date_not_todays_settings(env):
    _set_terms(env, 10)
    rid, _ = signed(env, **COMPANY)
    assert c.load_offer(rid, 1)["invoiceDueDate"] == "2026-10-30"  # Leverans 2026-10-20 + 10 days
    _set_terms(env, 45)
    params = _invoice_params(env, rid)
    assert params["due_date"] == _end_of_day("2026-10-30") and "days_until_due" not in params


def test_zero_payment_terms_is_due_on_the_delivery_day(env):
    _set_terms(env, 0)
    rid, _ = signed(env, **COMPANY)
    assert _invoice_params(env, rid)["due_date"] == _end_of_day("2026-10-20")


def test_an_offer_without_a_due_date_falls_back_to_its_terms(env):
    _set_terms(env, 0)
    rid, _ = signed(env, **COMPANY)
    env.res.Table("test-catering-history").update_item(Key=c.offer_key(rid, 1), UpdateExpression="REMOVE invoiceDueDate")
    params = _invoice_params(env, rid)
    assert params["days_until_due"] == 1 and "due_date" not in params  # 0 days: Stripe's minimum


def test_a_due_date_less_than_a_day_ahead_is_due_in_one_day():
    from shared import catering_stripe as cs
    from datetime import datetime as datetime_, timezone as tz
    now = datetime_(2026, 10, 20, 8, 0, tzinfo=tz.utc)
    assert cs._due({"invoiceDueDate": "2026-10-20"}, {}, {"timezone": "Europe/Stockholm"}, now) == \
        {"days_until_due": 1}
    assert cs._due({"invoiceDueDate": "2026-10-22"}, {}, None, now) == {"due_date": _end_of_day("2026-10-22")}
    assert cs._due({}, {"paymentTermsDays": 15}, None, now) == {"days_until_due": 15}


def test_company_offer_with_zero_terms_says_invoice(env):
    doc = {"version": 1, "customer": {"type": "company", "companyName": "Acme AB"}, "paymentTermsDays": 0,
           "lines": [], "totals": {"total": 100, "vat": 11}}
    html = env.m["document"].render_html(doc, {})
    assert "Faktura" in html and "kort eller Swish" not in html
    private = env.m["document"].render_html({**doc, "customer": {"type": "private", "name": "Anna"}}, {})
    assert "kort eller Swish" in private


# --- a checkout attempt that failed never blocks the next one -----------------------------------

def _checkout_keys(env):
    return [x["key"] for x in env.stripe.calls if x["path"] == "/v1/checkout/sessions"]


def test_a_failed_checkout_call_is_followed_by_a_new_attempt_with_a_new_key(env):
    rid, token = signed(env)
    fake, down = env.stripe, {"left": 1}

    def request(method, path, *args, **kwargs):
        answer = fake(method, path, *args, **kwargs)
        if path == "/v1/checkout/sessions" and down["left"]:
            down["left"] -= 1
            raise stripe_client.StripeUnavailable("timeout")  # it may exist at Stripe
        return answer
    env.monkeypatch.setattr(stripe_client, "request", request)
    assert guest(env, "POST", "/checkout", rid, token)["statusCode"] == 503
    item = c.load(LOC_A, rid)
    assert item["checkoutAttempts"] == 1 and "checkoutSessionId" not in item and item["status"] == "signed"
    assert guest(env, "POST", "/checkout", rid, token)["statusCode"] == 200
    assert _checkout_keys(env) == [f"checkout-{rid}-1", f"checkout-{rid}-2"]
    item = c.load(LOC_A, rid)
    assert item["checkoutAttempts"] == 2 and item["checkoutSessionId"] == "cs_cat_2" and item["stripeAccountId"]
    assert [h["action"] for h in c.history(rid)].count("checkout_started") == 1


def _changed_during(env, rid, path):
    """The request changes (version + 1) while the first call to `path` is at Stripe."""
    fake, state = env.stripe, {"first": True}

    def request(method, called, *args, **kwargs):
        if called == path and state["first"]:
            state["first"] = False
            item = c.load(LOC_A, rid)
            env.res.Table("test-catering-requests").update_item(
                Key={"PK": item["PK"], "SK": item["SK"]}, UpdateExpression="SET version = version + :one",
                ExpressionAttributeValues={":one": 1})
        return fake(method, called, *args, **kwargs)
    env.monkeypatch.setattr(stripe_client, "request", request)


def test_a_session_that_could_not_be_stored_is_a_conflict_and_the_retry_a_new_attempt(env):
    rid, token = signed(env)
    _changed_during(env, rid, "/v1/checkout/sessions")
    response = guest(env, "POST", "/checkout", rid, token)
    assert response["statusCode"] == 409 and body_of(response)["error"] == "changed_retry"
    assert "checkoutSessionId" not in c.load(LOC_A, rid)
    assert guest(env, "POST", "/checkout", rid, token)["statusCode"] == 200
    assert _checkout_keys(env) == [f"checkout-{rid}-1", f"checkout-{rid}-2"]


def test_a_request_that_changed_before_the_attempt_was_reserved_makes_no_session(env):
    rid, token = signed(env)
    guest(env, "POST", "/checkout", rid, token)
    _changed_during(env, rid, "/v1/checkout/sessions/cs_cat_1/expire")
    assert guest(env, "POST", "/checkout", rid, token)["statusCode"] == 409
    assert _checkout_keys(env) == [f"checkout-{rid}-1"]
