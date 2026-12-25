"""The guest changes their own booking from the manage link (Phase B).

Party size and/or date, time and table(s), with the booking's own
X-Manage-Token (create-pending-reservation routes):

    GET    .../reservations/{r}/change?date=&partySize=   the options: the
           online availability of that day and party, the booking's own
           tables counted as free
    POST   .../reservations/{r}/change   {date?, startTime?, tableIds?, partySize?}
           -> 201 change hold
    POST   .../reservations/{r}/change/{h}/confirm   -> 200 the changed booking,
           or 202 {cardRequired, setup} while the card step is open
    DELETE .../reservations/{r}/change/{h}   -> 200 {released}

The change hold
    A reservation item in status "held" (holdOnly, fromHold, changeOf = the
    booking, baseVersion = the booking's version when the guest picked) with
    a PENDING# marker, exactly like a table hold (docs/RESERVATIONS.md
    "Table holds"): its slot rows carry holdExpiresAt (15 minutes), so the
    new table(s) are unavailable to every other guest and staff, and once
    the time runs out they are free again by themselves. Only the rows the
    booking does not already own are claimed (a party-only change on the
    same tables claims nothing). The booking stays exactly as it is until
    the guest confirms; it only gets changeHold {holdId, expiresAt} (no
    version bump), so a new pick lets the previous hold go first (one hold
    per booking: the pointer is written only over the one the pick read, so
    of two picks racing one wins and the other's rows roll back, 409
    changed_retry).

Confirm: ONE transaction
    table locks bumped (old and new date), the booking's old slot rows that
    the new booking does not keep deleted, the hold's rows handed to the
    booking (reservationId, ttl, holdExpiresAt removed; only rows the hold
    still owns), the booking written (version = baseVersion, still
    reserved, no fee charge started; another date = a new row + the
    pointer), the hold closed (appliedAt, still held and not expired) and
    its marker deleted. A staff edit or cancel during the hold, an expired
    hold or a hold row someone took over after it ran out all fail the
    whole transaction: the old booking stays, 409 changed_retry or
    hold_expired. A second confirm answers the changed booking (200).

Rules (the online booking rules, checked at the pick):
    status reserved (not a walk-in, no fee charge started), at least
    LEAD_TIME before the booked start and outside the late-cancellation
    cutoff when a card guarantee would charge for cancelling now (409
    change_closed: inside it a change could dodge the fee, the restaurant
    handles it); the new slot from the same engine as a booking (horizon,
    lead time, opening hours, special days, no_online days, the online
    table options, maxPartySizeOnline). The booking's own rows count as free.

Fees (shared/guarantee.py)
    card on file      the snapshot is restamped for the new party (the
                      per-person amounts the guest accepted)
    no card, the new party needs one (more guests than before or a
                      cardNeeded booking, policy on, Stripe ready)
                      the confirm opens the card step on the hold
                      (Customer + SetupIntent, metadata purpose change):
                      202 {cardRequired: true, setup}; the guest confirms the
                      card on the manage page and confirms again; the swap
                      then stores the card and the snapshot. The card step
                      keeps the hold's clock.
    cardNeeded        restamped for the new party, dropped below the
                      threshold
    cardLink          an open card link page (shared/card_link.py) is closed
                      and the link dropped when the card came with the
                      change, cardNeeded went away or the date or time moved
The hold's answer carries `fees` and `feeText` (messages.fee_sentence).

Notices: changed_by_guest on the booking (guest: email/SMS with the fee
sentence and the manage link; restaurant: email with the time before).
"""

from datetime import timedelta

from botocore.exceptions import ClientError

from shared import availability, booking_rules, dynamo, guarantee, messages, table_names
from shared import reservations as r

PURPOSE = "change"
FIELDS = {"date", "startTime", "tableIds", "partySize", "turnstileToken"}


# --- rules -----------------------------------------------------------------------------------

def closed_reason(item, now):
    """Why the guest cannot change the booking now, or None."""
    if item.get("status") != r.RESERVED or item.get("source") == "walk_in" or item.get("payment"):
        return "not_changeable"
    if r.parse_iso(item["bookedFor"]) - now < availability.LEAD_TIME:
        return "change_closed"
    if guarantee.late_cancel_fee(item, now):
        return "change_closed"
    return None


def _open(item, now):
    reason = closed_reason(item, now)
    if reason:
        raise r.InvalidState(reason)


def open_hold(item, now):
    """The booking's change hold the guest is still choosing in, for the
    manage page after a reload: {holdId, expiresAt}, else None."""
    hold = item.get("changeHold")
    if isinstance(hold, dict) and hold.get("holdId") and hold.get("expiresAt") \
            and r.parse_iso(hold["expiresAt"]) > now:
        return {"holdId": hold["holdId"], "expiresAt": hold["expiresAt"]}
    return None


def _own_minutes(item):
    return availability.minute_of_day(item["endTime"]) - availability.minute_of_day(item["startTime"])


def card_step_needed(ctx, item, party):
    """The change needs the guest's card before it is made."""
    if guarantee.is_guaranteed(item) or not guarantee.required(ctx.location, ctx.tenant, party):
        return False
    return party > int(item.get("partySize") or 0) or isinstance(item.get("cardNeeded"), dict)


def _max_online_party(location):
    try:
        value = (location or {}).get("maxPartySizeOnline")
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _day(ctx, item, date_str, now, *, keep):
    availability.set_tenant(ctx.tenant_id)
    context = availability.day_context(
        item["locationId"], date_str, now, online=True,
        keep_start=item["startTime"] if keep else None, keep_minutes=_own_minutes(item) if keep else None)
    if context is None:
        raise r.NotFound
    return context


def _occupancies(context, item):
    """The day's slot rows, the booking's own (and its change holds') left out."""
    if not context["slots"]:
        return []
    rows = availability.query_occupancies(item["locationId"], context["date"])
    hold = (item.get("changeHold") or {}).get("holdId")
    return [o for o in rows if o.get("reservationId") not in (item["reservationId"], hold)]


# --- options ---------------------------------------------------------------------------------

def options(ctx, item, params, now):
    """GET .../change: the guest view of the availability for another date
    and/or party (the shape of GET /availability?partySize=)."""
    _open(item, now)
    unknown = sorted(set(params) - {"date", "partySize"})
    if unknown:
        raise ValueError(f"unsupported query parameters: {', '.join(unknown)}")
    date_str = r.validate_date(params.get("date") or item["date"])
    raw = params.get("partySize")
    if raw is None:
        party = int(item["partySize"])
    elif not isinstance(raw, str) or not raw.isdigit():
        raise ValueError(f"partySize must be a whole number between 1 and {r.MAX_PARTY_SIZE}")
    else:
        party = r.validate_party_size(int(raw))
    context = _day(ctx, item, date_str, now, keep=date_str == item["date"])
    body = availability._public_availability(  # noqa: SLF001 - the same view the booking page reads
        {**context, "partySize": party}, _occupancies(context, item), party_size=party)
    body["cardRequired"] = card_step_needed(ctx, item, party)
    return body


# --- the hold --------------------------------------------------------------------------------

def _keys(date_str, start, end, tables):
    return {(date_str, start, end, t) for t in tables}


def _fees(ctx, item, party, card):
    """(fees, projected booking) after the change: None without a fee."""
    if guarantee.is_guaranteed(item):
        snap = guarantee.restamp(item, party)
    elif card:
        snap = guarantee.snapshot(ctx.location, party)
    else:
        return None, None
    projected = {**item, "partySize": party, "guarantee": snap,
                 "stripePaymentMethodId": item.get("stripePaymentMethodId") or "card-step"}
    return snap, projected


def _release_hold(hold_item, now, actor="guest", action="change_abandoned"):
    """Lets a change hold go (its rows, its marker). False when it already
    ended (applied, expired, released)."""
    if hold_item.get("status") != r.HELD or hold_item.get("appliedAt"):
        return False
    try:
        r.transact(guarantee.expire_items(hold_item, now, action=action, actor=actor))
        return True
    except r.Conflict:
        return False


def _previous_hold(item):
    hold_id = (item.get("changeHold") or {}).get("holdId")
    if not hold_id:
        return None
    try:
        found = r.load(item["locationId"], hold_id)
    except r.NotFound:
        return None
    return found if found.get("changeOf") == item["reservationId"] else None


def hold(ctx, item, data, now):
    """POST .../change: the guest picked; the new table(s) are held for
    HOLD_MINUTES, the booking itself is untouched."""
    _open(item, now)
    date_str = r.validate_date(data.get("date", item["date"]))
    start = r.validate_time(data.get("startTime", item["startTime"]))
    tables = r.validate_table_ids(data.get("tableIds", item["tableIds"]))
    party = r.validate_party_size(data["partySize"]) if "partySize" in data else int(item.get("partySize") or 0)
    if (date_str == item["date"] and start == item["startTime"] and tables == sorted(item.get("tableIds") or [])
            and party == int(item.get("partySize") or 0)):
        raise ValueError("nothing to change")

    pointer_id = (item.get("changeHold") or {}).get("holdId") if isinstance(item.get("changeHold"), dict) else None
    previous = _previous_hold(item)
    if previous is not None:
        _release_hold(previous, now, action="change_replaced")
    location_id, rid = item["locationId"], item["reservationId"]
    same_time = date_str == item["date"] and start == item["startTime"]
    versions = r.read_lock_versions(location_id, date_str, tables)
    context = _day(ctx, item, date_str, now, keep=same_time)
    if (context["day"] or {}).get("kind") == "no_online":
        raise ValueError("online booking is closed for this date")
    free = availability.free_tables(context, _occupancies(context, {**item, "changeHold": None}))
    slot, seats = r.check_tables(context, free, start, tables, party, _max_online_party(ctx.location))
    offered = booking_rules.online_options(free[slot["startTime"]], party, context["tableRules"],
                                           context["tableCombinations"])
    if tables not in [o["tableIds"] for o in offered]:
        raise ValueError("tableIds are not offered online for this party size")

    old_keys = _keys(item["date"], item["startTime"], item["endTime"], item.get("tableIds") or [])
    new_keys = _keys(date_str, slot["startTime"], slot["endTime"], tables)
    claim = sorted(t for (_d, _s, _e, t) in new_keys - old_keys)
    hold_id = r.new_id()
    expires = now + timedelta(minutes=r.HOLD_MINUTES)
    card = card_step_needed(ctx, item, party)
    snap, projected = _fees(ctx, item, party, card)
    hold_item = {
        **r.reservation_key(location_id, date_str, hold_id),
        "reservationId": hold_id, "tenantId": ctx.tenant_id, "locationId": location_id,
        "date": date_str, "startTime": slot["startTime"], "endTime": slot["endTime"],
        "bookedFor": r.iso(slot["startUtc"]), "endsAt": r.iso(slot["endUtc"]), "timezone": context["timezone"],
        "tableIds": tables, "claimedTableIds": claim, "seats": seats, "partySize": party,
        "layoutVersion": slot["layoutVersion"],
        "bookingRule": item.get("bookingRule") if same_time and item.get("bookingRule") else slot["rule"],
        "extendedMinutes": int(item.get("extendedMinutes") or 0) if same_time else 0,
        "source": "online", "status": r.HELD, "holdOnly": True, "fromHold": True,
        "changeOf": rid, "baseVersion": int(item.get("version", 0)), "cardRequired": card,
        "pendingExpiresAt": r.iso(expires), "createdAt": r.iso(now), "createdBy": "guest", "version": 1,
        "history": [r.history_entry("held", "guest", now, status=r.HELD, source="change")],
        "ttl": int(expires.timestamp()) + 2 * 86400,
    }
    labels = table_names.stamp(tables, slot["tables"])
    if labels:
        hold_item["tableLabels"] = labels
    if card:
        hold_item["changeGuarantee"] = snap  # the amounts shown here are the ones confirm binds
    pointer = {**r.pointer_key(location_id, hold_id), "reservationId": hold_id, "date": date_str,
               "tenantId": ctx.tenant_id, "ttl": hold_item["ttl"]}
    r.transact(
        r.lock_updates(location_id, date_str, versions)
        + r.hold_items(location_id, date_str, slot["startTime"], slot["endTime"], claim, hold_id,
                       slot["endUtc"], now=now, hold_expires=expires)
        + [{"Put": {"TableName": r.reservation_table(), "Item": r.serialize(hold_item),
                    "ConditionExpression": "attribute_not_exists(PK)"}},
           {"Put": {"TableName": r.reservation_table(), "Item": r.serialize(pointer),
                    "ConditionExpression": "attribute_not_exists(PK)"}},
           guarantee.marker_put(hold_item),
           {"Update": {
               "TableName": r.reservation_table(),
               "Key": r.serialize(r.reservation_key(location_id, item["date"], rid)),
               # No version bump: a pick changes nothing the staff see.
               "UpdateExpression": "SET changeHold = :h",
               # Only over the pointer this pick read: of two racing picks
               # one wins, the other's rows roll back with it.
               "ConditionExpression": ("#s = :reserved AND (attribute_not_exists(version) OR version = :v) AND "
                                       + ("changeHold.holdId = :prev" if pointer_id
                                          else "attribute_not_exists(changeHold)")),
               "ExpressionAttributeNames": {"#s": "status"},
               "ExpressionAttributeValues": r.serialize({
                   ":h": {"holdId": hold_id, "expiresAt": r.iso(expires)}, ":reserved": r.RESERVED,
                   ":v": int(item.get("version", 0)), **({":prev": pointer_id} if pointer_id else {})}),
           }}])
    body = {
        "holdId": hold_id, "expiresAt": r.iso(expires), "holdMinutes": r.HOLD_MINUTES,
        "date": date_str, "startTime": slot["startTime"], "endTime": slot["endTime"], "tableIds": tables,
        "partySize": party, "durationMinutes": slot["durationMinutes"] if not same_time else _own_minutes(item),
        "cardRequired": card, "fees": None, "feeText": "",
    }
    if labels:
        body["tableLabels"] = labels
    if snap:
        body["fees"] = {k: int(snap.get(k) or 0) for k in (
            "noShowFee", "lateCancelFee", "noShowFeePerPerson", "lateCancelFeePerPerson", "cancelCutoffHours")}
        body["fees"]["currency"] = snap.get("currency", guarantee.CURRENCY)
        body["feeText"] = messages.fee_sentence(projected)
    return body


def _load_hold(item, hold_id):
    if not r.valid_reservation_id(hold_id):
        raise r.NotFound
    found = r.load(item["locationId"], hold_id)
    if found.get("changeOf") != item["reservationId"]:
        raise r.NotFound
    return found


def release(item, hold_id, now):
    """DELETE .../change/{h}: the guest keeps the booking as it is.
    Idempotent; never touches the booking itself (only its changeHold)."""
    hold_item = _load_hold(item, hold_id)
    released = _release_hold(hold_item, now)
    if (item.get("changeHold") or {}).get("holdId") == hold_id:
        try:
            dynamo.table(r.reservation_table()).update_item(
                Key=r.reservation_key(item["locationId"], item["date"], item["reservationId"]),
                UpdateExpression="REMOVE changeHold", ConditionExpression="changeHold.holdId = :h",
                ExpressionAttributeValues={":h": hold_id})
        except ClientError as exc:
            if not dynamo.conditional_failed(exc):
                raise
    return {"released": released}


# --- confirm ---------------------------------------------------------------------------------

def _card_step(item, hold_item, account):
    """The hold's SetupIntent (created once; the guest's own name and
    contact on the Customer). Returns the setup the manage page shows."""
    if not hold_item.get("setupIntentId"):
        card_item = {**hold_item, **{k: item.get(k) for k in ("customerName", "customerEmail", "customerPhone")}}
        customer_id, seti, secret = guarantee.start_setup(
            card_item, account, extra_metadata={"purpose": PURPOSE, "changeOf": item["reservationId"]})
        try:
            dynamo.table(r.reservation_table()).update_item(
                Key=r.reservation_key(hold_item["locationId"], hold_item["date"], hold_item["reservationId"]),
                UpdateExpression="SET stripeAccountId = :a, stripeCustomerId = :c, setupIntentId = :s",
                ConditionExpression="#s = :held AND attribute_not_exists(setupIntentId)",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":a": account, ":c": customer_id, ":s": seti, ":held": r.HELD})
        except ClientError as exc:
            if not dynamo.conditional_failed(exc):
                raise
            # A double click created it already (same idempotency key: same SetupIntent).
        hold_item.update({"stripeAccountId": account, "stripeCustomerId": customer_id, "setupIntentId": seti})
        return {"clientSecret": secret, "stripeAccount": account, "expiresAt": hold_item["pendingExpiresAt"]}, None
    intent = guarantee.retrieve_setup(hold_item)
    if guarantee.setup_matches(intent, hold_item) and intent.get("status") == "succeeded":
        return None, intent
    return {"clientSecret": intent.get("client_secret"), "stripeAccount": hold_item["stripeAccountId"],
            "expiresAt": hold_item["pendingExpiresAt"]}, None


def _new_booking(ctx, item, hold_item, now, intent):
    """The booking as it is after the change (and the history entry)."""
    party = int(hold_item["partySize"])
    same_time = hold_item["date"] == item["date"] and hold_item["startTime"] == item["startTime"]
    new = {k: v for k, v in item.items() if k not in ("changeHold", "notice")}
    new.update({
        **r.reservation_key(item["locationId"], hold_item["date"], item["reservationId"]),
        "date": hold_item["date"], "startTime": hold_item["startTime"], "endTime": hold_item["endTime"],
        "bookedFor": hold_item["bookedFor"], "endsAt": hold_item["endsAt"], "tableIds": hold_item["tableIds"],
        "seats": hold_item["seats"], "partySize": party, "layoutVersion": hold_item["layoutVersion"],
        "ttl": r.retention_ttl(r.parse_iso(hold_item["endsAt"])),
    })
    if hold_item.get("tableLabels"):
        new["tableLabels"] = hold_item["tableLabels"]
    else:
        new.pop("tableLabels", None)
    if not same_time:
        new.update({"bookingRule": hold_item["bookingRule"], "extendedMinutes": 0})
        new.pop("reminderSentAt", None)
        new["timeChangedAt"] = r.iso(now)
    old = int(item.get("partySize") or 0)
    log = {"previousDate": item["date"], "previousStartTime": item["startTime"], "previousPartySize": old,
           "previousTableIds": list(item.get("tableIds") or []), "date": new["date"],
           "startTime": new["startTime"], "partySize": party}
    extra = []
    if guarantee.is_guaranteed(item):
        if party != old:
            new["guarantee"] = guarantee.restamp(item, party)
            log.update({"previousNoShowFee": int(item["guarantee"].get("noShowFee") or 0),
                        "noShowFee": int(new["guarantee"]["noShowFee"]),
                        "previousLateCancelFee": int(item["guarantee"].get("lateCancelFee") or 0),
                        "lateCancelFee": int(new["guarantee"]["lateCancelFee"])})
    elif intent is not None:
        pm = intent.get("payment_method")
        card = None
        if isinstance(pm, dict):
            from shared import payment_methods
            card = payment_methods.from_details(pm)
            pm = pm.get("id")
        if not isinstance(pm, str):
            raise r.InvalidState("card_not_confirmed")
        new.update({"guarantee": hold_item.get("changeGuarantee") or guarantee.snapshot(ctx.location, party),
                    "stripeAccountId": hold_item["stripeAccountId"],
                    "stripeCustomerId": hold_item["stripeCustomerId"], "setupIntentId": hold_item["setupIntentId"],
                    "stripePaymentMethodId": pm})
        if card:
            new["guaranteeCard"] = card
        new.pop("cardNeeded", None)
        log.update({"noShowFee": int(new["guarantee"]["noShowFee"]),
                    "lateCancelFee": int(new["guarantee"]["lateCancelFee"])})
        extra.append(r.history_entry("guarantee_confirmed", "guest", now, purpose=PURPOSE,
                                     paidWith=(card or {}).get("method")))
    elif isinstance(item.get("cardNeeded"), dict):
        if guarantee.required(ctx.location, ctx.tenant, party):
            new["cardNeeded"] = guarantee.card_needed(ctx.location, party,
                                                      item["cardNeeded"].get("since") or r.iso(now))
        else:
            new.pop("cardNeeded", None)
    entry = r.history_entry("guest_changed", "guest", now, **log)
    new.update({"updatedAt": r.iso(now), "updatedBy": "guest", "version": int(item.get("version", 0)) + 1,
                "history": list(item.get("history") or []) + [entry] + extra})
    if r.can_be_notified(new):
        new["notice"] = r.notice(r.NOTICE_CHANGED_BY_GUEST, now)
    if _link_closes(item, new, same_time):
        new.pop("cardLink", None)
    for field in ("customerEmail", "customerPhone", "notes"):
        if new.get(field) is None:
            new.pop(field, None)
    return new


def _link_closes(item, new, same_time):
    """The booking's open card link (shared/card_link.py) ends with the
    change: the card came with it, cardNeeded went away, or a new date or
    time (the page closes at the old start)."""
    link = item.get("cardLink")
    if not isinstance(link, dict) or link.get("doneAt"):
        return False
    return not same_time or not isinstance(new.get("cardNeeded"), dict) or bool(new.get("stripePaymentMethodId"))


def _swap_ops(item, hold_item, new, now):
    location_id, rid, hold_id = item["locationId"], item["reservationId"], hold_item["reservationId"]
    lock_sets = {hold_item["date"]: set(hold_item["tableIds"])}
    lock_sets.setdefault(item["date"], set()).update(item.get("tableIds") or [])
    ops = []
    for date_str, tables in sorted(lock_sets.items()):
        ops += r.lock_updates(location_id, date_str, r.read_lock_versions(location_id, date_str, sorted(tables)))
    old_keys = _keys(item["date"], item["startTime"], item["endTime"], item.get("tableIds") or [])
    new_keys = _keys(hold_item["date"], hold_item["startTime"], hold_item["endTime"], hold_item["tableIds"])
    for d, s, e, t in sorted(old_keys - new_keys):
        ops.append({"Delete": {
            "TableName": r.occupancy_table(), "Key": r.serialize(r.slot_key(location_id, d, s, e, t)),
            "ConditionExpression": "attribute_not_exists(PK) OR reservationId = :rid",
            "ExpressionAttributeValues": r.serialize({":rid": rid})}})
    ttl = int(r.parse_iso(hold_item["endsAt"]).timestamp())
    for t in hold_item.get("claimedTableIds") or []:
        ops.append({"Update": {
            "TableName": r.occupancy_table(),
            "Key": r.serialize(r.slot_key(location_id, hold_item["date"], hold_item["startTime"],
                                          hold_item["endTime"], t)),
            "UpdateExpression": "SET reservationId = :rid, #ttl = :ttl REMOVE holdExpiresAt",
            # Only a row the hold still owns: one taken over after it ran out fails the swap.
            "ConditionExpression": "reservationId = :hold",
            "ExpressionAttributeNames": {"#ttl": "ttl"},
            "ExpressionAttributeValues": r.serialize({":rid": rid, ":ttl": ttl, ":hold": hold_id})}})
    guard = {
        "ConditionExpression": ("#s = :reserved AND (attribute_not_exists(version) OR version = :v) "
                                "AND attribute_not_exists(payment)"),
        "ExpressionAttributeNames": {"#s": "status"},
        "ExpressionAttributeValues": r.serialize({":reserved": r.RESERVED, ":v": int(hold_item["baseVersion"])}),
    }
    if new["date"] == item["date"]:
        ops.append({"Put": {"TableName": r.reservation_table(), "Item": r.serialize(new), **guard}})
        if new["ttl"] != item.get("ttl"):
            ops.append({"Update": {
                "TableName": r.reservation_table(), "Key": r.serialize(r.pointer_key(location_id, rid)),
                "UpdateExpression": "SET #ttl = :ttl", "ConditionExpression": "attribute_exists(PK)",
                "ExpressionAttributeNames": {"#ttl": "ttl"},
                "ExpressionAttributeValues": r.serialize({":ttl": new["ttl"]})}})
    else:
        ops.append({"Delete": {"TableName": r.reservation_table(),
                               "Key": r.serialize(r.reservation_key(location_id, item["date"], rid)), **guard}})
        ops.append({"Put": {"TableName": r.reservation_table(), "Item": r.serialize(new),
                            "ConditionExpression": "attribute_not_exists(PK)"}})
        ops.append({"Update": {
            "TableName": r.reservation_table(), "Key": r.serialize(r.pointer_key(location_id, rid)),
            "UpdateExpression": "SET #d = :d, #ttl = :ttl", "ConditionExpression": "attribute_exists(PK)",
            "ExpressionAttributeNames": {"#d": "date", "#ttl": "ttl"},
            "ExpressionAttributeValues": r.serialize({":d": new["date"], ":ttl": new["ttl"]})}})
    entry = r.history_entry("change_applied", "guest", now, status=r.EXPIRED)
    ops.append({"Update": {
        "TableName": r.reservation_table(),
        "Key": r.serialize(r.reservation_key(location_id, hold_item["date"], hold_id)),
        "UpdateExpression": ("SET #s = :expired, appliedAt = :now, holdsReleased = :true, updatedAt = :now, "
                             "history = list_append(if_not_exists(history, :empty), :entry), "
                             "version = if_not_exists(version, :zero) + :one REMOVE pendingExpiresAt"),
        "ConditionExpression": "#s = :held AND pendingExpiresAt > :now",
        "ExpressionAttributeNames": {"#s": "status"},
        "ExpressionAttributeValues": r.serialize({
            ":expired": r.EXPIRED, ":held": r.HELD, ":now": r.iso(now), ":true": True, ":entry": [entry],
            ":empty": [], ":zero": 0, ":one": 1}),
    }})
    ops += guarantee.marker_delete_ops(hold_item)
    return ops


def confirm(ctx, item, hold_id, now):
    """POST .../change/{h}/confirm. Returns (status code, body)."""
    hold_item = _load_hold(item, hold_id)
    if hold_item.get("appliedAt"):
        return 200, r.guest_view(item, ctx.location, now=now)  # confirmed twice
    if hold_item.get("status") != r.HELD or r.parse_iso(hold_item["pendingExpiresAt"]) <= now:
        raise r.InvalidState("hold_expired")
    if item.get("status") != r.RESERVED or int(item.get("version", 0)) != int(hold_item["baseVersion"]):
        # Staff changed (or someone cancelled) the booking meanwhile: the
        # guest decides again from the booking as it is now.
        _release_hold(hold_item, now, action="change_outdated", actor="system")
        raise r.Conflict("changed_retry")
    reason = closed_reason(item, now)
    if reason:
        _release_hold(hold_item, now, action="change_outdated", actor="system")
        raise r.InvalidState(reason)
    intent = None
    # A hold made before changeGuarantee was stored needs the policy to still be on.
    if hold_item.get("cardRequired") and not guarantee.is_guaranteed(item) \
            and (hold_item.get("changeGuarantee") or guarantee.policy_of(ctx.location)):
        account = guarantee.stripe_account(ctx.tenant, ctx.location)
        if not account:
            raise r.InvalidState("card_unavailable")
        setup, intent = _card_step(item, hold_item, account)
        if setup is not None:
            return 202, {"cardRequired": True, "holdId": hold_id, "expiresAt": hold_item["pendingExpiresAt"],
                         "setup": setup}
    new = _new_booking(ctx, item, hold_item, now, intent)
    for attempt in range(2):
        try:
            r.transact(_swap_ops(item, hold_item, new, now))
            break
        except r.Conflict:
            fresh_hold = r.load(item["locationId"], hold_id)
            fresh = r.load(item["locationId"], item["reservationId"])
            if fresh_hold.get("appliedAt"):
                return 200, r.guest_view(fresh, ctx.location, now=now)  # the other confirm won
            if fresh_hold.get("status") != r.HELD or r.parse_iso(fresh_hold["pendingExpiresAt"]) <= now:
                raise r.InvalidState("hold_expired") from None
            if fresh.get("status") != r.RESERVED or int(fresh.get("version", 0)) != int(hold_item["baseVersion"]):
                _release_hold(fresh_hold, now, action="change_outdated", actor="system")
                raise r.Conflict("changed_retry") from None
            if attempt:
                # A table lock kept moving (another booking that day): the
                # hold stays, the guest may confirm again.
                raise r.Conflict("changed_retry") from None
    if isinstance(item.get("cardLink"), dict) and "cardLink" not in new:
        from shared import card_link  # local: card_link imports guarantee, as this module does
        card_link.close(item)
    body = r.guest_view(new, ctx.location, now=now)
    body["changed"] = True
    return 200, body

