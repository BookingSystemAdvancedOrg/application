"""A guest-site queue party seated on the spot keeps source "online", but its
end changes like a walk-in's: any 5-minute start, any hour."""

from datetime import datetime, timezone

import pytest

from shared import reservations as shared_r
from test_reservations import edit
from test_waitlist import E1, LOC_A, NOW, Q, call, entry_row, env, load, walk_in  # noqa: F401


@pytest.mark.parametrize("now, ends", [
    (NOW.replace(hour=16, minute=29), ["20:55", "20:10"]),  # seated 18:25-20:25
    (datetime(2026, 9, 20, 7, 0, tzinfo=timezone.utc), ["11:15", "10:45"]),  # 09:00, before the 10:00 opening
])
def test_a_seated_site_party_can_be_extended_and_shortened(env, now, ends):
    env.clock.value = now
    assert walk_in(env)[0] == 201
    env.res.Table("test-waitlist").put_item(Item={**entry_row(env), "source": "site"})
    status, body = call(env, "POST", Q + "/{entryId}/seat", entry=E1, body={"tableIds": ["table-b"], "version": 1})
    assert status == 200, body
    rid = body["reservationId"]
    assert shared_r.load(LOC_A, rid)["source"] == "online"
    staff = {"m": {"staff": load("mark-arrived")}}
    for end in ends:
        response = edit(staff, rid, {"endTime": end, "overrideRule": True})  # longer than the rule
        assert response["statusCode"] == 200, response
        assert shared_r.load(LOC_A, rid)["endTime"] == end
