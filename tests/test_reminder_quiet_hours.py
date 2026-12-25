"""Reminders go out 09:00-21:00 local time. Due in the night: 09:00, or the
evening before when the booking starts before 10:00."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from shared import reservations as r
from shared import tenant as shared_tenant
from tenant_support import TENANT_A, tenant_row
from test_reservation_reminders import env, put  # noqa: F401

STOCKHOLM = ZoneInfo("Europe/Stockholm")


def local(day, clock):
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=STOCKHOLM).astimezone(timezone.utc)


def sent_at(env, monkeypatch, hours, starts, runs_from, *, created=None, **extra):
    """The local time of the run that reminds, with a run every 15 minutes."""
    module, table, tenants = env
    tenants.put_item(Item=tenant_row(TENANT_A, notifications={"reminderHours": hours}))
    shared_tenant.reset_caches()
    item = put(table, "a" * 32, starts=starts, created=created or starts - timedelta(days=5), **extra)
    now = runs_from
    while now < starts:
        if module._one_location({"tenantId": TENANT_A, "locationId": item["locationId"],
                                 "timezone": "Europe/Stockholm"}, module._Tenants(), now)[0]:
            return now.astimezone(STOCKHOLM).strftime("%d %H:%M")
        now += timedelta(minutes=15)
    return None


@pytest.mark.parametrize("hours, day, clock, expected", [
    (12, "2026-09-20", "11:30", "20 09:00"),  # due 23:30
    (12, "2026-09-20", "10:00", "20 09:00"),
    (12, "2026-09-20", "09:30", "19 20:45"),  # due 21:30, 09:00 is too late
    (12, "2026-09-20", "08:00", "19 20:00"),  # due 20:00: as before
    (2, "2026-09-20", "08:00", "19 20:45"),
    (2, "2026-09-20", "00:30", "19 20:45"),   # a start after midnight
    (2, "2026-09-20", "23:30", "20 20:45"),   # due 21:30, no morning before the start
    (24, "2026-09-20", "08:00", "19 09:00"),  # due 08:00
    (24, "2026-09-20", "21:30", "20 09:00"),
    (48, "2026-09-20", "22:00", "19 09:00"),
    (24, "2026-09-20", "19:00", "19 19:00"),  # daytime, unchanged
    (3, "2026-09-20", "19:00", "20 16:00"),
    (12, "2026-09-20", "21:00", "20 09:00"),
])
def test_when_a_reminder_goes_out(env, monkeypatch, hours, day, clock, expected):
    starts = local(day, clock)
    assert sent_at(env, monkeypatch, hours, starts, local("2026-09-17", "00:00")) == expected


def test_the_evening_before_is_only_for_early_starts(env, monkeypatch):
    """20:45: tomorrow's 08:00 is reminded, tomorrow's 12:00 waits for its own time."""
    assert sent_at(env, monkeypatch, 2, local("2026-09-20", "12:00"), local("2026-09-19", "20:45")) == "20 10:00"


@pytest.mark.parametrize("field", ["created", "timeChangedAt"])
def test_booked_long_enough_ago_counts_from_the_due_moment(env, monkeypatch, field):
    starts = local("2026-09-20", "11:30")  # 12 h: due 23:30
    late = local("2026-09-19", "23:45")
    extra = {"created": late} if field == "created" else {"timeChangedAt": r.iso(late)}
    assert sent_at(env, monkeypatch, 12, starts, local("2026-09-19", "00:00"), **extra) is None


@pytest.mark.parametrize("day, clock, expected", [
    ("2026-10-25", "11:30", "25 09:00"), ("2026-10-25", "08:00", "24 20:45"),  # due 21:00 summer time
    ("2026-03-29", "11:30", "29 09:00"), ("2026-03-29", "08:00", "28 19:00"),  # due 19:00 winter time
])
def test_a_night_when_the_clocks_change(env, monkeypatch, day, clock, expected):
    starts = local(day, clock)
    assert sent_at(env, monkeypatch, 12, starts, starts - timedelta(days=2)) == expected


def test_runs_that_drift_never_miss_the_evening(env, monkeypatch):
    for seconds in range(0, 900, 60):
        module = env[0]
        runs = [local("2026-09-19", "20:00") + timedelta(seconds=seconds + 900 * n) for n in range(5)]
        item = {"status": "reserved", "customerEmail": "g@example.se", "createdAt": "2026-09-01T00:00:00Z",
                "bookedFor": r.iso(local("2026-09-20", "08:00"))}
        assert any(module.is_due(item, now, 2, STOCKHOLM) for now in runs)


@pytest.mark.parametrize("clock, expected", [("20:30", "19 20:45"), ("20:50", None)])
def test_booked_in_the_last_run_of_the_evening_gives_no_reminder_minutes_later(env, monkeypatch, clock, expected):
    created = local("2026-09-19", clock)
    assert sent_at(env, monkeypatch, 2, local("2026-09-20", "08:00"), local("2026-09-19", "20:30"),
                   created=created) == expected
