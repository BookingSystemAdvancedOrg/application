"""Suggestions and offers for a party waiting now use the drop-in slot (from
now, rounded down to 5 minutes), as seating does; before opening, the grid."""

from datetime import datetime, timezone

from shared import reservations as r
from test_waitlist import E1, LOC_A, Q, call, env, guest_booking, offer, walk_in  # noqa: F401


def at(env, hour, minute=0):
    """Local time (Stockholm, summer) on DAY."""
    env.clock.value = datetime(2026, 9, 20, hour - 2, minute, tzinfo=timezone.utc)


def suggested(env):
    status, body = call(env, "GET", Q)
    assert status == 200
    return body["suggestions"]


def test_a_table_booked_until_2030_is_suggested_at_21(env):
    for table, party in (("table-a", 2), ("table-b", 4), ("table-c", 6)):
        assert guest_booking(env, tables=(table,), start="18:30", party=party)["statusCode"] == 201
    walk_in(env)
    at(env, 20, 25)
    assert suggested(env) == []
    at(env, 21)  # past the last start on the grid (20:00)
    assert suggested(env) == [{"entryId": E1, "tableIds": ["table-a"], "startTime": "21:00"}]
    status, body = offer(env, start="21:00")
    assert status == 200, body
    held = r.load(LOC_A, body["offer"]["reservationId"])
    assert (held["startTime"], held["endTime"]) == ("21:00", "23:00")


def test_a_booking_later_tonight_still_stops_the_table(env):
    walk_in(env)
    assert guest_booking(env, start="20:00")["statusCode"] == 201  # table-a 20:00-22:00
    at(env, 18, 20)
    assert suggested(env)[0]["tableIds"] == ["table-b"]


def test_an_offer_some_minutes_after_the_suggestion_works(env):
    walk_in(env)
    at(env, 18, 12)
    shown = suggested(env)[0]
    assert shown["startTime"] == "18:10"
    at(env, 18, 17)
    status, body = offer(env, tables=shown["tableIds"], start=shown["startTime"])
    assert status == 200 and body["offer"]["startTime"] == "18:10", body
    again = offer(env, tables=shown["tableIds"], start=shown["startTime"], version=1)  # the same offer again
    assert again[0] == 200 and again[1]["offer"]["reservationId"] == body["offer"]["reservationId"]


def test_an_old_suggestion_answers_look_again(env):
    walk_in(env)
    at(env, 18, 40)
    status, body = offer(env, start="18:10")
    assert (status, body["code"]) == (409, "table_taken")


def test_before_opening_the_first_time_is_suggested(env):
    walk_in(env)
    at(env, 9, 15)  # opens 10:00
    assert suggested(env)[0]["startTime"] == "10:00"
    status, body = offer(env, start="10:00")
    assert status == 200 and body["offer"]["startTime"] == "10:00", body


def test_a_later_time_is_still_an_ordinary_time_on_the_grid(env):
    walk_in(env)
    assert offer(env, start="20:15")[0] == 400
    status, body = offer(env, start="20:00")
    assert status == 200 and body["offer"]["endTime"] == "22:00"
