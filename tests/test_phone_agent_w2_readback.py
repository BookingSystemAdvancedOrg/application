"""A move or cancellation is not confirmed by a reply that named another date
or another weekday, even when the time and one weekday match."""

import pytest

from test_phone_agent_support import CALLER, env  # noqa: F401 (fixture)
from test_phone_agent_w2 import _ex, _next

assert env
FIRST, SECOND = "2026-11-03", "2026-11-10"      # two Tuesdays


def _two_bookings(env):
    for rid, day in (("r1", FIRST), ("r2", SECOND)):
        env.invoke.listed[day] = [{"reservationId": rid, "customerPhone": CALLER, "status": "reserved",
                                   "date": day, "startTime": "19:00", "partySize": 4}]
    for day in (FIRST, "2026-11-04", "2026-11-17"):
        env.availability.set(day, ["19:00", "20:30"])
    ex = _ex(env, state={"turn": 1})
    ex.run("find_reservations", {})
    assert ex.state["found"] == ["r1", "r2"]
    ex.heard("Jag hittade två bokningar.", "sv")
    ex.turn = ex.state["turn"] = 2
    return ex


def _cancel(ex, rid):
    return ex.run("cancel_reservation", {"reservationId": rid, "confirmed": True})


def _move(ex, day, time):
    return ex.run("move_reservation", {"reservationId": "r1", "date": day, "time": time, "confirmed": True})


@pytest.mark.parametrize("reply", [
    "Ska jag avboka tisdagen den tredje november klockan sju?",
    "Ska jag avboka tisdagen den tredje klockan sju?",
    "Ska jag avboka bokningen den 3 klockan sju, på tisdag?",
    "Ska jag avboka bokningen i morgon klockan sju, på tisdag?",
])
def test_a_cancel_of_another_week_than_the_one_read_back(env, reply):
    ex = _two_bookings(env)
    _next(ex, reply)
    assert _cancel(ex, "r2")["code"] == "readBackFirst"
    assert _cancel(ex, "r1")["cancelled"] is True


@pytest.mark.parametrize("reply, day, time", [
    # A date never spoken, on the same weekday.
    ("Ska jag flytta från tisdag den tredje november till tisdag den tionde november klockan sju?",
     "2026-11-17", "19:00"),
    # The old day again, though the caller said yes to Friday.
    ("Ska jag flytta från tisdag klockan sju till fredag klockan halv nio?", FIRST, "20:30"),
    # A third day.
    ("Ska jag flytta från tisdag klockan sju till fredag klockan halv nio?", "2026-11-04", "20:30"),
    # Only the old date is named, the new weekday never.
    ("Ska jag flytta bokningen den tredje november till klockan halv nio på tisdag?", "2026-11-17", "20:30"),
])
def test_a_move_to_another_day_than_the_one_read_back(env, reply, day, time):
    ex = _two_bookings(env)
    _next(ex, reply)
    assert _move(ex, day, time)["code"] == "readBackFirst"
    assert not [c for c in env.invoke.calls if c[0] == "mark-arrived"]


@pytest.mark.parametrize("reply", [
    "Ska jag flytta från tisdagen den tredje november till tisdagen den sjuttonde november klockan sju?",
    "Ska jag flytta från den tredje till tisdagen den 17 november klockan sju?",
])
def test_a_move_read_back_with_both_dates(env, reply):
    ex = _two_bookings(env)
    _next(ex, reply)
    assert _move(ex, "2026-11-17", "19:00")["moved"] is True
