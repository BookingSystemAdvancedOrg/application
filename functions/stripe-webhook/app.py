"""stripe-webhook

TRIGGER:
    Lambda Function URL (POST), called by the Stripe Connect endpoint for
    reservation payments (infrastructure payments/stripe). Auth: NONE -
    trust comes ONLY from the Stripe-Signature header, verified against the
    endpoint's signing secret before the body is used.

PURPOSE:
    Backstop for the card guarantee (shared/guarantee.py). The API does
    every step synchronously; these events settle what a guest or a
    network blip left open:

      setup_intent.succeeded         pending booking -> reserved (the guest
                                     closed the tab before POST .../confirm;
                                     a phone booking's only path: the
                                     SetupIntent of its Checkout page
                                     (setup_intent_data.metadata) is stored
                                     on the booking then); metadata.purpose
                                     card_needed: the card of a reserved
                                     booking that grew past the threshold is
                                     attached, status and tables unchanged
                                     (shared/card_link.py)
      payment_intent.succeeded       a fee whose result was unknown
      payment_intent.payment_failed  (Stripe unreachable / processing) ->
                                     *_charged / *_charge_failed; succeeded
                                     also repairs a fee recorded as failed
                                     when metadata.attempt is its attempt
      charge.refunded                payment.refundedAmount brought up to
                                     Stripe's amount_refunded: completes an
                                     owner refund whose answer was lost (with
                                     its guest notice) and records Dashboard
                                     refunds; never counts one twice
                                     (shared/refunds.py)
      refund.failed                  a refund of a fee that came back: listed
                                     on the booking once per refund id and
                                     mailed to the restaurant, who pays the
                                     guest another way (as for orders)

    Every event is matched to its reservation by metadata (reservationId,
    locationId) AND the event's connected account must be the booking's
    stripeAccountId - one restaurant can never touch another's booking.
    All writes are conditional, so duplicate or out-of-order deliveries
    are no-ops. Test-mode events reaching prod (and live ones reaching dev)
    are ignored.

    Gift cards and event tickets: the four event types above plus
    charge.dispute.closed and refund.failed whose object carries
    metadata.kind = "giftcard" (or "ticket") go to the gift-cards (or events-tickets) feature
    (stripe.event hook, shared/feature_hooks.py) with type, account and
    object, and its result is answered; a failing feature answers 500 so
    Stripe retries. Any other kind is handled as before. Nothing else
    changes. A Dispute has no metadata of its own: for charge.dispute.closed
    the PaymentIntent is read on the event's account (STRIPE_SECRET_ARN) and
    its metadata routes the event and travels on the object; without that
    key the dispute is ignored as before. The same for a refund.failed
    without a kind (a refund made in the Stripe Dashboard).

    Answers 200 for anything handled or deliberately ignored, 400 for a bad
    signature, 500 for a transient failure (Stripe retries).

ENV_VARS:
    ENVIRONMENT, TENANT_TABLE_NAME, LOCATION_TABLE_NAME, LOCATION_ID_INDEX_NAME,
    RESERVATION_TABLE_NAME, STRIPE_WEBHOOK_SECRET_ARN (whsec_..., plain string),
    STRIPE_SECRET_ARN (optional: platform key, to read the PaymentIntent of a dispute or Dashboard refund)
"""

import base64
import json
import logging
import os
import re
import time
from datetime import datetime, timezone

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from shared import dynamo
from shared import card_link, feature_hooks, guarantee, refunds, tenant
from shared import reservations as r
from shared import stripe_client as stripe

logger = logging.getLogger()
logger.setLevel(logging.INFO)

_SECRET_CACHE_SECONDS = 300
_FEATURE_EVENT_TYPES = ("payment_intent.succeeded", "payment_intent.payment_failed", "charge.refunded",
                        "charge.dispute.closed", "refund.failed")
# metadata.kind -> the stripe.event target that owns those payments (CONTRACTS.md 9.2)
_FEATURE_KINDS = {"giftcard": "gift-cards", "ticket": "events-tickets"}
_secret = {"value": None, "at": 0.0}
_INTENT_ID = re.compile(r"^pi_[A-Za-z0-9]{1,64}$")


def _signing_secret():
    now = time.monotonic()
    if _secret["value"] is None or now - _secret["at"] > _SECRET_CACHE_SECONDS:
        value = boto3.client("secretsmanager").get_secret_value(
            SecretId=os.environ["STRIPE_WEBHOOK_SECRET_ARN"])["SecretString"]
        _secret.update(value=value.strip(), at=now)
    return _secret["value"]


def _respond(status, body):
    return {"statusCode": status, "headers": {"Content-Type": "application/json"},
            "body": json.dumps(body)}


def _payload(event):
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        return base64.b64decode(body)
    return body.encode("utf-8")


def _header(event, name):
    for key, value in (event.get("headers") or {}).items():
        if key.lower() == name:
            return value
    return None


def _booking(obj, account):
    """The reservation an event object belongs to, or None (ignore)."""
    meta = obj.get("metadata") or {}
    location_id, reservation_id = meta.get("locationId"), meta.get("reservationId")
    if not location_id or not reservation_id:
        return None
    try:
        item = r.load(location_id, reservation_id)
    except r.NotFound:
        return None
    if item.get("stripeAccountId") != account:
        logger.warning(json.dumps({"ignored": "account_mismatch", "reservationId": reservation_id}))
        return None
    return item


def _setup_succeeded(obj, account, now):
    item = _booking(obj, account)
    purpose = (obj.get("metadata") or {}).get("purpose")
    if item and purpose == card_link.PURPOSE:
        # A booking that grew past the card threshold: the card is attached,
        # its status and tables stay as they are.
        try:
            done = card_link.attach_if_ready(item, now, "stripe", intent=guarantee.with_card_details(obj, account))
        except r.InvalidState as exc:
            return f"ignored:{exc.code}"
        return "card_attached" if done.get("stripePaymentMethodId") and done is not item else "ignored"
    if not item or item["status"] != r.PENDING:
        # Also a guest change hold's card (purpose change): the guest's own
        # POST .../change/{holdId}/confirm makes the swap (shared/guest_change.py).
        return "ignored"
    try:
        guarantee.confirm_if_ready(item, now, "stripe", intent=guarantee.with_card_details(obj, account))
    except r.InvalidState as exc:
        return f"ignored:{exc.code}"
    return "confirmed"


def _payment_settled(obj, account, now, succeeded):
    item = _booking(obj, account)
    payment = (item or {}).get("payment") or {}
    kind = (obj.get("metadata") or {}).get("feeKind")
    if not item or kind not in (guarantee.KIND_NO_SHOW, guarantee.KIND_LATE_CANCEL) or payment.get("kind") != kind:
        return "ignored"
    attempt = (obj.get("metadata") or {}).get("attempt")  # none on a charge from before it was sent
    if payment.get("status") == guarantee.PAY_FAILED and succeeded and attempt:
        if attempt != str(payment.get("attempt")):
            return "other_attempt"
    elif payment.get("status") not in (guarantee.PAY_PENDING, guarantee.PAY_PROCESSING):
        return "already_settled"
    elif payment.get("paymentIntentId") not in (None, obj.get("id")) or \
            attempt not in (None, str(payment.get("attempt"))):
        return "other_attempt"
    if succeeded:
        status, error = guarantee.PAY_SUCCEEDED, None
    else:
        err = obj.get("last_payment_error") or {}
        status, error = guarantee.PAY_FAILED, err.get("decline_code") or err.get("code") or "failed"
    try:
        guarantee.record_outcome(item, kind, status, obj.get("id"), error, now, "stripe")
    except ClientError as exc:
        if dynamo.conditional_failed(exc):
            return "superseded"
        raise
    return "recorded"


def _charge_refunded(obj, account, now, sent):
    item = _booking(obj, account)
    payment = (item or {}).get("payment") or {}
    if not item or payment.get("paymentIntentId") != obj.get("payment_intent"):
        return "ignored"
    return guarantee.record_stripe_refund(item, obj.get("amount_refunded"), now, sent)


def _refund_failed(obj, account, now, sent):
    item = _booking(obj, account)
    intent = obj.get("payment_intent")
    if not item or not intent or (item.get("payment") or {}).get("paymentIntentId") != intent:
        return "ignored"
    result = guarantee.record_refund_failure(item, obj, now, sent)
    if result == "refund_failed":
        logger.error(json.dumps({"refundFailed": item["reservationId"], "locationId": item["locationId"],
                                 "refundId": obj["id"], "reason": obj.get("failure_reason")}))
    return result


def _with_intent_metadata(obj, account):
    """A Dispute carries no metadata of its own (Stripe does not copy the
    PaymentIntent's), nor does a refund made in the Stripe Dashboard, so the
    PaymentIntent is read on the event's account and its metadata (kind,
    tenantId, purchaseId/orderId) put on the object. The object as it is
    when the platform key is not configured or it names no PaymentIntent;
    StripeUnavailable propagates (Stripe retries)."""
    intent_id = obj.get("payment_intent")
    if isinstance(intent_id, dict):
        intent_id = intent_id.get("id")
    if not isinstance(intent_id, str) or not _INTENT_ID.match(intent_id) or not os.environ.get("STRIPE_SECRET_ARN"):
        return obj
    try:
        intent = stripe.request("GET", f"/v1/payment_intents/{intent_id}", account=account)
    except stripe.StripeError:
        logger.warning(json.dumps({"ignored": "intent_unreadable", "object": obj.get("id")}))
        return obj
    return {**obj, "metadata": {**(obj.get("metadata") or {}), **((intent or {}).get("metadata") or {})}}


def _feature_payment(feature_id, kind, account, obj):
    """The owning feature's answer to a gift card or ticket payment event."""
    tenant_id = (obj.get("metadata") or {}).get("tenantId")
    if not tenant_id:
        return "ignored:no_tenant"
    targets = feature_hooks.targets_for("stripe.event", tenant.get_tenant(str(tenant_id)), ever=True)
    if feature_id not in targets:
        return "ignored:feature_off"
    answer = feature_hooks.call("stripe.event", {"tenantId": tenant_id, "type": kind, "account": account,
                                                 "object": obj}, targets=[feature_id]).get(feature_id)
    if answer is None:
        return "ignored:not_deployed"
    return str(answer.get("result")) if answer["ok"] else f"refused:{answer.get('code')}"


def handler(event, context):
    method = ((event.get("requestContext") or {}).get("http") or {}).get("method", "POST")
    if method != "POST":
        return _respond(405, {"error": "method not allowed"})
    try:
        stripe_event = stripe.verify_webhook(_payload(event), _header(event, "stripe-signature") or "",
                                             _signing_secret())
    except stripe.InvalidSignature as exc:
        logger.warning("rejected webhook: %s", exc)
        return _respond(400, {"error": "invalid signature"})
    except (BotoCoreError, ClientError):
        logger.exception("signing secret unavailable")
        return _respond(500, {"error": "unavailable"})

    want_live = os.environ.get("ENVIRONMENT") == "prod"
    if bool(stripe_event.get("livemode")) != want_live:
        return _respond(200, {"ignored": "livemode"})
    account = stripe_event.get("account")
    obj = ((stripe_event.get("data") or {}).get("object")) or {}
    kind = stripe_event.get("type")
    now = r.now_utc()
    created = stripe_event.get("created")
    sent = datetime.fromtimestamp(created, timezone.utc) if isinstance(created, int) else now  # when it happened
    try:
        payment_kind = (obj.get("metadata") or {}).get("kind")
        if account and (kind == "charge.dispute.closed" and payment_kind not in _FEATURE_KINDS
                        or kind == "refund.failed" and not payment_kind):
            obj = _with_intent_metadata(obj, account)
        if not account:
            result = "ignored:no_account"
        elif kind in _FEATURE_EVENT_TYPES and (obj.get("metadata") or {}).get("kind") in _FEATURE_KINDS:
            result = _feature_payment(_FEATURE_KINDS[obj["metadata"]["kind"]], kind, account, obj)
        elif kind == "setup_intent.succeeded":
            result = _setup_succeeded(obj, account, now)
        elif kind == "payment_intent.succeeded":
            result = _payment_settled(obj, account, now, True)
        elif kind == "payment_intent.payment_failed":
            result = _payment_settled(obj, account, now, False)
        elif kind == "charge.refunded":
            result = _charge_refunded(obj, account, now, sent)
        elif kind == "refund.failed":
            result = _refund_failed(obj, account, now, sent)
        else:
            result = "ignored:type"
    except (BotoCoreError, ClientError, stripe.StripeUnavailable, r.Conflict, feature_hooks.HookFailed,
            refunds.Changed):
        logger.exception("webhook %s failed transiently", stripe_event.get("id"))
        return _respond(500, {"error": "retry"})
    logger.info(json.dumps({"event": stripe_event.get("id"), "type": kind, "result": result}))
    return _respond(200, {"received": True, "result": result})
