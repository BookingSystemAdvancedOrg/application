"""The guest has paid and left (docs/RESERVATIONS.md "Leaving early").

An arrived booking gets ``leftAt``: its tables are released at once, so the
rest of its time can be booked again. The status stays ``arrived`` (it was a
visit, for statistics and the guest register). Written by table-order (closing
the order, or "Har gått" on the table) and by mark-arrived (Bokningar).

Both directions are one transaction part: lock counters, hold rows and the
booking itself, guarded like every other reservation write. So is moving a
seated party to another table with its order (``move_table``).
"""

from datetime import date, timedelta

from shared import availability, orders
from shared import reservations as r
from shared import table_orders as t

LEFT_AT = "leftAt"
LEFT_BY_TAB = "leftByTab"


class TableBooked(Exception):
    """The table a seated party moves to is booked before their end."""

    def __init__(self, minute):
        super().__init__("table_booked")
        self.clock = f"{minute // 60 % 24:02d}:{minute % 60:02d}"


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
    ops = r.release_items(item)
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


def taken_from(item, table_ids, now, location, *, end_time=None, before_start=False):
    """The minute (from the booking's own midnight) another booking or block takes one of ``table_ids`` from,
    between now and the booking's end (``end_time`` when that is about to
    change), or None. What ended earlier stops nobody. ``before_start``: also
    the time from now to a start still ahead (a party that sat down early)."""
    location_id, date_str = item["locationId"], item["date"]
    first, last = item["startTime"], end_time or item["endTime"]
    begins = availability.minute_of_day(first)
    end = begins + availability.booked_minutes(first, last)
    local = orders.local_now(location, now)
    days = (local.date() - date.fromisoformat(date_str)).days
    start = max(days * 24 * 60 + local.hour * 60 + local.minute, 0)
    if not before_start:
        start = max(start, begins)
    own = {r.slot_key(location_id, *x)["SK"] for x in r.slot_rows(date_str, first, last, table_ids)}
    taken = []
    for row in availability.context_occupancies(
            {"locationId": location_id, "date": date_str, "slots": [{"endMinute": end}]}):
        other = availability.validate_occupancy(row, location_id, date_str)
        if other["tableId"] not in table_ids or row.get("reservationId") == item["reservationId"]:
            continue
        # The same start and end is the same row key: it cannot be written next to it, even afterwards.
        same_row = row["SK"] in own
        if same_row or (start < end and availability.intervals_overlap(
                start, end, other["startMinute"], other["endMinute"])):
            taken.append(other["startMinute"])
    return min(taken, default=None)


def guest_bookings(location_id, location, now):
    """The bookings a table's guest is picked from: today's, and just after
    midnight also last night's (seated, or booked past midnight and not here yet)."""
    bookings = r.list_day(location_id, t.local_date(location, now))
    yesterday = t.late_night_date(location, now)
    if yesterday:
        bookings += r.list_day(location_id, yesterday)
    return bookings


def seated_parties(location_id, location, now):
    """{table id: reservationId} of the parties seated (arrived, not left) now. One who stays past their booked end
    holds no slot row any more, but nobody else is moved onto their table."""
    guests = t.guests_by_table(guest_bookings(location_id, location, now), now, location)
    return {table_id: g["reservationId"] for table_id, g in guests.items()
            if not g.get("upcoming") and g.get("status") == r.ARRIVED}


def move_table(item, dropped, tables, actor, now, location):
    """Transaction items that move a seated booking's table hold: ``dropped``
    (table ids) are given back, ``tables`` ([{tableId, label, seats}])
    are its tables afterwards. The booking keeps its own start and end, but a
    new table only has to be free from now on. Raises TableBooked."""
    location_id, date_str = item["locationId"], item["date"]
    old = item.get("tableIds") or []
    new = [x["tableId"] for x in tables]
    added = [x for x in new if x not in old]
    leaving = r.item_rows({**item, "tableIds": sorted(dropped)})
    taking = r.item_rows({**item, "tableIds": added})
    versions = r.read_locks(location_id, r.night_locks(date_str, {t for *_, t in leaving | taking}))
    taken = taken_from(item, added, now, location, before_start=True)
    if taken is not None:
        raise TableBooked(taken)
    seats = sum(int(x["seats"]) for x in tables)
    entry = r.history_entry("edited", actor, now, fields=["tableIds"], previousTableIds=list(old), tableIds=new)
    return [
        *r.bump_locks(location_id, versions, leaving | taking),
        *(() if item.get("holdsReleased") else r.drop_items(location_id, leaving, item["reservationId"])),
        *r.hold_items(location_id, taking, item["reservationId"], r.parse_iso(item["endsAt"]), now=now),
        _booking_update(item, actor, now, entry, condition=f"attribute_not_exists({LEFT_AT})",
                        sets=("tableIds = :tables", "tableLabels = :labels", "seats = :seats"),
                        values={":tables": new, ":labels": [x["label"] for x in tables], ":seats": seats}),
    ]


def retake_holds(item, now, location):
    """Transaction items that put a released booking's table holds back.
    r.Conflict("table_taken") if a table was given away meanwhile for a time
    that is not over."""
    location_id, date_str = item["locationId"], item["date"]
    tables = item.get("tableIds") or []
    rows = r.item_rows(item)
    versions = r.read_locks(location_id, r.night_locks(date_str, tables))
    if taken_from(item, tables, now, location) is not None:
        raise r.Conflict("table_taken")
    return r.bump_locks(location_id, versions, rows) + r.hold_items(
        location_id, rows, item["reservationId"], r.parse_iso(item["endsAt"]), now=now)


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


def come_back(item, actor, now, location):
    """Undo ``leave``: (transaction items, the booking afterwards). Raises
    r.Conflict("table_taken") when the table has been booked again."""
    if item.get("status") != r.ARRIVED or not has_left(item):
        raise r.InvalidState("not_left")
    if now >= r.stay_ends_at(item, location, r.parse_iso(item["endsAt"])) + timedelta(minutes=t.ARRIVED_GRACE_MINUTES):
        raise r.InvalidState("already_ended")
    entry = r.history_entry("returned", actor, now)
    ops = retake_holds(item, now, location)
    ops.append(_booking_update(item, actor, now, entry, condition=f"attribute_exists({LEFT_AT})",
                               removes=(LEFT_AT, LEFT_BY_TAB, "holdsReleased")))
    back = _after(item, entry, actor, now)
    for key in (LEFT_AT, LEFT_BY_TAB, "holdsReleased"):
        back.pop(key, None)
    return ops, back
