"""An order without a booking belongs to the business day: it is not parked at
midnight, only from 06:00 local."""

from datetime import datetime, timezone

from shared import table_auto_free as auto
from test_table_auto_free import LOCATION
from test_table_order_api import BOOKED, env, hold, open_tab, unseat  # noqa: F401


def test_a_bar_tab_survives_midnight(env):
    env.clock["now"] = datetime(2026, 11, 19, 18, 0, tzinfo=timezone.utc)  # 19:00 local
    hold(env, "t3")
    status, body = open_tab(env, "t3")
    assert status == 201, body
    unseat(env, BOOKED)  # no booking behind the order, as at a bar without bookings
    after_midnight = datetime(2026, 11, 19, 23, 15, tzinfo=timezone.utc)  # 00:15 local
    assert auto.sweep(LOCATION, after_midnight)["parked"] == 0
    assert auto.sweep(LOCATION, datetime(2026, 11, 20, 5, 0, tzinfo=timezone.utc))["parked"] == 1  # 06:00
