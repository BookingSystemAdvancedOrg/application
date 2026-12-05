"""The guest has paid and left (docs/RESERVATIONS.md "Leaving early").

An arrived booking gets ``leftAt``: its tables are released at once, so the
rest of its time can be booked again. The status stays ``arrived`` (it was a
visit, for statistics and the guest register). Written by table-order (closing
the order, or "Har gått" on the table) and by mark-arrived (Bokningar).

Both directions are one transaction part: lock counters, hold rows and the
booking itself, guarded like every other reservation write.
"""

from datetime import timedelta

from shared import availability
from shared import reservations as r
from shared import table_orders as t

LEFT_AT = "leftAt"
LEFT_BY_TAB = "leftByTab"


def has_left(item):
    return bool(item.get(LEFT_AT))


def _booking_update(item, actor, now, entry, *, condition, sets=(), removes=(), values=None):
    assignments = ["updatedAt = :now", "updatedBy = :by",
                   "history = list_append(if_not_exists(history, :empty), :entry)",
                   "version = if_not_exists(version, :zero) + :one", *sets]
    expression = "SET " + ", ".join(assignments)
    if removes:
        expression += " REMOVE " + ", ".join(removes)
    return {
        "Update": {
            "TableName": r.reservation_table(),
            "Key": r.serialize(r.reservation_key(item["locationId"], item["date"], item["reservationId"])),
            "UpdateExpression": expression,
            # A staff edit that committed after this read wins.
            "ConditionExpression": f"#s = :arrived AND {condition} AND "
                                   "(attribute_not_exists(version) OR version = :v)",
            "ExpressionAttributeNames": {"#s": "status"},
            "ExpressionAttributeValues": r.serialize({
                ":arrived": r.ARRIVED, ":v": int(item.get("version", 0)), ":entry": [entry], ":empty": [],
                ":zero": 0, ":one": 1, ":now": r.iso(now), ":by": actor, **(values or {}),
            }),
        }
    }


def _after(item, entry, actor, now, **changes):
    return {**item, **changes, "updatedAt": r.iso(now), "updatedBy": actor,
            "version": int(item.get("version", 0)) + 1, "history": (item.get("history") or []) + [entry]}


def leave(item, actor, now, *, tab_id=None):
    """(transaction items, the booking afterwards). ``tab_id``: closing that
    order made the guest leave, so reopening it brings them back."""
    if item.get("status") != r.ARRIVED or has_left(item):
        raise r.InvalidState("not_seated")
    entry = r.history_entry("left", actor, now)
    versions = r.read_lock_versions(item["locationId"], item["date"], item.get("tableIds") or [])
    ops = r.lock_updates(item["locationId"], item["date"], versions) + r.release_items(item)
    sets = [f"{LEFT_AT} = :now", "holdsReleased = :true"]
    values = {":true": True}
    changes = {LEFT_AT: r.iso(now), "holdsReleased": True}
    if tab_id:
        sets.append(f"{LEFT_BY_TAB} = :tab")
        values[":tab"] = tab_id
        changes[LEFT_BY_TAB] = tab_id
    ops.append(_booking_update(item, actor, now, entry, condition=f"attribute_not_exists({LEFT_AT})",
                               sets=sets, values=values))
    return ops, _after(item, entry, actor, now, **changes)


def retake_holds(item, tenant_id):
    """Transaction items that put a released booking's table holds back.
    r.Conflict("table_taken") if a table was given away for an overlapping
    time meanwhile."""
    location_id, date_str = item["locationId"], item["date"]
    tables = item.get("tableIds") or []
    versions = r.read_lock_versions(location_id, date_str, tables)
    availability.set_tenant(tenant_id)
    start = availability.minute_of_day(item["startTime"])
    end = availability.minute_of_day(item["endTime"])
    for occupancy in availability.query_occupancies(location_id, date_str):
        details = availability.validate_occupancy(occupancy, location_id, date_str)
        if (
            details["tableId"] in tables
            and occupancy.get("reservationId") != item["reservationId"]
            and availability.intervals_overlap(start, end, details["startMinute"], details["endMinute"])
        ):
            raise r.Conflict("table_taken")
    return r.lock_updates(location_id, date_str, versions) + r.hold_items(
        location_id, date_str, item["startTime"], item["endTime"], tables,
        item["reservationId"], r.parse_iso(item["endsAt"]),
    )


def touch(item):
    """A version bump on a seated booking, written together with opening an
    order, or closing one while the party has another: it makes a leave
    computed at the same moment fail, so a table with an open order is never
    freed and the last of two simultaneous closes is noticed."""
    return {
        "Update": {
            "TableName": r.reservation_table(),
            "Key": r.serialize(r.reservation_key(item["locationId"], item["date"], item["reservationId"])),
            "UpdateExpression": "SET version = if_not_exists(version, :zero) + :one",
            "ConditionExpression": f"#s = :arrived AND attribute_not_exists({LEFT_AT}) AND "
                                   "(attribute_not_exists(version) OR version = :v)",
            "ExpressionAttributeNames": {"#s": "status"},
            "ExpressionAttributeValues": r.serialize({
                ":arrived": r.ARRIVED, ":v": int(item.get("version", 0)), ":zero": 0, ":one": 1,
            }),
        }
    }


def come_back(item, tenant_id, actor, now):
    """Undo ``leave``: (transaction items, the booking afterwards). Raises
    r.Conflict("table_taken") when the table has been booked again."""
    if item.get("status") != r.ARRIVED or not has_left(item):
        raise r.InvalidState("not_left")
    if now >= r.parse_iso(item["endsAt"]) + timedelta(minutes=t.ARRIVED_GRACE_MINUTES):
        raise r.InvalidState("already_ended")
    entry = r.history_entry("returned", actor, now)
    ops = retake_holds(item, tenant_id)
    ops.append(_booking_update(item, actor, now, entry, condition=f"attribute_exists({LEFT_AT})",
                               removes=(LEFT_AT, LEFT_BY_TAB, "holdsReleased")))
    back = _after(item, entry, actor, now)
    for key in (LEFT_AT, LEFT_BY_TAB, "holdsReleased"):
        back.pop(key, None)
    return ops, back
