"""Card link for a booking that grew past the card threshold (cardNeeded).

Staff raise the party of a RESERVED booking past the location's
minPartySize and no card is on file (mark-arrived, docs/RESERVATIONS.md
"Changing the party"): the booking keeps its table and its status, and the
guest gets an SMS with a short link to a Stripe Checkout page (mode setup)
on the restaurant's account. The booking never goes back to PENDING (a
pending hold expires and would free the table).

    link     Customer (reused when the booking has one on the same account)
             + Checkout Session, metadata {reservationId, locationId,
             tenantId, date, purpose: card_needed, cardLinkCode}, the same
             on its SetupIntent (setup_intent_data). The page is open until
             the booking starts, at most 24 h (Stripe's limit; at least 31
             minutes or no link is sent). success_url is the short link
             itself: GET /k/{code} answers "Kortet är tillagt".
    record   item.cardLink {code, url, sessionId, expiresAt, partySize,
             sends, textedAt, smsFailed?, smsUnconfirmed?, earlier?} + cardLinkSends (never reset: at
             most MAX_SENDS per booking) + stripeAccountId/stripeCustomerId,
             with the LINK#<code> row (purpose card_needed), one
             version-guarded transaction BEFORE the SMS (a double click or a
             racing staff edit sends nothing twice). The Stripe idempotency
             keys carry the link code: an attempt that never got stored (a
             racing edit, a timeout) never blocks the next one. `earlier`
             keeps the {code, sessionId} of the links a resend replaced.
             smsFailed: the SMS surely did not go out (the next party change
             texts again); smsUnconfirmed: no answer came back, it may have
             (never texted again by itself, staff may resend).
    attach   setup_intent.succeeded (stripe-webhook) or POST .../confirm
             (confirm_if_ready): the SetupIntent must have succeeded, be the
             booking's customer's, carry its reservationId and the code of
             the current link or of one it replaced (a guest who finished
             the older page while staff sent a new one keeps that card). One version-guarded update: guarantee (the
             per-person amounts of cardNeeded times the current party, the
             same rule as a card-on-file party change), stripePaymentMethodId,
             setupIntentId, guaranteeCard, a card_added notice, history
             guarantee_confirmed (purpose card_needed); cardNeeded removed.
             Status, tables, slot rows and locks are never touched.

The url is a bearer link: never in a view, history or log.

ENV_VARS (mark-arrived): NOTIFICATION_FUNCTION_NAME (shared/link_sms.py),
SHORT_LINK_BASE (shared/short_link.py), STRIPE_SECRET_ARN.
"""

import json
import logging
from datetime import timedelta

from shared import dynamo, guarantee, link_sms, messages, payment_methods, short_link, site, sms
from shared import reservations as r
from shared import stripe_client as stripe
from shared import super_context

logger = logging.getLogger(__name__)

PURPOSE = "card_needed"
MAX_SENDS = 3
PAGE_MAX = timedelta(hours=24) - timedelta(minutes=1)  # Stripe: expires_at within 24 h
PAGE_MIN = timedelta(minutes=31)  # Stripe: at least 30 minutes, plus a margin
FALLBACK_URL = "https://booqy.se"
CLOSE_SECONDS = 5


def snapshot_of(need):
    """The guarantee snapshot a card added for `need` (item.cardNeeded) carries."""
    return {"currency": need.get("currency") or guarantee.CURRENCY,
            "noShowFee": int(need.get("noShowFee") or 0), "lateCancelFee": int(need.get("lateCancelFee") or 0),
            "noShowFeePerPerson": int(need.get("noShowFeePerPerson") or 0),
            "lateCancelFeePerPerson": int(need.get("lateCancelFeePerPerson") or 0),
            "cancelCutoffHours": int(need.get("cutoffHours") or 0)}


def page_expires(item, now):
    return min(now + PAGE_MAX, r.parse_iso(item["bookedFor"]))


def _same_number(phone, other):
    try:
        return isinstance(other, str) and r.normalize_phone(other) == phone
    except ValueError:
        return False


def _state_blocked(item, location, now):
    """Why the booking itself cannot get a card link now, or None (no
    environment checks: the read Lambdas have none of the send settings)."""
    if item.get("status") != r.RESERVED or item.get("source") == "walk_in":
        return "not_reserved"
    if not isinstance(item.get("cardNeeded"), dict) or item.get("stripePaymentMethodId"):
        return "no_card_needed"
    if int(item.get("cardLinkSends") or 0) >= MAX_SENDS:
        return "limit"
    phone = item.get("customerPhone")
    if (not sms.textable(phone) or sms.filler(phone)
            or _same_number(phone, (location or {}).get("phoneNumber"))):
        return "not_textable"
    if page_expires(item, now) - now < PAGE_MIN:
        return "too_soon"
    return None


def blocked(item, location, now):
    """Why no card link can be sent now, or None."""
    if super_context.active() is not None:
        return "super_user"                    # a card page is Stripe: not in a super request
    reason = _state_blocked(item, location, now)
    if reason:
        return reason
    if not link_sms.configured():
        return "sms_unavailable"
    if not short_link.base():
        return "no_short_link"
    return None


def view(item, now):
    """What staff see of the link: {sends, textedAt?, expiresAt, doneAt?,
    smsFailed?, smsUnconfirmed?, canSend}, never the url. canSend is decided
    from the booking only (the same answer in every Lambda that shows it)."""
    link = item.get("cardLink") or {}
    out = {"sends": int(item.get("cardLinkSends") or link.get("sends") or 0)}
    for key in ("textedAt", "expiresAt", "doneAt"):
        if link.get(key):
            out[key] = link[key]
    for key in ("smsFailed", "smsUnconfirmed"):
        if link.get(key):
            out[key] = True
    out["canSend"] = _state_blocked(item, None, now) is None
    return out


def _link_base(ctx):
    """The restaurant's own site (/api/k) when it is live, else SHORT_LINK_BASE."""
    default = short_link.base()
    try:
        host = site.canonical_host(ctx.tenant_id, ctx.tenant)
    except Exception as exc:  # noqa: BLE001 - the shared base still works
        logger.warning(json.dumps({"event": "card_link_host_failed", "tenantId": ctx.tenant_id,
                                   "type": type(exc).__name__}))
        host = None
    own = f"https://{host}/api/k" if host else None
    return own if own and short_link.PLAIN_URL.fullmatch(own) else default


def _home(ctx):
    try:
        base, slug = site.base(ctx.tenant_id, ctx.tenant)
    except Exception as exc:  # noqa: BLE001 - FALLBACK_URL still works
        logger.warning(json.dumps({"event": "card_link_home_failed", "tenantId": ctx.tenant_id,
                                   "type": type(exc).__name__}))
        base, slug = None, None
    return site.page(base, slug, "/") if base else FALLBACK_URL


def _metadata(item, code):
    return {"reservationId": item["reservationId"], "locationId": item["locationId"],
            "tenantId": item["tenantId"], "date": item["date"], "purpose": PURPOSE, "cardLinkCode": code}


def _open_page(ctx, item, account, now, code, url):
    """Customer + Checkout Session. Returns (customer id, session)."""
    rid = item["reservationId"]
    customer_id = item.get("stripeCustomerId") if item.get("stripeAccountId") == account else None
    if not customer_id:
        customer = stripe.request("POST", "/v1/customers", {
            "name": item.get("customerName"), "email": item.get("customerEmail"),
            "phone": item.get("customerPhone"), "metadata": _metadata(item, code),
        }, account=account, idempotency_key=f"customer-cn-{rid}-{code}")
        customer_id = customer["id"]
    lang = item.get("language")
    projected = {**item, "guarantee": snapshot_of(item["cardNeeded"])}
    session = stripe.request("POST", "/v1/checkout/sessions", {
        "mode": "setup",
        "customer": customer_id,
        "payment_method_types": ["card"],
        "locale": "en" if lang == "en" else "sv",
        "expires_at": int(page_expires(item, now).timestamp()),
        "success_url": url,
        "cancel_url": _home(ctx),
        "client_reference_id": rid,
        "metadata": _metadata(item, code),
        "setup_intent_data": {"description": f"Kortgaranti bordsbokning {item['date']} {item['startTime']}",
                              "metadata": _metadata(item, code)},
        "custom_text": {"submit": {"message": " ".join(messages.guarantee_terms(projected, lang))[:1200]}},
    }, account=account, idempotency_key=f"checkout-cn-{rid}-{code}")
    if not isinstance(session.get("url"), str) or not session.get("id"):
        raise stripe.StripeUnavailable("checkout session without url")
    return customer_id, session


def _close(account, session_id):
    """Best effort: an older card page of the booking can no longer be used."""
    if not account or not session_id:
        return
    try:
        stripe.request("POST", f"/v1/checkout/sessions/{session_id}/expire", account=account,
                       timeout=CLOSE_SECONDS)
    except (stripe.StripeError, stripe.StripeUnavailable) as exc:
        logger.warning(json.dumps({"cardLinkClose": type(exc).__name__}))


def close(item):
    """Best effort after cardNeeded went away (party back under the
    threshold, waived): the open card page is expired."""
    link = item.get("cardLink") or {}
    if link.get("sessionId") and not link.get("doneAt"):
        _close(item.get("stripeAccountId"), link["sessionId"])


def send(ctx, item, now, actor, *, lambda_context=None):
    """Sends (or sends again) the card link of a cardNeeded booking.
    Returns (item, sent, reason): the stored booking after the write, True
    when the SMS went out, else why not."""
    reason = blocked(item, ctx.location, now)
    if reason:
        return item, False, reason
    account = guarantee.stripe_account(ctx.tenant, ctx.location)
    if not account:
        return item, False, "no_account"
    base = _link_base(ctx)
    code = short_link.new_code()
    url = short_link.url(code, base)
    try:
        customer_id, session = _open_page(ctx, item, account, now, code, url)
    except (stripe.StripeError, stripe.StripeUnavailable) as exc:
        logger.warning(json.dumps({"cardLink": "stripe_failed", "reason": type(exc).__name__,
                                   "reservationId": item["reservationId"]}))
        return item, False, "payment_unavailable"
    expires = page_expires(item, now)
    sends = int(item.get("cardLinkSends") or 0)
    previous = item.get("cardLink") if isinstance(item.get("cardLink"), dict) else {}
    link = {"code": code, "url": url, "sessionId": session["id"], "expiresAt": r.iso(expires),
            "partySize": int(item["cardNeeded"].get("partySize") or item.get("partySize") or 0),
            "sends": sends + 1, "textedAt": r.iso(now)}
    earlier = _earlier(previous)
    if earlier:
        link["earlier"] = earlier
    entry = r.history_entry("card_link_sent", actor, now, sends=sends + 1)
    version = int(item.get("version", 0))
    short_put = short_link.put_op(code, table=r.reservation_table(), target=session["url"], item=item,
                                  expires=expires, serialize=r.serialize, keep_until=r.parse_iso(item["endsAt"]),
                                  purpose=PURPOSE)
    condition = ("#s = :reserved AND (attribute_not_exists(version) OR version = :v) "
                 "AND attribute_exists(cardNeeded) AND attribute_not_exists(stripePaymentMethodId) AND "
                 + ("cardLinkSends = :sends" if sends else "attribute_not_exists(cardLinkSends)"))
    try:
        r.transact([{"Update": {
            "TableName": r.reservation_table(),
            "Key": r.serialize(r.reservation_key(item["locationId"], item["date"], item["reservationId"])),
            "UpdateExpression": ("SET cardLink = :link, cardLinkSends = :next, stripeAccountId = :acct, "
                                 "stripeCustomerId = :cus, updatedAt = :now, updatedBy = :by, version = :nv, "
                                 "history = list_append(if_not_exists(history, :empty), :entry)"),
            "ConditionExpression": condition,
            "ExpressionAttributeNames": {"#s": "status"},
            "ExpressionAttributeValues": r.serialize({
                ":link": link, ":next": sends + 1, ":acct": account, ":cus": customer_id, ":now": r.iso(now),
                ":by": actor, ":nv": version + 1, ":entry": [entry], ":empty": [], ":reserved": r.RESERVED,
                ":v": version, ":sends": sends or None}),
        }}, short_put])
    except r.Conflict:
        _close(account, session["id"])
        return item, False, "changed_retry"
    stored = {**item, "cardLink": link, "cardLinkSends": sends + 1, "stripeAccountId": account,
              "stripeCustomerId": customer_id, "updatedAt": r.iso(now), "updatedBy": actor, "version": version + 1,
              "history": list(item.get("history") or []) + [entry]}
    if previous.get("sessionId") and previous.get("sessionId") != session["id"]:
        _close(account, previous["sessionId"])
    text = messages.card_link_sms(item, ctx.tenant, ctx.location, url, snapshot_of(item["cardNeeded"]))
    result, why, maybe = link_sms.send(ctx.tenant_id, item["locationId"], item["customerPhone"], text,
                                        reservation_id=item["reservationId"], lambda_context=lambda_context,
                                        email=item.get("customerEmail"))
    if result == "sent":
        return stored, True, None
    # Best effort: staff see it did not go out (the send still counts). No
    # answer (maybe sent): marked unconfirmed, never texted again by itself.
    flag = "smsUnconfirmed" if maybe else "smsFailed"
    try:
        dynamo.table(r.reservation_table()).update_item(
            Key=r.reservation_key(item["locationId"], item["date"], item["reservationId"]),
            UpdateExpression=f"SET cardLink.{flag} = :t",
            ConditionExpression="cardLink.code = :code",
            ExpressionAttributeValues={":t": True, ":code": code})
        stored["cardLink"] = {**link, flag: True}
    except Exception:  # noqa: BLE001
        logger.warning(json.dumps({"cardLink": "mark_failed", "reservationId": item["reservationId"]}))
    if why == "sms_unavailable":
        return stored, False, why
    return stored, False, "sms_unconfirmed" if maybe else "sms_failed"


def _earlier(previous):
    """{code, sessionId} of the links a new one replaces (newest first)."""
    out = []
    if previous.get("code") and previous.get("sessionId") and not previous.get("doneAt"):
        out.append({"code": previous["code"], "sessionId": previous["sessionId"]})
    for old in previous.get("earlier") or []:
        if isinstance(old, dict) and old.get("code") and old.get("sessionId"):
            out.append({"code": old["code"], "sessionId": old["sessionId"]})
    return out[:MAX_SENDS]


def session_of(item, code):
    """The Checkout Session id of the booking's link `code` (current or one a
    resend replaced), else None."""
    link = item.get("cardLink") if isinstance(item.get("cardLink"), dict) else {}
    if not code:
        return None
    if link.get("code") == code:
        return link.get("sessionId")
    for old in link.get("earlier") or []:
        if isinstance(old, dict) and old.get("code") == code:
            return old.get("sessionId")
    return None


# --- attaching the card -------------------------------------------------------------------

def waiting(item):
    """The booking waits for the card of an open link (reserved or arrived)."""
    link = item.get("cardLink")
    return (item.get("status") in (r.RESERVED, r.ARRIVED) and isinstance(item.get("cardNeeded"), dict)
            and isinstance(link, dict) and bool(link.get("sessionId")) and not item.get("stripePaymentMethodId"))


def session_setup(item, session_id=None):
    """The SetupIntent of the link's (or `session_id`'s) completed Checkout
    page, else None."""
    session_id = session_id or (item.get("cardLink") or {})["sessionId"]
    session = stripe.request("GET", f"/v1/checkout/sessions/{session_id}",
                             {"expand": ["setup_intent", "setup_intent.payment_method"]},
                             account=item["stripeAccountId"])
    intent = session.get("setup_intent")
    return intent if session.get("status") == "complete" and isinstance(intent, dict) else None


def _matches(intent, item):
    meta = (intent or {}).get("metadata") or {}
    return (str(intent.get("id") or "").startswith("seti_") and intent.get("status") == "succeeded"
            and meta.get("purpose") == PURPOSE and meta.get("reservationId") == item.get("reservationId")
            and session_of(item, meta.get("cardLinkCode")) is not None
            and intent.get("customer") == item.get("stripeCustomerId"))


def attach_if_ready(item, now, actor, *, intent=None):
    """Stores the card of a cardNeeded booking whose link page succeeded.
    Returns the booking (unchanged when the card is not added yet). Raises
    r.InvalidState("card_not_confirmed") for a SetupIntent that is not this
    link's. The status and the tables are never touched."""
    for _ in range(3):
        if not waiting(item):
            return item
        if intent is None:
            try:
                found = session_setup(item)
            except (stripe.StripeError, stripe.StripeUnavailable) as exc:
                # The manage page asks again later (or the webhook brings it).
                logger.warning(json.dumps({"cardLinkCheck": type(exc).__name__,
                                           "reservationId": item["reservationId"]}))
                return item
            if found is None:
                return item
        else:
            found = intent
        if not _matches(found, item):
            raise r.InvalidState("card_not_confirmed")
        pm = found.get("payment_method")
        card = None
        if isinstance(pm, dict):
            card = payment_methods.from_details(pm)
            pm = pm.get("id")
        if not isinstance(pm, str):
            raise r.InvalidState("card_not_confirmed")
        snap = guarantee.restamp({"guarantee": snapshot_of(item["cardNeeded"]),
                                  "partySize": item["cardNeeded"].get("partySize")}, int(item["partySize"]))
        entry = r.history_entry("guarantee_confirmed", actor, now, purpose=PURPOSE,
                                paidWith=(card or {}).get("method"))
        version = int(item.get("version", 0))
        notice = r.notice(r.NOTICE_CARD_ADDED, now) if r.can_be_notified(item) else None
        sets = ("SET guarantee = :g, stripePaymentMethodId = :pm, setupIntentId = :seti, updatedAt = :now, "
                "updatedBy = :by, version = :nv, cardLink.doneAt = :now, "
                "history = list_append(if_not_exists(history, :empty), :entry)")
        values = {":g": snap, ":pm": pm, ":seti": found["id"], ":now": r.iso(now), ":by": actor, ":nv": version + 1,
                  ":entry": [entry], ":empty": [], ":reserved": r.RESERVED, ":arrived": r.ARRIVED, ":v": version,
                  ":code": item["cardLink"]["code"]}
        if card:
            sets += ", guaranteeCard = :card"
            values[":card"] = card
        if notice:
            sets += ", notice = :notice"
            values[":notice"] = notice
        try:
            r.transact([{"Update": {
                "TableName": r.reservation_table(),
                "Key": r.serialize(r.reservation_key(item["locationId"], item["date"], item["reservationId"])),
                "UpdateExpression": sets + " REMOVE cardNeeded",
                "ConditionExpression": ("#s IN (:reserved, :arrived) AND (attribute_not_exists(version) OR "
                                        "version = :v) AND cardLink.code = :code AND attribute_exists(cardNeeded) "
                                        "AND attribute_not_exists(stripePaymentMethodId) "
                                        "AND attribute_not_exists(payment)"),
                "ExpressionAttributeNames": {"#s": "status"},
                "ExpressionAttributeValues": r.serialize(values),
            }}])
        except r.Conflict:
            # A staff edit (party restamp, a move) or the other path got there
            # first: decide again from the booking as it is now.
            item = r.load(item["locationId"], item["reservationId"])
            continue
        done = {k: v for k, v in item.items() if k != "cardNeeded"}
        done.update({"guarantee": snap, "stripePaymentMethodId": pm, "setupIntentId": found["id"],
                     "updatedAt": r.iso(now), "updatedBy": actor, "version": version + 1,
                     "cardLink": {**item["cardLink"], "doneAt": r.iso(now)},
                     "history": list(item.get("history") or []) + [entry]})
        if card:
            done["guaranteeCard"] = card
        if notice:
            done["notice"] = notice
        if (found.get("metadata") or {}).get("cardLinkCode") != item["cardLink"]["code"]:
            # The card came from a link a resend replaced: the newer page closes.
            _close(item.get("stripeAccountId"), item["cardLink"].get("sessionId"))
        return done
    raise r.Conflict("changed_retry")


def page_done(item, code=None):
    """For GET /k/{code}: the card is on file, or the page of link `code`
    (default: the current one; a link a resend replaced too) was completed
    (the webhook is on its way). Stripe down: False."""
    code = code or (item.get("cardLink") or {}).get("code")
    session_id = session_of(item, code)
    if session_id is None:
        return False
    if item.get("stripePaymentMethodId"):
        return True
    if not waiting(item) or not item.get("stripeAccountId"):
        return False
    try:
        return session_setup(item, session_id) is not None
    except (stripe.StripeError, stripe.StripeUnavailable):
        return False
