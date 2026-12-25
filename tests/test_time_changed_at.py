"""A new time stamps timeChangedAt, so the reminder does not follow right on
the message about the change."""

from datetime import datetime, timedelta, timezone

from shared import reservations as r
from test_guest_change import booked, confirm, item_of, pick
from test_reservation_reminders import NOW, get, put
from test_reservation_reminders import env as reminders  # noqa: F401
from test_reservations import (DAY, body_of, edit, env, guest_booking, guest_get, staff_list, stored_item)  # noqa: F401


def test_staff_moving_the_time_stamps_it_and_no_view_shows_it(env):
    created = body_of(guest_booking(env))
    rid = created["reservationId"]
    env["clock"].value = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)
    moved = edit(env, rid, {"startTime": "18:30"})
    assert moved["statusCode"] == 200
    assert stored_item(env, rid)["timeChangedAt"] == "2026-09-10T12:00:00Z"
    guest = guest_get(env, rid, created["manageToken"])
    for response in (moved, guest, staff_list(env)):
        assert "timeChangedAt" not in response["body"]


def test_staff_changing_only_the_table_or_party_does_not(env):
    rid = body_of(guest_booking(env))["reservationId"]
    assert edit(env, rid, {"tableIds": ["table-c"], "partySize": 4})["statusCode"] == 200
    assert "timeChangedAt" not in stored_item(env, rid)


def test_the_guests_own_change_stamps_it_for_a_new_time_only(env):
    rid, token = booked(env)
    _, hold = pick(env, rid, token, partySize=4)
    assert confirm(env, rid, token, hold["holdId"])[0]["statusCode"] == 200
    assert "timeChangedAt" not in item_of(env, rid)
    _, hold = pick(env, rid, token, startTime="19:00")
    response, body = confirm(env, rid, token, hold["holdId"])
    assert response["statusCode"] == 200 and "timeChangedAt" not in body
    assert item_of(env, rid)["timeChangedAt"] == r.iso(r.now_utc())


def test_moved_half_an_hour_today_gives_no_reminder(reminders):
    module, table, _ = reminders
    today = put(table, "a" * 32, starts=NOW + timedelta(minutes=90), timeChangedAt=r.iso(NOW - timedelta(hours=1)))
    assert module.handler({}, None)["reminders"] == 0 and "reminderSentAt" not in get(table, today)


def test_moved_to_next_week_gives_one_when_it_is_due(reminders, monkeypatch):
    module, table, _ = reminders
    starts = NOW + timedelta(days=7)
    moved = put(table, "a" * 32, starts=starts, timeChangedAt=r.iso(NOW))
    assert module.handler({}, None)["reminders"] == 0
    monkeypatch.setattr(r, "now_utc", lambda: starts - timedelta(hours=24))
    assert module.handler({}, None)["reminders"] == 1 and get(table, moved)["notice"]["type"] == "reminder"
