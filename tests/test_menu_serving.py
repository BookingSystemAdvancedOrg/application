"""shared/menu.py serving periods: weekly local-time periods on a dish."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from shared import menu

STOCKHOLM = "Europe/Stockholm"
WEEKDAYS = [1, 2, 3, 4, 5]
SECOND = timedelta(seconds=1)


def period(days, start, end):
    return {"days": days, "from": start, "to": end}


def dish(*periods, **extra):
    return {"active": True, "serving": list(periods), **extra}


def utc(day, hour, minute=0, month=12):
    return datetime(2026, month, day, hour, minute, tzinfo=timezone.utc)


LUNCH = period(WEEKDAYS, "11:00", "14:00")
DINNER = period([5, 6], "17:00", "22:00")


@pytest.mark.parametrize("now, served", [
    (utc(1, 10) - SECOND, False),   # Tuesday 10:59:59 local
    (utc(1, 10), True),             # start inclusive
    (utc(1, 13) - SECOND, True),
    (utc(1, 13), False),            # end exclusive
    (utc(1, 17), False),            # Tuesday dinner: not a dinner day
    (utc(4, 17), True),             # Friday 18:00
    (utc(5, 11), False),            # Saturday lunch: not a lunch day
    (utc(5, 16), True),
])
def test_lunch_and_dinner_on_their_own_days(now, served):
    assert menu.is_served(dish(LUNCH, DINNER), now, STOCKHOLM) is served


def test_without_periods_a_dish_is_always_served():
    for item in ({"active": True}, {"active": True, "serving": None}, {"active": True, "serving": []}):
        assert menu.is_orderable(item, utc(1, 3), STOCKHOLM) is True


@pytest.mark.parametrize("now, served", [
    (utc(4, 20, 59), False),   # Friday 21:59
    (utc(4, 21), True),        # Friday 22:00
    (utc(4, 23, 30), True),    # Saturday 00:30 belongs to Friday
    (utc(5, 1), False),        # Saturday 02:00
    (utc(5, 21, 30), False),   # Saturday 22:30
    (utc(3, 23, 30), False),   # Friday 00:30 would belong to Thursday
])
def test_past_midnight_belongs_to_the_day_it_starts(now, served):
    assert menu.is_served(dish(period([5], "22:00", "02:00")), now, STOCKHOLM) is served


def test_past_midnight_from_sunday_reaches_monday_and_midnight_end():
    sunday = dish(period([7], "23:00", "01:00"))
    assert menu.is_served(sunday, utc(6, 23, 30), STOCKHOLM) is True   # Monday 00:30
    until_midnight = dish(period([1], "18:00", "00:00"))
    assert menu.is_served(until_midnight, utc(7, 23) - SECOND, STOCKHOLM) is True
    assert menu.is_served(until_midnight, utc(7, 23), STOCKHOLM) is False


def test_the_location_time_zone_decides():
    assert menu.is_served(dish(LUNCH), utc(1, 17), "America/New_York") is True
    assert menu.is_served(dish(LUNCH), utc(1, 17), STOCKHOLM) is False
    for broken in (None, "", "Mars/Olympus"):
        assert menu.is_served(dish(LUNCH), utc(1, 10), broken) is True


@pytest.mark.parametrize("hour, minute, served", [(0, 59, False), (1, 0, True), (1, 29, True), (1, 30, False)])
def test_spring_gap_follows_the_wall_clock(hour, minute, served):
    # 2026-03-29 (Sunday) 01:59 CET is followed by 03:00 CEST.
    item = dish(period([7], "02:30", "03:30"))
    assert menu.is_served(item, utc(29, hour, minute, month=3), STOCKHOLM) is served


@pytest.mark.parametrize("hour, minute, served", [(0, 0, True), (0, 45, False), (1, 0, True), (1, 30, False)])
def test_autumn_double_hour_is_served_both_times(hour, minute, served):
    # 2026-10-25 (Sunday) 02:00-03:00 happens twice.
    item = dish(period([7], "02:00", "02:30"))
    assert menu.is_served(item, utc(25, hour, minute, month=10), STOCKHOLM) is served


def test_dynamodb_decimals_read_back_as_ints():
    item = dish({"days": [Decimal(2), Decimal(1)], "from": "11:00", "to": "14:00"})
    assert menu.serving_view(item) == [period([1, 2], "11:00", "14:00")]
    assert all(type(d) is int for d in menu.serving_view(item)[0]["days"])
    assert menu.is_served(item, utc(1, 11), STOCKHOLM) is True


def test_pause_and_validity_window_win_over_the_periods():
    now = utc(1, 11)
    assert menu.is_orderable(dish(LUNCH), now, STOCKHOLM) is True
    assert menu.is_orderable(dish(LUNCH, active=False), now, STOCKHOLM) is False
    assert menu.is_orderable(dish(LUNCH, availableUntil="2026-12-01T11:00:00Z"), now, STOCKHOLM) is False
    # No availableUntil: tills vidare.
    assert menu.is_orderable(dish(LUNCH), now + timedelta(weeks=520), STOCKHOLM) is True
    # is_available keeps its meaning: catering and marketing ignore the periods.
    assert menu.is_available(dish(LUNCH), utc(1, 3)) is True


def test_validate_normalises_and_clears():
    assert menu.validate_serving({"name": "x"}) == {}
    assert menu.validate_serving({"serving": None}) == {"serving": None}
    assert menu.validate_serving({"serving": []}) == {"serving": None}
    assert menu.validate_serving({"serving": [{"days": [Decimal(6), Decimal(5)], "from": "22:00", "to": "00:00"}]}) \
        == {"serving": [period([5, 6], "22:00", "00:00")]}
    assert len(menu.validate_serving({"serving": [LUNCH] * 6})["serving"]) == 6


@pytest.mark.parametrize("value", [
    "lunch", {}, 5, True, [LUNCH] * 7, [None], [{"days": [1], "from": "11:00"}], [{**LUNCH, "x": 1}],
    [period([], "11:00", "14:00")], [period(None, "11:00", "14:00")], [period([0], "11:00", "14:00")],
    [period([8], "11:00", "14:00")], [period([1, 1], "11:00", "14:00")], [period([True], "11:00", "14:00")],
    [period([Decimal("1.5")], "11:00", "14:00")], [period(["1"], "11:00", "14:00")],
    [period([1], "11:00", "11:00")], [period([1], "11:00", "24:00")], [period([1], "9:00", "14:00")],
    [period([1], "11:60", "14:00")], [period([1], "11:00:00", "14:00")], [period([1], 1100, "14:00")],
    [period([1], "11:00", "14:00\n")],
])
def test_validate_refuses_bad_periods(value):
    with pytest.raises(ValueError, match="serving"):
        menu.validate_serving({"serving": value})
