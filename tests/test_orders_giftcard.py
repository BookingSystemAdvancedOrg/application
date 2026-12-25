"""Gift cards at the order checkout (CONTRACTS.md 6.E, AP11): giftCardCode
is refused while giftCards is off, reserved through the checkout.giftcard
hook when on, and given back once when the payment fails. Orders without a
code go through exactly the same checkout as before."""

import json
from datetime import timedelta

import pytest

from hooks_fake import install_hook, no_hooks
from test_orders import set_status, status_event
from shared import feature_hooks
from shared import orders as o
from shared import stripe_client
from shared import tenant as shared_tenant
from tenant_support import TENANT_A, TENANT_TABLE
from test_orders import (LOC_A, TODAY, body_of, env, notify, order_record, paid_session,  # env, notify: fixtures
                         post_order, set_location, stored, stripe_event, webhook)

TOTAL = 2 * 12500 + 3550


def giftcards_on(env):
    env["res"].Table(TENANT_TABLE).update_item(
        Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"},
        UpdateExpression="SET entitlements.features.giftCards = :t", ExpressionAttributeValues={":t": True})
    shared_tenant.reset_caches()


def reserve(debited):
    return lambda r: ({"ok": True, "debitedOre": debited, "cardId": "card1", "cardLast4": "1234"}
                      if r["op"] == "reserve" else {"ok": True, "reversedOre": debited})


def test_off_refuses_the_code_and_touches_nothing(env, monkeypatch):
    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve(5000))
    response = post_order(env, giftCardCode="ABCD-1234")
    assert response["statusCode"] == 400 and body_of(response) == {"error": "gift_cards_off"}
    assert calls == [] and env["stripe"].calls == []
    assert [i for i in o.list_day(LOC_A, TODAY) if i["SK"].startswith("ORDER#")] == []


@pytest.mark.parametrize("code", [123, "x" * 65])
def test_bad_code_is_400(env, code):
    giftcards_on(env)
    assert post_order(env, giftCardCode=code)["statusCode"] == 400


def test_unknown_or_foreign_location_is_404_without_a_hook_call(env, monkeypatch):
    giftcards_on(env)
    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve(5000))
    assert post_order(env, locationId="loc-nowhere", giftCardCode="ABCD")["statusCode"] == 404
    assert calls == []


def _without_ids(item):
    return {k: v for k, v in item.items() if k not in ("PK", "SK", "orderId", "statusToken")}


def test_on_without_a_code_is_identical_to_off(env, monkeypatch):
    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve(5000))
    off = body_of(post_order(env))
    off_params = env["stripe"].calls[-1]["params"]
    giftcards_on(env)
    on = body_of(post_order(env))
    on_params = env["stripe"].calls[-1]["params"]
    assert calls == [] and set(off) == set(on) and "giftCard" not in on
    strip = ("client_reference_id", "metadata", "payment_intent_data", "success_url", "cancel_url")
    assert {k: v for k, v in off_params.items() if k not in strip} == \
        {k: v for k, v in on_params.items() if k not in strip}
    a, b = stored(env, off["orderId"]), stored(env, on["orderId"])
    assert set(a) == set(b) and a["totalAmount"] == b["totalAmount"] == TOTAL and "giftCard" not in b


def test_partial_cover_charges_the_rest_and_confirms_on_payment(env, monkeypatch):
    giftcards_on(env)
    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve(10000))
    response = post_order(env, giftCardCode="ABCD-1234")
    assert response["statusCode"] == 201, response
    body = body_of(response)
    assert body["totalAmount"] == TOTAL and body["chargedAmount"] == TOTAL - 10000
    assert body["giftCard"] == {"last4": "1234", "debitedOre": 10000}
    (req,) = calls
    assert req == {"hook": "checkout.giftcard", "hookVersion": 1, "tenantId": TENANT_A, "op": "reserve",
                   "locationId": LOC_A, "orderId": body["orderId"], "code": "ABCD-1234", "totalOre": TOTAL}
    (line,) = env["stripe"].calls[0]["params"]["line_items"]
    assert line["price_data"]["unit_amount"] == TOTAL - 10000 and line["quantity"] == 1
    item = stored(env, body["orderId"])
    assert item["giftCard"] == {"cardId": "card1", "last4": "1234", "debitedOre": 10000}
    assert item["totalAmount"] == TOTAL and len(item["lines"]) == 2
    result = webhook(env, stripe_event("checkout.session.completed", paid_session(env, body["orderId"])))
    assert body_of(result)["result"] == "confirmed" and stored(env, body["orderId"])["status"] == "confirmed"


def test_full_cover_needs_no_stripe_and_confirms_at_once(env, monkeypatch):
    giftcards_on(env)
    install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve(TOTAL))
    body = body_of(post_order(env, giftCardCode="ABCD-1234", embedded=True))
    assert env["stripe"].calls == []
    assert body["chargedAmount"] == 0 and "checkoutUrl" not in body and "clientSecret" not in body
    item = stored(env, body["orderId"])
    assert item["status"] == "confirmed" and item["paymentMethod"] == "giftcard"
    assert item["notice"]["type"] == "order_confirmed" and o.token_matches(item, body["statusToken"])


@pytest.mark.parametrize("code", ["card_expired", "insufficient_balance", "not_found"])
def test_refused_card_is_409_with_the_features_code(env, monkeypatch, code):
    giftcards_on(env)
    install_hook(monkeypatch, "gift-cards", "checkout.giftcard",
                 lambda r: {"ok": False, "status": 409, "code": code})
    response = post_order(env, giftCardCode="ABCD")
    assert response["statusCode"] == 409 and body_of(response)["error"] == code
    assert env["stripe"].calls == []


def test_rest_below_stripes_minimum_is_refused_and_reversed(env, monkeypatch):
    giftcards_on(env)
    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve(TOTAL - 100))
    response = post_order(env, giftCardCode="ABCD")
    assert response["statusCode"] == 409 and body_of(response)["error"] == "gift_card_min_order"
    assert [c["op"] for c in calls] == ["reserve", "reverse"]


def test_stripe_rejection_after_the_reserve_gives_it_back(env, monkeypatch):
    giftcards_on(env)
    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve(10000))
    env["stripe"].fail = stripe_client.StripeError(400, {"message": "bad", "code": "x"})
    assert post_order(env, giftCardCode="ABCD")["statusCode"] == 503
    assert [c["op"] for c in calls] == ["reserve", "reverse"]


def test_a_debit_whose_answer_was_lost_is_given_back(env, monkeypatch):
    giftcards_on(env)

    def lost(request):
        if request["op"] == "reserve":
            raise TimeoutError  # debited, but payment-intent never hears it
        return {"ok": True, "reversedOre": 10000}

    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", lost)
    response = post_order(env, giftCardCode="ABCD")
    assert response["statusCode"] == 503 and body_of(response) == {"error": "gift_card_unavailable"}
    assert [c["op"] for c in calls] == ["reserve", "reverse"] and calls[0]["orderId"] == calls[1]["orderId"]
    assert env["stripe"].calls == []


def test_feature_failure_or_not_deployed_is_503(env, monkeypatch):
    giftcards_on(env)
    install_hook(monkeypatch, "gift-cards", "checkout.giftcard", lambda r: 1 / 0)
    assert body_of(post_order(env, giftCardCode="ABCD")) == {"error": "gift_card_unavailable"}
    no_hooks(monkeypatch)
    assert post_order(env, giftCardCode="ABCD")["statusCode"] == 503
    assert env["stripe"].calls == []


REQUEST_ID = "a" * 32


def _reverses(*answers):
    """Reserves 10000; each reverse gets the next answer (None: the feature crashed)."""
    left = list(answers)

    def answer(request):
        if request["op"] == "reserve":
            return reserve(10000)(request)
        return left.pop(0) or 1 / 0
    return answer


def _markers(caplog):
    """The log lines of a debit left to the gift-cards nightly job (test_gift_cards.py), which alarms if it can't."""
    return [json.loads(r.getMessage()) for r in caplog.records if "reverse_left_to_nightly" in r.getMessage()]


GIVEN_BACK = {"ok": True, "reversedOre": 10000}
REFUSED = {"ok": False, "status": 409, "code": "changed_retry"}


@pytest.mark.parametrize("answers, codes", [
    ((REFUSED, REFUSED), ["changed_retry"]),
    ((None, None), ["hook_failed"]),
    ((REFUSED, GIVEN_BACK), []),
    ((None, GIVEN_BACK), []),
    (({"ok": True, "reversedOre": 0, "code": "card_void"},), []),
])
def test_only_a_reverse_that_fails_twice_is_left_to_the_nightly_job(env, monkeypatch, caplog, answers, codes):
    giftcards_on(env)
    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", _reverses(*answers))
    env["stripe"].fail = stripe_client.StripeError(400, {"message": "bad", "code": "x"})
    response = post_order(env, giftCardCode="ABCD")
    assert response["statusCode"] == 503 and body_of(response) == {"error": "payment_unavailable"}
    assert [c["op"] for c in calls] == ["reserve"] + ["reverse"] * len(answers)
    assert _markers(caplog) == [{"giftCard": "reverse_left_to_nightly", "orderId": calls[0]["orderId"], "code": code}
                                for code in codes]


def test_a_reverse_that_timed_out_is_not_tried_again(env, monkeypatch, caplog):
    giftcards_on(env)
    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", _reverses(None))
    monkeypatch.setattr(env["m"]["create"], "_REVERSE_AGAIN_WITHIN", 0)
    env["stripe"].fail = stripe_client.StripeError(400, {"message": "bad", "code": "x"})
    assert post_order(env, giftCardCode="ABCD")["statusCode"] == 503
    assert [c["op"] for c in calls] == ["reserve", "reverse"] and len(_markers(caplog)) == 1


def test_repeat_after_a_rejected_checkout_that_was_given_back_never_reverses_again(env, monkeypatch, caplog):
    giftcards_on(env)
    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", _reverses(GIVEN_BACK))
    env["stripe"].fail = stripe_client.StripeError(400, {"message": "bad", "code": "x"})
    assert post_order(env, giftCardCode="ABCD", requestId=REQUEST_ID)["statusCode"] == 503
    item = stored(env, calls[0]["orderId"])
    assert item["status"] == "failed" and item["giftCard"]["reversedAt"] and item["giftCard"]["reversedOre"] == 10000

    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", _reverses(None, None))
    assert body_of(post_order(env, giftCardCode="ABCD", requestId=REQUEST_ID))["error"] == "changed_retry"
    assert calls == [] and _markers(caplog) == []


def test_repeat_after_a_rejected_checkout_still_debited_gives_it_back(env, monkeypatch, caplog):
    giftcards_on(env)
    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", _reverses(None, None))
    env["stripe"].fail = stripe_client.StripeError(400, {"message": "bad", "code": "x"})
    assert post_order(env, giftCardCode="ABCD", requestId=REQUEST_ID)["statusCode"] == 503
    order_id = calls[0]["orderId"]
    assert len(_markers(caplog)) == 1 and "reversedAt" not in stored(env, order_id)["giftCard"]

    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", _reverses(GIVEN_BACK))
    assert body_of(post_order(env, giftCardCode="ABCD", requestId=REQUEST_ID))["error"] == "changed_retry"
    assert [c["op"] for c in calls] == ["reverse"] and stored(env, order_id)["giftCard"]["reversedAt"]


def _order_without_checkout(env, monkeypatch):
    """The POST died after writing the order: pending, the card debited, no Checkout Session."""
    giftcards_on(env)
    install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve(10000))
    order_id = body_of(post_order(env, giftCardCode="ABCD", requestId=REQUEST_ID))["orderId"]
    item = stored(env, order_id)
    o.dynamo.table(o.order_table()).update_item(Key={"PK": item["PK"], "SK": item["SK"]},
                                                UpdateExpression="REMOVE checkoutSessionId")
    return order_id


def test_repeat_of_an_order_without_checkout_tries_the_reverse_twice(env, monkeypatch, caplog):
    order_id = _order_without_checkout(env, monkeypatch)
    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", _reverses(None, GIVEN_BACK))
    response = post_order(env, giftCardCode="ABCD", requestId=REQUEST_ID)
    assert response["statusCode"] == 409 and body_of(response)["error"] == "changed_retry"
    assert [c["op"] for c in calls] == ["reverse", "reverse"] and _markers(caplog) == []
    assert stored(env, order_id)["giftCard"]["reversedAt"]


def test_failed_order_with_a_debited_card_is_logged_and_given_back_on_the_next_repeat(env, monkeypatch, caplog):
    order_id = _order_without_checkout(env, monkeypatch)
    install_hook(monkeypatch, "gift-cards", "checkout.giftcard", _reverses(None, None))
    response = post_order(env, giftCardCode="ABCD", requestId=REQUEST_ID)
    assert response["statusCode"] == 503 and body_of(response) == {"error": "gift_card_unavailable"}
    assert _markers(caplog) == [{"giftCard": "reverse_left_to_nightly", "orderId": order_id, "code": "hook_failed"}]
    assert stored(env, order_id)["status"] == "failed"

    caplog.clear()
    install_hook(monkeypatch, "gift-cards", "checkout.giftcard", _reverses(None, None))
    assert body_of(post_order(env, giftCardCode="ABCD", requestId=REQUEST_ID))["error"] == "changed_retry"
    assert len(_markers(caplog)) == 1  # still debited; the guest can go on with a new order

    caplog.clear()
    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", _reverses(GIVEN_BACK))
    for _ in range(2):
        assert body_of(post_order(env, giftCardCode="ABCD", requestId=REQUEST_ID))["error"] == "changed_retry"
    assert [c["op"] for c in calls] == ["reverse"] and _markers(caplog) == []
    assert stored(env, order_id)["giftCard"]["reversedAt"]


def test_repeat_of_an_order_stripe_retries_never_raises_the_alarm(env, monkeypatch, caplog):
    giftcards_on(env)
    install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve(10000))
    post_order(env, giftCardCode="ABCD", requestId=REQUEST_ID)
    install_hook(monkeypatch, "gift-cards", "checkout.giftcard", lambda r: 1 / 0)
    event = stripe_event("checkout.session.expired", dict(env["stripe"].session, status="expired"))
    assert webhook(env, event)["statusCode"] == 500
    assert body_of(post_order(env, giftCardCode="ABCD", requestId=REQUEST_ID))["error"] == "changed_retry"
    assert _markers(caplog) == []


def test_discount_hold_of_an_order_without_checkout_logs_a_failed_reverse(env, monkeypatch, caplog):
    order_id = _order_without_checkout(env, monkeypatch)
    install_hook(monkeypatch, "gift-cards", "checkout.giftcard", _reverses(None, None))
    late = o.now_utc() + timedelta(days=1)
    with pytest.raises(feature_hooks.HookFailed):
        env["m"]["create"]._hold_released(LOC_A, order_id, "guest@example.com", late)
    assert [m["orderId"] for m in _markers(caplog)] == [order_id]


@pytest.mark.parametrize("kind", ["checkout.session.expired", "checkout.session.async_payment_failed"])
def test_failed_payment_reverses_once_even_on_replay(env, monkeypatch, kind):
    giftcards_on(env)
    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve(10000))
    body = body_of(post_order(env, giftCardCode="ABCD"))
    event = stripe_event(kind, dict(env["stripe"].session, status="expired"))
    assert body_of(webhook(env, event))["result"] == "failed"
    assert body_of(webhook(env, event))["result"] == "already_settled"
    assert [c["op"] for c in calls] == ["reserve", "reverse"]
    item = stored(env, body["orderId"])
    assert item["status"] == "failed" and item["giftCard"]["reversedAt"] and item["giftCard"]["reversedOre"] == 10000


def test_reverse_failure_answers_500_and_the_retry_reverses(env, monkeypatch):
    giftcards_on(env)
    install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve(10000))
    body = body_of(post_order(env, giftCardCode="ABCD"))
    install_hook(monkeypatch, "gift-cards", "checkout.giftcard", lambda r: 1 / 0)
    event = stripe_event("checkout.session.expired", dict(env["stripe"].session, status="expired"))
    assert webhook(env, event)["statusCode"] == 500
    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve(10000))
    assert webhook(env, event)["statusCode"] == 200
    assert [c["op"] for c in calls] == ["reverse"] and stored(env, body["orderId"])["giftCard"]["reversedAt"]


def test_session_for_the_full_total_does_not_match_a_gift_card_order(env, monkeypatch):
    giftcards_on(env)
    install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve(10000))
    body = body_of(post_order(env, giftCardCode="ABCD"))
    full = dict(paid_session(env, body["orderId"]), amount_total=TOTAL)
    assert body_of(webhook(env, stripe_event("checkout.session.completed", full)))["result"] == "ignored:mismatch"


def test_status_page_settles_a_part_gift_card_order(env, monkeypatch):
    giftcards_on(env)
    install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve(10000))
    body = body_of(post_order(env, giftCardCode="ABCD"))
    assert env["stripe"].session["amount_total"] == TOTAL - 10000
    env["stripe"].session.update(payment_status="paid", status="complete", payment_intent="pi_9")
    page = body_of(env["m"]["get"].handler(status_event(body["orderId"], body["statusToken"]), None))
    assert page["status"] == "confirmed"


def test_status_page_offers_only_the_part_the_gift_card_did_not_cover(env, monkeypatch):
    giftcards_on(env)
    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve(10000))
    body = body_of(post_order(env, giftCardCode="ABCD", embedded=True))
    page = body_of(env["m"]["get"].handler(status_event(body["orderId"], body["statusToken"]), None))
    assert page["payment"]["chargedAmount"] == TOTAL - 10000 == body["chargedAmount"]
    assert [c["op"] for c in calls] == ["reserve"]


def _paid_gift_order(env, monkeypatch, debited):
    giftcards_on(env)
    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve(debited))
    body = body_of(post_order(env, giftCardCode="ABCD"))
    if debited < TOTAL:
        webhook(env, stripe_event("checkout.session.completed", paid_session(env, body["orderId"])))
    env["stripe"].calls.clear()
    return body["orderId"], calls


def test_cancel_refunds_the_card_part_and_stripe_only_the_charged_part(env, monkeypatch):
    oid, calls = _paid_gift_order(env, monkeypatch, 10000)
    result = body_of(set_status(env, oid, "cancelled"))
    assert result["status"] == "cancelled" and result["paymentStatus"] == "refunded"
    assert [c["op"] for c in calls] == ["reserve", "refundPart"]
    (refund,) = env["stripe"].calls
    assert refund["path"] == "/v1/refunds" and refund["key"] == f"refund-{oid}-1"
    assert refund["params"]["amount"] == TOTAL - 10000
    item = stored(env, oid)
    assert item["giftCard"]["refundedAt"] and item["giftCard"]["refundedOre"] == 10000


def test_cancel_of_a_fully_covered_order_makes_no_stripe_refund(env, monkeypatch):
    oid, calls = _paid_gift_order(env, monkeypatch, TOTAL)
    result = body_of(set_status(env, oid, "cancelled"))
    assert result["status"] == "cancelled" and env["stripe"].calls == []
    assert [c["op"] for c in calls] == ["reserve", "refundPart"]


def test_stripe_failure_leaves_the_card_uncredited_and_a_retry_credits_it_once(env, monkeypatch):
    oid, calls = _paid_gift_order(env, monkeypatch, 10000)
    before = stored(env, oid)
    env["stripe"].fail = stripe_client.StripeError(400, {"message": "no", "code": "balance_insufficient"})
    assert set_status(env, oid, "cancelled")["statusCode"] == 502
    after = stored(env, oid)
    assert {k: v for k, v in after.items() if k != "refund"} == before
    assert after["refund"]["amount"] == 0 and "pending" not in after["refund"]
    assert [c["op"] for c in calls] == ["reserve"]
    env["stripe"].fail = None
    assert body_of(set_status(env, oid, "cancelled"))["status"] == "cancelled"
    assert set_status(env, oid, "cancelled")["statusCode"] == 409
    assert [c["op"] for c in calls] == ["reserve", "refundPart"]
    # a refused key is never reused (Stripe would answer the same error): failed n=1, then n=2
    assert [c["key"] for c in env["stripe"].calls if c["path"] == "/v1/refunds"] == [
        f"refund-{oid}-1", f"refund-{oid}-2"]
    assert stored(env, oid)["refund"]["amount"] == TOTAL - 10000


def test_card_failure_after_the_stripe_refund_retries_without_a_second_stripe_refund(env, monkeypatch):
    oid, calls = _paid_gift_order(env, monkeypatch, 10000)
    install_hook(monkeypatch, "gift-cards", "checkout.giftcard", lambda r: 1 / 0)
    assert set_status(env, oid, "cancelled")["statusCode"] == 503
    assert stored(env, oid)["status"] == "confirmed" and stored(env, oid)["refund"]
    refunds = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve(10000))
    env["stripe"].calls.clear()
    assert body_of(set_status(env, oid, "cancelled"))["status"] == "cancelled"
    assert env["stripe"].calls == [] and [c["op"] for c in refunds] == ["refundPart"]


def test_orders_without_a_gift_card_cancel_as_before(env, monkeypatch):
    from test_orders import place_and_pay
    calls = install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve(10000))
    created = place_and_pay(env)
    env["stripe"].calls.clear()
    result = body_of(set_status(env, created["orderId"], "cancelled"))
    assert result["paymentStatus"] == "refunded" and result["refund"]["amount"] == 28550
    (refund,) = env["stripe"].calls
    assert refund["params"]["payment_intent"] == "pi_1" and calls == []
    assert "giftCard" not in stored(env, created["orderId"])


# --- the card was voided after it paid -------------------------------------------------------------

def _void(request):
    return {"ok": True, "reversedOre": 0, "code": "card_void"}


def test_cancel_with_a_void_card_tells_the_restaurant_once_and_the_guest_the_truth(env, notify, monkeypatch):
    module, ses, sns = notify
    set_location(env, email="kok@roma.se")
    oid, _ = _paid_gift_order(env, monkeypatch, 10000)
    install_hook(monkeypatch, "gift-cards", "checkout.giftcard", _void)
    staff, images = env["m"]["staff"], [stored(env, oid)]
    update = staff._update_status

    def lost(*args, **kwargs):
        images.append(stored(env, oid))
        raise o.InvalidState("changed_retry")
    monkeypatch.setattr(staff, "_update_status", lost)
    assert set_status(env, oid, "cancelled")["statusCode"] == 409  # the card part is recorded, the cancel is not
    monkeypatch.setattr(staff, "_update_status", update)
    result = body_of(set_status(env, oid, "cancelled"))
    images.append(stored(env, oid))
    assert result["status"] == "cancelled"
    assert result["giftCard"]["refundedOre"] == 0 and result["giftCard"]["unreturnedOre"] == 10000

    ses.calls.clear(), sns.calls.clear()
    records = [order_record(new, old=old) for old, new in zip(images, images[1:])]
    assert module.handler({"Records": records}, None) == {"batchItemFailures": []}
    to_staff, to_guest = ses.calls
    assert to_staff["Destination"]["ToAddresses"] == ["kok@roma.se"]
    assert "Betala tillbaka 100 kr" in to_staff["Message"]["Subject"]["Data"]
    text = to_staff["Message"]["Body"]["Text"]["Data"]
    assert "100 kr" in text and "spärrat" in text and "anna@example.se" not in text
    text = to_guest["Message"]["Body"]["Text"]["Data"]
    assert "100 kr av restaurangen direkt till dig" in text and "till ditt presentkort" not in text


def test_the_guests_page_says_the_restaurant_pays_back(env, monkeypatch):
    giftcards_on(env)
    install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve(TOTAL))
    body = body_of(post_order(env, giftCardCode="ABCD"))
    install_hook(monkeypatch, "gift-cards", "checkout.giftcard", _void)
    set_status(env, body["orderId"], "cancelled")
    page = body_of(env["m"]["get"].handler(status_event(body["orderId"], body["statusToken"]), None))
    assert page["refundIssue"] is True
    assert page["giftCard"] == {"last4": page["giftCard"]["last4"], "debitedOre": TOTAL, "refundedOre": 0}


def test_the_guests_page_says_what_each_card_paid_and_got_back(env, monkeypatch):
    oid, _ = _paid_gift_order(env, monkeypatch, 10000)
    token = o.status_token(stored(env, oid))

    def page():
        return body_of(env["m"]["get"].handler(status_event(oid, token), None))
    last4 = stored(env, oid)["giftCard"]["last4"]
    assert page()["giftCard"] == {"last4": last4, "debitedOre": 10000}
    assert page()["totalAmount"] == TOTAL
    result = body_of(set_status(env, oid, "cancelled"))
    assert page()["giftCard"] == {"last4": last4, "debitedOre": 10000, "refundedOre": 10000}
    assert result["giftCard"]["refundedAt"]  # staff keep the whole record


def test_the_guest_view_hides_an_unpaid_gift_card_part_and_the_restaurants_debt():
    item = {"orderId": "o", "locationId": "l", "status": "cancelled", "mode": "pickup", "totalAmount": 30000,
            "giftCard": {"cardId": "c", "last4": "4321", "debitedOre": 20000, "refundedOre": 0,
                         "refundedAt": "2026-12-25T10:00:00Z", "unreturnedOre": 20000}}
    assert o.guest_view(item)["giftCard"] == {"last4": "4321", "debitedOre": 20000, "refundedOre": 0}
    assert "giftCard" not in o.guest_view({**item, "status": "failed"})
    assert "giftCard" not in o.guest_view({**item, "giftCard": None})
    assert o.staff_view(item)["giftCard"]["unreturnedOre"] == 20000


def test_a_normal_cancel_owes_the_guest_nothing(env, monkeypatch):
    oid, _ = _paid_gift_order(env, monkeypatch, 10000)
    result = body_of(set_status(env, oid, "cancelled"))
    assert "unreturnedOre" not in result["giftCard"] and "refundIssue" not in result
    assert stored(env, oid)["notice"]["type"] == "order_cancelled"
