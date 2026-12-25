"""mark-arrived (staff reservation actions)

TRIGGER:
    API Gateway -- Auth: JWT (owner_user, staff_user)
    POST  /locations/{locationId}/reservations/{reservationId}/status
          {"status": "arrived" | "left" | "reserved" | "no_show" | "cancelled",
           "reason": "...", "cancelledBy": "guest"}
    PATCH /locations/{locationId}/reservations/{reservationId}
          guest details, party size, notes, and/or a move:
          {"date", "startTime", "tableIds"}
          or, on its own, a new end: {"endTime", "overrideRule"}
          (extend / shorten, docs/RESERVATIONS.md "Booking length")
          A changed partySize also restamps the card guarantee's fees and
          answers partyChange (docs/RESERVATIONS.md "Changing the party");
          a reserved booking that grows past the card threshold without a
          card gets the card link by SMS (shared/card_link.py, Stripe
          Checkout page, the table and status stay); {"sendCardLink": true}
          sends it again (at most 3 per booking)
    POST  /locations/{locationId}/reservations/{reservationId}/payment
          {"action": "charge"}                 charge / retry the fee
          {"action": "refund", "amount": öre,  refund (owner only; amount
           "reason", "notifyGuest"}            optional = the rest; reason shown
                                               to the guest; notifyGuest default
                                               true = fee_refunded email + SMS;
                                               rules in shared/refunds.py)

PURPOSE:
    Everything the restaurant does with a booking after it exists:
      reserved  -> arrived            guest showed up (from 3 h before)
      arrived   -> left               paid and gone: leftAt, tables released
                                      at once (shared/departure.py); the
                                      status stays arrived. Restaurants with
                                      the "ordering" feature do this through
                                      table-order instead (409
                                      leave_in_orders)
      left      -> arrived            undo, if the table is still free
      arrived   -> reserved           undo a mis-tap (before the end)
      reserved  -> no_show            after start + the location's grace
                                      period; frees the tables
      no_show   -> arrived            the guest came late after all
      reserved/pending -> cancelled   restaurant cancels; frees the tables.
                                      With "cancelledBy": "guest" (the phone
                                      assistant only) it is the guest's own
                                      cancel: receipt instead of apology, no
                                      fee by itself (staff may charge it)
    Guest notices: cancelling and moving to another date/time notify the
    guest (email/SMS via the Reservation stream) unless the body has
    "notifyGuest": false. Table-only moves, arrivals and no-shows don't,
    and neither does cancelling a booking still pending (waiting for the
    card): its guest never got a confirmation, and its card page is closed
    (best effort, guarantee.close_card_page).

    A drop-in (source walk_in) is arrived from the start and not bound by
    opening hours: it may still change tables, time (today) and party while
    arrived, and its end may pass closing.

    A seated guest's new table has to be free from now to their end, not for
    the whole booked time. Where tables take orders the admin moves them with
    table-order (guests/{reservationId}/move), which takes the open order
    along; this function cannot see orders, on purpose.

    A move re-checks availability with the shared engine (ignoring the
    booking's own holds) and swaps holds, locks and - for a new date - the
    row itself in ONE transaction, so it can't collide with a guest booking.
    Editing tables or the party keeps the booking's own end (its rule
    snapshot); a move to another time takes that time's rule. Staff extend
    or shorten with endTime: 15-minute steps, never past closing, free on
    every table, within the snapshot rule unless overrideRule (logged).
    Every change appends to the booking's history (who, when, what).

    Card guarantee (shared/guarantee.py): no_show on a guaranteed booking
    charges the no-show fee the guest accepted at booking, unless the body
    says "chargeFee": false (waived). The tables are freed first; the
    charge result lands as no_show_charged / no_show_charge_failed (the
    guest gets a receipt, the restaurant an email on failure). A failed or
    interrupted charge can be retried with POST .../payment - an interrupted
    attempt is re-sent with the same Stripe idempotency key, so it can
    never charge twice. Refunds are owner only.

    Multi-tenant: token's tenant; staff limited to their own location.

ENV_VARS:
    ENVIRONMENT, TENANT_TABLE_NAME, LOCATION_TABLE_NAME, LOCATION_ID_INDEX_NAME,
    PUBLISHED_LAYOUT_SNAPSHOT_TABLE_NAME, SLOT_OCCUPANCY_TABLE_NAME,
    RESERVATION_TABLE_NAME, USER_TABLE_NAME,
    STRIPE_SECRET_ARN, STRIPE_API_VERSION (fees, refunds, the card link page)
    NOTIFICATION_FUNCTION_NAME (notification:live alias ARN: the card link
        SMS, RequestResponse; unset: no link, cardLinkSkipped sms_unavailable)
    SHORT_LINK_BASE (the SMS link's short form; unset: no link)
    FINANCE_TABLE_NAME, SMS_PLATFORM_PARTS_PER_MONTH (optional: is the
        month's SMS allowance used up, for partyChange.notified; read only)

AWS RESOURCE ACCESS:
    Item access on the reservation and slot occupancy tables, read on the
    published layouts, GetItem on the finance table (the month's SMS count),
    GetSecretValue on the Stripe key,
    lambda:InvokeFunction on notification:live only (the card link SMS).

Full details: docs/RESERVATIONS.md
"""

import json
import os
import logging
from datetime import date, timedelta
from decimal import Decimal

from botocore.exceptions import BotoCoreError, ClientError

from shared import availability, booking_rules, card_link, departure, dynamo, guarantee, http, marketing, refunds
from shared import sms, sms_quota, table_names, table_orders, tenant
from shared import reservations as r
from shared import stripe_client as stripe
from shared import super_access

_STATUS = "/locations/{locationId}/reservations/{reservationId}/status"
_EDIT = "/locations/{locationId}/reservations/{reservationId}"
_PAYMENT = "/locations/{locationId}/reservations/{reservationId}/payment"
_ARRIVE_EARLY = timedelta(hours=3)
_EDIT_FIELDS = {"date", "startTime", "tableIds", "partySize", "name", "email",
                "phone", "notes", "language", "notifyGuest", "endTime", "overrideRule", "waiveCard",
                "sendCardLink"}
# Stripe's answer when the card page of a cancelled booking is closed.
CARD_PAGE_CLOSE_SECONDS = 5
logger = logging.getLogger()
logger.setLevel(logging.INFO)


def _grace(location):
    try:
        return timedelta(hours=float(Decimal(str(location.get("gracePeriodHours", 0)))))
    except (ArithmeticError, TypeError, ValueError):
        return timedelta(0)


def _status_update(item, new_status, actor, now, *, release=False, retake=None, reason=None,
                   notice=None):
    entry = r.history_entry("status", actor, now, status=new_status, previous=item["status"], reason=reason)
    ops = []
    if release:
        versions = r.read_lock_versions(item["locationId"], item["date"], item.get("tableIds") or [])
        ops += r.lock_updates(item["locationId"], item["date"], versions) + r.release_items(item)
        ops += guarantee.marker_delete_ops(item)
    if retake:
        ops += retake
    expression = ("SET #s = :new, updatedAt = :now, updatedBy = :by, "
                  "history = list_append(if_not_exists(history, :empty), :entry), "
                  "version = if_not_exists(version, :zero) + :one")
    if release:
        expression += ", holdsReleased = :true"
    removes = ["pendingExpiresAt"] if release and item.get("pendingExpiresAt") else []
    if notice:
        expression += ", notice = :notice"
    if new_status == r.CANCELLED_BY_GUEST:
        expression += ", cancelledAt = :now"  # the late fee counts from it
    if retake:
        removes.append("holdsReleased")
    if removes:
        expression += " REMOVE " + ", ".join(removes)
    ops.append({
        "Update": {
            "TableName": r.reservation_table(),
            "Key": r.serialize(r.reservation_key(item["locationId"], item["date"], item["reservationId"])),
            "UpdateExpression": expression,
            # Version guarded: a staff edit (party restamp, tables moved) that
            # committed after this request read the booking wins, and this
            # request answers 409 changed_retry instead of charging or
            # releasing from a stale copy.
            "ConditionExpression": "#s = :old AND (attribute_not_exists(version) OR version = :v)",
            "ExpressionAttributeNames": {"#s": "status"},
            "ExpressionAttributeValues": r.serialize({
                ":new": new_status, ":old": item["status"], ":v": int(item.get("version", 0)),
                ":now": r.iso(now), ":by": actor,
                ":entry": [entry], ":empty": [], ":zero": 0, ":one": 1,
                ":true": True if release else None, ":notice": notice,
            }),
        }
    })
    r.transact(ops)
    updated = {**item, "status": new_status, "updatedAt": r.iso(now), "updatedBy": actor,
               "version": int(item.get("version", 0)) + 1,
               "history": (item.get("history") or []) + [entry]}
    if release:
        updated["holdsReleased"] = True
        updated.pop("pendingExpiresAt", None)
    if retake:
        updated.pop("holdsReleased", None)
    if notice:
        updated["notice"] = notice
    return updated


def _set_status(event, ctx, item):
    data = http.body(event, allowed={"status", "reason", "notifyGuest", "chargeFee", "cancelledBy"})
    notify = r.notify_flag(data)
    charge_fee = data.get("chargeFee", True)
    if not isinstance(charge_fee, bool):
        raise ValueError("chargeFee must be true or false")
    wanted = data.get("status")
    reason = data.get("reason")
    if reason is not None and (not isinstance(reason, str) or len(reason) > 300):
        raise ValueError("reason must be a string of at most 300 characters")
    by_guest = "cancelledBy" in data
    if by_guest and (data["cancelledBy"] != "guest" or wanted != "cancelled" or not tenant.is_system_sub(ctx.sub)):
        raise ValueError("cancelledBy is only for the phone assistant cancelling for the guest")
    now = r.now_utc()
    current = item["status"]
    starts, ends = r.parse_iso(item["bookedFor"]), r.parse_iso(item["endsAt"])

    if wanted == "left":
        # Where tables take orders, only table-order may do this: it can see
        # whether an order is still open (this function cannot, on purpose).
        if ((ctx.tenant.get("entitlements") or {}).get("features") or {}).get("ordering"):
            raise r.InvalidState("leave_in_orders")
        ops, updated = departure.leave(item, ctx.sub, now)
        try:
            r.transact(ops)
        except r.Conflict:
            raise r.Conflict("changed_retry") from None
        return updated
    if wanted == "arrived" and current == r.ARRIVED and departure.has_left(item):
        # Pressed "Har gått" by mistake: back at the table, if it is still free.
        ops, updated = departure.come_back(item, ctx.sub, now, ctx.location)
        r.transact(ops)
        return updated
    if wanted == "arrived":
        if current not in (r.RESERVED, r.NO_SHOW):
            raise r.InvalidState("not_arrivable")
        if now < starts - _ARRIVE_EARLY:
            raise r.InvalidState("too_early")
        if current == r.NO_SHOW:
            # Late after all: only while the booking runs, and only if the
            # tables weren't given away meanwhile - the holds come back.
            if now >= ends:
                raise r.InvalidState("already_ended")
            retake = departure.retake_holds(item, now, ctx.location) if item.get("holdsReleased") else None
            return _status_update(item, r.ARRIVED, ctx.sub, now, retake=retake, reason=reason)
        return _status_update(item, r.ARRIVED, ctx.sub, now, reason=reason)
    if wanted == "reserved":
        if current != r.ARRIVED or now >= ends or departure.has_left(item):
            raise r.InvalidState("cannot_undo")
        return _status_update(item, r.RESERVED, ctx.sub, now, reason=reason)
    if wanted == "no_show":
        if current != r.RESERVED:
            raise r.InvalidState("not_reserved")
        if now < starts + _grace(ctx.location):
            raise r.InvalidState("grace_period_not_over")
        fee = guarantee.no_show_fee(item) if charge_fee else 0
        waived = bool(guarantee.no_show_fee(item)) and not charge_fee
        item = _status_update(item, r.NO_SHOW, ctx.sub, now, release=True,
                              reason=(reason or "fee waived") if waived else reason)
        if fee:
            item = guarantee.run_charge(item, guarantee.KIND_NO_SHOW, now, ctx.sub, amount=fee)
        return item
    if wanted == "cancelled":
        if current not in r.ACTIVE:
            raise r.InvalidState("not_cancellable")
        if now >= ends:
            raise r.InvalidState("already_ended")
        # A booking still waiting for the card never had a confirmation:
        # cancelling it tells the guest nothing (it may be a mistyped number).
        status, kind = ((r.CANCELLED_BY_GUEST, r.NOTICE_CANCELLED_BY_GUEST) if by_guest
                        else (r.CANCELLED_BY_RESTAURANT, r.NOTICE_CANCELLED_BY_RESTAURANT))
        notice = r.notice(kind, now) if notify and current != r.PENDING and r.can_be_notified(item) else None
        return _status_update(item, status, ctx.sub, now, release=True,
                              reason=reason, notice=notice)
    raise ValueError("status must be arrived, left, reserved, no_show or cancelled")


def _payment(event, ctx, item):
    data = http.body(event, allowed={"action", "amount", "reason", "notifyGuest"})
    action = data.get("action")
    now = r.now_utc()
    status = item["status"]
    payment = item.get("payment") or {}
    if action == "charge":
        if status in (r.NO_SHOW, r.NO_SHOW_CHARGE_FAILED):
            if not guarantee.no_show_fee(item):
                raise r.InvalidState("no_fee")
            return guarantee.run_charge(item, guarantee.KIND_NO_SHOW, now, ctx.sub)
        if status in (r.CANCELLED_BY_GUEST, r.CANCELLED_CHARGE_FAILED):
            amount = int(payment.get("amount") or 0) if payment.get("kind") == guarantee.KIND_LATE_CANCEL else 0
            if not amount:
                cancelled_at = item.get("cancelledAt")
                amount = (guarantee.late_cancel_fee(item, r.parse_iso(cancelled_at))
                          if cancelled_at else 0)
            if not amount:
                raise r.InvalidState("no_fee")
            return guarantee.run_charge(item, guarantee.KIND_LATE_CANCEL, now, ctx.sub, amount=amount)
        raise r.InvalidState("not_chargeable")
    if action == "refund":
        if not ctx.is_owner:
            raise tenant.TenantError(403, "owner_only")
        try:
            return guarantee.refund(item, data.get("amount"), now, ctx.sub,
                                    reason=refunds.parse_reason(data.get("reason")),
                                    notify=refunds.parse_notify(data.get("notifyGuest")))
        except stripe.StripeError as exc:
            raise _RefundRefused(exc.code) from exc
    raise ValueError("action must be charge or refund")


class _RefundRefused(Exception):
    """Stripe refused an owner refund: not a card decline (no card to change),
    502 refund_failed as for orders, so the screen says to check Stripe."""


def _own_minutes(item):
    return availability.minute_of_day(item["endTime"]) - availability.minute_of_day(item["startTime"])


def _extend(ctx, item, end_time, override, now):
    """Staff change a booking's end (extend or shorten) on the 15-minute
    grid. Longer than the rule snapshot needs the snapshot to allow it,
    within its max and not into a window without extension - unless staff
    override it (logged). Never past closing, never into another booking
    on any of its tables; the slot rows are swapped in one transaction."""
    if item["status"] not in (r.RESERVED, r.ARRIVED):
        raise r.InvalidState("not_extendable")
    if departure.has_left(item):
        raise r.InvalidState("guest_left")
    location_id, date_str = item["locationId"], item["date"]
    start = availability.minute_of_day(item["startTime"])
    end = availability.minute_of_day(r.validate_time(end_time, "endTime"))
    if end < start:
        # Past midnight ("00:15" after 23:00): bookings end by 24:00 on their own day.
        raise r.InvalidState("after_closing")
    walk_in = item.get("source") == "walk_in" or item.get("dropIn") is True  # or seated from the queue
    # A drop-in starts on any 5 minutes: its quarters may count from its start.
    # 23:59 is midnight: a booking ends on the date it starts.
    if end_time != r.DAY_END and end % booking_rules.TIME_STEP and not (walk_in and (end - start) % booking_rules.TIME_STEP == 0):
        raise ValueError(f"endTime must be in steps of {booking_rules.TIME_STEP} minutes")
    if end - start < booking_rules.MIN_MINUTES:
        raise ValueError(f"endTime must be at least {booking_rules.MIN_MINUTES} minutes after startTime")
    if end == availability.minute_of_day(item["endTime"]):
        return None
    availability.set_tenant(ctx.tenant_id)
    location = availability.read_location(location_id)
    if location is None:
        raise r.NotFound
    # A drop-in is not bound by opening hours: staff decide how long it sits.
    if not walk_in:
        closes = availability.closing_minute(location, date_str, start)
        if closes is None or end > closes:
            raise r.InvalidState("after_closing")
    rule = r.booking_rule(item)
    extended = (end - start) - rule["durationMinutes"]
    overridden = False
    # Only a longer extension than the booking has needs the rule; shortening never does.
    if extended > 0 and extended > _own_minutes(item) - rule["durationMinutes"]:
        blocked = booking_rules.blocking_window(
            location.get("bookingTimeRules"), date.fromisoformat(date_str),
            start + rule["durationMinutes"], end)
        if not rule["extensionAllowed"] or extended > rule["maxExtensionMinutes"] or blocked:
            if not override:
                if blocked and rule["extensionAllowed"] and extended <= rule["maxExtensionMinutes"]:
                    raise r.InvalidState("window_not_extendable")
                raise r.InvalidState("not_extendable" if not rule["extensionAllowed"]
                                     else "extension_too_long")
            overridden = True
    try:
        ends_at = availability.local_instant(location, date_str, end)
        starts_at = availability.local_instant(location, date_str, start)
    except ValueError:
        raise ValueError("endTime falls on a clock change") from None
    if ends_at - starts_at != timedelta(minutes=end - start):
        raise ValueError("endTime falls on a clock change")
    if ends_at <= now:
        raise r.InvalidState("already_ended")

    tables = item.get("tableIds") or []
    versions = r.read_lock_versions(location_id, date_str, tables)
    new_end = f"{end // 60:02d}:{end % 60:02d}"
    if departure.taken_from(item, tables, now, ctx.location, end_time=new_end) is not None:
        raise r.Conflict("table_taken")
    ops = r.lock_updates(location_id, date_str, versions)
    for t in tables:
        ops.append({"Delete": {
            "TableName": r.occupancy_table(),
            "Key": r.serialize(r.slot_key(location_id, date_str, item["startTime"], item["endTime"], t)),
            # TTL may already have removed the row (extending after the old end).
            "ConditionExpression": "attribute_not_exists(PK) OR reservationId = :rid",
            "ExpressionAttributeValues": r.serialize({":rid": item["reservationId"]}),
        }})
    ops += r.hold_items(location_id, date_str, item["startTime"], new_end, tables,
                        item["reservationId"], ends_at, now=now)
    action = "extended" if end > availability.minute_of_day(item["endTime"]) else "shortened"
    entry = r.history_entry(action, ctx.sub, now, previous=item["endTime"], endTime=new_end,
                            override=True if overridden else None)
    version = int(item.get("version", 0))
    new_item = {**item, "endTime": new_end, "endsAt": r.iso(ends_at), "extendedMinutes": max(extended, 0),
                "ttl": r.retention_ttl(ends_at), "updatedAt": r.iso(now), "updatedBy": ctx.sub,
                "version": version + 1, "history": (item.get("history") or []) + [entry]}
    if "bookingRule" not in item:
        new_item["bookingRule"] = rule  # the derived rule of an older booking, frozen now
    new_item.pop("notice", None)
    ops.append({"Put": {
        "TableName": r.reservation_table(), "Item": r.serialize(new_item),
        "ConditionExpression": "#s = :status AND (attribute_not_exists(version) OR version = :v)",
        "ExpressionAttributeNames": {"#s": "status"},
        "ExpressionAttributeValues": r.serialize({":status": item["status"], ":v": version}),
    }})
    ops.append({"Update": {
        "TableName": r.reservation_table(),
        "Key": r.serialize(r.pointer_key(location_id, item["reservationId"])),
        "UpdateExpression": "SET #ttl = :ttl",
        "ConditionExpression": "attribute_exists(PK)",
        "ExpressionAttributeNames": {"#ttl": "ttl"},
        "ExpressionAttributeValues": r.serialize({":ttl": new_item["ttl"]}),
    }})
    r.transact(ops)
    return new_item


def _party_fees(ctx, item, party, now, waive):
    """What a staff change of partySize does to the card guarantee, decided
    from the stored booking only (never the live policy for a card already
    on file). Returns (sets, drops, entries, log, summary):
      card on file      the snapshot is restamped: the per-person amounts
                        the guest accepted times the new party, same card
      no card, grown past minPartySize (RESERVED, not a walk-in)
                        item.cardNeeded = the amounts that will apply; the
                        table is never touched; `waive` skips it (logged)
      cardNeeded already there   restamped, or dropped when the party fell
                        back under the threshold
    Refuses (409 charge_started) once a fee charge started for the booking."""
    old = int(item.get("partySize") or 0)
    snap = item.get("guarantee") if isinstance(item.get("guarantee"), dict) else None
    if snap and item.get("payment"):
        raise r.InvalidState("charge_started")
    if snap and item["status"] == r.PENDING and not item.get("stripePaymentMethodId"):
        # The guest is on the card page with the OLD amounts and confirming
        # the card never restamps: refuse rather than leave a stale snapshot.
        raise r.InvalidState("pending_card")
    sets, drops, entries = {}, [], []
    log = {"previousPartySize": old, "partySize": party}
    previous = (int(snap.get("noShowFee") or 0), int(snap.get("lateCancelFee") or 0)) if snap else (0, 0)
    fees, currency = previous, (snap or {}).get("currency", guarantee.CURRENCY)
    cutoff = int((snap or {}).get("cancelCutoffHours") or 0) if snap else None
    waived = False
    needed = item.get("cardNeeded") if isinstance(item.get("cardNeeded"), dict) else None
    if guarantee.is_guaranteed(item):
        new_snap = guarantee.restamp(item, party)
        sets["guarantee"] = new_snap
        fees = (int(new_snap["noShowFee"]), int(new_snap["lateCancelFee"]))
        log.update({"previousNoShowFee": previous[0], "noShowFee": fees[0],
                    "previousLateCancelFee": previous[1], "lateCancelFee": fees[1]})
    elif item["status"] == r.RESERVED and item.get("source") != "walk_in":
        required_now = guarantee.required(ctx.location, ctx.tenant, party)
        if needed and waive:
            drops += ["cardNeeded", "cardLink"]
            waived = True
            entries.append(r.history_entry("guarantee_waived", ctx.sub, now))
        elif needed:
            if required_now:
                sets["cardNeeded"] = guarantee.card_needed(ctx.location, party, needed.get("since") or r.iso(now))
            else:
                drops += ["cardNeeded", "cardLink"]  # an open card page is closed after the write
        elif required_now and party > old and not guarantee.required(ctx.location, ctx.tenant, old):
            if waive:
                waived = True
                entries.append(r.history_entry("guarantee_waived", ctx.sub, now))
            else:
                sets["cardNeeded"] = guarantee.card_needed(ctx.location, party, r.iso(now))
                entries.append(r.history_entry(
                    "card_needed", ctx.sub, now, partySize=party, noShowFee=sets["cardNeeded"]["noShowFee"],
                    lateCancelFee=sets["cardNeeded"]["lateCancelFee"]))
    if "cardNeeded" in sets:
        fees = (int(sets["cardNeeded"]["noShowFee"]), int(sets["cardNeeded"]["lateCancelFee"]))
        currency, cutoff = sets["cardNeeded"]["currency"], int(sets["cardNeeded"]["cutoffHours"])
    summary = {
        "from": old, "to": party, "noShowFee": fees[0], "lateCancelFee": fees[1],
        "previousNoShowFee": previous[0], "previousLateCancelFee": previous[1], "currency": currency,
        "cardOnFile": bool(item.get("stripePaymentMethodId")), "cardRequired": "cardNeeded" in sets,
        # Set once the card link SMS went out, after the write (_card_link).
        "cardLinkSent": False, "cardWaived": waived, "notified": False,
    }
    if cutoff is not None:
        summary["cancelCutoffHours"] = cutoff
    return sets, drops, entries, log, summary


def _waive_card(ctx, item, now):
    """Staff skip the missing card of a booking that grew past the threshold:
    item.cardNeeded is cleared (logged), version guarded."""
    entry = r.history_entry("guarantee_waived", ctx.sub, now)
    new_item = {k: v for k, v in item.items() if k not in ("cardNeeded", "cardLink")}
    version = int(item.get("version", 0))
    new_item.update({"updatedAt": r.iso(now), "updatedBy": ctx.sub, "version": version + 1,
                     "history": (item.get("history") or []) + [entry]})
    r.transact([{"Update": {
        "TableName": r.reservation_table(),
        "Key": r.serialize(r.reservation_key(item["locationId"], item["date"], item["reservationId"])),
        "UpdateExpression": "SET updatedAt = :now, updatedBy = :by, version = :next, "
                            "history = list_append(if_not_exists(history, :empty), :entry) "
                            "REMOVE cardNeeded, cardLink",
        "ConditionExpression": "#s = :status AND (attribute_not_exists(version) OR version = :v)",
        "ExpressionAttributeNames": {"#s": "status"},
        "ExpressionAttributeValues": r.serialize({
            ":now": r.iso(now), ":by": ctx.sub, ":next": version + 1, ":entry": [entry], ":empty": [],
            ":status": item["status"], ":v": version}),
    }}])
    return new_item


def _link_closes(before, after):
    """The edit drops an open card link (need waived or gone, a new date or
    time): its page is closed after the write."""
    link = before.get("cardLink")
    return isinstance(link, dict) and not link.get("doneAt") and not isinstance(after.get("cardLink"), dict)


def _link_will_text(ctx, after, now, notify):
    """The card link SMS goes out right after this write (_card_link without
    force): the change notice then skips its own SMS (the card link text says
    the time and the party), the email still goes."""
    if not notify or not isinstance(after.get("cardNeeded"), dict):
        return False
    link = after.get("cardLink") if isinstance(after.get("cardLink"), dict) else None
    if link and not link.get("smsFailed"):
        return False
    return (card_link.blocked(after, ctx.location, now) is None
            and bool(guarantee.stripe_account(ctx.tenant, ctx.location)))


def _card_link(ctx, after, now, lambda_context, *, force=False, notify=True):
    """After a committed edit: the card link SMS of a booking that needs a
    card (shared/card_link.py), once per need (again with force, at most
    card_link.MAX_SENDS per booking). Not again by itself after a definite
    failure only (smsFailed; an unconfirmed SMS may have gone out). Returns
    (booking, sent, reason not sent)."""
    if not isinstance(after.get("cardNeeded"), dict):
        return after, False, None
    link = after.get("cardLink") if isinstance(after.get("cardLink"), dict) else None
    if not force and link and not link.get("smsFailed"):
        return after, False, "already_sent"
    if not notify and not force:
        return after, False, "notify_off"
    return card_link.send(ctx, after, now, ctx.sub, lambda_context=lambda_context)


def _change_texted(ctx, item):
    """Whether the guest can get a `changed` notice by SMS: a number that takes one, the SMS setting
    on (always in dev and for a booking the phone assistant made) and the month's allowance not used up."""
    phone = item.get("customerPhone")
    return (sms.textable(phone) and not sms.filler(phone)
            and (os.environ.get("ENVIRONMENT") == "dev" or r.always_texted(item, r.NOTICE_CHANGED)
                 or (ctx.tenant.get("notifications") or {}).get("sms") is True)
            and sms_quota.has_room(ctx.tenant))


def _text_change(ctx, stored, reason, now):
    """A new `changed` notice that notification texts itself, for a guest
    without e-mail. Not after sms_unconfirmed: the card link may have arrived.
    Best effort; returns (booking, whether the guest is being told)."""
    if reason == "sms_unconfirmed" or not _change_texted(ctx, stored):
        return stored, False
    notice = r.notice(r.NOTICE_CHANGED, now)
    try:
        dynamo.table(r.reservation_table()).update_item(
            Key=r.reservation_key(stored["locationId"], stored["date"], stored["reservationId"]),
            UpdateExpression="SET notice = :n",
            ConditionExpression="version = :v",
            ExpressionAttributeValues={":n": notice, ":v": stored["version"]})
    except (BotoCoreError, ClientError):
        logger.warning(json.dumps({"changeNotice": "not_written", "reservationId": stored["reservationId"]}))
        return stored, False
    return {**stored, "notice": notice}, True


def _edit(event, ctx, item, lambda_context=None):
    data = http.body(event, allowed=_EDIT_FIELDS)
    notify = r.notify_flag(data)
    data.pop("notifyGuest", None)
    override = data.pop("overrideRule", False)
    if not isinstance(override, bool):
        raise ValueError("overrideRule must be true or false")
    waive = data.pop("waiveCard", False)
    if not isinstance(waive, bool):
        raise ValueError("waiveCard must be true or false")
    send_link = data.pop("sendCardLink", False)
    if not isinstance(send_link, bool):
        raise ValueError("sendCardLink must be true or false")
    if "endTime" in data:
        if set(data) != {"endTime"}:
            raise ValueError("endTime is changed on its own")
        if not ctx.allows("bokningar"):
            # Förläng changes the booking: Planritning alone does not reach it.
            raise tenant.TenantError(403, "no_access")
        new_item = _extend(ctx, item, data["endTime"], override, r.now_utc())
        return r.staff_view(new_item or item)
    if not data and waive and isinstance(item.get("cardNeeded"), dict):
        waived = _waive_card(ctx, item, r.now_utc())
        card_link.close(item)
        return r.staff_view(waived)
    if not data and send_link:
        if not isinstance(item.get("cardNeeded"), dict):
            raise r.InvalidState("no_card_needed")
        stored, sent, reason = _card_link(ctx, item, r.now_utc(), lambda_context, force=True)
        view = r.staff_view(stored)
        view["cardLinkSent"] = sent
        if reason:
            view["cardLinkSkipped"] = reason
        return view
    if not data:
        raise ValueError("nothing to update")
    now = r.now_utc()
    location_id = item["locationId"]
    changes = {}

    contact = {k: data[k] for k in ("name", "email", "phone", "notes", "language") if k in data}
    if contact:
        merged = {
            "name": item.get("customerName"), "email": item.get("customerEmail"),
            "phone": item.get("customerPhone"), "notes": item.get("notes"),
            "language": item.get("language", "sv"), **contact,
        }
        guest = r.validate_guest(merged, require_contact=item.get("source") == "online",
                                 stored_email=item.get("customerEmail"))
        for field in ("customerName", "customerEmail", "customerPhone", "notes", "language"):
            changes[field] = guest[field]

    party = r.validate_party_size(data["partySize"]) if "partySize" in data else item.get("partySize")
    moving = any(k in data for k in ("date", "startTime", "tableIds"))
    ops = []
    new_item = dict(item)
    restamp, table_labels = False, None

    # Gone home: the tables are free again, nothing may take them back by edit.
    if departure.has_left(item) and (moving or party != item.get("partySize")):
        raise r.InvalidState("guest_left")

    if moving or (party != item.get("partySize") and party > int(item.get("seats", 0))):
        # A seated guest can still change tables; only a drop-in also its time.
        same_time = (data.get("date", item["date"]) == item["date"]
                     and data.get("startTime", item["startTime"]) == item["startTime"])
        seated = item["status"] == r.ARRIVED and (
            item.get("source") == "walk_in" or ("tableIds" in data and same_time))
        if item["status"] not in r.ACTIVE and not seated:
            raise r.InvalidState("not_movable")
        new_date = r.validate_date(data.get("date", item["date"]))
        new_start = r.validate_time(data.get("startTime", item["startTime"]))
        new_tables = r.validate_table_ids(data.get("tableIds", item["tableIds"]))
        if item.get("source") == "walk_in" and new_date != item["date"]:
            # The guest is in the restaurant: another time today, never another day.
            raise ValueError("a walk-in stays on its day")

        availability.set_tenant(ctx.tenant_id)
        old_tables = item.get("tableIds") or []
        lock_sets = {new_date: set(new_tables)}
        lock_sets.setdefault(item["date"], set()).update(old_tables)
        versions = {d: r.read_lock_versions(location_id, d, sorted(t)) for d, t in lock_sets.items()}
        # Keeping its own date and time (new tables, more guests) may happen
        # right up to and during the booking - even when that time predates
        # the half-hour grid. A move to another time needs the usual 30 min
        # lead time, like any new booking - except a walk-in's, which follows
        # the walk-in rule (the guest is already there).
        # Keeping its time also keeps its length (rule snapshot + extension),
        # whatever the location's rules say today.
        if same_time and (item.get("source") == "walk_in" or item["status"] == r.ARRIVED):
            # A drop-in may sit outside opening hours and off the grid; a seated guest just stays.
            # One who stays past the end may change tables too, as Flytta lets them.
            late = same_time and item["status"] == r.ARRIVED and table_orders.still_seated(item, now, ctx.location)
            context = availability.own_time_context(
                location_id, new_date, min(now, r.parse_iso(item["endsAt"]) - timedelta(minutes=1)) if late else now,
                item["startTime"], _own_minutes(item))
        else:
            context = availability.day_context(
                location_id, new_date, now,
                include_started=same_time or item.get("source") == "walk_in",
                keep_start=item["startTime"] if same_time else None,
                keep_minutes=_own_minutes(item) if same_time else None,
                # The phone assistant moves a guest's booking: online rules.
                online=tenant.is_system_sub(ctx.sub),
            )
        if context is None:
            raise r.NotFound
        if same_time and item["status"] == r.ARRIVED:
            # They sit down now: a new table only has to be free from now to
            # their end, as Flytta checks it (departure.move_table).
            added = [x for x in new_tables if x not in old_tables]
            parties = departure.seated_parties(location_id, ctx.location, now) if added else {}
            if (any(parties.get(x, item["reservationId"]) != item["reservationId"] for x in added)
                    or departure.taken_from(item, added, now, ctx.location, before_start=True) is not None):
                raise r.Conflict("table_taken")
            occupancies = []
        else:
            occupancies = availability.query_occupancies(location_id, new_date) if context["slots"] else []
        free = availability.free_tables(context, occupancies, ignore_reservation_id=item["reservationId"])
        slot, seats = r.check_tables(context, free, new_start, new_tables, party, None)
        # The tables' names in this slot's layout version; not a tracked
        # change (history fields and a no-op PATCH stay as they are).
        table_labels = table_names.stamp(new_tables, slot["tables"])
        restamp = True

        old_keys = {(item["date"], item["startTime"], item["endTime"], t) for t in old_tables}
        new_keys = {(new_date, slot["startTime"], slot["endTime"], t) for t in new_tables}
        ends_at = slot["endUtc"]
        for d, t_set in versions.items():
            ops += r.lock_updates(location_id, d, t_set)
        for d, s, e, t in sorted(old_keys - new_keys):
            ops.append({"Delete": {
                "TableName": r.occupancy_table(),
                "Key": r.serialize(r.slot_key(location_id, d, s, e, t)),
                "ConditionExpression": "attribute_not_exists(PK) OR reservationId = :rid",
                "ExpressionAttributeValues": r.serialize({":rid": item["reservationId"]}),
            }})
        for d, s, e, t in sorted(new_keys - old_keys):
            ops += r.hold_items(location_id, d, s, e, [t], item["reservationId"], ends_at)
        changes.update({
            "date": new_date, "startTime": slot["startTime"], "endTime": slot["endTime"],
            "bookedFor": r.iso(slot["startUtc"]), "endsAt": r.iso(ends_at),
            "tableIds": new_tables, "seats": seats, "layoutVersion": slot["layoutVersion"],
            "ttl": r.retention_ttl(ends_at),
        })
        if not same_time:
            # A new start time gets the rule of that time; extensions are gone.
            changes.update({"bookingRule": slot["rule"], "extendedMinutes": 0})
    elif "partySize" in data and item["status"] not in r.HOLDS_TABLES:
        raise r.InvalidState("not_editable")

    if "partySize" in data:
        changes["partySize"] = party
    changes = {k: v for k, v in changes.items() if item.get(k) != v}
    if not changes:
        return r.staff_view(item)

    party_change, party_entries = None, []
    if "partySize" in changes:
        sets, drops, party_entries, log, party_change = _party_fees(ctx, item, party, now, waive)
        new_item.update(sets)
        for key in drops:
            new_item.pop(key, None)
    else:
        log = {}
    entry = r.history_entry("edited", ctx.sub, now, fields=sorted(changes), **log)
    new_item.update(changes)
    if restamp:
        if table_labels:
            new_item["tableLabels"] = table_labels
        else:
            new_item.pop("tableLabels", None)
    # A notice is a one-shot signal: the rewritten row never carries an old
    # one (a date move is a new row = stream INSERT, which would resend it).
    new_item.pop("notice", None)
    # A new date is a new row, so its stream record has no old image: when the
    # e-mail changes too, marketing-sync finds the visit held for the old
    # address by its subscriber id (a hash, never the address itself).
    new_item.pop(marketing.MOVED_FROM, None)
    if {"date", "customerEmail"} <= set(changes) and item.get("customerEmail"):
        new_item[marketing.MOVED_FROM] = marketing.subscriber_id(ctx.tenant_id, item["customerEmail"])
    if {"date", "startTime"} & set(changes):
        new_item.pop("reminderSentAt", None)  # a new time earns a new reminder
        new_item["timeChangedAt"] = r.iso(now)  # unless the change itself was that late
        # The card page closes at the old start and its short link row lives
        # until the old end: a new time gets a new link.
        new_item.pop("cardLink", None)
    link_closes = _link_closes(item, new_item)
    # The guest hears about a new date/time or party (not about a table swap):
    # one notice, whatever mix changed. A party change of a booking not
    # reserved (pending, arrived) is no news to the guest.
    party_news = party_change is not None and item["status"] == r.RESERVED
    # An arrived guest (a seated drop-in) is told nothing: they are here.
    if notify and item["status"] != r.ARRIVED and (({"date", "startTime"} & set(changes)) or party_news) \
            and r.can_be_notified(new_item):
        new_item["notice"] = r.notice(r.NOTICE_CHANGED, now)
        if _link_will_text(ctx, new_item, now, notify):
            new_item["notice"]["smsBy"] = "card_link"
        if party_change:
            # By e-mail, by the card link text (corrected below when it fails) or by its own SMS.
            party_change["notified"] = bool(new_item.get("customerEmail") or new_item["notice"].get("smsBy")
                                            or _change_texted(ctx, new_item))
    for field in ("customerEmail", "customerPhone", "notes"):
        if new_item.get(field) is None:
            new_item.pop(field, None)
    version = int(item.get("version", 0))
    new_item.update({"updatedAt": r.iso(now), "updatedBy": ctx.sub, "version": version + 1,
                     "history": (item.get("history") or []) + [entry] + party_entries})
    new_key = r.reservation_key(location_id, new_item["date"], item["reservationId"])
    new_item.update(new_key)
    condition = "#s = :status AND (attribute_not_exists(version) OR version = :v)"
    if party_change and isinstance(item.get("guarantee"), dict):
        condition += " AND attribute_not_exists(payment)"  # a fee charge starting meanwhile wins
    guard = {
        "ConditionExpression": condition,
        "ExpressionAttributeNames": {"#s": "status"},
        "ExpressionAttributeValues": r.serialize({":status": item["status"], ":v": version}),
    }
    if new_item["date"] == item["date"]:
        ops.append({"Put": {"TableName": r.reservation_table(), "Item": r.serialize(new_item), **guard}})
        if new_item.get("ttl") != item.get("ttl"):
            ops.append({"Update": {
                "TableName": r.reservation_table(),
                "Key": r.serialize(r.pointer_key(location_id, item["reservationId"])),
                "UpdateExpression": "SET #ttl = :ttl",
                "ConditionExpression": "attribute_exists(PK)",
                "ExpressionAttributeNames": {"#ttl": "ttl"},
                "ExpressionAttributeValues": r.serialize({":ttl": new_item["ttl"]}),
            }})
    else:
        ops.append({"Delete": {"TableName": r.reservation_table(),
                               "Key": r.serialize(r.reservation_key(location_id, item["date"], item["reservationId"])),
                               **guard}})
        ops.append({"Put": {"TableName": r.reservation_table(), "Item": r.serialize(new_item),
                            "ConditionExpression": "attribute_not_exists(PK)"}})
        ops.append({"Update": {
            "TableName": r.reservation_table(),
            "Key": r.serialize(r.pointer_key(location_id, item["reservationId"])),
            "UpdateExpression": "SET #d = :d, #ttl = :ttl",
            "ConditionExpression": "attribute_exists(PK)",
            "ExpressionAttributeNames": {"#d": "date", "#ttl": "ttl"},
            "ExpressionAttributeValues": r.serialize({":d": new_item["date"], ":ttl": new_item["ttl"]}),
        }})
    r.transact(ops)
    if link_closes:
        card_link.close(item)
    stored, sent, reason = new_item, False, None
    if party_change is not None or send_link or link_closes:
        stored, sent, reason = _card_link(ctx, new_item, now, lambda_context, force=send_link,
                                          notify=notify)
    if new_item.get("notice", {}).get("smsBy") == "card_link" and not sent and not new_item.get("customerEmail"):
        # The change SMS was left to the card link text, which did not go out.
        stored, told = _text_change(ctx, stored, reason, now)
        if party_change:
            party_change["notified"] = told
    view = r.staff_view(stored)
    if party_change:
        party_change["cardLinkSent"] = sent
        if sent:  # also a link sent again on request: its text says the time and the party
            party_change["notified"] = True
        if party_change["cardRequired"] and not sent and reason:
            party_change["cardLinkSkipped"] = reason
        view["partyChange"] = party_change
    elif send_link or (link_closes and isinstance(new_item.get("cardNeeded"), dict)):
        view["cardLinkSent"] = sent
        if reason:
            view["cardLinkSkipped"] = reason
    return view


def _close_card_page(item):
    """Best effort after staff cancel a booking still waiting for the card:
    its card page (Stripe Checkout or the site's SetupIntent) is closed, so
    the guest cannot add a card to a booking that no longer holds a table.
    The cancel itself already stands; the log carries no personal data."""
    result = guarantee.close_card_page(item, timeout=CARD_PAGE_CLOSE_SECONDS)
    if result != "none":
        logger.info(json.dumps({"cardPageOnCancel": result, "reservationId": item.get("reservationId")}))


def _super_limits(event, path, item):
    """A Booqy super user never touches a booking in a way that reaches the
    guest's card: one waiting for a card is left alone (apart from arrivals),
    and a guaranteed one keeps its party size (the fees follow it)."""
    data = http.body(event, required=False) or {}
    waiting = item.get("status") == r.PENDING or isinstance(item.get("cardNeeded"), dict)
    if path == _STATUS:
        if waiting and data.get("status") in ("cancelled", "no_show"):
            super_access.refuse("a booking waiting for a card")
        return
    if waiting:
        super_access.refuse("a booking waiting for a card")
    if guarantee.is_guaranteed(item) and "partySize" in data and data["partySize"] != item.get("partySize"):
        super_access.refuse("the party size of a guaranteed booking")


@super_access.guard
def handler(event, context):
    method, path = http.route(event)
    if path in (_STATUS, _PAYMENT):
        allowed = "POST"
    elif path == _EDIT:
        allowed = "PATCH"
    else:
        return http.error(404, "not found")
    if method != allowed:
        return http.respond(405, {"error": "method not allowed"}, {"Allow": allowed})
    try:
        location_id = http.path_id(event, "locationId")
        ctx = tenant.for_jwt(event, location_id=location_id, feature="reservations", area=("bokningar", "layout"))
        item = r.load(location_id, http.path_id(event, "reservationId"))
        if ctx.super:
            _super_limits(event, path, item)
        if path == _STATUS:
            updated = _set_status(event, ctx, item)
            if item.get("status") == r.PENDING and updated.get("status") in (
                    r.CANCELLED_BY_RESTAURANT, r.CANCELLED_BY_GUEST):
                _close_card_page(updated)
            return http.respond(200, r.staff_view(updated))
        if path == _PAYMENT:
            return http.respond(200, r.staff_view(_payment(event, ctx, item)))
        return http.respond(200, _edit(event, ctx, item, context))
    except tenant.TenantError as exc:
        return exc.response()
    except r.NotFound:
        return http.error(404, "not found")
    except (r.InvalidState, refunds.Conflict, r.Conflict) as exc:
        return http.error(409, exc.code)
    except ValueError as exc:
        return http.error(400, str(exc))
    except availability.AvailabilityConflict:
        return http.error(409, "availability_changed")
    except _RefundRefused:
        return http.error(502, "refund_failed")
    except stripe.StripeError as exc:
        return http.error(402, exc.code or "payment_error")
    except stripe.StripeUnavailable:
        return http.error(503, "payment_unavailable")
    except (BotoCoreError, ClientError, availability.AvailabilityServiceFailure):
        return http.error(503, "reservation service unavailable")
