"""Seating a waiting party books from now (the staff walk-in slot), not the
half-hour slot that already started (or has not started yet)."""

from datetime import datetime, timezone

import pytest

from shared import reservations as shared_r
from test_waitlist import E1, LOC_A, NOW, Q, call, env, walk_in  # noqa: F401


@pytest.mark.parametrize("now, start, end", [
    (NOW.replace(hour=16, minute=29), "18:25", "20:25"),  # 18:29 local, was 18:00-20:00
    (datetime(2026, 9, 20, 7, 0, tzinfo=timezone.utc), "09:00", "11:00"),  # before the 10:00 opening
])
def test_seating_starts_now(env, now, start, end):
    env.clock.value = now
    assert walk_in(env)[0] == 201
    status, body = call(env, "POST", Q + "/{entryId}/seat", entry=E1, body={"tableIds": ["table-b"], "version": 1})
    assert status == 200, body
    booking = shared_r.load(LOC_A, body["reservationId"])
    assert (booking["status"], booking["startTime"], booking["endTime"]) == ("arrived", start, end)
