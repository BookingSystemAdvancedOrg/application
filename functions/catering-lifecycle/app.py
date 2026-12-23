"""catering-lifecycle

TRIGGER:
    - DynamoDB stream of catering-requests (REQUEST# head items, filtered
      upstream), ReportBatchItemFailures
    - EventBridge Scheduler one-time schedules it creates itself:
      {"action": "expire", "kind": "request" | "offer", "locationId", "requestId"}
    - {"action": "reconcile", ...} from dlq-replay (logged; per-record
      replays cover the rest)
    - {"action": "cert_check"} daily from an EventBridge schedule: the days
      left on the BankID RP certificate (shared/bankid.py cert_days_left)
      as the CloudWatch metric Booqy/<ENVIRONMENT> BankIdCertDaysLeft
      (embedded metric format log line, no API call). Nothing is emitted
      for the simulator or when no signing provider is configured. A
      configured but broken setup (unreadable certPem or secret) raises,
      so the lifecycle errors alarm fires.

PURPOSE:
    Reacts to status changes of a catering request (shared/catering.py):

    - signed + company, no invoice yet: creates, finalizes and sends the
      Stripe invoice (due on the offer's invoiceDueDate, "Fakturan ska vara
      betald senast"; older offers: in paymentTermsDays) on the
      restaurant's account -> confirmed (notice catering_confirmed). A
      Stripe failure fails the record, so the stream retries it
      (idempotency keys make that safe).
    - requested: schedule `request-expiry-<id>` at expiresAt.
    - offer_sent: (re)schedule `offer-expiry-<id>` at the end of validUntil.
    - customer_signed (customer first): reschedule it to the end of
      countersignBy, the restaurant's last day to sign.
    - signed, private, customer first: reschedule it to the end of payBy.
    - leaving those states: the schedule is deleted.
    - a schedule firing: requested / offer_sent / customer_signed /
      change_requested / signed (unpaid) -> expired, held capacity
      released, notice catering_expired (what=countersign from
      customer_signed: the restaurant did not sign in time). An offer that
      expires while its provider document is open (offer_sent,
      customer_signed) has that document cancelled, so nobody can sign it
      on the provider's page after "Sista dag att signera" (customer first
      keeps it open until countersignBy). Without the provider secret, or
      when the cancel fails, the order is kept as staleSigningOrder and the
      signing webhook cancels it at the provider's next callback. An order
      of a provider that is no longer active (shared/signing.py retired) is
      never kept: nothing can close it. A schedule for a request that moved
      on is a no-op. Reminders do not depend on the provider: the guest or
      the restaurant who follows one to an offer in flight on a retired
      provider starts again with BankID (catering_signing.begin renews it).
    - reminders (issue 5, M5), each a one-time schedule, each a notice when
      it fires and still applies (catering_messages.py sends it):
        owner-reminder-<id>  requested + ownerReminderHours: the request is
                             still unanswered -> owner e-mail + SMS
        sign-reminder-<id>   the version reached the guest (customer first: at
                             lock; legacy: when the restaurant sent it): 10:00
                             local time, signReminderDaysBefore days before
                             validUntil, the guest has not signed -> guest e-mail + SMS
        countersign-reminder-<id>  customer_signed + ownerReminderHours (not
                             after countersignBy): the restaurant has not
                             signed -> owner e-mail + SMS
        countersign-lastday-<id>  customer_signed: 10:00 local time on
                             countersignBy, the restaurant has still not
                             signed -> owner e-mail + SMS (lastDay)
        day-before-<id>      confirmed: 10:00 local time the day before the
                             delivery, if dayBeforeReminder -> guest e-mail
      A reminder time already passed is skipped. Leaving the state deletes it.

ENV_VARS:
    ENVIRONMENT, TENANT_TABLE_NAME, LOCATION_TABLE_NAME, LOCATION_ID_INDEX_NAME,
    CATERING_REQUESTS_TABLE_NAME, CATERING_REQUEST_HISTORY_TABLE_NAME,
    STRIPE_SECRET_ARN, STRIPE_API_VERSION,
    SCHEDULE_GROUP_NAME, SCHEDULER_INVOKE_ROLE_ARN, SCHEDULER_DLQ_ARN,
    SIGNING_PROVIDER_SECRET_ARN (optional: cancels the open BankID order of an expired offer;
    cert_check reads the RP certificate from it)
"""

import json
import logging
import os
import time
from datetime import date, datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from shared import catering as c
from shared import catering_stripe as cs
from shared import orders as o
from shared import stripe_client as stripe
from shared import tenant

logger = logging.getLogger()
logger.setLevel(logging.INFO)

_clients = {}
EXPIRABLE = {"request": (c.REQUESTED,), "offer": (c.OFFER_SENT, c.CUSTOMER_SIGNED, c.CHANGE_REQUESTED, c.SIGNED)}
REMINDERS = {"owner": "owner-reminder", "sign": "sign-reminder", "day": "day-before",
             "countersign": "countersign-reminder", "countersign_last": "countersign-lastday"}
_NOTICE = {"owner": c.N_OWNER_REMINDER, "sign": c.N_SIGN_REMINDER, "day": c.N_DAY_BEFORE,
           "countersign": c.N_COUNTERSIGN_REMINDER, "countersign_last": c.N_COUNTERSIGN_REMINDER}
_NOTICE_EXTRA = {"countersign_last": {"lastDay": True}}
_LEAVES_OFFER = (c.CONFIRMED, c.DECLINED, c.REJECTED, c.CANCELLED, c.EXPIRED)


def _scheduler():
    if "scheduler" not in _clients:
        _clients["scheduler"] = boto3.client("scheduler")
    return _clients["scheduler"]


def _name(kind, request_id):
    return f"{kind}-expiry-{request_id}"


def _delete(name):
    try:
        _scheduler().delete_schedule(Name=name, GroupName=os.environ["SCHEDULE_GROUP_NAME"])
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
            raise


def _delete_schedule(kind, request_id):
    _delete(_name(kind, request_id))


def _schedule(kind, item, at, function_arn):
    """One-time schedule (replaced if it exists). A time already passed
    expires right away instead."""
    now = c.now_utc()
    if at <= now:
        _expire({"kind": kind, "locationId": item["locationId"], "requestId": item["requestId"]})
        return
    _create(_name(kind, item["requestId"]), at, {"action": "expire", "kind": kind, "locationId": item["locationId"],
                                                  "requestId": item["requestId"]}, function_arn)


def _remind_at(kind, item, at, function_arn):
    """A reminder schedule; a time already passed is skipped (no late reminders)."""
    name = f"{REMINDERS[kind]}-{item['requestId']}"
    if at <= c.now_utc():
        _delete(name)
        return False
    _create(name, at, {"action": "remind", "kind": kind, "locationId": item["locationId"],
                       "requestId": item["requestId"]}, function_arn)
    return True


def _local(day, hour, tz_name):
    """`hour`:00 on a local calendar day, as UTC (DST-safe: zoneinfo picks the offset of that day)."""
    local = datetime.combine(day, dtime(hour, 0), tzinfo=ZoneInfo(tz_name or "Europe/Stockholm"))
    return local.astimezone(timezone.utc)


def _create(name, at, payload, function_arn):
    _delete(name)
    target = {
        "Arn": function_arn,
        "RoleArn": os.environ["SCHEDULER_INVOKE_ROLE_ARN"],
        "Input": json.dumps(payload),
    }
    if os.environ.get("SCHEDULER_DLQ_ARN"):
        target["DeadLetterConfig"] = {"Arn": os.environ["SCHEDULER_DLQ_ARN"]}
    _scheduler().create_schedule(
        Name=name,
        GroupName=os.environ["SCHEDULE_GROUP_NAME"],
        ScheduleExpression=f"at({at.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')})",
        ScheduleExpressionTimezone="UTC",
        FlexibleTimeWindow={"Mode": "OFF"},
        ActionAfterCompletion="DELETE",
        Target=target,
    )


def _end_of_day(day, tz_name):
    local = datetime.combine(datetime.fromisoformat(day).date(), dtime(23, 59),
                             tzinfo=ZoneInfo(tz_name or "Europe/Stockholm"))
    return local.astimezone(timezone.utc)


def _context(item):
    tenant_row = tenant.get_tenant(item["tenantId"])
    location = tenant.get_location(item["tenantId"], item["locationId"]) if tenant_row else None
    return tenant_row or {}, location or {}


def _no_longer_wanted(item, invoice_id=None):
    """The request left SIGNED without this invoice (cancelled): it must not
    stay payable. Still SIGNED with a newer version is not that: the later
    stream record finishes with the same invoice."""
    return item["status"] != c.SIGNED and (not invoice_id or item.get("stripeInvoiceId") != invoice_id)


def _void(account, invoice_id, request_id):
    """A failed void raises, so the stream record is retried."""
    cs.void_invoice(account, invoice_id)
    logger.warning(json.dumps({"invoice": "voided_superseded", "requestId": request_id, "invoiceId": invoice_id}))


def _invoice_company(item):
    item = c.load(item["locationId"], item["requestId"])  # the stream image can be old (retries)
    if item.get("stripeInvoiceId"):
        return item["stripeInvoiceId"]
    tenant_row, location = _context(item)
    account = o.stripe_account(tenant_row, location)
    if not account:
        raise RuntimeError("no Stripe account can take charges for this restaurant")
    if _no_longer_wanted(item):
        # Never create one now, but an earlier attempt may have died between
        # Stripe and the database write.
        for invoice_id in cs.open_invoices(account, item):
            _void(account, invoice_id, item["requestId"])
        return "none"
    settings = c.settings_of(location)
    offer = c.load_offer(item["requestId"], item["signedOfferVersion"])
    invoice = cs.invoice(item, offer, account, settings, location)
    now = c.now_utc()
    try:
        c.transact([
            c.head_update(item, to_status=c.CONFIRMED, sets=[
                "stripeInvoiceId = :id", "invoiceNumber = :num", "invoiceUrl = :url", "invoiceStatus = :st",
                "stripeAccountId = :acct", "notice = :n", "updatedAt = :now", "invoicedAt = :now"],
                values={":id": invoice["id"], ":num": invoice.get("number") or "-",
                        ":url": invoice.get("hosted_invoice_url") or "-", ":st": invoice.get("status") or "open",
                        ":acct": account, ":n": c.notice(c.N_CONFIRMED, now), ":now": c.iso(now)},
                expected=c.SIGNED),
            c.audit_put(item["requestId"], "invoiced", "system", now, invoice=invoice["id"],
                        number=invoice.get("number")),
        ])
    except c.InvalidState:
        logger.info(json.dumps({"invoice": "superseded", "requestId": item["requestId"]}))
        fresh = c.load(item["locationId"], item["requestId"])
        if _no_longer_wanted(fresh, invoice["id"]):
            _void(account, invoice["id"], item["requestId"])
    return invoice["id"]


def _expire(payload):
    kind = payload.get("kind")
    try:
        item = c.load(payload.get("locationId") or "", payload.get("requestId") or "")
    except c.NotFound:
        return "gone"
    if item["status"] not in EXPIRABLE.get(kind, ()):
        return "moved_on"
    if item["status"] == c.SIGNED and (item.get("paid") or item.get("customerType") == c.COMPANY):
        return "paid" if item.get("paid") else "invoiced"  # a company's binding contract is invoiced, never expired
    if item["status"] == c.SIGNED:
        # An open Checkout must not take money for an expired request; a
        # payment that still lands is refunded by catering-stripe-webhook.
        cs.expire_checkout(item.get("stripeAccountId"), item.get("checkoutSessionId"))
    what = "countersign" if item["status"] == c.CUSTOMER_SIGNED else kind  # countersign: the restaurant was late
    sets = ["notice = :n", "updatedAt = :now", "expiredAt = :now", "capacityHeld = :zero"]
    now = c.now_utc()
    values = {":n": c.notice(c.N_EXPIRED, now, what=what), ":now": c.iso(now), ":zero": 0}
    order = (item.get("signing") or {}).get("order")
    if item["status"] in (c.OFFER_SENT, c.CUSTOMER_SIGNED) and order and not _cancel_order(order, item["requestId"]):
        sets.append("staleSigningOrder = :so")  # the signing webhook cancels it (it has the secret)
        values[":so"] = order
    _, location = _context(item)
    # A signed contract keeps its signing record (signers, locked evidence, PDF).
    removes = [] if item["status"] == c.SIGNED else ["signing"]
    try:
        c.transact([
            c.head_update(item, to_status=c.EXPIRED, sets=sets, values=values, removes=removes),
            c.capacity_change(item["locationId"], c.settings_of(location), item["deliveryDate"],
                              -int(item.get("capacityHeld") or 0)),
            c.audit_put(item["requestId"], "expired", "system", now, kind=kind),
        ])
    except c.InvalidState:
        return "moved_on"
    return "expired"


def _cancel_order(order, request_id):
    """Cancels the provider's open document of an expired offer; False when
    it could not (no provider secret here, or the provider failed)."""
    if order.get("provider") == "simulator":
        return True  # nothing open anywhere
    from shared import signing  # noqa: PLC0415
    if signing.retired(order):
        return True  # a retired provider's order: nothing Booqy can (or needs to) close, never kept as stale
    if not os.environ.get("SIGNING_PROVIDER_SECRET_ARN"):
        logger.warning(json.dumps({"expire": "cancel_deferred", "requestId": request_id}))
        return False
    from shared import catering_signing as sign  # noqa: PLC0415 - only with the provider secret
    if sign.cancel_quietly(order):
        return True
    logger.warning(json.dumps({"expire": "cancel_failed", "requestId": request_id}))
    return False


def _remind(payload):
    """A reminder firing: a notice when it still applies, else a no-op."""
    kind = payload.get("kind")
    if kind not in REMINDERS:
        return "unknown"
    try:
        item = c.load(payload.get("locationId") or "", payload.get("requestId") or "")
    except c.NotFound:
        return "gone"
    customer_signed = bool(((item.get("signing") or {}).get("signatures") or {}).get("customer"))
    applies = {"owner": item["status"] == c.REQUESTED,
               "sign": item["status"] == c.OFFER_SENT and c.offer_at_customer(item) and not customer_signed,
               "day": item["status"] == c.CONFIRMED,
               "countersign": item["status"] == c.CUSTOMER_SIGNED,
               "countersign_last": item["status"] == c.CUSTOMER_SIGNED}[kind]
    if not applies:
        return "moved_on"
    now = c.now_utc()
    try:
        c.transact([
            c.head_update(item, sets=["notice = :n", "updatedAt = :now"],
                          values={":n": c.notice(_NOTICE[kind], now, **_NOTICE_EXTRA.get(kind, {})),
                                  ":now": c.iso(now)}),
            c.audit_put(item["requestId"], f"reminder_{kind}", "system", now),
        ])
    except c.InvalidState:
        return "moved_on"
    return "reminded"


def _at_customer(item):
    """When the current version reached the guest (None: not yet)."""
    return (item.get("sentToCustomerAt") or item.get("restaurantSignedAt")) if c.offer_at_customer(item) else None


def _reminders(new, old, function_arn):
    """Creates and deletes the reminder schedules for this change."""
    status, before = new.get("status"), old.get("status")
    request_id = new["requestId"]
    done = []
    if status == c.REQUESTED and before != c.REQUESTED:
        _, location = _context(new)
        hours = c.settings_of(location)["ownerReminderHours"]
        if hours and new.get("createdAt"):
            if _remind_at("owner", new, c.parse_iso(new["createdAt"]) + timedelta(hours=hours), function_arn):
                done.append("owner")
    if before == c.REQUESTED and status != c.REQUESTED:
        _delete(f"{REMINDERS['owner']}-{request_id}")
    if status == c.OFFER_SENT and _at_customer(new) and _at_customer(new) != _at_customer(old) \
            and new.get("validUntil"):
        _, location = _context(new)
        days = c.settings_of(location)["signReminderDaysBefore"]
        if days:
            day = date.fromisoformat(new["validUntil"]) - timedelta(days=days)
            if _remind_at("sign", new, _local(day, 10, location.get("timezone")), function_arn):
                done.append("sign")
    if before in (c.OFFER_SENT, c.CHANGE_REQUESTED) and status != c.OFFER_SENT:
        _delete(f"{REMINDERS['sign']}-{request_id}")
    if status == c.CUSTOMER_SIGNED and before != c.CUSTOMER_SIGNED and new.get("customerSignedAt"):
        _, location = _context(new)
        hours = c.settings_of(location)["ownerReminderHours"]
        at = c.parse_iso(new["customerSignedAt"]) + timedelta(hours=hours)
        deadline = new.get("countersignBy") or new.get("validUntil")
        last_day = _local(date.fromisoformat(deadline), 10, location.get("timezone")) if deadline else None
        # The last-day reminder covers a regular one that would fire on or after it.
        if hours and (not last_day or at < last_day):
            if _remind_at("countersign", new, at, function_arn):
                done.append("countersign")
        if last_day and _remind_at("countersign_last", new, last_day, function_arn):
            done.append("countersign_last")
    if before == c.CUSTOMER_SIGNED and status != c.CUSTOMER_SIGNED:
        _delete(f"{REMINDERS['countersign']}-{request_id}")
        _delete(f"{REMINDERS['countersign_last']}-{request_id}")
    if status == c.CONFIRMED and before != c.CONFIRMED and new.get("deliveryDate"):
        _, location = _context(new)
        if c.settings_of(location)["dayBeforeReminder"]:
            day = date.fromisoformat(new["deliveryDate"]) - timedelta(days=1)
            if _remind_at("day", new, _local(day, 10, location.get("timezone")), function_arn):
                done.append("day")
    if before == c.CONFIRMED and status == c.CANCELLED:
        _delete(f"{REMINDERS['day']}-{request_id}")
    return done


def _record(record, function_arn):
    new = c.deserialize(record["dynamodb"].get("NewImage"))
    old = c.deserialize(record["dynamodb"].get("OldImage"))
    if not str(new.get("SK", "")).startswith("REQUEST#"):
        return "skip"
    status, before = new.get("status"), old.get("status")
    request_id = new["requestId"]
    reminded = _reminders(new, old, function_arn)
    if reminded:
        logger.info(json.dumps({"reminders": reminded, "requestId": request_id}))

    if status == c.SIGNED and new.get("customerType") == c.COMPANY and not new.get("stripeInvoiceId"):
        if before != c.SIGNED:
            _delete_schedule("offer", request_id)  # binding and invoiced: nothing left to expire
        return f"invoiced:{_invoice_company(new)}"

    if status == c.CUSTOMER_SIGNED and before != c.CUSTOMER_SIGNED:
        _, location = _context(new)
        _schedule("offer", new, _end_of_day(new.get("countersignBy") or new["validUntil"], location.get("timezone")),
                  function_arn)
        return "countersign_timer"
    if status == c.SIGNED and before != c.SIGNED and new.get("customerType") == c.PRIVATE and new.get("payBy") \
            and c.customer_first(new):
        _, location = _context(new)
        _schedule("offer", new, _end_of_day(new["payBy"], location.get("timezone")), function_arn)
        return "payment_timer"

    if status == c.REQUESTED and before != c.REQUESTED and new.get("expiresAt"):
        _schedule("request", new, c.parse_iso(new["expiresAt"]), function_arn)
        return "request_timer"
    if before == c.REQUESTED and status != c.REQUESTED:
        _delete_schedule("request", request_id)

    if status == c.OFFER_SENT and (before != c.OFFER_SENT
                                    or new.get("currentOfferVersion") != old.get("currentOfferVersion")):
        _, location = _context(new)
        _schedule("offer", new, _end_of_day(new["validUntil"], location.get("timezone")), function_arn)
        return "offer_timer"
    if before in (c.OFFER_SENT, c.CUSTOMER_SIGNED, c.CHANGE_REQUESTED, c.SIGNED) and status in _LEAVES_OFFER:
        _delete_schedule("offer", request_id)
        return "offer_timer_removed"
    return "nothing"


def _cert_check():
    """Emits BankIdCertDaysLeft once. Not configured stays quiet; a configured
    provider whose certificate or secret can't be read raises, so the
    invocation fails: the catering-lifecycle errors alarm fires and the
    scheduler retries, then dead-letters (no silent day without a datapoint)."""
    try:
        from shared import bankid  # noqa: PLC0415 - only this action needs it
        days = bankid.cert_days_left()
    except Exception as exc:
        logger.warning(json.dumps({"certCheck": "failed", "error": type(exc).__name__}))
        raise
    if days is None:
        logger.info(json.dumps({"certCheck": "not_configured"}))
        return "not_configured"
    print(json.dumps({
        "_aws": {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": [{
            "Namespace": f"Booqy/{os.environ.get('ENVIRONMENT', 'dev')}", "Dimensions": [[]],
            "Metrics": [{"Name": "BankIdCertDaysLeft", "Unit": "Count"}]}]},
        "BankIdCertDaysLeft": days,
    }))
    logger.info(json.dumps({"certCheck": "ok", "daysLeft": days}))
    return "emitted"


def handler(event, context):
    function_arn = getattr(context, "invoked_function_arn", None) or os.environ.get("SELF_ARN", "")
    if isinstance(event, dict) and event.get("action") == "expire":
        result = _expire(event)
        logger.info(json.dumps({"expire": event.get("requestId"), "kind": event.get("kind"), "result": result}))
        return {"result": result}
    if isinstance(event, dict) and event.get("action") == "remind":
        result = _remind(event)
        logger.info(json.dumps({"remind": event.get("requestId"), "kind": event.get("kind"), "result": result}))
        return {"result": result}
    if isinstance(event, dict) and event.get("action") == "cert_check":
        return {"result": _cert_check()}
    if isinstance(event, dict) and event.get("action") == "reconcile":
        logger.warning(json.dumps({"reconcile": "requested", "source": event.get("source")}))
        return {"result": "logged"}
    failures = []
    for record in (event or {}).get("Records") or []:
        sequence = (record.get("dynamodb") or {}).get("SequenceNumber")
        try:
            if record.get("eventName") in ("INSERT", "MODIFY"):
                result = _record(record, function_arn)
                logger.info(json.dumps({"record": sequence, "result": result}))
        except (BotoCoreError, ClientError, stripe.StripeError, stripe.StripeUnavailable, RuntimeError,
                c.NotFound):
            logger.exception("lifecycle failed for record %s", sequence)
            if sequence:
                failures.append({"itemIdentifier": sequence})
    return {"batchItemFailures": failures}
