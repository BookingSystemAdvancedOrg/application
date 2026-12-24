"""Open to midnight or past it: a two hour booking at 22:00 runs to midnight
and is stored as 22:00-23:59. That one minute never costs the start."""

from decimal import Decimal

import pytest

from test_guest_change import booked, confirm, pick, slot_rows
from test_reservations import (DAY, WEEK, body_of, edit, env, free_tables_at, set_location,  # noqa: F401
                               staff_booking, stored_item)


def open_hours(env, opens="17:00", closes="00:00", **rules):
    set_location(env, businessHours={d: [{"opensAt": opens, "closesAt": closes}] for d in WEEK},
                 bookingTimeRules={"defaultMinutes": Decimal(120), "lastSeatingMinutes": Decimal(120),
                                   "extension": {"allowed": True, "maxMinutes": Decimal(60)}, "windows": [], **rules})


@pytest.mark.parametrize("opens, closes", [("17:00", "00:00"), ("18:00", "02:00")])
def test_the_last_start_is_two_hours_before_midnight(env, opens, closes):
    open_hours(env, opens, closes)
    assert free_tables_at(env, "22:00") and not free_tables_at(env, "22:30")


def test_the_booking_ends_2359_and_keeps_its_rule(env):
    open_hours(env)
    rid, _ = booked(env, start="22:00")
    item = stored_item(env, rid)
    assert (item["startTime"], item["endTime"]) == ("22:00", "23:59")
    assert item["bookingRule"]["durationMinutes"] == 120 and item["extendedMinutes"] == 0
    assert [x["SK"] for x in slot_rows(env)] == [f"SLOT#{DAY}#22:00-23:59#table-b"]
    assert "table-b" not in free_tables_at(env, "22:00")


def test_staff_book_and_change_it(env):
    open_hours(env)
    rid = body_of(staff_booking(env, startTime="22:00"))["reservationId"]
    for body in ({"partySize": 3}, {"tableIds": ["table-c"]}):
        response = edit(env, rid, body)
        assert response["statusCode"] == 200, response
    item = stored_item(env, rid)
    assert (item["startTime"], item["endTime"], item["tableIds"]) == ("22:00", "23:59", ["table-c"])
    assert edit(env, rid, {"startTime": "21:00"})["statusCode"] == 200
    assert stored_item(env, rid)["endTime"] == "23:00"
    assert edit(env, rid, {"startTime": "22:00"})["statusCode"] == 200
    assert stored_item(env, rid)["endTime"] == "23:59"


def test_the_guest_changes_it(env):
    open_hours(env)
    rid, token = booked(env, start="22:00")
    _, hold = pick(env, rid, token, partySize=4)
    assert confirm(env, rid, token, hold["holdId"])[0]["statusCode"] == 200
    assert stored_item(env, rid)["endTime"] == "23:59" and stored_item(env, rid)["partySize"] == 4
    _, hold = pick(env, rid, token, startTime="21:30")
    assert confirm(env, rid, token, hold["holdId"])[0]["statusCode"] == 200
    assert stored_item(env, rid)["endTime"] == "23:30"


def test_it_is_shortened_and_extended_back_to_midnight(env):
    open_hours(env, extension={"allowed": False, "maxMinutes": Decimal(0)})
    rid = body_of(staff_booking(env, startTime="22:00"))["reservationId"]
    for end in ("23:15", "23:45", "23:59"):  # its own length: needs no extension rule
        response = edit(env, rid, {"endTime": end})
        assert response["statusCode"] == 200, response
        assert stored_item(env, rid)["endTime"] == end and stored_item(env, rid)["extendedMinutes"] == 0


def test_an_earlier_booking_is_extended_to_midnight(env):
    open_hours(env)
    rid = body_of(staff_booking(env, startTime="21:30"))["reservationId"]  # to 23:30
    assert edit(env, rid, {"endTime": "23:59"})["statusCode"] == 200
    assert stored_item(env, rid)["extendedMinutes"] == 29
    assert edit(env, rid, {"endTime": "23:58"})["statusCode"] == 400


def test_the_next_date_is_untouched(env):
    open_hours(env, "18:00", "02:00")
    rid = body_of(staff_booking(env, startTime="22:00"))["reservationId"]
    assert rid and slot_rows(env, "2026-09-21") == []
    assert "table-b" in free_tables_at(env, "00:00", day="2026-09-21")
