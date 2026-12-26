"""POST /locations/{locationId}/orders/{orderId}/refund (manage-order):
owner refunds without cancelling (the card part first, then the gift card),
paymentStatus partly_refunded / refunded, what the restaurant pays by hand, the guest's e-mail, the webhook agreeing, the
cancel refunding only what is left, and the bookkeeping per day."""

from zoneinfo import ZoneInfo

from hooks_fake import install_hook
from shared import accounting, order_messages, order_payments, stripe_client
from shared import orders as o
from test_orders import (LOC_A, ORDER_TABLE, body_of, env, place_and_pay, set_status, staff_event, stored,  # noqa: F401
                         stripe_event, webhook)
from test_orders_giftcard import TOTAL, _paid_gift_order


def refund(env, oid, role="owner_user", **body):
    return env["m"]["staff"].handler(staff_event("POST", f"{oid}/refund", body=body, role=role), None)


def refund_calls(env):
    return [c for c in env["stripe"].calls if c["path"] == "/v1/refunds" and c["method"] == "POST"]


def test_partial_then_rest_on_a_completed_order(env):
    oid = place_and_pay(env)["orderId"]
    set_status(env, oid, "completed")
    body = body_of(refund(env, oid, amount=5000, reason="Fel rätt"))
    assert body["status"] == "completed" and body["paymentStatus"] == "partly_refunded"
    assert body["refund"]["amount"] == 5000 and body["refundable"] == TOTAL - 5000
    assert body["refund"]["items"][0]["reason"] == "Fel rätt"
    item = stored(env, oid)
    assert item["notice"]["type"] == "order_refunded" and item["refund"]["notice"]["amount"] == 5000
    body = body_of(refund(env, oid))
    assert body["paymentStatus"] == "refunded" and body["refund"]["amount"] == TOTAL and body["refundable"] == 0
    assert [(c["key"], c["params"]["amount"]) for c in refund_calls(env)] == [
        (f"refund-{oid}-1", 5000), (f"refund-{oid}-2", TOTAL - 5000)]
    assert body_of(refund(env, oid, amount=1)) == {"error": "nothing_to_refund"}


def test_the_same_refund_sent_again_after_a_lost_answer_is_refused(env):
    oid = place_and_pay(env)["orderId"]
    assert o.staff_view(stored(env, oid))["refundLeft"] == TOTAL
    first = body_of(refund(env, oid, amount=5000, left=TOTAL))
    assert first["refundLeft"] == TOTAL - 5000
    again = refund(env, oid, amount=5000, left=TOTAL)
    assert again["statusCode"] == 409 and body_of(again) == {"error": "changed_retry"}
    assert len(refund_calls(env)) == 1
    assert refund(env, oid, amount=5000, left=TOTAL - 5000)["statusCode"] == 200


def test_owner_only_and_paid_orders_only(env):
    oid = place_and_pay(env)["orderId"]
    assert refund(env, oid, role="staff_user", amount=100)["statusCode"] == 403
    assert refund(env, oid, amount=TOTAL + 1)["statusCode"] == 400
    assert refund(env, oid, amount=0)["statusCode"] == 400
    assert env["m"]["staff"].handler(staff_event("GET", f"{oid}/refund"), None)["statusCode"] == 405
    set_status(env, oid, "cancelled")
    assert body_of(refund(env, oid, amount=100)) == {"error": "not_refundable"}  # cancelled: all refunded


def test_pending_payment_order_cannot_be_refunded(env):
    from test_orders import post_order
    oid = body_of(post_order(env))["orderId"]
    assert body_of(refund(env, oid, amount=100)) == {"error": "not_paid"}
    assert refund_calls(env) == []


def gift_hook(env, monkeypatch, debited, *, answers=None):
    """A paid order with ``debited`` öre on a gift card, and a card that
    credits like the feature does: once per number, capped."""
    credits = {}

    def card(r):
        if answers:
            answer = answers.pop(0)
            if answer is not None:
                return answer
        before = sum(credits.values())
        if r["n"] not in credits:
            credits[r["n"]] = min(r["amountOre"], debited - before)
        return {"ok": True, "reversedOre": credits[r["n"]], "creditedOre": sum(credits.values())}
    oid, _ = _paid_gift_order(env, monkeypatch, debited)
    return oid, install_hook(monkeypatch, "gift-cards", "checkout.giftcard", card)


def order_email(env, oid):
    return order_messages.email("order_refunded", stored(env, oid), {"name": "Roma"}, {"name": "Södermalm"}, "x")[1]


def test_card_part_first_then_the_gift_card(env, monkeypatch):
    oid, calls = gift_hook(env, monkeypatch, 10000)
    set_status(env, oid, "completed")
    card = TOTAL - 10000
    assert refund(env, oid, amount=TOTAL + 1)["statusCode"] == 400
    body = body_of(refund(env, oid, amount=card - 1000))
    assert body["paymentStatus"] == "partly_refunded" and calls == []
    assert body["refundable"] == 1000 and body["giftCard"]["refundableOre"] == 10000
    body = body_of(refund(env, oid, amount=5000, reason="Kall mat"))
    assert body["refund"]["amount"] == card and body["giftCard"]["refundedOre"] == 4000
    assert body["paymentStatus"] == "partly_refunded" and body["status"] == "completed"
    assert [(c["op"], c["amountOre"], c["n"]) for c in calls] == [("refundPart", 4000, 1)]
    text = order_email(env, oid)
    assert ("har betalat tillbaka 50 kr för din beställning #1: 40 kr till ditt presentkort ****1234 och 10 kr till "
            "ditt kort inom några bankdagar.") in text and "Kall mat" in text
    assert order_messages.sms("order_refunded", stored(env, oid), {"name": "Roma"}, {}) == \
        "Roma: 50 kr har betalats tillbaka för din beställning #1."
    body = body_of(refund(env, oid))
    assert body["paymentStatus"] == "refunded" and body["giftCard"]["refundedOre"] == 10000
    assert body["giftCard"]["refundableOre"] == 0 and body["refundable"] == 0
    assert "60 kr för din beställning #1 till ditt presentkort ****1234." in order_email(env, oid)
    assert body_of(refund(env, oid)) == {"error": "nothing_to_refund"}
    assert [e.get("to") for e in body["history"] if e["action"] == "refunded"] == [None, None, "giftCard", "giftCard"]


def test_order_paid_with_a_gift_card_alone_goes_back_to_it(env, monkeypatch):
    oid, _ = gift_hook(env, monkeypatch, TOTAL)
    body = body_of(refund(env, oid, amount=5000, notifyGuest=False))
    assert body["paymentStatus"] == "partly_refunded" and refund_calls(env) == []
    assert stored(env, oid)["notice"]["type"] != "order_refunded"
    body = body_of(set_status(env, oid, "cancelled"))
    assert body["giftCard"]["refundedOre"] == TOTAL and body["paymentStatus"] == "refunded"


def test_void_gift_card_the_restaurant_pays_that_part(env, monkeypatch):
    oid, _ = gift_hook(env, monkeypatch, 10000,
                       answers=[{"ok": True, "reversedOre": 0, "creditedOre": 0, "code": "card_void"}])
    notices = []
    write = order_payments._set
    monkeypatch.setattr(order_payments, "_set", lambda item, sets, values, condition: notices.append(
        values.get(":notice")) or write(item, sets, values, condition))
    body = body_of(refund(env, oid))
    assert body["giftCard"]["unreturnedOre"] == 10000 and body["giftCard"]["refundedOre"] == 0
    assert body["paymentStatus"] == "refunded" and body["repayOre"] == 10000
    assert [n["type"] for n in notices if n] == ["order_gift_card_unreturned", "order_refunded"]
    item = stored(env, oid)
    subject, staff = order_messages.staff_gift_card_unreturned(item, {"name": "Roma"}, {})
    assert "Betala tillbaka 100 kr" in subject and "avbryts" not in staff
    assert "100 kr av restaurangen direkt till dig" in order_email(env, oid)
    assert "Vi betalar tillbaka" in order_messages.sms("order_refunded", item, {"name": "Roma"}, {})


def test_lost_answer_from_the_gift_card_is_finished_not_repeated(env, monkeypatch):
    oid, calls = gift_hook(env, monkeypatch, 10000, answers=[{"ok": False, "status": 503, "code": "down"}])
    response = refund(env, oid)
    assert response["statusCode"] == 503 and body_of(response) == {"error": "gift_card_unavailable"}
    item = stored(env, oid)
    assert item["refund"]["amount"] == TOTAL - 10000 and item["giftCard"]["refundPending"]["amount"] == 10000
    assert item["paymentStatus"] == "partly_refunded"
    assert item["notice"]["card"] == TOTAL - 10000 and "gift" not in item["notice"]  # told what did go back
    assert body_of(refund(env, oid)) == {"error": "changed_retry"}
    item = stored(env, oid)
    assert item["giftCard"]["refundedOre"] == 10000 and "refundPending" not in item["giftCard"]
    assert item["paymentStatus"] == "refunded" and item["notice"]["gift"] == 10000
    assert [c["n"] for c in calls] == [1, 1] and len(refund_calls(env)) == 1


def test_dashboard_refund_of_the_card_part_leaves_the_gift_card(env, monkeypatch):
    oid, _ = gift_hook(env, monkeypatch, 10000)
    charge = {"payment_intent": "pi_1", "amount_refunded": TOTAL - 10000,
              "metadata": {"orderId": oid, "locationId": LOC_A}}
    webhook(env, stripe_event("charge.refunded", charge))
    assert stored(env, oid)["paymentStatus"] == "partly_refunded"
    body = body_of(refund(env, oid))
    assert body["giftCard"]["refundedOre"] == 10000 and body["paymentStatus"] == "refunded"


def repaid(env, oid, amount, role="staff_user"):
    return env["m"]["staff"].handler(staff_event("POST", f"{oid}/repaid", body={"amount": amount}, role=role), None)


def late(env):
    return body_of(env["m"]["staff"].handler(staff_event("GET", query={"late": "true"}), None))["orders"]


def refund_failed(env, oid, refund_id, amount):
    order_payments.record_refund_failure(stored(env, oid), {"id": refund_id, "amount": amount, "status": "failed"},
                                         o.now_utc())


def make_late(env, oid):
    item = stored(env, oid)
    env["res"].Table(ORDER_TABLE).update_item(Key={"PK": item["PK"], "SK": item["SK"]},
                                              UpdateExpression="SET paidLate = :t", ExpressionAttributeValues={":t": True})


def test_late_order_whose_refund_came_back_is_marked_as_paid(env):
    oid = place_and_pay(env)["orderId"]
    assert late(env) == []
    make_late(env, oid)
    assert [i["orderId"] for i in late(env)] == [oid]
    body_of(refund(env, oid))
    assert late(env) == []
    refund_failed(env, oid, "re_1", TOTAL)
    (item,) = late(env)
    assert item["repayOre"] == TOTAL and item["lateOpen"] is True
    guest = o.guest_view(stored(env, oid))
    assert guest["refundIssue"] is True and "refundHandled" not in guest and "refundedOre" not in guest
    assert body_of(repaid(env, oid, TOTAL - 1)) == {"error": "changed_retry"}
    body = body_of(repaid(env, oid, TOTAL))
    assert body["repayOre"] == 0 and body["lateOpen"] is False and body["history"][-1]["action"] == "repaid_by_hand"
    assert late(env) == [] and body_of(repaid(env, oid, TOTAL)) == {"error": "changed_retry"}
    assert o.guest_view(stored(env, oid))["refundHandled"] is True


def test_more_coming_back_after_it_was_handled_is_owed_again(env):
    oid = place_and_pay(env)["orderId"]
    body_of(refund(env, oid, amount=1000))
    body_of(refund(env, oid, amount=2000))
    refund_failed(env, oid, "re_1", 1000)
    assert repaid(env, oid, 1000)["statusCode"] == 200
    refund_failed(env, oid, "re_2", 2000)
    assert o.staff_view(stored(env, oid))["repayOre"] == 2000
    assert repaid(env, oid, 0)["statusCode"] == 400


def test_an_older_admin_marks_it_by_cancelling(env):
    oid = place_and_pay(env)["orderId"]
    make_late(env, oid)
    body_of(refund(env, oid))
    refund_failed(env, oid, "re_1", TOTAL)
    body = body_of(set_status(env, oid, "cancelled"))
    assert body["repayOre"] == 0 and late(env) == []


def test_cancel_after_a_partial_refund_refunds_only_the_rest(env):
    oid = place_and_pay(env)["orderId"]
    body_of(refund(env, oid, amount=8000))
    body = body_of(set_status(env, oid, "cancelled"))
    assert body["paymentStatus"] == "refunded" and body["refund"]["amount"] == TOTAL
    assert [c["params"]["amount"] for c in refund_calls(env)] == [8000, TOTAL - 8000]
    assert stored(env, oid)["notice"]["type"] == "order_cancelled"


def test_concurrent_refund_is_refused_while_one_is_in_flight(env, monkeypatch):
    oid = place_and_pay(env)["orderId"]
    fake = env["stripe"]
    seen = {}

    def concurrent(method, path, params=None, **kw):
        if path == "/v1/refunds" and method == "POST" and "second" not in seen:
            seen["second"] = refund(env, oid, amount=100)
            seen["cancel"] = set_status(env, oid, "cancelled")
        return fake(method, path, params, **kw)
    monkeypatch.setattr(stripe_client, "request", concurrent)
    body_of(refund(env, oid, amount=3000))
    assert body_of(seen["second"]) == {"error": "refund_in_progress"}
    assert body_of(seen["cancel"]) == {"error": "refund_in_progress"}
    assert stored(env, oid)["refund"]["amount"] == 3000 and len(refund_calls(env)) == 1


def test_webhook_agrees_with_api_refunds(env, monkeypatch):
    oid = place_and_pay(env)["orderId"]
    charge = {"payment_intent": "pi_1", "amount_refunded": 4000, "metadata": {"orderId": oid, "locationId": LOC_A}}
    fake = env["stripe"]

    def webhook_first(method, path, params=None, **kw):
        result = fake(method, path, params, **kw)
        if path == "/v1/refunds" and method == "POST":
            assert body_of(webhook(env, stripe_event("charge.refunded", charge)))["result"] == "recorded"
        return result
    monkeypatch.setattr(stripe_client, "request", webhook_first)
    body = body_of(refund(env, oid, amount=4000))
    monkeypatch.setattr(stripe_client, "request", fake)
    assert body["refund"]["amount"] == 4000 and len(body["refund"]["items"]) == 1
    assert body_of(webhook(env, stripe_event("charge.refunded", charge)))["result"] == "already_recorded"
    item = stored(env, oid)
    assert item["paymentStatus"] == "partly_refunded" and item["notice"]["type"] == "order_refunded"


def test_refund_email_says_the_amount_and_the_reason(env):
    oid = place_and_pay(env)["orderId"]
    body_of(refund(env, oid, amount=5000, reason="Kall pizza"))
    subject, text, html = order_messages.email("order_refunded", stored(env, oid), {"name": "Roma"},
                                               {"name": "Södermalm"}, "https://x")
    assert subject == "Återbetalning för beställning #1 - Roma Södermalm"
    assert "har betalat tillbaka 50 kr" in text and "Kall pizza" in text and "https://x" not in text
    assert "Kall pizza" in html


def test_partial_refunds_are_booked_on_their_own_days():
    rows = [{"rate": 12, "gross": 10000, "net": 8929, "vat": 1071}]
    item = {"paymentStatus": "partly_refunded", "vat": rows, "totalAmount": 10000,
            "confirmedAt": "2026-11-01T10:00:00Z",
            "refund": {"amount": 3000, "at": "2026-11-05T10:00:00Z",
                       "items": [{"amount": 1000, "at": "2026-11-02T10:00:00Z"},
                                 {"amount": 2000, "at": "2026-11-05T10:00:00Z"}]}}
    events = accounting.order_events([item], "2026-11-01", "2026-11-30", ZoneInfo("Europe/Stockholm"))
    assert [e.day for e in events] == ["2026-11-01", "2026-11-02", "2026-11-05"]
    refunded = [-sum(p.amount for p in e.postings if p.role == "stripe") for e in events[1:]]
    assert refunded == [1000, 2000]


def test_gift_card_refund_takes_back_the_sale_and_its_vat():
    rows = [{"rate": 12, "gross": 10000, "net": 8929, "vat": 1071}]
    item = {"paymentStatus": "refunded", "vat": rows, "totalAmount": 10000, "confirmedAt": "2026-11-01T10:00:00Z",
            "refund": {"amount": 4000, "at": "2026-11-02T10:00:00Z",
                       "items": [{"amount": 4000, "at": "2026-11-02T10:00:00Z"}]},
            "giftCard": {"debitedOre": 6000, "refundedOre": 5000, "unreturnedOre": 1000, "refundItems": [
                {"n": 1, "amount": 5000, "at": "2026-11-02T10:00:00Z"},
                {"n": 2, "amount": 1000, "at": "2026-11-03T10:00:00Z", "void": True}]}}
    events = accounting.order_events([item], "2026-11-01", "2026-11-30", ZoneInfo("Europe/Stockholm"))
    totals = [(e.day, {p.role: p.amount for p in e.postings}) for e in events]
    assert [(day, t.get("stripe"), t.get("refundsOwed")) for day, t in totals] == [
        ("2026-11-01", 10000, None), ("2026-11-02", -9000, None), ("2026-11-03", None, -1000)]
    assert all(sum(t.values()) == 0 for _, t in totals)
    old = {**item, "giftCard": {"debitedOre": 6000, "refundedOre": 6000, "refundedAt": "2026-11-02T10:00:00Z"}}
    events = accounting.order_events([old], "2026-11-01", "2026-11-30", ZoneInfo("Europe/Stockholm"))
    assert len(events) == 2  # its gift card part is booked by the feature alone, as before
