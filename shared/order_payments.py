"""Stripe for food orders: Checkout on the restaurant's connected account
(direct charge), settling the order when the payment is known, refunds.

    create   Checkout Session (mode payment, one line per dish, prices from
             the order record) - idempotency key checkout-<orderId>. The
             session's metadata carries locationId/orderId/date/tenantId so
             the webhook finds the order without a lookup.
             embedded: ui_mode "elements" - the site shows Stripe's Payment
             Element on its own page (card data stays in Stripe's iframes)
             and confirms with the session's client_secret. The session,
             its events and the settling below are the same as hosted
             Checkout; only the page the guest pays on differs.
    settle   paid  -> status confirmed, paymentStatus paid, daily number,
                      ready estimate, order_confirmed notice (SMS + receipt)
             failed -> status failed (checkout expired, async payment failed)
             paid after the order's day (a webhook days late): recorded with
                      paidLate so the owner can refund it, but no receipt
                      and no kitchen ticket, and PAID_ORDER_LATE is logged
             paid the same day but too late for the chosen pickupAt: cooked
                      at once, ready estimate now + prepMinutes
             Every write is conditional on status pending_payment, so the
             webhook, the guest's status page and Stripe's retries can all
             try - the first wins and the rest are no-ops.
    refund   owner refund (part of the card payment) or staff cancel (what is
             left): Refund with an explicit amount, key refund-<orderId>-<n>
             (shared/refunds.py: reserved, capped, recorded once)

Methods: only card (Apple Pay, Google Pay), Swish and Klarna; whatever else
the account has on is never offered (shared/payment_methods.py
checkout_session).

Only payment_status == "paid" confirms: Swish/Klarna complete the session
first and settle later (checkout.session.async_payment_*).
"""

import json
import logging
from datetime import timedelta

from botocore.exceptions import ClientError

from shared import dynamo, feature_hooks, refunds, orders as o
from shared import payment_methods as pm
from shared import stripe_client as stripe

logger = logging.getLogger(__name__)

_LOCALES = {"sv": "sv", "en": "en"}


def create_checkout(item, account, success_url, cancel_url, now, *, embedded=False):
    metadata = {"orderId": item["orderId"], "locationId": item["locationId"],
                "tenantId": item["tenantId"], "date": item["date"]}
    params = {
        "mode": "payment",
        "line_items": [{
            "price_data": {
                "currency": o.CURRENCY,
                "unit_amount": line["unitPrice"],
                "product_data": {"name": o.line_label(line)[:250]},
            },
            "quantity": line["quantity"],
        } for line in item["lines"]],
        "client_reference_id": item["orderId"],
        "customer_email": item.get("customerEmail"),
        # No Stripe Link: it texts its own code to the phone on the guest's
        # Link account, not the number in the order. With it off, the only
        # SMS about the order go to the number the guest typed (ours).
        "wallet_options": {"link": {"display": "never"}},
        "metadata": metadata,
        "payment_intent_data": {"metadata": metadata,
                                "description": f"Beställning {item['date']} ({item['orderId'][:8]})"},
        # Stripe's minimum is 30 minutes; a minute more so clock skew never
        # makes the request invalid.
        "expires_at": int((now + timedelta(minutes=o.CHECKOUT_MINUTES + 1)).timestamp()),
    }
    if embedded:
        # Swish, Klarna and 3-D Secure redirects come back to the status page.
        params.update({"ui_mode": "elements", "return_url": success_url})
    else:
        params.update({"locale": _LOCALES.get(item.get("language"), "sv"),
                       "success_url": success_url, "cancel_url": cancel_url})
    # Only card (Apple Pay, Google Pay), Swish and Klarna (shared/payment_methods.py).
    return pm.checkout_session(params, account=account, idempotency_key=f"checkout-{item['orderId']}")


def retrieve_session(item):
    return stripe.request("GET", f"/v1/checkout/sessions/{item['checkoutSessionId']}",
                          account=item["stripeAccountId"])


def charged_amount(item):
    """What the guest pays by card: the total less a gift card's part (öre)."""
    return int(item.get("totalAmount") or 0) - int((item.get("giftCard") or {}).get("debitedOre") or 0)


def session_matches(session, item):
    meta = (session or {}).get("metadata") or {}
    return (meta.get("orderId") == item.get("orderId")
            and meta.get("locationId") == item.get("locationId")
            and (not item.get("checkoutSessionId") or session.get("id") == item["checkoutSessionId"])
            and session.get("amount_total") == (charged_amount(item) if item.get("giftCard") else item.get("totalAmount"))
            and (session.get("currency") or "").lower() == o.CURRENCY)


def settle_paid(item, session, now, actor, *, method="online"):
    """pending_payment -> confirmed. Returns the updated item, or None when
    the order was already settled (by someone else first). ``method``
    giftcard: paid in full with a gift card."""
    if item.get("status") != o.PENDING_PAYMENT:
        return None
    # Read before the number is taken: the receipt (order_confirmed notice)
    # names the method. Best effort - None leaves the receipt at "Kort".
    paid_with = pm.lookup(item.get("stripeAccountId"), session.get("payment_intent")) \
        if method == "online" else None
    late = not o.awaiting_payment(item, now) and o.local_now(item, now).date().isoformat() > item["date"]
    number = o.next_number(item["locationId"], item["date"])
    entry = o.history_entry("paid", actor, now, status=o.CONFIRMED,
                            **({"paidWith": paid_with["method"]} if paid_with else {}),
                            **({"late": True} if late else {}))
    values = {
        ":confirmed": o.CONFIRMED, ":paid": o.PAY_PAID, ":number": number,
        ":now": o.iso(now),
        ":pi": session.get("payment_intent") or "-",
        ":entry": [entry], ":empty": [], ":zero": 0, ":one": 1,
        ":pending": o.PENDING_PAYMENT, ":method": method,
    }
    if late:
        # No ready time: nothing is cooked, so no page may promise food.
        extra = "paidLate = :late, "
        values[":late"] = True
    else:
        extra = "readyEstimate = :ready, notice = :notice, "
        values[":ready"] = o.ready_estimate(item, now)
        values[":notice"] = o.notice(o.NOTICE_CONFIRMED, now)
    if paid_with:
        extra += "paidWith = :with, "
        values[":with"] = paid_with
    try:
        result = dynamo.table(o.order_table()).update_item(
            Key=o.order_key(item["locationId"], item["date"], item["orderId"]),
            UpdateExpression=(
                "SET #s = :confirmed, paymentStatus = :paid, #n = :number, confirmedAt = :now, "
                "paymentIntentId = :pi, paymentMethod = :method, updatedAt = :now, "
                + extra +
                "history = list_append(if_not_exists(history, :empty), :entry), "
                "version = if_not_exists(version, :zero) + :one REMOVE #ttl"),
            ConditionExpression="attribute_exists(PK) AND #s = :pending",
            ExpressionAttributeNames={"#s": "status", "#n": "number", "#ttl": "ttl"},
            ExpressionAttributeValues=values,
            ReturnValues="ALL_NEW",
        )
    except ClientError as exc:
        if dynamo.conditional_failed(exc):
            return None
        raise
    if late:
        logger.error("PAID_ORDER_LATE %s", json.dumps({"orderId": item["orderId"], "locationId": item["locationId"],
                                                       "date": item["date"]}))
    return result["Attributes"]


def settle_failed(item, now, actor, reason):
    """pending_payment -> failed."""
    if item.get("status") != o.PENDING_PAYMENT:
        return None
    entry = o.history_entry("payment_failed", actor, now, status=o.FAILED, reason=reason)
    try:
        result = dynamo.table(o.order_table()).update_item(
            Key=o.order_key(item["locationId"], item["date"], item["orderId"]),
            UpdateExpression=(
                "SET #s = :failed, paymentStatus = :pfailed, failureReason = :reason, updatedAt = :now, "
                "history = list_append(if_not_exists(history, :empty), :entry), "
                "version = if_not_exists(version, :zero) + :one REMOVE #ttl"),
            ConditionExpression="attribute_exists(PK) AND #s = :pending",
            ExpressionAttributeNames={"#s": "status", "#ttl": "ttl"},
            ExpressionAttributeValues={
                ":failed": o.FAILED, ":pfailed": o.PAY_FAILED, ":reason": reason, ":now": o.iso(now),
                ":entry": [entry], ":empty": [], ":zero": 0, ":one": 1, ":pending": o.PENDING_PAYMENT,
            },
            ReturnValues="ALL_NEW",
        )
    except ClientError as exc:
        if dynamo.conditional_failed(exc):
            return None
        raise
    return result["Attributes"]


def reverse_gift_card(item, now):
    """Gives a failed order's gift card amount back, once (giftCard.reversedAt)."""
    gift = item.get("giftCard")
    if not gift or gift.get("reversedAt") or item.get("status") != o.FAILED:
        return
    # Regardless of the flag (CONTRACTS.md 9.2): the order carries the card.
    answer = feature_hooks.call("checkout.giftcard", {
        "tenantId": item["tenantId"], "op": "reverse", "locationId": item["locationId"],
        "orderId": item["orderId"]}, targets=["gift-cards"]).get("gift-cards")
    if answer is None or not answer["ok"]:
        raise feature_hooks.HookFailed("gift-cards")
    try:
        dynamo.table(o.order_table()).update_item(
            Key=o.order_key(item["locationId"], item["date"], item["orderId"]),
            UpdateExpression="SET giftCard.reversedAt = :now, giftCard.reversedOre = :ore",
            ConditionExpression="attribute_exists(giftCard) AND attribute_not_exists(giftCard.reversedAt)",
            ExpressionAttributeValues={":now": o.iso(now), ":ore": int(answer.get("reversedOre") or 0)})
    except ClientError as exc:
        if not dynamo.conditional_failed(exc):
            raise


def sync_from_stripe(item, now, actor):
    """The guest's status page asks while the order is still pending: look at
    the Checkout Session and settle it if Stripe already knows. Returns the
    current item and, while the guest can still pay it, the open session."""
    if item.get("status") != o.PENDING_PAYMENT or not item.get("checkoutSessionId") \
            or not item.get("stripeAccountId"):
        return item, None
    session = retrieve_session(item)
    if not session_matches(session, item):
        return item, None
    if session.get("payment_status") == "paid":
        return settle_paid(item, session, now, actor) or o.load(item["locationId"], item["orderId"]), None
    if session.get("status") == "expired":
        return settle_failed(item, now, actor, "checkout_expired") or \
            o.load(item["locationId"], item["orderId"]), None
    return item, session if session.get("status") == "open" else None


# --- refunds (shared/refunds.py rules) ---------------------------------------------------
#
# order.refund = {amount (card part refunded, öre), at (last), count (refunds
# Booqy started: key refund-<orderId>-<n>), rev, pending?, items [{n?, amount,
# at, by, reason?, refundId?, external?}], notice? {amount, reason?} (what
# the guest's order_refunded e-mail says)}. Older records carry only
# {amount, at[, refundId, status]}. paymentStatus follows the card part:
# paid -> partly_refunded -> refunded.

REFUNDABLE_STATUSES = (o.CONFIRMED, o.PREPARING, o.READY, o.COMPLETED)
PAID_STATUSES = (o.PAY_PAID, o.PAY_PARTLY_REFUNDED, o.PAY_REFUNDED)


class _CardRefunds(refunds.Domain):
    def __init__(self, item, notice_kind=o.NOTICE_REFUNDED):
        self.prefix = f"refund-{item['orderId']}"
        self.notice_kind = notice_kind

    def state(self, item):
        record = item.get("refund") or {}
        total = int(record.get("amount") or 0)
        items = list(record.get("items") or [])
        if total and not items:  # recorded before the list existed (cancel or Stripe Dashboard)
            items = [{"amount": total, "at": record.get("at"), "by": "stripe" if "refundId" not in record else "cancel",
                      **({"refundId": record["refundId"]} if record.get("refundId") else {})}]
        return refunds.normal(total, record.get("count"), record.get("rev"), record.get("pending"), items)

    def reload(self, item):
        return o.load(item["locationId"], item["orderId"])

    def create(self, item, pending, *, replay=False):
        return refunds.stripe_create(item["stripeAccountId"], item["paymentIntentId"], pending,
                                     {"orderId": item["orderId"], "locationId": item["locationId"],
                                      "by": pending.get("by") or ""}, replay=replay)

    def write(self, item, old, new, completed, now):
        record = {k: v for k, v in (item.get("refund") or {}).items() if k not in ("pending",)}
        record.update({"amount": new["total"], "count": new["count"], "rev": new["rev"], "items": new["items"]})
        if new["pending"]:
            record["pending"] = new["pending"]
        if completed:
            record["at"] = o.iso(now)
        sets = ["#rf = :refund", "updatedAt = :now"]
        values = {":refund": record, ":now": o.iso(now)}
        names = {"#rf": "refund"}
        charged = charged_amount(item)
        pay = item.get("paymentStatus")
        if pay in PAID_STATUSES and new["total"] > 0:
            pay = o.PAY_REFUNDED if new["total"] >= charged else o.PAY_PARTLY_REFUNDED
            sets.append("paymentStatus = :pay")
            values[":pay"] = pay
        if completed:
            sets.append("history = list_append(if_not_exists(history, :empty), :entries)")
            values[":empty"] = []
            values[":entries"] = [o.history_entry("refunded", e.get("by") or "stripe", now, amount=e["amount"],
                                                  reason=e.get("reason")) for e in completed]
            told = [e for e in completed if e.get("notify")]
            if told and self.notice_kind and (item.get("customerEmail") or item.get("customerPhone")):
                record["notice"] = {k: v for k, v in {"amount": told[-1]["amount"],
                                                      "reason": told[-1].get("reason")}.items() if v}
                sets.append("notice = :notice")
                values[":notice"] = o.notice(self.notice_kind, now)
        if old["rev"]:
            condition = "#rf.rev = :rev"
            values[":rev"] = old["rev"]
        elif old["total"]:
            condition = "attribute_not_exists(#rf.rev) AND #rf.amount = :total"
            values[":total"] = old["total"]
        else:
            condition = "attribute_exists(PK) AND attribute_not_exists(#rf)"
        try:
            result = dynamo.table(o.order_table()).update_item(
                Key=o.order_key(item["locationId"], item["date"], item["orderId"]),
                UpdateExpression="SET " + ", ".join(sets), ConditionExpression=condition,
                ExpressionAttributeNames=names, ExpressionAttributeValues=values, ReturnValues="ALL_NEW")
        except ClientError as exc:
            if dynamo.conditional_failed(exc):
                raise refunds.Changed() from None
            raise
        return result["Attributes"]


def refund(item, amount, now, actor, *, reason=None, notify=True, notice_kind=o.NOTICE_REFUNDED,
           statuses=REFUNDABLE_STATUSES):
    """(Part of) the card payment back. amount None = what is left. Raises
    o.InvalidState not_paid / not_refundable, refunds.Conflict, ValueError,
    Stripe errors. Returns the updated order."""
    if item.get("paymentStatus") not in PAID_STATUSES or not item.get("paymentIntentId") \
            or item.get("paymentIntentId") == "-":
        raise o.InvalidState("not_paid")
    if item.get("status") not in statuses:
        raise o.InvalidState("not_refundable")
    item, _ = refunds.start(_CardRefunds(item, notice_kind), item, amount=amount, cap=charged_amount(item),
                            actor=actor, now=now, reason=reason, notify=notify)
    return item


def failed_refund_total(item):
    """öre of refunds Stripe gave back to the balance (refundFailed)."""
    return sum(int(e.get("amount") or 0) for e in item.get("refundFailed") or [] if isinstance(e, dict))


def record_stripe_refund(item, amount_refunded, now):
    """charge.refunded on the order's PaymentIntent: (item, result). A
    failed refund stays in our total (the guest is still owed it, paid back
    by hand) while Stripe drops it from amount_refunded: it is added back
    before comparing, so a later Dashboard refund is still recorded."""
    return refunds.from_stripe(_CardRefunds(item), item, int(amount_refunded or 0) + failed_refund_total(item), now)


def record_refund_failure(item, refund, now):
    """refund.failed on the order's payment (Swish reports some refunds as
    failed after accepting them; Stripe puts the money back on the
    restaurant's balance). The refund stays recorded - the guest is still
    owed it, now from the restaurant directly - and the failure is listed
    once per refund id (refundFailed) with a history entry, so the order
    screen tells staff to pay the guest back another way, and the
    order_refund_failed notice e-mails the restaurant (the order may be
    from an earlier day). The accounting
    export books the balance coming back (refund_failure) to the OBS
    account with the same advice. Returns the result."""
    refund_id = refund.get("id")
    if not isinstance(refund_id, str) or not refund_id.startswith("re_"):
        return "ignored"
    entry = {"refundId": refund_id, "amount": int(refund.get("amount") or 0), "at": o.iso(now)}
    method = (item.get("paidWith") or {}).get("method")
    if method:
        entry["method"] = method
    history = o.history_entry("refund_failed", "stripe", now, amount=entry["amount"],
                              reason=refund.get("failure_reason"))
    try:
        dynamo.table(o.order_table()).update_item(
            Key=o.order_key(item["locationId"], item["date"], item["orderId"]),
            UpdateExpression=(
                "SET refundFailed = list_append(if_not_exists(refundFailed, :empty), :failed), "
                "history = list_append(if_not_exists(history, :empty), :entry), updatedAt = :now, "
                "notice = :notice, version = if_not_exists(version, :zero) + :one ADD refundFailedIds :ids"),
            ConditionExpression="attribute_exists(PK) AND NOT contains(refundFailedIds, :id)",
            ExpressionAttributeValues={":failed": [entry], ":entry": [history], ":empty": [], ":now": o.iso(now),
                                       ":zero": 0, ":one": 1, ":ids": {refund_id}, ":id": refund_id,
                                       # The restaurant gets an e-mail (notification): the order
                                       # may be from another day than the one on the screen.
                                       ":notice": o.notice(o.NOTICE_REFUND_FAILED, now)})
    except ClientError as exc:
        if dynamo.conditional_failed(exc):
            return "already_recorded"
        raise
    return "refund_failed"
