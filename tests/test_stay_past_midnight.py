"""A booking ends 23:59 in the data. Open past midnight, its guests sit until
closing: the sweep must not free the table at midnight."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from shared import departure
from shared import reservations as r
from shared import table_auto_free as auto
from shared import table_orders as t
from tenant_support import LOC_A
from test_table_order_api import (RESERVATION, booking, call, env, open_tab, unseat)  # noqa: F401

DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
NIGHT = "9" * 32
EVERYONE = ("1", "2", "4", "b")


def open_hours(opens, closes, **extra):
    return {"locationId": LOC_A, "timezone": "Europe/Stockholm",
            "businessHours": {d: [{"opensAt": opens, "closesAt": closes}] for d in DAYS}, **extra}


BAR = open_hours("18:00", "02:00")


def drop_in(env, day="2026-11-19", ends=datetime(2026, 11, 19, 22, 59, tzinfo=timezone.utc)):
    """Seated 22:30 local at t1, cut at 23:59; nobody else in the restaurant."""
    for x in EVERYONE:
        unseat(env, x * 32)
    table = env.res.Table(RESERVATION)
    table.put_item(Item={
        "PK": f"LOCATION#{LOC_A}", "SK": f"RESERVATION#{day}#{NIGHT}", "reservationId": NIGHT, "locationId": LOC_A,
        "date": day, "startTime": "22:30", "endTime": "23:59", "status": "arrived", "source": "walk_in",
        "bookedFor": t.iso(ends - timedelta(minutes=89)), "endsAt": t.iso(ends), "tableIds": ["t1"],
        "partySize": Decimal(2), "customerName": "Natt"})
    table.put_item(Item={"PK": f"LOCATION#{LOC_A}", "SK": f"RID#{NIGHT}", "date": day})
    return booking(env, NIGHT, day)


def utc(day, hour, minute=0):
    return datetime(2026, 11, day, hour, minute, tzinfo=timezone.utc)


def test_a_drop_in_stays_until_closing_and_then_leaves(env):
    item = drop_in(env)
    after_midnight = utc(19, 23, 15)  # 00:15 local
    assert auto.sweep(BAR, after_midnight) == {"closed": 0, "parked": 0, "left": 0}
    assert t.guests_by_table([item], after_midnight, BAR)["t1"]["reservationId"] == NIGHT
    assert auto.sweep(BAR, utc(20, 0, 59))["left"] == 0
    assert auto.sweep(BAR, utc(20, 1, 0))["left"] == 1  # 02:00 local


def test_an_order_of_that_guest_is_not_parked_at_midnight(env):
    drop_in(env)
    env.clock["now"] = utc(19, 21, 45)
    status, body = open_tab(env, "t1", reservationId=NIGHT)
    assert status == 201, body
    assert auto.sweep(BAR, utc(19, 23, 15))["parked"] == 0
    assert auto.sweep(BAR, utc(20, 1, 0))["parked"] == 1


def test_still_seated_two_hours_past_closing_at_most(env):
    item = drop_in(env)
    assert t.still_seated(item, utc(20, 2, 59), BAR) and not t.still_seated(item, utc(20, 3, 0), BAR)


@pytest.mark.parametrize("closes", ["23:00", "00:00", "23:59"])
def test_closing_by_midnight_is_as_before(env, closes):
    item = drop_in(env)
    location = open_hours("18:00", closes)
    assert auto.stay_over(item, location, utc(19, 22, 59)) and not auto.stay_over(item, location, utc(19, 22, 58))


def test_only_a_stay_cut_at_midnight_is_longer(env):
    item = {**drop_in(env), "endTime": "23:30", "endsAt": t.iso(utc(19, 22, 30))}
    assert auto.stay_over(item, BAR, utc(19, 22, 30))


def test_a_closed_evening_or_a_day_and_night_restaurant(env):
    item = drop_in(env)
    closed = {**BAR, "specialDays": [{"date": "2026-11-19", "kind": "closed"}]}
    assert auto.stay_over(item, closed, utc(19, 22, 59))
    around_the_clock = open_hours("06:00", "06:00")
    ends = r.stay_ends_at(item, around_the_clock, utc(19, 22, 59))
    assert ends <= utc(20, 5, 0)  # 06:00 local at the latest: then the night is over


@pytest.mark.parametrize("day, ends, closing", [
    # Closing 03:00: 02:00 UTC once the clocks are back, 01:00 UTC once they are forward.
    ("2026-10-24", datetime(2026, 10, 24, 21, 59, tzinfo=timezone.utc), datetime(2026, 10, 25, 2, 0, tzinfo=timezone.utc)),
    ("2026-03-28", datetime(2026, 3, 28, 22, 59, tzinfo=timezone.utc), datetime(2026, 3, 29, 1, 0, tzinfo=timezone.utc)),
])
def test_a_night_when_the_clocks_change_ends_at_closing_time(env, day, ends, closing):
    item = drop_in(env, day, ends)
    assert r.stay_ends_at(item, open_hours("18:00", "03:00"), ends) == closing


def test_leaving_by_mistake_is_undone_as_long_as_the_stay_can_last(env):
    late = open_hours("18:00", "04:00")
    item = {**drop_in(env), "leftAt": t.iso(utc(20, 1, 30)), "holdsReleased": True}
    ops, back = departure.come_back(item, "sub", utc(20, 1, 35), late)  # 02:35 local
    assert ops and "leftAt" not in back
    with pytest.raises(r.InvalidState):
        departure.come_back(item, "sub", utc(20, 1, 35), open_hours("18:00", "23:00"))
