"""Bokningar: a seated guest of any source can change table, not time."""

from datetime import datetime, timezone

from test_reservations import (DAY, LOC_A, RESERVATION_TABLE, body_of, edit, env, guest_booking, set_status,  # noqa: F401
                               stored_item)


def seated(env):
    rid = body_of(guest_booking(env))["reservationId"]
    env["clock"].value = datetime(2026, 9, 20, 16, 5, tzinfo=timezone.utc)  # 18:05 local, DAY
    assert set_status(env, rid, "arrived")["statusCode"] == 200
    return rid


def test_a_seated_online_guest_changes_table(env):
    rid = seated(env)
    response = edit(env, rid, {"tableIds": ["table-c"]})
    assert response["statusCode"] == 200, response
    item = stored_item(env, rid)
    assert item["tableIds"] == ["table-c"] and item["status"] == "arrived" and "notice" not in item
    assert (item["startTime"], item["endTime"]) == ("18:00", "20:00")
    rows = [x for x in env["res"].Table("test-occupancy").scan()["Items"] if x["SK"].startswith("SLOT#")]
    assert [x["SK"].rsplit("#", 1)[1] for x in rows] == ["table-c"]


def test_a_seated_online_guest_keeps_date_and_time(env):
    rid = seated(env)
    for body in ({"startTime": "19:00"}, {"tableIds": ["table-c"], "startTime": "19:00"},
                 {"tableIds": ["table-c"], "date": "2026-09-21"}):
        response = edit(env, rid, body)
        assert response["statusCode"] == 409 and body_of(response)["error"] == "not_movable", body


def test_a_guest_who_left_does_not_change_table(env):
    rid = seated(env)
    # As closing the order does (shared/departure.py leave).
    env["res"].Table(RESERVATION_TABLE).put_item(Item={**stored_item(env, rid), "leftAt": "2026-09-20T16:05:00Z"})
    assert body_of(edit(env, rid, {"tableIds": ["table-c"]}))["error"] == "guest_left"


def put_block(env, table, start, end):
    """Another party's row on the table."""
    env["res"].Table("test-occupancy").put_item(Item={
        "PK": f"LOCATION#{LOC_A}", "SK": f"SLOT#{DAY}#{start}-{end}#{table}", "reservationId": "e" * 32, "ttl": 1900000000})


def test_a_seated_guest_is_extended_past_a_booking_that_ended_before(env):
    """After Flytta the new table may carry a booking that was over by then."""
    rid = seated(env)
    env["clock"].value = datetime(2026, 9, 20, 16, 40, tzinfo=timezone.utc)  # 18:40
    table = stored_item(env, rid)["tableIds"][0]
    put_block(env, table, "17:00", "18:30")
    assert edit(env, rid, {"endTime": "20:15", "overrideRule": True})["statusCode"] == 200
    put_block(env, table, "20:15", "22:00")
    assert body_of(edit(env, rid, {"endTime": "20:30", "overrideRule": True}))["error"] == "table_taken"


def test_a_seated_guest_takes_a_table_that_was_booked_earlier(env):
    """Only the time from now to their end counts, as with Flytta."""
    rid = seated(env)
    env["clock"].value = datetime(2026, 9, 20, 16, 40, tzinfo=timezone.utc)  # 18:40
    put_block(env, "table-c", "17:00", "18:30")
    assert edit(env, rid, {"tableIds": ["table-c"]})["statusCode"] == 200
    assert stored_item(env, rid)["tableIds"] == ["table-c"]


def test_a_table_booked_before_the_seated_guest_leaves_is_refused(env):
    rid = seated(env)
    put_block(env, "table-c", "19:30", "21:30")
    response = edit(env, rid, {"tableIds": ["table-c"]})
    assert response["statusCode"] == 409 and body_of(response)["error"] == "table_taken"


def test_a_guest_who_stays_past_the_end_changes_table(env):
    rid = seated(env)
    env["clock"].value = datetime(2026, 9, 20, 18, 20, tzinfo=timezone.utc)  # 20:20, booked to 20:00
    assert edit(env, rid, {"tableIds": ["table-c"]})["statusCode"] == 200
    assert stored_item(env, rid)["endTime"] == "20:00"


def test_nobody_is_moved_onto_a_party_that_stays_past_its_end(env):
    rid = seated(env)
    item = stored_item(env, rid)
    other = "f" * 32
    env["clock"].value = datetime(2026, 9, 20, 17, 40, tzinfo=timezone.utc)  # 19:40
    env["res"].Table(RESERVATION_TABLE).put_item(Item={
        **item, "SK": item["SK"].replace(rid, other), "reservationId": other, "tableIds": ["table-c"],
        "startTime": "17:30", "endTime": "19:30", "bookedFor": "2026-09-20T15:30:00Z", "endsAt": "2026-09-20T17:30:00Z"})
    assert body_of(edit(env, rid, {"tableIds": ["table-c"]}))["error"] == "table_taken"
