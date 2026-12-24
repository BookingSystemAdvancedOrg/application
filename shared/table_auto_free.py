"""Tables free themselves when the stay is over (run by reservation-reminders, every 15 min).

A seated party's stay ends at its booking's ``endsAt``: the booking length the
restaurant set (Inställningar, Bokningstid; a drop-in the same) plus any
extension staff gave it from the table map (mark-arrived, ``endTime``). After
that the sweep frees the table (a booking cut at 23:59 on an evening open past
midnight: after closing time, ``reservations.stay_ends_at``), so the admin map shows it as free and the
holds are gone:

* an open order with nothing to pay is closed the way Stäng closes it
  (``table_orders.close`` with held lines dropped, the table lock deleted,
  the booking marked as left in the same transaction);
* an open order with something left to pay is never closed or voided: it is
  parked (``parkedAt``): the table lock goes, the order stays open in the
  list (``tabs``) with a marker until staff settle it with Stäng, and it is
  kept for table_orders.PARKED_TTL_DAYS instead of the usual 48 hours;
* an arrived booking without an open order is marked as left
  (``departure.leave``).

An order without a booking (a restaurant without bookings) is only freed
when it was opened before the restaurant's current day (yesterday's orders
stay until table_orders.LATE_NIGHT_UNTIL_HOUR, 06:00). Every write is
conditional (tab version, lock owner, booking version), so overlapping or
retried runs never do anything twice.
"""

import json
import logging
from datetime import date, timedelta

from shared import departure
from shared import reservations as r
from shared import table_orders as t

logger = logging.getLogger(__name__)

ACTOR = {"sub": "booqy-auto", "name": "Booqy"}


def _ends_at(booking, location):
    try:
        return r.stay_ends_at(booking, location, r.parse_iso(booking["endsAt"]))
    except (KeyError, TypeError, ValueError):
        return None


def _seated(booking):
    return booking.get("status") == r.ARRIVED and not departure.has_left(booking)


def stay_over(booking, location, now):
    """True when a seated booking's stay (with extensions) has ended."""
    end = _ends_at(booking, location)
    return _seated(booking) and end is not None and end <= now


def _tab_due(tab, booking, location, cutoff, now):
    if booking is not None and booking.get("status") == r.ARRIVED:
        end = _ends_at(booking, location)
        return end is not None and end <= now
    return (tab.get("openedDate") or cutoff) < cutoff


def park(tab, now):
    """The order leaves its table but stays open until someone settles it."""
    tab["parkedAt"] = t.iso(now)
    t._history(tab, "parked", ACTOR, now)
    t._touch(tab, now)


def _bookings(location_id, today):
    yesterday = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
    out = {}
    for day in (yesterday, today):
        for item in r.list_day(location_id, day):
            if item.get("reservationId"):
                out[item["reservationId"]] = item
    return out


def _leave_ops(booking, now, tab_id=None):
    return departure.leave(booking, ACTOR["sub"], now, tab_id=tab_id)[0]


def sweep(location, now):
    """Frees the tables whose stay is over at one location. Returns
    {"closed": n, "parked": n, "left": n}."""
    location_id = location["locationId"]
    today = t.local_date(location, now)
    # Yesterday's tabs stay until late_night_date says its guests are gone.
    cutoff = t.late_night_date(location, now) or today
    done = {"closed": 0, "parked": 0, "left": 0}
    locks = t.open_locks(location_id, now)
    tabs = t.load_by_locks(location_id, locks) if locks else []
    bookings = _bookings(location_id, today)
    if not tabs and not any(stay_over(b, location, now) for b in bookings.values()):
        return done
    by_booking = {}
    for tab in tabs:
        if tab.get("reservationId"):
            by_booking.setdefault(tab["reservationId"], []).append(tab)
    handled = set()
    for tab in tabs:
        if tab.get("parkedAt"):
            continue
        booking = bookings.get(tab.get("reservationId") or "")
        if not _tab_due(tab, booking, location, cutoff, now):
            continue
        before = int(tab["version"])
        paid_nothing = int(tab.get("referenceTotal") or 0) == 0
        if paid_nothing:
            t.close(tab, ACTOR, now, drop_held=True)
        else:
            park(tab, now)
        ops = [t.tab_put_op(location_id, tab, before), t.state_op(location_id),
               t.pointer_put_op(location_id, tab, refresh=True),
               t.lock_delete_op(location_id, tab["tableId"], tab["tabId"])]
        if not paid_nothing:
            ops.append(t.parked_put_op(location_id, tab))
        # The party's last order: the guests have left, the booking's tables go back.
        others = [x for x in by_booking.get(tab.get("reservationId") or "", []) if x["tabId"] != tab["tabId"]
                  and x["tabId"] not in handled and not x.get("parkedAt")]
        leaving = booking is not None and _seated(booking) and not others and booking["reservationId"] not in handled
        if leaving:
            ops += _leave_ops(booking, now, tab["tabId"] if paid_nothing else None)
        try:
            t.transact(ops)
        except t.TransactionFailed:
            # Staff changed the order or the booking meanwhile: the next run looks again.
            logger.info(json.dumps({"autoFree": "skipped", "tabId": tab["tabId"]}))
            continue
        handled.add(tab["tabId"])
        if leaving:
            handled.add(booking["reservationId"])
            done["left"] += 1
        done["closed" if paid_nothing else "parked"] += 1
    open_bookings = {x.get("reservationId") for x in tabs
                     if x["tabId"] not in handled and not x.get("parkedAt")}
    for booking in bookings.values():
        rid = booking["reservationId"]
        if rid in handled or rid in open_bookings or not stay_over(booking, location, now):
            continue
        try:
            r.transact([*_leave_ops(booking, now), t.state_op(location_id)])
        except (r.Conflict, r.InvalidState):
            logger.info(json.dumps({"autoFree": "skipped", "reservationId": rid}))
            continue
        done["left"] += 1
    if any(done.values()):
        logger.info(json.dumps({"autoFree": done, "locationId": location_id}))
    return done
