"""Card guarantee for table bookings: the location's policy, the card-on-file
SetupIntent at booking and the off-session fee charges afterwards.

Policy (location item, `guarantee`, edited by the owner):
    enabled                  bool
    minPartySize             card required from this party size (1 = always)
    noShowFeePerPerson       kr per guest when staff mark a guaranteed no-show
    lateCancelFeePerPerson   kr per guest when the guest cancels inside the cutoff
    cancelCutoffHours        hours before the start after which cancelling costs

The policy applies only when the tenant's Stripe account can take charges.
At booking the fees are SNAPSHOTTED on the reservation (`guarantee`): the
amounts and cutoff the guest accepted are what may be charged later, even
if the owner changes the policy.

Stripe (Connect, direct charges on the restaurant's account):
    booking   Customer + SetupIntent (usage off_session, card) - 0 kr; the
              guest confirms it with the embedded Payment Element (3-D Secure
              happens then, while present)
    confirm   SetupIntent succeeded -> reservation pending -> reserved,
              payment method stored (shared by POST .../confirm and the
              setup_intent.succeeded webhook - whichever comes first)
    charge    PaymentIntent off_session + confirm, idempotency key
              <kind>-<reservationId>-<attempt>: a retried request never
              charges twice; a deliberate retry after a decline is a new
              attempt. The attempt is in the metadata too, so the webhook can
              repair a fee recorded as failed that Stripe did take
    refund    Owner refund of (part of) the fee's PaymentIntent, key
              refund-<reservationId>-<n> (shared/refunds.py: reserved,
              capped, recorded once, agrees with charge.refunded)

Reservation attributes: guarantee (snapshot), stripeAccountId,
stripeCustomerId, setupIntentId, stripePaymentMethodId, payment = {kind,
status, amount, attempt, paymentIntentId, error, chargedAt, refundedAmount}.
"""

import time
from datetime import timedelta
from decimal import Decimal

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from shared import dynamo, payment_methods, refunds, retention, sms
from shared import reservations as r
from shared import stripe_client as stripe

CURRENCY = "sek"
MAX_FEE_PER_PERSON = 5000
MAX_CUTOFF_HOURS = 168
PENDING_MINUTES = 20
# A phone booking (source "phone": the AI phone agent, or staff who take the
# call, the same window): the guest gets an SMS link to a Stripe-hosted
# Checkout page (mode setup) and has this long to add the card. Stripe needs
# a Checkout Session to live at least 30 minutes, so the page closes
# CHECKOUT_MARGIN after the window the guest is told, and the booking (its
# tables) is held CHECKOUT_MARGIN after the page closes: a card added in the
# last second still finds its booking.
PHONE_PENDING_MINUTES = 30
CHECKOUT_MARGIN = timedelta(minutes=1)
# A staff phone booking asks for the card only when the hold ends at least
# this long before the start (so it starts 47 minutes ahead or later): a
# pending hold must never lapse while the guest sits at the table.
PHONE_LINK_MIN_LEAD = timedelta(minutes=15)
# The card link SMS of one booking on its counter (guaranteeLink.sends):
# at most this many, the first one included (the AI agent's own resend
# during its call is not counted); a resend only while this many minutes
# of the window are left.
MAX_LINK_SMS = 3
RESEND_MIN_MINUTES = 3
# A fee Stripe could not answer for is sent again with the same idempotency
# key for this long; Stripe forgets a key after 24 hours.
FEE_RETRY = timedelta(hours=23)
# A charge younger than this may still be running where it was started, and
# retry_fees stops asking after this long: the job has other work to do.
FEE_RUNNING = timedelta(minutes=2)
FEE_RETRY_SECONDS = 5

# payment.status
PAY_PENDING = "pending"          # charge started / outcome unknown - retry is safe
PAY_PROCESSING = "processing"    # Stripe is processing; the webhook settles it
PAY_SUCCEEDED = "succeeded"
PAY_FAILED = "failed"
PAY_REFUNDED = "refunded"

KIND_NO_SHOW = "no_show"
KIND_LATE_CANCEL = "late_cancel"
_FINAL_STATUS = {
    (KIND_NO_SHOW, True): r.NO_SHOW_CHARGED,
    (KIND_NO_SHOW, False): r.NO_SHOW_CHARGE_FAILED,
    (KIND_LATE_CANCEL, True): r.CANCELLED_CHARGED,
    (KIND_LATE_CANCEL, False): r.CANCELLED_CHARGE_FAILED,
}
_BASE_STATUS = {KIND_NO_SHOW: r.NO_SHOW, KIND_LATE_CANCEL: r.CANCELLED_BY_GUEST}


# --- policy -------------------------------------------------------------------------

def _int(value, low, high, field):
    if isinstance(value, bool):
        raise ValueError(f"guarantee.{field} must be a whole number")
    if isinstance(value, Decimal):
        if value != value.to_integral_value():
            raise ValueError(f"guarantee.{field} must be a whole number")
        value = int(value)
    if not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"guarantee.{field} must be a whole number between {low} and {high}")
    return value


def validate_policy(raw):
    """Owner input -> stored policy (raises ValueError). None removes it."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("guarantee must be an object")
    allowed = {"enabled", "minPartySize", "noShowFeePerPerson", "lateCancelFeePerPerson",
               "cancelCutoffHours"}
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ValueError(f"unsupported guarantee fields: {', '.join(unknown)}")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("guarantee.enabled must be true or false")
    policy = {
        "enabled": enabled,
        "minPartySize": _int(raw.get("minPartySize", 1), 1, r.MAX_PARTY_SIZE, "minPartySize"),
        "noShowFeePerPerson": _int(raw.get("noShowFeePerPerson", 0), 0, MAX_FEE_PER_PERSON,
                                   "noShowFeePerPerson"),
        "lateCancelFeePerPerson": _int(raw.get("lateCancelFeePerPerson", 0), 0, MAX_FEE_PER_PERSON,
                                       "lateCancelFeePerPerson"),
        "cancelCutoffHours": _int(raw.get("cancelCutoffHours", 24), 0, MAX_CUTOFF_HOURS,
                                  "cancelCutoffHours"),
    }
    if enabled and not (policy["noShowFeePerPerson"] or policy["lateCancelFeePerPerson"]):
        raise ValueError("an enabled guarantee needs a no-show or late-cancellation fee")
    return policy


def policy_of(location):
    """The location's policy, or None when off / missing / unreadable."""
    try:
        policy = validate_policy((location or {}).get("guarantee"))
    except ValueError:
        return None
    return policy if policy and policy["enabled"] else None


def stripe_account(tenant_row, location=None):
    """The connected account fees go to: the location's own account (a
    separate company in the group) or the tenant's when it can take
    charges. None = no card guarantee possible."""
    own = (location or {}).get("stripeAccountId")
    if isinstance(own, str) and own.startswith("acct_"):
        return own
    stripe_state = (tenant_row or {}).get("stripe") or {}
    account = stripe_state.get("accountId")
    if isinstance(account, str) and account.startswith("acct_") and stripe_state.get("chargesEnabled"):
        return account
    return None


def public_policy(location, tenant_row):
    """What the booking site shows before the guest books (None = no card needed)."""
    policy = policy_of(location)
    if not policy or not stripe_account(tenant_row, location):
        return None
    return {k: policy[k] for k in ("minPartySize", "noShowFeePerPerson", "lateCancelFeePerPerson",
                                   "cancelCutoffHours")}


def required(location, tenant_row, party_size):
    policy = policy_of(location)
    return bool(policy and stripe_account(tenant_row, location) and party_size >= policy["minPartySize"])


def snapshot(location, party_size):
    """The fees the guest accepts at booking, in öre (Stripe's minor unit)."""
    policy = policy_of(location)
    return {
        "currency": CURRENCY,
        "noShowFee": policy["noShowFeePerPerson"] * party_size * 100,
        "lateCancelFee": policy["lateCancelFeePerPerson"] * party_size * 100,
        "noShowFeePerPerson": policy["noShowFeePerPerson"],
        "lateCancelFeePerPerson": policy["lateCancelFeePerPerson"],
        "cancelCutoffHours": policy["cancelCutoffHours"],
    }


def _per_person_ore(snap, party_size, total_key, per_person_key):
    """Öre per guest of a stored snapshot: its per-person kronor, else the
    stored total divided by the party it was made for."""
    per_person = snap.get(per_person_key)
    if per_person is not None:
        return int(per_person) * 100
    return int(snap.get(total_key) or 0) // max(int(party_size or 1), 1)


def restamp(item, party_size):
    """The booking's snapshot for another party size (staff changed it): the
    SAME per-person amounts and cutoff the guest accepted, times the new
    party. Never reads the live policy. Used in the same version-guarded
    write that changes the party; the card stays."""
    snap = item["guarantee"]
    old = int(item.get("partySize") or 1)
    out = dict(snap)
    for total_key, per_person_key in (("noShowFee", "noShowFeePerPerson"),
                                      ("lateCancelFee", "lateCancelFeePerPerson")):
        ore = _per_person_ore(snap, old, total_key, per_person_key)
        out[total_key] = ore * party_size
        if per_person_key not in out and ore % 100 == 0:
            out[per_person_key] = ore // 100
    return out


def card_needed(location, party_size, since):
    """item.cardNeeded: a booking that grew past the card threshold has no
    card yet; the amounts that WILL apply once it has one (the live policy,
    as snapshot() would stamp it for this party)."""
    snap = snapshot(location, party_size)
    return {"since": since, "partySize": party_size, "noShowFee": snap["noShowFee"],
            "lateCancelFee": snap["lateCancelFee"], "currency": snap["currency"],
            "cutoffHours": snap["cancelCutoffHours"],
            "noShowFeePerPerson": snap["noShowFeePerPerson"],
            "lateCancelFeePerPerson": snap["lateCancelFeePerPerson"]}


def is_guaranteed(item):
    return bool(item.get("stripePaymentMethodId") and item.get("stripeCustomerId")
                and item.get("stripeAccountId") and isinstance(item.get("guarantee"), dict))


def late_cancel_fee(item, now):
    """Öre the guest would be charged for cancelling now (0 = free)."""
    if not is_guaranteed(item):
        return 0
    snap = item["guarantee"]
    fee = int(snap.get("lateCancelFee") or 0)
    if not fee:
        return 0
    cutoff = r.parse_iso(item["bookedFor"]) - timedelta(hours=int(snap.get("cancelCutoffHours") or 0))
    return fee if now >= cutoff else 0


def free_cancel_until(item):
    """ISO UTC instant until which cancelling is free (None = no late-cancel fee)."""
    snap = item.get("guarantee") if isinstance(item.get("guarantee"), dict) else {}
    if not int(snap.get("lateCancelFee") or 0) or not int(snap.get("cancelCutoffHours") or 0):
        return None
    cutoff = r.parse_iso(item["bookedFor"]) - timedelta(hours=int(snap.get("cancelCutoffHours") or 0))
    return r.iso(cutoff)


def no_show_fee(item):
    if not is_guaranteed(item):
        return 0
    return int(item["guarantee"].get("noShowFee") or 0)


# --- pending holds ---------------------------------------------------------------------
#
# A pending booking (card not confirmed yet) holds its tables for
# PENDING_MINUTES. A marker row LOCATION#<l> / PENDING#<expiresAt>#<id> lets
# the sweep (reservation-reminders) find the expired ones with one Query per
# location instead of reading every future booking. Confirming or cancelling
# deletes the marker in the same transaction.

def marker_key(location_id, expires_iso, reservation_id):
    return {"PK": r.location_pk(location_id), "SK": f"PENDING#{expires_iso}#{reservation_id}"}


def marker_put(item):
    return {
        "Put": {
            "TableName": r.reservation_table(),
            "Item": r.serialize({
                **marker_key(item["locationId"], item["pendingExpiresAt"], item["reservationId"]),
                "reservationId": item["reservationId"], "date": item["date"],
                "tenantId": item["tenantId"], "ttl": int(r.parse_iso(item["pendingExpiresAt"]).timestamp()) + 86400,
            }),
            "ConditionExpression": "attribute_not_exists(PK)",
        }
    }


def marker_delete_ops(item):
    if not item.get("pendingExpiresAt"):
        return []
    return [{"Delete": {
        "TableName": r.reservation_table(),
        "Key": r.serialize(marker_key(item["locationId"], item["pendingExpiresAt"], item["reservationId"])),
    }}]


def expire_items(item, now, *, action="expired", actor="system"):
    """Transaction items: a pending booking whose card was never confirmed,
    or a table hold that ran out / was let go -> expired, its tables
    released, its marker gone."""
    entry = r.history_entry(action, actor, now, status=r.EXPIRED)
    return (r.release_items(item) + [{
        "Update": {
            "TableName": r.reservation_table(),
            "Key": r.serialize(r.reservation_key(item["locationId"], item["date"], item["reservationId"])),
            "UpdateExpression": ("SET #s = :expired, holdsReleased = :true, updatedAt = :now, "
                                 "updatedBy = :by, history = list_append(if_not_exists(history, :empty), :entry), "
                                 "version = if_not_exists(version, :zero) + :one REMOVE pendingExpiresAt"),
            "ConditionExpression": "#s IN (:pending, :held)",
            "ExpressionAttributeNames": {"#s": "status"},
            "ExpressionAttributeValues": r.serialize({
                ":expired": r.EXPIRED, ":pending": r.PENDING, ":held": r.HELD, ":true": True,
                ":now": r.iso(now), ":by": actor, ":entry": [entry], ":empty": [], ":zero": 0, ":one": 1,
            }),
        }
    }] + marker_delete_ops(item))


# --- Stripe: card on file ------------------------------------------------------------------

def _metadata(item):
    """What the webhook (setup_intent.succeeded) finds the booking by."""
    return {"reservationId": item["reservationId"], "locationId": item["locationId"],
            "tenantId": item["tenantId"], "date": item["date"]}


def _customer(item, account):
    return stripe.request("POST", "/v1/customers", {
        "name": item.get("customerName"),
        "email": item.get("customerEmail"),
        "phone": item.get("customerPhone"),
        "metadata": _metadata(item),
    }, account=account, idempotency_key=f"customer-{item['reservationId']}")


def start_setup(item, account, *, extra_metadata=None):
    """Customer + SetupIntent on the restaurant's account. Idempotent per
    booking. `extra_metadata`: e.g. a guest change hold's purpose and the
    booking it changes (shared/guest_change.py)."""
    rid = item["reservationId"]
    metadata = {**_metadata(item), **(extra_metadata or {})}
    customer = _customer(item, account)
    intent = stripe.request("POST", "/v1/setup_intents", {
        "customer": customer["id"],
        "usage": "off_session",
        "payment_method_types": ["card"],
        "description": f"Kortgaranti bordsbokning {item['date']} {item['startTime']}",
        "metadata": metadata,
    }, account=account, idempotency_key=f"setup-{rid}")
    return customer["id"], intent["id"], intent["client_secret"]


def _checkout_fee_text(item, lang):
    """The fees the guest accepts, shown above the button on the Checkout page."""
    from shared import messages  # local: messages is a leaf module, keep guarantee's imports small
    lines = messages.guarantee_terms(item, lang)
    return " ".join(lines)[:1200]


def start_checkout(item, account, *, return_url, lang, now, success_url=None):
    """Customer + Checkout Session (mode setup) on the restaurant's account:
    the Stripe-hosted page a phone guest opens from the SMS. The SetupIntent
    Checkout creates carries the booking's metadata, so the webhook's
    setup_intent.succeeded turns the booking reserved exactly like an online
    one. `success_url` (default `return_url`): where the guest lands after
    adding the card (the booking's manage page, which confirms it).
    Idempotent per booking. Returns (customer id, session)."""
    rid = item["reservationId"]
    customer = _customer(item, account)
    session = stripe.request("POST", "/v1/checkout/sessions", {
        "mode": "setup",
        "customer": customer["id"],
        "payment_method_types": ["card"],
        "locale": "en" if lang == "en" else "sv",
        "expires_at": int((now + timedelta(minutes=PHONE_PENDING_MINUTES) + CHECKOUT_MARGIN).timestamp()),
        "success_url": success_url or return_url,
        "cancel_url": return_url,
        "client_reference_id": rid,
        "metadata": _metadata(item),
        "setup_intent_data": {
            "description": f"Kortgaranti bordsbokning {item['date']} {item['startTime']}",
            "metadata": _metadata(item),
        },
        "custom_text": {"submit": {"message": _checkout_fee_text(item, lang)}},
    }, account=account, idempotency_key=f"checkout-{rid}")
    if not isinstance(session.get("url"), str) or not session.get("id"):
        raise stripe.StripeUnavailable("checkout session without url")
    return customer["id"], session


def phone_pending_expires(now):
    """pendingExpiresAt of a phone booking: the Checkout page closes first
    (the same window for the restaurant's own card page)."""
    return now + timedelta(minutes=PHONE_PENDING_MINUTES) + 2 * CHECKOUT_MARGIN


def phone_link_fits(now, starts_at):
    """A staff phone booking may wait for the card: its hold ends at least
    PHONE_LINK_MIN_LEAD before the start."""
    return starts_at >= phone_pending_expires(now) + PHONE_LINK_MIN_LEAD


def link_minutes_left(item, now):
    """Whole minutes the guest still has to add the card (the window the
    SMS names; 0 without a hold)."""
    expires = item.get("pendingExpiresAt")
    if not expires:
        return 0
    return max(0, int((r.parse_iso(expires) - 2 * CHECKOUT_MARGIN - now).total_seconds() // 60))


def link_view(item, now):
    """What staff see of a phone booking's card link (never the url, a
    bearer link): {by: "booqy" | "caller", sends, textedAt?, canResend}.
    None without one."""
    link = item.get("guaranteeLink")
    if not isinstance(link, dict):
        return None
    sends = int(link.get("sends") or 1)
    view = {"by": link.get("by"), "sends": sends}
    if link.get("textedAt"):
        view["textedAt"] = link["textedAt"]
    phone = item.get("customerPhone")
    # The restaurant's own number is refused by the resend itself (409
    # not_textable): a view has no location row to compare with.
    view["canResend"] = bool(item.get("status") == r.PENDING and link.get("url") and sends < MAX_LINK_SMS
                             and link_minutes_left(item, now) >= RESEND_MIN_MINUTES
                             and sms.textable(phone) and not sms.filler(phone))
    return view


def close_card_page(item, *, timeout=None):
    """Best effort, for a phone booking released before its card came: the
    Stripe Checkout Session is expired (or the site page's SetupIntent
    cancelled), so no card can be added to a booking that no longer holds
    a table. Returns "closed", "none" (nothing to close) or the error class."""
    if item.get("checkoutSessionId"):
        path = f"/v1/checkout/sessions/{item['checkoutSessionId']}/expire"
    elif item.get("setupIntentId"):
        path = f"/v1/setup_intents/{item['setupIntentId']}/cancel"
    else:
        return "none"
    try:
        stripe.request("POST", path, account=item.get("stripeAccountId"), timeout=timeout)
    except (stripe.StripeError, stripe.StripeUnavailable) as exc:
        return type(exc).__name__
    return "closed"


def forget_customer(item, *, timeout=None):
    """The booking's Stripe Customer (the guest's name, phone, email and
    saved card on the restaurant's account) is deleted: after close_card_page
    for a booking that never was, and when a guest is erased (guest-privacy).
    Safe to repeat: a customer that is already gone counts as deleted.
    Charges and refunds stay in Stripe. Returns "deleted", "none" or the
    error class; never logs personal data."""
    if not item.get("stripeCustomerId") or not item.get("stripeAccountId"):
        return "none"
    try:
        stripe.request("DELETE", f"/v1/customers/{item['stripeCustomerId']}", account=item["stripeAccountId"],
                       timeout=timeout)
    except stripe.StripeError as exc:
        return "deleted" if exc.code == "resource_missing" else type(exc).__name__
    except stripe.StripeUnavailable as exc:
        return type(exc).__name__
    return "deleted"


# What the booking keeps of its card: worthless once the customer is deleted.
CARD_FIELDS = ("stripeCustomerId", "stripePaymentMethodId", "setupIntentId", "checkoutSessionId", "guaranteeCard")
_DISPUTE_CLOSED = ("won", "lost", "warning_closed", "prevented")


def fee_open(item):
    """A fee or a fee refund is running, or a fee that failed can be charged
    again: the card and the guest's contact details are still needed."""
    payment = item.get("payment") or {}
    if payment.get("status") in (PAY_PENDING, PAY_PROCESSING) or payment.get("refundPending"):
        return True
    return item.get("status") in (r.NO_SHOW_CHARGE_FAILED, r.CANCELLED_CHARGE_FAILED) and is_guaranteed(item)


def fee_disputed(item, *, timeout=None):
    """The guest's bank is disputing the charged fee (asked at Stripe, a
    booking does not store it). Raises StripeError / StripeUnavailable."""
    payment = item.get("payment") or {}
    if payment.get("status") not in (PAY_SUCCEEDED, PAY_REFUNDED) or not payment.get("paymentIntentId"):
        return False
    found = stripe.request("GET", "/v1/disputes", {"payment_intent": payment["paymentIntentId"], "limit": 100},
                           account=item["stripeAccountId"], timeout=timeout)
    return any(d.get("status") not in _DISPUTE_CLOSED for d in (found or {}).get("data") or [])


def retrieve_setup(item):
    # payment_method expanded: the card's brand, last four and wallet
    # (Apple Pay, Google Pay) are stored for staff (guaranteeCard).
    return stripe.request("GET", f"/v1/setup_intents/{item['setupIntentId']}", {"expand": ["payment_method"]},
                          account=item["stripeAccountId"])


def with_card_details(intent, account):
    """A webhook's SetupIntent names its payment method by id only: read it
    (best effort) so the confirmation stores guaranteeCard too."""
    pm = (intent or {}).get("payment_method")
    if not isinstance(pm, str) or not pm.startswith("pm_") or not account:
        return intent
    try:
        found = stripe.request("GET", f"/v1/payment_methods/{pm}", account=account, timeout=8)
    except (stripe.StripeError, stripe.StripeUnavailable):
        return intent
    return {**intent, "payment_method": found} if isinstance(found, dict) and found.get("id") == pm else intent


def card_hold_open(item, now):
    """A pending booking with a card step (SetupIntent) whose hold has not
    run out: the guest can still add the card, even when card_step could
    not read the form from Stripe just now."""
    expires = item.get("pendingExpiresAt")
    return (item.get("status") == r.PENDING and bool(item.get("setupIntentId"))
            and bool(item.get("stripeAccountId")) and bool(expires) and r.parse_iso(expires) > now)


def card_step(item, now):
    """The card form of a pending booking for its manage page (the guest's
    GET with a valid manage token): {clientSecret, stripeAccount, expiresAt},
    the shape the online booking answers with. Read from Stripe, never
    stored. None when the booking is not pending, has no SetupIntent (a
    Checkout-page phone booking), its hold ran out, the SetupIntent is no
    longer open or Stripe cannot be asked."""
    if item.get("status") != r.PENDING or not item.get("setupIntentId") or not item.get("stripeAccountId"):
        return None
    expires = item.get("pendingExpiresAt")
    if not expires or r.parse_iso(expires) <= now:
        return None
    try:
        intent = retrieve_setup(item)
    except (stripe.StripeError, stripe.StripeUnavailable):
        return None
    secret = (intent or {}).get("client_secret")
    if (not isinstance(secret, str) or not secret or intent.get("status") in ("succeeded", "canceled")
            or not setup_matches(intent, item)):
        return None
    return {"clientSecret": secret, "stripeAccount": item["stripeAccountId"], "expiresAt": expires}


def checkout_setup(item):
    """The SetupIntent of a phone booking's completed Checkout page, else None."""
    if not item.get("checkoutSessionId"):
        return None
    session = stripe.request("GET", f"/v1/checkout/sessions/{item['checkoutSessionId']}",
                             {"expand": ["setup_intent", "setup_intent.payment_method"]},
                             account=item["stripeAccountId"])
    intent = session.get("setup_intent")
    return intent if session.get("status") == "complete" and isinstance(intent, dict) else None


def setup_matches(intent, item):
    """The SetupIntent is this booking's: the one created at booking, or for
    a phone booking (Checkout creates its SetupIntent only when the guest
    submits the page) any SetupIntent of the booking's own customer that
    carries its reservationId."""
    meta = (intent or {}).get("metadata") or {}
    own = item.get("setupIntentId")
    if own:
        same = intent.get("id") == own
    else:
        same = bool(item.get("checkoutSessionId")) and str(intent.get("id") or "").startswith("seti_")
    return (same and meta.get("reservationId") == item.get("reservationId")
            and intent.get("customer") == item.get("stripeCustomerId"))


def confirm_items(item, payment_method, now, actor, setup_intent_id=None, card=None):
    """Transaction item: pending -> reserved with the card stored + the
    guest's confirmation notice. `setup_intent_id`: a phone booking's
    Checkout SetupIntent, stored now (the booking had none). `card`: how it
    was saved (shared/payment_methods.py: card, Apple Pay, Google Pay with
    brand and last four), shown to staff as guaranteeCard."""
    entry = r.history_entry("guarantee_confirmed", actor, now, status=r.RESERVED,
                            paidWith=(card or {}).get("method"))
    expression = ("SET #s = :reserved, stripePaymentMethodId = :pm, updatedAt = :now, "
                  "updatedBy = :by, notice = :notice, "
                  "history = list_append(if_not_exists(history, :empty), :entry), "
                  "version = if_not_exists(version, :zero) + :one")
    extra_values = {}
    if card:
        expression += ", guaranteeCard = :card"
        extra_values[":card"] = card
    if setup_intent_id:
        expression += ", setupIntentId = :seti"
        condition = "#s = :pending AND attribute_not_exists(setupIntentId)"
    else:
        condition = "#s = :pending AND setupIntentId = :seti"
    return {
        "Update": {
            "TableName": r.reservation_table(),
            "Key": r.serialize(r.reservation_key(item["locationId"], item["date"], item["reservationId"])),
            "UpdateExpression": expression + " REMOVE pendingExpiresAt",
            "ConditionExpression": condition,
            "ExpressionAttributeNames": {"#s": "status"},
            "ExpressionAttributeValues": r.serialize({
                ":reserved": r.RESERVED, ":pending": r.PENDING, ":pm": payment_method,
                ":now": r.iso(now), ":by": actor, ":seti": setup_intent_id or item["setupIntentId"],
                ":notice": r.notice(r.NOTICE_CONFIRMED, now), ":entry": [entry], ":empty": [],
                ":zero": 0, ":one": 1, **extra_values,
            }),
        }
    }


def confirm_if_ready(item, now, actor, *, intent=None):
    """Pending booking whose SetupIntent succeeded -> reserved. Returns the
    (possibly updated) item; raises r.InvalidState('card_not_confirmed')
    while the guest hasn't finished, r.InvalidState('expired') if the hold
    ran out first."""
    if item["status"] in (r.RESERVED, r.ARRIVED) and isinstance(item.get("cardLink"), dict):
        # A booking that grew past the card threshold keeps its table and its
        # status: the card of its link is attached as it is (shared/card_link.py).
        from shared import card_link  # local: card_link imports this module
        return card_link.attach_if_ready(item, now, actor, intent=intent)
    if item["status"] == r.RESERVED or item["status"] not in (r.PENDING, r.EXPIRED):
        return item
    if item["status"] == r.EXPIRED:
        raise r.InvalidState("expired")
    # Started from a table hold: the hold's clock is the card step's clock -
    # once it ran out the tables may already be someone else's.
    if item.get("fromHold") and item.get("pendingExpiresAt") and r.parse_iso(item["pendingExpiresAt"]) <= now:
        raise r.InvalidState("expired")
    if intent is None and not item.get("setupIntentId"):
        # A phone booking: the SetupIntent of its Checkout page, once the
        # guest submitted it (the return page and the expiry job ask; the
        # webhook brings it).
        intent = checkout_setup(item)
        if not isinstance(intent, dict):
            raise r.InvalidState("card_not_confirmed")
    intent = intent or retrieve_setup(item)
    if not setup_matches(intent, item) or intent.get("status") != "succeeded":
        raise r.InvalidState("card_not_confirmed")
    payment_method = intent.get("payment_method")
    card = None
    if isinstance(payment_method, dict):
        card = payment_methods.from_details(payment_method)
        payment_method = payment_method.get("id")
    if not isinstance(payment_method, str):
        raise r.InvalidState("card_not_confirmed")
    adopted = None if item.get("setupIntentId") else intent["id"]
    try:
        r.transact([confirm_items(item, payment_method, now, actor, adopted, card)] + marker_delete_ops(item)
                   + (r.keep_hold_items(item) if item.get("fromHold") else []))
    except r.Conflict:
        fresh = r.load(item["locationId"], item["reservationId"])
        if fresh["status"] == r.RESERVED:
            return fresh  # the webhook (or a double click) got there first
        if fresh["status"] == r.EXPIRED:
            raise r.InvalidState("expired") from None
        raise
    done = {**item, "status": r.RESERVED, "stripePaymentMethodId": payment_method}
    if card:
        done["guaranteeCard"] = card
    if adopted:
        done["setupIntentId"] = adopted
    return done


# --- Stripe: fees -----------------------------------------------------------------------------

def _outcome_from_intent(intent):
    status = (intent or {}).get("status")
    if status == "succeeded":
        return PAY_SUCCEEDED, None
    if status == "processing":
        return PAY_PROCESSING, None
    error = (intent.get("last_payment_error") or {}) if intent else {}
    return PAY_FAILED, error.get("decline_code") or error.get("code") or status or "failed"


def charge(item, kind):
    """Off-session fee charge for `item` (whose payment.attempt is set).
    Returns (pay_status, payment_intent_id, error_code). Raises
    StripeUnavailable when the outcome is unknown (retry = same key)."""
    payment = item["payment"]
    amount = int(payment["amount"])
    rid = item["reservationId"]
    label = "Utebliven gäst" if kind == KIND_NO_SHOW else "Sen avbokning"
    try:
        intent = stripe.request("POST", "/v1/payment_intents", {
            "amount": amount,
            "currency": CURRENCY,
            "customer": item["stripeCustomerId"],
            "payment_method": item["stripePaymentMethodId"],
            "payment_method_types": ["card"],
            "off_session": True,
            "confirm": True,
            "description": f"{label} - bordsbokning {item['date']} {item['startTime']}",
            "metadata": {"reservationId": rid, "locationId": item["locationId"],
                         "tenantId": item["tenantId"], "date": item["date"], "feeKind": kind,
                         "attempt": str(int(payment.get("attempt") or 1))},
        }, account=item["stripeAccountId"],
            idempotency_key=f"{kind}-{rid}-{int(payment.get('attempt') or 1)}")
    except stripe.StripeError as exc:
        if exc.type == "idempotency_error":
            # The key is already used with other parameters (a charge started by an older
            # release): that charge exists, its outcome comes with the webhook.
            raise stripe.StripeUnavailable("idempotency key already used") from None
        intent_id = exc.payment_intent.get("id") if isinstance(exc.payment_intent, dict) else None
        return PAY_FAILED, intent_id, exc.decline_code or exc.code or exc.type or "card_error"
    status, error = _outcome_from_intent(intent)
    return status, intent.get("id"), error


# --- DynamoDB: recording fee outcomes -----------------------------------------------------------

def _key(item):
    return r.reservation_key(item["locationId"], item["date"], item["reservationId"])


def begin_charge_update(item, kind, now, actor, amount=None):
    """Mark a charge as started (payment.status pending, attempt + 1) on a
    booking already in its base status (no_show / cancelled_no_charge) or a
    *_charge_failed one being retried. Returns the item with `payment`."""
    previous = item.get("payment") or {}
    # An attempt whose outcome is unknown (Stripe unreachable / processing)
    # is re-sent with the SAME idempotency key - Stripe answers with the
    # original result instead of charging again. Only a settled failure
    # starts a new attempt.
    unsettled = previous.get("status") in (PAY_PENDING, PAY_PROCESSING) and previous.get("kind") == kind
    attempt = int(previous.get("attempt") or 0) + (0 if unsettled else 1)
    if amount is None:
        amount = int(previous.get("amount") or 0) or (no_show_fee(item) if kind == KIND_NO_SHOW else 0)
    if amount <= 0:
        raise r.InvalidState("no_fee")
    payment = {"kind": kind, "status": PAY_PENDING, "amount": amount, "attempt": max(attempt, 1),
               "startedAt": (previous.get("startedAt") if unsettled else None) or r.iso(now), "startedBy": actor}
    if unsettled and previous.get("paymentIntentId"):
        payment["paymentIntentId"] = previous["paymentIntentId"]
    allowed = [_BASE_STATUS[kind], _FINAL_STATUS[(kind, False)]]
    dynamo.table(r.reservation_table()).update_item(
        Key=_key(item),
        UpdateExpression="SET payment = :p, updatedAt = :now, updatedBy = :by",
        ConditionExpression=("#s IN (:a, :b) AND (attribute_not_exists(payment) "
                             "OR payment.#ps <> :succeeded)"),
        ExpressionAttributeNames={"#s": "status", "#ps": "status"},
        ExpressionAttributeValues={":p": payment, ":now": r.iso(now), ":by": actor,
                                   ":a": allowed[0], ":b": allowed[1], ":succeeded": PAY_SUCCEEDED},
    )
    return {**item, "payment": payment}


def record_outcome(item, kind, pay_status, intent_id, error, now, actor):
    """Store the charge result; a final result moves the status to
    *_charged / *_charge_failed and notifies (guest receipt / restaurant).
    Guarded on the attempt, so a late webhook for an old attempt is a no-op,
    and on the money: a fee already taken (or refunded) is never overwritten."""
    payment = dict(item["payment"])
    payment.update({"status": pay_status, "paymentIntentId": intent_id, "error": error,
                    "settledAt": r.iso(now)})
    payment = {k: v for k, v in payment.items() if v is not None}
    names = {"#pa": "attempt", "#ps": "status"}
    values = {":p": payment, ":now": r.iso(now), ":by": actor, ":attempt": payment["attempt"],
              ":taken": PAY_SUCCEEDED, ":refunded": PAY_REFUNDED}
    expression = "SET payment = :p, updatedAt = :now, updatedBy = :by"
    new_status = item["status"]
    if pay_status in (PAY_SUCCEEDED, PAY_FAILED):
        new_status = _FINAL_STATUS[(kind, pay_status == PAY_SUCCEEDED)]
        notice_kind = r.NOTICE_FEE_CHARGED if pay_status == PAY_SUCCEEDED else r.NOTICE_FEE_FAILED
        entry = r.history_entry("fee", actor, now, status=new_status, amount=payment["amount"],
                                kind=kind, error=error)
        names["#s"] = "status"
        expression += (", #s = :status, notice = :notice, "
                       "history = list_append(if_not_exists(history, :empty), :entry)")
        values.update({":status": new_status, ":notice": r.notice(notice_kind, now),
                       ":entry": [entry], ":empty": []})
    dynamo.table(r.reservation_table()).update_item(
        Key=_key(item),
        UpdateExpression=expression,
        ConditionExpression="payment.#pa = :attempt AND NOT payment.#ps IN (:taken, :refunded)",
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )
    if pay_status == PAY_SUCCEEDED:
        _keep_receipt(item)
    return {**item, "status": new_status, "payment": payment}


def _keep_receipt(item):
    """A charged fee is bookkeeping: the booking and its pointer outlive the
    booking's TTL until the accounting period ends (also set by data-retention,
    which may only be counting)."""
    day = retention.parse_day(item.get("date"))
    if not day:
        return
    ttl = retention.accounting_ttl(day, retention.policy().accounting_years)
    for key in (_key(item), r.pointer_key(item["locationId"], item["reservationId"])):
        try:
            dynamo.table(r.reservation_table()).update_item(
                Key=key, UpdateExpression="SET #t = :t", ConditionExpression="attribute_exists(PK)",
                ExpressionAttributeNames={"#t": "ttl"}, ExpressionAttributeValues={":t": ttl})
        except ClientError as exc:
            if not dynamo.conditional_failed(exc):
                raise


def run_charge(item, kind, now, actor, amount=None):
    """begin -> Stripe -> record. A Stripe outage leaves payment.status
    pending (retry_fees tries again every 15 minutes, staff can too; the same
    attempt key can't double-charge). When someone else settled the fee
    meanwhile (another member of staff, the webhook) the booking as it is
    now is returned."""
    try:
        item = begin_charge_update(item, kind, now, actor, amount)
    except ClientError as exc:
        fresh = r.load(item["locationId"], item["reservationId"]) if dynamo.conditional_failed(exc) else {}
        if (fresh.get("payment") or {}).get("status") not in (PAY_SUCCEEDED, PAY_REFUNDED):
            raise
        return fresh
    # Before Stripe is asked, so that a function stopped in the middle of the
    # call leaves its fee to retry_fees too (which also removes the row).
    dynamo.table(r.reservation_table()).put_item(Item={
        "PK": r.location_pk(item["locationId"]), "SK": f"FEE#{item['reservationId']}",
        "reservationId": item["reservationId"], "tenantId": item["tenantId"], "startedAt": r.iso(now),
        "ttl": int((now + timedelta(days=7)).timestamp())})
    return _charge_and_record(item, kind, now, actor)


def _charge_and_record(item, kind, now, actor):
    try:
        pay_status, intent_id, error = charge(item, kind)
    except stripe.StripeUnavailable:
        return item
    try:
        return record_outcome(item, kind, pay_status, intent_id, error, now, actor)
    except ClientError as exc:
        if not dynamo.conditional_failed(exc):
            raise
        return r.load(item["locationId"], item["reservationId"])


def retry_fees(location_id, now):
    """Charges the location's fees that Stripe could not answer for (found by
    their FEE# marker rows), called by reservation-reminders. After FEE_RETRY
    the fee is recorded as failed: the restaurant is told and can charge
    again. The rows of settled fees are removed."""
    table = dynamo.table(r.reservation_table())
    markers = table.query(KeyConditionExpression=Key("PK").eq(r.location_pk(location_id))
                          & Key("SK").begins_with("FEE#")).get("Items") or []
    stop_at = time.monotonic() + FEE_RETRY_SECONDS
    for marker in markers:
        if now - r.parse_iso(marker["startedAt"]) < FEE_RUNNING:
            continue
        try:
            item = r.load(location_id, marker["reservationId"])
        except r.NotFound:
            item = {}
        payment = item.get("payment") or {}
        kind = payment.get("kind")
        # A guest who came after all (arrived) is not charged.
        if payment.get("status") == PAY_PENDING and item["status"] in (
                _BASE_STATUS[kind], _FINAL_STATUS[(kind, False)]):
            if now - r.parse_iso(payment["startedAt"]) < FEE_RETRY:
                if time.monotonic() >= stop_at:
                    return  # Stripe is slow: the next run goes on
                if _charge_and_record(item, kind, now, "system")["payment"]["status"] == PAY_PENDING:
                    continue  # still no answer for this one: the next run asks again
            else:
                try:
                    record_outcome(item, kind, PAY_FAILED, payment.get("paymentIntentId"),
                                   "stripe_unavailable", now, "system")
                except ClientError as exc:
                    if not dynamo.conditional_failed(exc):
                        raise  # else settled in the same instant: its own write wins
        table.delete_item(Key={"PK": marker["PK"], "SK": marker["SK"]})


# --- refunds (shared/refunds.py rules) -------------------------------------------------------
#
# payment.refundedAmount (total), payment.refunds (count of refunds Booqy
# started, n in the key refund-<reservationId>-<n>), payment.refundRev,
# payment.refundPending, payment.refundItems [{n?, amount, at, by, reason?,
# refundId?, external?}], payment.refundNotice {amount, reason?} (what the
# guest's fee_refunded message says), refundedAt (last refund).

class _Fees(refunds.Domain):
    def __init__(self, item):
        self.prefix = f"refund-{item['reservationId']}"

    def state(self, item):
        payment = item.get("payment") or {}
        total = int(payment.get("refundedAmount") or 0)
        items = list(payment.get("refundItems") or [])
        if total and not items:  # recorded before refundItems existed
            items = [{"amount": total, "at": payment.get("refundedAt") or payment.get("settledAt"), "by": "stripe"}]
        return refunds.normal(total, payment.get("refunds"), payment.get("refundRev"),
                              payment.get("refundPending"), items)

    def reload(self, item):
        return r.load(item["locationId"], item["reservationId"])

    def create(self, item, pending, *, replay=False):
        return refunds.stripe_create(item["stripeAccountId"], item["payment"]["paymentIntentId"], pending,
                                     {"reservationId": item["reservationId"], "locationId": item["locationId"],
                                      "kind": "fee_refund"}, replay=replay)

    def write(self, item, old, new, completed, now):
        payment = dict(item["payment"])
        payment.update({"refundedAmount": new["total"], "refunds": new["count"], "refundRev": new["rev"],
                        "refundItems": new["items"]})
        payment.pop("refundPending", None)
        if new["pending"]:
            payment["refundPending"] = new["pending"]
        if completed:
            payment["refundedAt"] = r.iso(now)
        if new["total"] >= int(payment["amount"]):
            payment["status"] = PAY_REFUNDED
        sets = ["payment = :p", "updatedAt = :now", "updatedBy = :by"]
        values = {":p": payment, ":now": r.iso(now), ":attempt": payment["attempt"],
                  ":by": ((completed[-1] if completed else None) or new["pending"] or old["pending"]
                          or {}).get("by") or "stripe"}
        if completed:
            sets.append("history = list_append(if_not_exists(history, :empty), :entries)")
            values[":empty"] = []
            values[":entries"] = [r.history_entry("refund", e.get("by") or "stripe", now, amount=e["amount"],
                                                  reason=e.get("reason")) for e in completed]
            told = [e for e in completed if e.get("notify")]
            if told and r.can_be_notified(item):
                payment["refundNotice"] = {k: v for k, v in {"amount": told[-1]["amount"],
                                                             "reason": told[-1].get("reason")}.items() if v}
                sets.append("notice = :notice")
                values[":notice"] = r.notice(r.NOTICE_FEE_REFUNDED, now)
        condition = "payment.#pa = :attempt AND "
        if old["rev"]:
            condition += "payment.#rr = :rev"
            values[":rev"] = old["rev"]
        else:
            condition += "attribute_not_exists(payment.#rr)"
        try:
            dynamo.table(r.reservation_table()).update_item(
                Key=_key(item), UpdateExpression="SET " + ", ".join(sets), ConditionExpression=condition,
                ExpressionAttributeNames={"#pa": "attempt", "#rr": "refundRev"}, ExpressionAttributeValues=values)
        except ClientError as exc:
            if dynamo.conditional_failed(exc):
                raise refunds.Changed() from None
            raise
        return {**item, "payment": payment}


def refundable(item):
    """What is left to refund of a charged fee (öre); 0 when nothing can be."""
    payment = item.get("payment") or {}
    if item.get("status") not in (r.NO_SHOW_CHARGED, r.CANCELLED_CHARGED) or payment.get("status") not in (
            PAY_SUCCEEDED, PAY_REFUNDED):
        return 0
    return max(int(payment.get("amount") or 0) - int(payment.get("refundedAmount") or 0), 0)


def refund(item, amount, now, actor, *, reason=None, notify=True):
    """Owner refund of (part of) a charged fee. Raises refunds.Conflict /
    ValueError / stripe errors; returns the updated item."""
    payment = item.get("payment") or {}
    if item.get("status") not in (r.NO_SHOW_CHARGED, r.CANCELLED_CHARGED) or payment.get("status") not in (
            PAY_SUCCEEDED, PAY_REFUNDED) or not payment.get("paymentIntentId"):
        raise r.InvalidState("not_refundable")
    domain = _Fees(item)
    item, _ = refunds.start(domain, item, amount=amount, cap=int(payment["amount"]), actor=actor, now=now,
                            reason=reason, notify=notify)
    return item


def record_stripe_refund(item, amount_refunded, now, sent=None):
    """charge.refunded on the fee's PaymentIntent. Returns the result string.
    A failed refund stays in our total while Stripe drops it from
    amount_refunded, so it is added back before comparing. An event Stripe
    made (`sent`) before the failure and delivers after it still has it in."""
    sent = r.iso(sent or now)
    failed = sum(int(e.get("amount") or 0) for e in item.get("refundFailed") or [] if e["at"] <= sent)
    _, result = refunds.from_stripe(_Fees(item), item, int(amount_refunded or 0) + failed, now)
    return result


def record_refund_failure(item, refund, now, sent=None):
    """refund.failed on the fee's PaymentIntent: Stripe took the refund and
    could not carry it out (a closed card). As for orders
    (order_payments.record_refund_failure) the refund stays recorded, the
    guest is still owed it, and the failure is listed once per refund id with
    a history entry and the notice that e-mails the restaurant what to do. On
    the booking itself, not in `payment`, which refunds write whole."""
    refund_id = refund.get("id")
    if not isinstance(refund_id, str) or not refund_id.startswith("re_"):
        return "ignored"
    failed = {"refundId": refund_id, "amount": int(refund.get("amount") or 0), "at": r.iso(sent or now)}
    entry = r.history_entry("refund_failed", "stripe", now, amount=failed["amount"],
                            reason=refund.get("failure_reason"))
    try:
        dynamo.table(r.reservation_table()).update_item(
            Key=_key(item),
            UpdateExpression=("SET refundFailed = list_append(if_not_exists(refundFailed, :empty), :failed), "
                              "history = list_append(if_not_exists(history, :empty), :entry), "
                              "updatedAt = :now, notice = :notice ADD refundFailedIds :ids"),
            ConditionExpression="attribute_exists(PK) AND NOT contains(refundFailedIds, :id)",
            ExpressionAttributeValues={":failed": [failed], ":entry": [entry], ":empty": [], ":now": r.iso(now),
                                       ":notice": r.notice(r.NOTICE_FEE_REFUND_FAILED, now),
                                       ":ids": {refund_id}, ":id": refund_id})
    except ClientError as exc:
        if dynamo.conditional_failed(exc):
            return "already_recorded"
        raise
    return "refund_failed"
