"""A POST that is sent again (requestId), an order that replaces an abandoned one (replacesOrderId), and
payments that arrive long after the order was placed."""

import json
from datetime import timedelta

import pytest

from hooks_fake import install_hook
from test_orders import (ACCOUNT, LOC_A, LOC_A2, NOW, ORDER_TABLE, TODAY, _with_codes, body_of, env,  # noqa: F401 - env: fixture
                         load, paid_session, post_order, status_event, stored, stripe_event, webhook)
from test_orders_giftcard import TOTAL, giftcards_on
from shared import orders as o
from shared import stripe_client

RID, RID2 = "a1" * 16, "b2" * 16


class Card:
    """The gift-cards feature's ledger for one card: one debit and one credit per order."""

    def __init__(self, balance):
        self.balance, self.debits, self.credited = balance, {}, set()

    def __call__(self, r):
        oid = r["orderId"]
        if r["op"] == "reserve":
            if oid not in self.debits:
                amount = min(self.balance, r["totalOre"])
                if amount <= 0:
                    return {"ok": False, "status": 409, "code": "insufficient_balance"}
                self.balance -= amount
                self.debits[oid] = amount
            return {"ok": True, "debitedOre": self.debits[oid], "cardId": "card1", "cardLast4": "1234"}
        if oid in self.debits and oid not in self.credited:
            self.credited.add(oid)
            self.balance += self.debits[oid]
        return {"ok": True, "reversedOre": self.debits.get(oid, 0)}


def card(env, monkeypatch, balance):
    giftcards_on(env)
    ledger = Card(balance)
    install_hook(monkeypatch, "gift-cards", "checkout.giftcard", ledger)
    return ledger


def orders_today():
    return o.list_day(LOC_A, TODAY)


def created_sessions(env):
    return [c for c in env["stripe"].calls if c["path"] == "/v1/checkout/sessions"]


# --- requestId (40) ---------------------------------------------------------------------------

def test_repeated_post_of_a_gift_card_order_is_one_order_and_one_debit(env, monkeypatch):
    ledger = card(env, monkeypatch, 3 * TOTAL)
    first = post_order(env, requestId=RID, giftCardCode="ABCD-1234")
    again = post_order(env, requestId=RID, giftCardCode="ABCD-1234")
    assert first["statusCode"] == again["statusCode"] == 201
    assert body_of(again) == body_of(first) and body_of(again)["chargedAmount"] == 0
    assert ledger.balance == 2 * TOTAL and len(orders_today()) == 1


@pytest.mark.parametrize("embedded", [True, False])
def test_repeated_post_gets_the_same_checkout(env, embedded):
    env["stripe"].offers = ["card", "swish"]
    first = body_of(post_order(env, requestId=RID, embedded=embedded))
    again = body_of(post_order(env, requestId=RID, embedded=embedded))
    assert again == first and first["methods"] == ["card", "swish"]
    assert len(created_sessions(env)) == 1 and len(orders_today()) == 1


def test_repeat_still_answers_when_ordering_has_closed_meanwhile(env):
    first = body_of(post_order(env, requestId=RID))
    env["monkeypatch"].setattr(o, "now_utc", lambda: NOW + timedelta(hours=9))
    assert body_of(post_order(env, requestId=RID)) == first


@pytest.mark.parametrize("change", [{"items": [{"menuItemId": "pizza", "quantity": 1}]}, {"phone": "070-765 43 21"},
                                    {"notes": "Ingen lök"}, {"email": "bertil@example.se"}, {"embedded": True}])
def test_other_content_under_the_same_request_id_is_changed_retry(env, change):
    assert post_order(env, requestId=RID)["statusCode"] == 201
    response = post_order(env, requestId=RID, **change)
    assert response["statusCode"] == 409 and body_of(response) == {"error": "changed_retry"}
    assert len(orders_today()) == 1
    assert post_order(env, requestId=RID2, **change)["statusCode"] == 201


def test_a_paid_order_answers_a_repeat_with_nothing_to_pay(env):
    created = body_of(post_order(env, requestId=RID))
    session = paid_session(env, created["orderId"])
    env["stripe"].session = session
    assert body_of(post_order(env, requestId=RID))["chargedAmount"] == 0  # paid, webhook not here yet
    webhook(env, stripe_event("checkout.session.completed", session))
    again = body_of(post_order(env, requestId=RID))
    assert again["chargedAmount"] == 0 and again["orderId"] == created["orderId"] and "checkoutUrl" not in again


@pytest.mark.parametrize("error", [stripe_client.StripeError(400, {"message": "bad"}),
                                   stripe_client.StripeUnavailable("down")])
def test_a_failed_first_attempt_needs_a_new_id_and_keeps_no_gift_card(env, monkeypatch, error):
    ledger = card(env, monkeypatch, 10000)
    env["stripe"].fail = error
    assert post_order(env, requestId=RID, giftCardCode="ABCD")["statusCode"] == 503
    assert [i["status"] for i in orders_today()] == ["failed"] and ledger.balance == 10000
    env["stripe"].fail = None
    assert body_of(post_order(env, requestId=RID, giftCardCode="ABCD")) == {"error": "changed_retry"}
    assert body_of(post_order(env, requestId=RID2, giftCardCode="ABCD"))["giftCard"]["debitedOre"] == 10000


def test_a_parallel_repeat_waits_and_never_touches_the_first_ones_gift_card(env, monkeypatch):
    ledger, seen = card(env, monkeypatch, 3 * TOTAL), []

    def reserve(request):
        if request["op"] == "reserve" and not seen:
            seen.append(None)
            seen[0] = post_order(env, requestId=RID, giftCardCode="ABCD")  # the second POST, mid-flight
        return ledger(request)
    install_hook(monkeypatch, "gift-cards", "checkout.giftcard", reserve)
    first = post_order(env, requestId=RID, giftCardCode="ABCD")
    assert first["statusCode"] == 201
    assert seen[0]["statusCode"] == 503 and body_of(seen[0])["error"] == "order_in_progress"
    assert ledger.balance == 2 * TOTAL and ledger.credited == set() and len(orders_today()) == 1


def test_an_attempt_that_died_before_its_checkout_is_failed_and_gives_the_card_back(env, monkeypatch):
    ledger = card(env, monkeypatch, 10000)
    created = body_of(post_order(env, requestId=RID, giftCardCode="ABCD"))
    item = stored(env, created["orderId"])
    table = env["res"].Table(ORDER_TABLE)
    table.update_item(Key={"PK": item["PK"], "SK": item["SK"]}, UpdateExpression="REMOVE checkoutSessionId")
    lease = o.request_key(LOC_A, created["orderId"])
    table.update_item(Key=lease, UpdateExpression="SET leasedUntil = :u",
                      ExpressionAttributeValues={":u": int(NOW.timestamp()) + 60})
    assert post_order(env, requestId=RID, giftCardCode="ABCD")["statusCode"] == 503  # may still be running
    env["monkeypatch"].setattr(o, "now_utc", lambda: NOW + timedelta(seconds=61))
    assert body_of(post_order(env, requestId=RID, giftCardCode="ABCD")) == {"error": "changed_retry"}
    assert stored(env, created["orderId"])["status"] == "failed" and ledger.balance == 10000


@pytest.mark.parametrize("bad", ["", "x" * 32, "A1" * 16, "a1" * 15, 5])
def test_request_id_must_be_32_hex(env, bad):
    assert post_order(env, requestId=bad)["statusCode"] == 400


def test_the_request_hash_is_never_shown(env):
    created = body_of(post_order(env, requestId=RID))
    item = stored(env, created["orderId"])
    assert item["requestHash"] and "requestHash" not in o.staff_view(item)
    assert "requestHash" not in stored(env, body_of(post_order(env))["orderId"])


# --- replacesOrderId (41) -----------------------------------------------------------------------

def replaces(created, **extra):
    return {"replacesOrderId": created["orderId"], "replacesOrderToken": created["statusToken"], **extra}


def test_back_and_resubmit_gets_the_gift_card_again(env, monkeypatch):
    ledger = card(env, monkeypatch, 20000)
    first = body_of(post_order(env, requestId=RID, giftCardCode="ABCD"))
    assert ledger.balance == 0
    second = post_order(env, giftCardCode="ABCD", requestId=RID2, items=[{"menuItemId": "pizza", "quantity": 3}],
                        **replaces(first))
    assert second["statusCode"] == 201, second
    assert body_of(second)["giftCard"]["debitedOre"] == 20000 and ledger.balance == 0
    old = stored(env, first["orderId"])
    assert old["status"] == "failed" and old["giftCard"]["reversedAt"]
    assert any(c["path"].endswith("/expire") and c["account"] == ACCOUNT for c in env["stripe"].calls)
    # The expiry webhook afterwards gives nothing back twice.
    webhook(env, stripe_event("checkout.session.expired", {
        "id": old["checkoutSessionId"], "metadata": {"orderId": first["orderId"], "locationId": LOC_A},
        "amount_total": TOTAL - 20000, "currency": "sek", "status": "expired"}))
    assert ledger.balance == 0


def test_a_paid_previous_order_is_never_released(env, monkeypatch):
    ledger = card(env, monkeypatch, 20000)
    first = body_of(post_order(env, giftCardCode="ABCD"))
    session = paid_session(env, first["orderId"])
    real = env["stripe"]

    def complete(method, path, params=None, **kw):  # Stripe refuses to expire a completed session
        if path.endswith("/expire"):
            raise stripe_client.StripeError(400, {"message": "not open"})
        return dict(session) if path.startswith("/v1/checkout/sessions/") else real(method, path, params, **kw)
    monkeypatch.setattr(stripe_client, "request", complete)
    for _ in range(2):  # first the webhook is not here yet, then it is
        response = post_order(env, **replaces(first))
        assert response["statusCode"] == 409 and body_of(response) == {"error": "previous_order_paid"}
        webhook(env, stripe_event("checkout.session.completed", session))
    assert stored(env, first["orderId"])["status"] == "confirmed" and ledger.credited == set()
    assert len(orders_today()) == 1


def test_without_the_right_token_the_previous_order_is_left_alone(env):
    first, other = body_of(post_order(env)), body_of(post_order(env))
    response = post_order(env, replacesOrderId=first["orderId"], replacesOrderToken=other["statusToken"])
    assert response["statusCode"] == 201 and stored(env, first["orderId"])["status"] == "pending_payment"
    assert not any(c["path"].endswith("/expire") for c in env["stripe"].calls)
    assert post_order(env, locationId=LOC_A, replacesOrderId="c3" * 16, replacesOrderToken="x")["statusCode"] == 201


@pytest.mark.parametrize("fields", [{"replacesOrderId": "a1" * 16}, {"replacesOrderToken": "x"},
                                    {"replacesOrderId": "nope", "replacesOrderToken": "x"}])
def test_replaces_needs_both_fields(env, fields):
    assert post_order(env, **fields)["statusCode"] == 400


def test_stripe_down_releases_nothing(env, monkeypatch):
    ledger = card(env, monkeypatch, 20000)
    first = body_of(post_order(env, giftCardCode="ABCD"))
    env["stripe"].fail = stripe_client.StripeUnavailable("down")
    assert post_order(env, giftCardCode="ABCD", **replaces(first))["statusCode"] == 503
    assert stored(env, first["orderId"])["status"] == "pending_payment" and ledger.balance == 0


def test_a_discount_takeover_gives_the_gift_card_back_too(env, monkeypatch):
    _, code = _with_codes(env)
    ledger = card(env, monkeypatch, 5000)
    code()
    assert post_order(env, discountCode="ABCD-EFGH", giftCardCode="ABCD")["statusCode"] == 201
    second = post_order(env, discountCode="ABCD-EFGH", giftCardCode="ABCD")
    assert second["statusCode"] == 201 and body_of(second)["giftCard"]["debitedOre"] == 5000
    assert ledger.balance == 0 and len(ledger.credited) == 1


# --- late payments (5) ----------------------------------------------------------------------------

def test_an_unpaid_order_outlives_stripes_webhook_retries(env):
    item = stored(env, body_of(post_order(env))["orderId"])
    assert int(item["ttl"]) - NOW.timestamp() >= 4 * 86400


def test_paid_session_without_an_order_is_an_error_that_can_alarm(env, caplog):
    session = paid_session(env, body_of(post_order(env))["orderId"])
    session["metadata"] = {**session["metadata"], "orderId": "d4" * 16}
    before = len(env["stripe"].calls)
    result = webhook(env, stripe_event("checkout.session.completed", session))
    assert result["statusCode"] == 200 and body_of(result)["result"] == "paid_without_order"
    (line,) = [r for r in caplog.records if "PAID_ORDER_MISSING" in r.getMessage()]
    assert line.levelname == "ERROR" and "pi_1" in line.getMessage()
    assert len(env["stripe"].calls) == before  # nothing is refunded by itself


@pytest.mark.parametrize("change", [{"payment_status": "unpaid"}, {"metadata": {}}])
def test_sessions_that_are_not_a_paid_order_are_ignored_quietly(env, caplog, change):
    session = {**paid_session(env, body_of(post_order(env))["orderId"]),
               "metadata": {"orderId": "d4" * 16, "locationId": LOC_A}, **change}
    assert body_of(webhook(env, stripe_event("checkout.session.completed", session)))["result"] == "ignored"
    assert "PAID_ORDER_MISSING" not in caplog.text


def test_a_payment_days_late_is_recorded_but_not_sent_to_the_kitchen(env, monkeypatch, caplog):
    created = body_of(post_order(env))
    old = stored(env, created["orderId"])
    monkeypatch.setattr(o, "now_utc", lambda: NOW + timedelta(days=2))
    webhook(env, stripe_event("checkout.session.completed", paid_session(env, created["orderId"])))
    item = stored(env, created["orderId"])
    assert item["status"] == "confirmed" and item["paymentStatus"] == "paid" and item["paidLate"] is True
    assert "notice" not in item and "PAID_ORDER_LATE" in caplog.text
    for view in (o.guest_view(item), o.staff_view(item)):
        assert view["paidLate"] is True and "readyEstimate" not in view  # no food is promised
    assert o.refundable_amount(item) == TOTAL  # the owner gives it back from the order
    assert not any(c["path"] == "/v1/refunds" for c in env["stripe"].calls)
    printer, sent = load("print-jobs", "late_print"), []
    monkeypatch.setattr(printer.p, "on_order_paid", lambda order, now: sent.append(order["orderId"]))
    monkeypatch.setattr(printer, "_image", lambda image: image)
    printer._record({"dynamodb": {"OldImage": old, "NewImage": item}}, NOW)
    assert sent == []
    printer._record({"dynamodb": {"OldImage": old, "NewImage": {**item, "paidLate": None}}}, NOW)
    assert sent == [created["orderId"]]


def test_paid_just_after_midnight_is_an_ordinary_order(env, monkeypatch):
    late_evening = NOW.replace(hour=21, minute=55)  # 23:55 in Stockholm
    created = body_of(post_order(env))
    item = stored(env, created["orderId"])
    env["res"].Table(ORDER_TABLE).update_item(Key={"PK": item["PK"], "SK": item["SK"]},
                                              UpdateExpression="SET createdAt = :c",
                                              ExpressionAttributeValues={":c": o.iso(late_evening)})
    monkeypatch.setattr(o, "now_utc", lambda: late_evening + timedelta(minutes=10))
    webhook(env, stripe_event("checkout.session.completed", paid_session(env, created["orderId"])))
    item = stored(env, created["orderId"])
    assert item["notice"]["type"] == "order_confirmed" and "paidLate" not in item
    for view in (o.guest_view(item), o.staff_view(item)):
        assert view["readyEstimate"] == item["readyEstimate"] and "paidLate" not in view
