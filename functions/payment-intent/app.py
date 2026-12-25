"""payment-intent

TRIGGER:
    API Gateway -- POST /order -- Auth: NONE (guests)

PURPOSE:
    A guest orders food online for pickup and pays first. The request names the location, the dishes (menuItemId + quantity 1-20,
    at most 30 lines) and the guest (name, mobile, e-mail).

      1. Abuse checks: attempts per IP address and per phone/e-mail
         (shared/request_guard.py) and the bot check (shared/bot_check.py).
      2. The location must take orders now in that mode (shared/orders.py:
         policy on, Stripe ready, not paused, open with time before last
         order). With `pickupAt` (optional, UTC, later the same day) it must
         be one of orders.pickup_times instead, also while closed or paused
         right now (409 pickup_time_unavailable), and the dishes must be
         served at that time. The owner's limit on orders per 15 minutes
         (ordering.maxPerSlot) is counted in the transaction that writes the
         order: a full time, also as soon as possible, is the same 409.
      3. Prices and VAT come from the menu - never from the request. A
         welcome-offer code (`discountCode`, shared/marketing_offer.py)
         lowers every line by its percent; the code is held for this order
         while the guest pays and used up when the payment arrives.
         `marketingOptIn`: the guest ticked "offers" (subscribed when paid).
      4. The order is written "pending_payment" (with a pointer and a TTL
         backstop), then a Stripe Checkout Session is created on the
         restaurant's connected account and its id stored on the order.
         `embedded: true` (the site's own payment step): the session is
         ui_mode "elements" and the site confirms it with Stripe's Payment
         Element; without it, hosted Checkout (sites from before the
         embedded step).

    Response 201: {orderId, statusToken, totalAmount} plus checkoutUrl
    (hosted) or {clientSecret, stripeAccount} (embedded), and methods
    (["card", "swish", "klarna"], the allowed ones this session offers;
    absent when Stripe did not say). The site keeps
    statusToken (it opens /bestallning/<locationId>/<orderId> after
    payment) and sends the guest to checkoutUrl, or shows the Payment
    Element for clientSecret on the restaurant's account. The order becomes
    "confirmed" when Stripe reports the payment (webhook-payment-intent, or
    the status page asking get-order).

    Gift cards (`giftCardCode`, CONTRACTS.md 6.E): refused with 400
    gift_cards_off unless the tenant has giftCards. Otherwise the
    gift-cards feature reserves the card's amount for the order
    (checkout.giftcard hook, op reserve) after any discount; the order
    stores giftCard {cardId, last4, debitedOre} and Stripe charges the
    rest as one line. A card that covers everything: no Stripe call, the
    order is confirmed at once. A refused card is 409 with the feature's
    code; a failure after the reserve gives the amount back (op reverse).

    Repeated POSTs (`requestId`, optional, made by the site): the order id
    is derived from it, so the same order posted again (the answer was
    lost) gets the first answer instead of a second order. Other content
    under the same id, or an order that failed, is 409 changed_retry (the
    site then makes a new id). A lease row (REQ#<orderId>) lets one POST at
    a time place that order: a repeat meanwhile is 503 order_in_progress.

    A guest who goes back from the payment step to change the cart sends
    `replacesOrderId` + `replacesOrderToken` (its statusToken): that
    checkout is expired first and its gift card part given back. If it is
    already paid: 409 previous_order_paid and nothing is released.

    QR ordering at the table is off (owner decision 2026-11-17: ordering
    and paying at the table needs a certified register). mode "table" or
    any tableCode (sites built before that) answers 410 table_ordering_off
    with a guest text: order and pay in the restaurant's till.

    Multi-tenant: the location decides the tenant; tenants without the
    "ordering" feature, or inactive ones, get 404.

ENV_VARS:
    ENVIRONMENT, TENANT_TABLE_NAME, LOCATION_TABLE_NAME, LOCATION_ID_INDEX_NAME,
    ORDER_TABLE_NAME, MENU_TABLE_NAME, SITE_DOMAIN, CUSTOMER_SITE_URL (dev return pages),
    STRIPE_SECRET_ARN, STRIPE_API_VERSION,
    RESERVATION_LINK_KEY_SECRET_ARN (status links are signed with it),
    BOT_CHECK_ENFORCED, SITE_WAF_SECRET, REQUEST_GUARD_TABLE_NAME,
    MARKETING_TABLE_NAME (discount codes; unset = codes are refused)

Full details: docs/ORDERS.md
"""

import json
import logging
import os
import time
from datetime import timedelta

from botocore.exceptions import BotoCoreError, ClientError

from shared import consent, dynamo, feature_hooks, http, manage_link, marketing, order_payments, payment_domains
from shared import payment_methods
from shared import request_guard
from shared import site
from shared import marketing_offer as offer
from shared import bot_check, tenant
from shared import orders as o
from shared import reservations as r
from shared import stripe_client as stripe

logger = logging.getLogger()
logger.setLevel(logging.INFO)

_PATH = "/order"
_FIELDS = {"locationId", "mode", "tableCode", "items", "name", "phone", "email", "notes",
           "language", "acceptTerms", "turnstileToken", "attribution", "discountCode", "marketingOptIn",
           "embedded", "marketingConsent", "giftCardCode", "pickupAt", "requestId", "replacesOrderId", "replacesOrderToken"}
MIN_CHARGE_ORE = 300        # Stripe's smallest card charge in SEK
IP_LIMIT = (10, 10 * 60)
CONTACT_LIMIT = (10, 60 * 60)
_NOTES_MAX = 300
_REVERSE_AGAIN_WITHIN = 5   # seconds: a slower failure was a timeout, and a second one would outlast the function
_LEASE_SECONDS = 60         # longer than the function can run (28 s)


def marketing_table():
    return os.environ.get("MARKETING_TABLE_NAME")


def _guard(event, guest, now):
    ip = http.source_ip(event)
    request_guard.check([("order-ip", ip, *IP_LIMIT)], now)
    bot_check.verify(event, "order")
    return request_guard.check([
        ("order-phone", guest["customerPhone"], *CONTACT_LIMIT),
        ("order-email", guest["customerEmail"], *CONTACT_LIMIT),
    ], now)


class TableOrderingOff(Exception):
    """mode "table" or a tableCode: QR ordering at the table is off."""


class InProgress(Exception):
    """The same requestId is being placed by another POST right now."""


def _guest(data):
    guest = r.validate_guest({k: data.get(k) for k in ("name", "email", "phone", "language")
                              if data.get(k) is not None}, require_contact=True)
    notes = data.get("notes")
    if notes not in (None, ""):
        if not isinstance(notes, str):
            raise ValueError("notes must be a string")
        notes = notes.strip()
        if len(notes) > _NOTES_MAX:
            raise ValueError(f"notes may be at most {_NOTES_MAX} characters")
    return {**guest, "notes": notes or None}


def _create(event):
    data = http.body(event, allowed=_FIELDS)
    if data.get("mode") == o.TABLE or data.get("tableCode") not in (None, ""):
        raise TableOrderingOff
    location_id = data.get("locationId")
    if not isinstance(location_id, str) or not location_id.strip() or "#" in location_id \
            or len(location_id) > 128:
        raise ValueError("locationId is invalid")
    ctx = tenant.for_public(location_id, feature="ordering")
    mode = data.get("mode")
    if mode not in o.MODES:
        raise ValueError("mode must be pickup")
    if data.get("acceptTerms") is not True:
        raise ValueError("acceptTerms must be true")
    wanted = o.validate_lines(data.get("items"))
    guest = _guest(data)
    attribution = marketing.validate_attribution(data.get("attribution"))
    if attribution:
        guest["attribution"] = attribution
    opt_in = data.get("marketingOptIn", False)
    if not isinstance(opt_in, bool):
        raise ValueError("marketingOptIn must be true or false")
    # Marketing consent: voluntary, never needed for the order (shared/consent.py).
    ticked = consent.parse_request(data.get("marketingConsent"), email=guest.get("customerEmail"),
                                   phone=guest.get("customerPhone"), legacy_opt_in=opt_in, source="order")
    guest["orderMarketingOptIn"] = bool(ticked and consent.EMAIL in ticked[1])
    if data.get("discountCode") not in (None, "") and not isinstance(data.get("discountCode"), str):
        raise ValueError("discountCode must be text")
    if not isinstance(data.get("embedded", False), bool):
        raise ValueError("embedded must be true or false")
    if data.get("giftCardCode") not in (None, ""):
        if not isinstance(data["giftCardCode"], str) or len(data["giftCardCode"]) > 64:
            raise ValueError("giftCardCode must be text")
        if not ((ctx.tenant.get("entitlements") or {}).get("features") or {}).get("giftCards"):
            raise ValueError("gift_cards_off")
    if data.get("requestId") is not None and not o.valid_order_id(data["requestId"]):
        raise ValueError("requestId must be 32 lowercase hex characters")
    if data.get("replacesOrderId") is not None or data.get("replacesOrderToken") is not None:
        if not o.valid_order_id(data.get("replacesOrderId")) or not isinstance(data.get("replacesOrderToken"), str):
            raise ValueError("replacesOrderId needs the order's id and its replacesOrderToken")
    now = o.now_utc()

    counted = _guard(event, guest, now)
    try:
        if data.get("requestId"):
            response, repeated = _place_once(ctx, location_id, mode, data, wanted, guest, now)
            if repeated:
                return response
        else:
            response = _place(ctx, location_id, mode, data, wanted, guest, now, o.new_id())
    except Exception:
        request_guard.refund(counted)
        raise
    consent.record_from_form(ctx.tenant, ctx.tenant_id, parsed=ticked, email=guest.get("customerEmail"),
                             phone=guest.get("customerPhone"), location_id=location_id, source="order",
                             ref=consent.ref_from_response(response, "orderId"))
    return response


def _place_once(ctx, location_id, mode, data, wanted, guest, now):
    """(response, repeated): the order of this requestId, placed now or by an earlier POST."""
    order_id = o.request_order_id(ctx.tenant_id, location_id, data["requestId"])
    digest = o.request_hash([mode, wanted, {k: v for k, v in guest.items()
                                            if k not in ("attribution", "orderMarketingOptIn")},
                             data.get("discountCode") or None, data.get("giftCardCode") or None,
                             data.get("embedded") is True,
                             *([data["pickupAt"]] if data.get("pickupAt") is not None else [])])
    lease = o.request_key(location_id, order_id)
    seconds = int(now.timestamp())
    table = dynamo.table(o.order_table())
    try:
        table.update_item(Key=lease, UpdateExpression="SET leasedUntil = :until, #ttl = :ttl",
                          ConditionExpression="attribute_not_exists(leasedUntil) OR leasedUntil < :now",
                          ExpressionAttributeNames={"#ttl": "ttl"},
                          ExpressionAttributeValues={":until": seconds + _LEASE_SECONDS, ":now": seconds,
                                                     ":ttl": seconds + 86400})
    except ClientError as exc:
        if dynamo.conditional_failed(exc):
            raise InProgress from None
        raise
    try:
        try:
            stored = o.load(location_id, order_id)
        except o.NotFound:
            return _place(ctx, location_id, mode, data, wanted, guest, now, order_id, digest), False
        return _repeat(stored, digest, now, embedded=data.get("embedded") is True), True
    finally:
        try:
            table.update_item(Key=lease, UpdateExpression="SET leasedUntil = :zero",
                              ExpressionAttributeValues={":zero": 0})
        except (BotoCoreError, ClientError):
            logger.warning(json.dumps({"order": "lease_not_released", "orderId": order_id}))


def _repeat(item, digest, now, *, embedded):
    """The answer the first POST of this order got (or would have got)."""
    if item.get("status") == o.FAILED:
        _repair_failed(item, now)
    if item.get("requestHash") != digest or item.get("status") in (o.FAILED, o.CANCELLED):
        raise o.Closed("changed_retry")
    if item.get("status") != o.PENDING_PAYMENT:
        return _created(item, charged=0)
    if not item.get("checkoutSessionId"):
        # Only the lease holder gets here, so the POST that wrote it died before the guest had a checkout.
        failed = order_payments.settle_failed(item, now, "system", "checkout_rejected")
        _reverse_unretried(failed or item, now)
        raise o.Closed("changed_retry")
    session = order_payments.retrieve_session(item) or {}
    if session.get("status") == "complete":
        return _created(item, charged=0)  # paid, or Swish/Klarna still deciding: the status page follows it
    if session.get("status") != "open":
        raise o.Closed("changed_retry")
    return _created(item, session, embedded=embedded)


def _place(ctx, location_id, mode, data, wanted, guest, now, order_id, digest=None):
    pickup_at = None
    if data.get("pickupAt") is None:
        policy = o.require_open(ctx.location, ctx.tenant, mode, now)
    else:
        pickup_at = o.require_pickup_time(ctx.location, ctx.tenant, mode, data["pickupAt"], now)
        policy = o.policy_of(ctx.location)
    account = o.stripe_account(ctx.tenant, ctx.location)
    local_date = o.local_now(ctx.location, now).date()
    lines, total = o.price_lines(location_id, wanted, mode, local_date,
                                 timezone_name=ctx.location.get("timezone"), at=pickup_at)

    base, slug = site.base(ctx.tenant_id, ctx.tenant)
    if not base:
        raise o.Closed("ordering_no_site")

    if data.get("replacesOrderId"):
        _release_replaced(ctx.tenant_id, location_id, data["replacesOrderId"], data["replacesOrderToken"], now)
    # After the replaced order gave its place back, before anything is reserved.
    slot = o.require_slot(ctx.location, policy, pickup_at, now)
    discount = None
    raw_code = data.get("discountCode")
    if raw_code:
        features = (ctx.tenant.get("entitlements") or {}).get("features") or {}
        if not features.get("marketing") or not marketing_table():
            raise o.Closed("discount_invalid")
        codes = dynamo.table(marketing_table())
        email = guest["customerEmail"]
        try:
            try:
                terms = offer.reserve_code(codes, ctx.tenant_id, raw_code, order_id, location_id, email, total, now)
            except offer.CodeHeld as held:
                previous = held.item.get("orderId")
                if not _hold_released(held.item.get("holdLocationId"), previous, email, now):
                    raise offer.CodeRefused("discount_used") from None
                terms = offer.reserve_code(codes, ctx.tenant_id, raw_code, order_id, location_id, email, total, now,
                                           takeover_from=previous)
        except offer.CodeRefused as exc:
            raise o.Closed(exc.code) from None
        lines, discounted, saved = offer.apply_discount(lines, int(terms["percent"]))
        discount = {"code": terms["code"], "percent": int(terms["percent"]), "amount": saved, "subtotal": total}
        if discounted < MIN_CHARGE_ORE:
            offer.release_code(codes, ctx.tenant_id, terms["code"], order_id)
            raise o.Closed("discount_min_order")
        total = discounted
    gift = None
    try:
        if data.get("giftCardCode"):
            gift = _reserve_gift_card(ctx, location_id, order_id, data["giftCardCode"], total)
        return _write_and_checkout(ctx, location_id, mode, guest, policy, account, local_date, lines, total,
                                   discount, base, slug, order_id, now,
                                   embedded=data.get("embedded") is True, gift=gift, digest=digest,
                                   pickup_at=pickup_at, slot=slot)
    except Exception:
        if discount:
            offer.release_code(dynamo.table(marketing_table()), ctx.tenant_id, discount["code"], order_id)
        if gift:
            answer = _reverse_gift_card(ctx.tenant_id, location_id, order_id)
            if answer:
                _note_given_back(o.order_key(location_id, local_date.isoformat(), order_id), answer, now)
        raise


def _gift_card_answer(tenant_id, payload):
    # Only reached with giftCards on (checked in _create), so the target is entitled.
    answer = feature_hooks.call("checkout.giftcard", {"tenantId": tenant_id, **payload},
                                targets=["gift-cards"]).get("gift-cards")
    if answer is None:  # gift cards on, but the feature isn't deployed
        raise feature_hooks.HookFailed("gift-cards")
    return answer


def _reserve_gift_card(ctx, location_id, order_id, code, total):
    """{cardId, last4, debitedOre} reserved for this order, or raises Closed
    (409) with the feature's code."""
    try:
        answer = _gift_card_answer(ctx.tenant_id, {"op": "reserve", "locationId": location_id, "orderId": order_id,
                                                   "code": code, "totalOre": total})
    except feature_hooks.HookFailed:
        # The debit may be made with only its answer lost; without one this reverses nothing.
        _reverse_gift_card(ctx.tenant_id, location_id, order_id)
        raise
    if not answer["ok"]:
        raise o.Closed(str(answer.get("code") or "gift_card_refused"))
    gift = {"cardId": answer["cardId"], "last4": answer["cardLast4"], "debitedOre": int(answer["debitedOre"])}
    rest = total - gift["debitedOre"]
    if gift["debitedOre"] <= 0 or rest < 0 or 0 < rest < MIN_CHARGE_ORE:
        _reverse_gift_card(ctx.tenant_id, location_id, order_id)
        raise o.Closed("gift_card_min_order")
    return gift


def _give_back(order_id, reverse):
    """Runs a reversal that no job or Stripe event repeats. Tried twice (the credit's id is per order, so it is
    made once). The logged reverse_failed raises the gift-card-reverse-failed alarm: the card may still be
    debited for an order that does not exist."""
    started = time.monotonic()
    try:
        return reverse()
    except feature_hooks.HookFailed as exc:
        failure = exc
    if time.monotonic() - started < _REVERSE_AGAIN_WITHIN:
        try:
            return reverse()
        except feature_hooks.HookFailed as exc:
            failure = exc
    logger.error(json.dumps({"giftCard": "reverse_failed", "orderId": order_id,
                             "code": getattr(failure, "code", None) or "hook_failed"}))
    raise failure


def _reverse_gift_card(tenant_id, location_id, order_id):
    """Gives a reserved amount back. Best effort: the error that ended the order is the one the guest gets.
    Returns the feature's answer, None when it failed."""
    def reverse():
        answer = _gift_card_answer(tenant_id, {"op": "reverse", "locationId": location_id, "orderId": order_id})
        if not answer["ok"]:
            refused = feature_hooks.HookFailed("gift-cards")
            refused.code = answer.get("code")
            raise refused
        return answer
    try:
        return _give_back(order_id, reverse)
    except feature_hooks.HookFailed:
        return None  # logged


def _note_given_back(key, answer, now):
    """Marks the order, if it was written, so a repeat does not reverse again (and raise a false alarm)."""
    try:
        dynamo.table(o.order_table()).update_item(
            Key=key,
            UpdateExpression="SET giftCard.reversedAt = :now, giftCard.reversedOre = :ore",
            ConditionExpression="attribute_exists(giftCard) AND attribute_not_exists(giftCard.reversedAt) "
                                "AND #s IN (:failed, :pending)",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":now": o.iso(now), ":ore": int(answer.get("reversedOre") or 0),
                                       ":failed": o.FAILED, ":pending": o.PENDING_PAYMENT})
    except (BotoCoreError, ClientError) as exc:
        if not dynamo.conditional_failed(exc):  # the card has its money; a repeat reverses nothing more
            logger.warning(json.dumps({"giftCard": "reversal_not_noted", "order": key["SK"]}))


def _reverse_unretried(item, now):
    """For a failed order that never had a checkout, so no Stripe event gives its gift card part back later."""
    _give_back(item["orderId"], lambda: order_payments.reverse_gift_card(item, now))


def _repair_failed(item, now):
    """A failed order posted again: gives back a gift card part that is still debited. Never blocks the answer
    (changed_retry), so the guest can go on with a new order."""
    try:
        if item.get("failureReason") == "checkout_rejected":
            _reverse_unretried(item, now)
        else:
            order_payments.reverse_gift_card(item, now)
    except feature_hooks.HookFailed:
        pass  # logged, or Stripe's event for the checkout tries again


def _hold_released(location_id, order_id, email, now):
    """Another order holds the code. It may be taken over only when that
    order can never be paid: gone, failed or cancelled; never given a
    checkout before its checkout time ran out (failed here); or still waiting
    for payment by the same guest (back from Stripe to change the cart),
    whose checkout is then expired first so it can't be paid as well."""
    try:
        previous = o.load(location_id, order_id) if location_id else None
    except o.NotFound:
        previous = None
    if previous is None or previous.get("status") in (o.FAILED, o.CANCELLED):
        return True
    if previous.get("status") != o.PENDING_PAYMENT:
        return False
    if not previous.get("checkoutSessionId"):
        if o.awaiting_payment(previous, now):
            return False  # its request may still be on the way to Stripe
        failed = order_payments.settle_failed(previous, now, "system", "checkout_rejected")
        if failed:
            _reverse_unretried(failed, now)
        return failed is not None
    if offer.canonical_email(previous.get("customerEmail")) != offer.canonical_email(email):
        return False
    return _expire_unpaid(previous, now) == "expired"


def _expire_unpaid(previous, now):
    """Ends an unpaid order's checkout so it can never be paid, fails the order and gives its gift card part
    back. Returns the Checkout Session's status; anything but "expired" released nothing."""
    try:
        session = stripe.request("POST", f"/v1/checkout/sessions/{previous['checkoutSessionId']}/expire",
                                 account=previous["stripeAccountId"])
    except stripe.StripeError:
        session = order_payments.retrieve_session(previous)  # already completed or expired
    status = (session or {}).get("status")
    if status == "expired":
        failed = order_payments.settle_failed(previous, now, "guest", "replaced_by_new_order")
        order_payments.reverse_gift_card(failed or o.load(previous["locationId"], previous["orderId"]), now)
    return status


def _release_replaced(tenant_id, location_id, order_id, token, now):
    """The guest went back from the payment step: the abandoned order must not keep the gift card (or be paid
    as well). Its own status token proves it is this guest's order."""
    try:
        previous = o.load(location_id, order_id)
    except o.NotFound:
        return
    if previous.get("tenantId") != tenant_id or not o.token_matches(previous, token):
        logger.warning(json.dumps({"order": "replaces_ignored", "orderId": order_id}))
        return
    if previous.get("status") in (o.CONFIRMED, o.PREPARING, o.READY, o.COMPLETED):
        raise o.Closed("previous_order_paid")
    if previous.get("status") == o.FAILED:
        order_payments.reverse_gift_card(previous, now)  # a no-op once it was given back
        return
    if previous.get("status") != o.PENDING_PAYMENT or not previous.get("checkoutSessionId"):
        return
    status = _expire_unpaid(previous, now)
    if status == "complete":
        raise o.Closed("previous_order_paid")
    if status != "expired":
        raise stripe.StripeUnavailable("the previous checkout could not be ended")


def _write_and_checkout(ctx, location_id, mode, guest, policy, account, local_date, lines, total, discount,
                        base, slug, order_id, now, *, slot, embedded=False, gift=None, digest=None,
                        pickup_at=None):
    date_str = local_date.isoformat()
    item = {
        **o.order_key(location_id, date_str, order_id),
        "orderId": order_id,
        "tenantId": ctx.tenant_id,
        "locationId": location_id,
        "date": date_str,
        "timezone": ctx.location.get("timezone") or "Europe/Stockholm",
        "mode": mode,
        "tableId": None,        # pickup and delivery: no table (past table orders keep theirs)
        "tableLabel": None,
        "lines": lines,
        "totalAmount": total,
        "vat": o.vat_breakdown(lines),
        "currency": o.CURRENCY,
        **({"discount": discount} if discount else {}),
        **({"giftCard": gift} if gift else {}),
        **{k: v for k, v in guest.items() if v is not None and k not in ("marketingOptIn", "orderMarketingOptIn")},
        **({"marketingOptIn": True} if guest.get("orderMarketingOptIn") else {}),
        "prepMinutes": policy["prepMinutes"],
        **({"pickupAt": o.iso(pickup_at)} if pickup_at else {}),
        "slotAt": o.iso(slot),
        "status": o.PENDING_PAYMENT,
        "paymentStatus": o.PAY_PROCESSING,
        "stripeAccountId": account,
        "termsAcceptedAt": o.iso(now),
        "createdAt": o.iso(now),
        "updatedAt": o.iso(now),
        "version": 1,
        **({"requestHash": digest} if digest else {}),
        "history": [o.history_entry("created", "guest", now, status=o.PENDING_PAYMENT, mode=mode)],
        "ttl": int((now + timedelta(minutes=o.PENDING_TTL_MINUTES)).timestamp()),
    }
    # Signed before anything is written: a missing key fails the request
    # instead of leaving an order the guest can't follow.
    o.status_token(item)
    pointer = {**o.pointer_key(location_id, order_id), "orderId": order_id, "date": date_str,
               "tenantId": ctx.tenant_id}
    o.place_order(item, pointer, policy.get("maxPerSlot"))

    charge = total - (gift or {}).get("debitedOre", 0)
    if gift and charge == 0:
        order_payments.settle_paid(item, {}, now, "guest", method="giftcard")
        logger.info(json.dumps({"order": "created", "orderId": order_id, "tenantId": ctx.tenant_id,
                                "mode": mode, "total": total, "giftCard": True}))
        return _created(item, charged=0)
    if embedded:
        payment_domains.ensure(account, lambda: site.hosts(ctx.tenant_id, ctx.tenant))
    status_page = site.page(base, slug, f"/bestallning/{location_id}/{order_id}")
    cancel_page = site.page(base, slug, "/bestall") + ("&" if slug else "?") + f"avbruten={order_id}"
    # With a gift card Stripe charges the rest as one line (the order keeps its dishes).
    checkout_item = {**item, "lines": [{"name": f"Beställning, presentkort ****{gift['last4']} avdraget",
                                        "unitPrice": charge, "quantity": 1}]} if gift else item
    try:
        session = order_payments.create_checkout(checkout_item, account, status_page, cancel_page, now,
                                                 embedded=embedded)
        dynamo.table(o.order_table()).update_item(
            Key=o.order_key(location_id, date_str, order_id),
            UpdateExpression="SET checkoutSessionId = :id",
            ConditionExpression="attribute_exists(PK)",
            ExpressionAttributeValues={":id": session["id"]},
        )
    except (stripe.StripeError, stripe.StripeUnavailable, BotoCoreError, ClientError) as exc:
        # The guest never got this checkout, so the order can't be paid: failed now, not left pending.
        logger.error(json.dumps({"checkout": "rejected", "orderId": order_id, "code": getattr(exc, "code", None),
                                 "message": str(exc)}))
        order_payments.settle_failed(item, now, "system", "checkout_rejected")
        raise
    logger.info(json.dumps({"order": "created", "orderId": order_id, "tenantId": ctx.tenant_id,
                            "mode": mode, "total": total}))
    return _created(item, session, embedded=embedded)


def _created(item, session=None, *, embedded=False, charged=None):
    """201 for an order: how to pay for it (session), or charged=0 when there is nothing left to pay."""
    gift = item.get("giftCard")
    out = {"orderId": item["orderId"], "locationId": item["locationId"]}
    if session:
        charged = order_payments.charged_amount(item) if gift else None
        out.update({"clientSecret": session["client_secret"], "stripeAccount": item["stripeAccountId"]}
                   if embedded else {"checkoutUrl": session["url"]})
        methods = payment_methods.offered(session)
        if methods is not None:
            out["methods"] = methods  # the allowed methods this session offers (shared/payment_methods.py)
    out.update(statusToken=o.status_token(item), totalAmount=item["totalAmount"])
    if gift:
        out["giftCard"] = {"last4": gift["last4"], "debitedOre": gift["debitedOre"]}
    if charged is not None:
        out["chargedAmount"] = charged
    return http.respond(201, out)


def _refused(status, error):
    """One log line per refused order: the error code only - no guest data
    (validation messages name the field, never its value)."""
    logger.warning("order refused: %s %s", status, str(error)[:200])


def handler(event, context):
    method, path = http.route(event)
    if path != _PATH:
        return http.error(404, "not found")
    if method != "POST":
        return http.respond(405, {"error": "method not allowed"}, {"Allow": "POST"})
    try:
        return _create(event)
    except TableOrderingOff:
        _refused(410, o.TABLE_ORDERING_OFF)
        return o.table_ordering_off()
    except tenant.TenantError as exc:
        _refused(exc.status, exc.error)
        return exc.response()
    except request_guard.Limited as exc:
        _refused(429, "too_many_requests")
        return http.respond(429, {"error": "too_many_requests"}, {"Retry-After": str(exc.retry_after)})
    except bot_check.Unavailable:
        _refused(503, "verification_unavailable")
        return http.error(503, "verification_unavailable")
    except InProgress:
        _refused(503, "order_in_progress")
        return http.respond(503, {"error": "order_in_progress"}, {"Retry-After": "2"})
    except o.Closed as exc:
        _refused(409, exc.code)
        return http.error(409, exc.code)
    except (stripe.StripeError, stripe.StripeUnavailable):
        logger.warning("order refused: 503 payment_unavailable", exc_info=True)
        return http.error(503, "payment_unavailable")
    except ValueError as exc:
        _refused(400, str(exc))
        return http.error(400, str(exc))
    except feature_hooks.HookFailed:
        logger.error("order refused: 503 gift_card_unavailable")
        return http.error(503, "gift_card_unavailable")
    except (BotoCoreError, ClientError, manage_link.LinkKeyUnavailable):
        logger.exception("order service unavailable")
        return http.error(503, "order service unavailable")
