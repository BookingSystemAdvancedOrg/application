"""shared/menu.py serving periods: weekly local-time periods on a dish or its
category, and the businessHours shaped availability built from them."""

import random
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
    assert menu.is_served(dish(LUNCH, DINNER), None, now, STOCKHOLM) is served


def test_without_periods_a_dish_is_always_served():
    for item in ({"active": True}, {"active": True, "serving": None}, {"active": True, "serving": []}):
        assert menu.is_orderable(item, None, utc(1, 3), STOCKHOLM) is True


@pytest.mark.parametrize("now, served", [
    (utc(4, 20, 59), False),   # Friday 21:59
    (utc(4, 21), True),        # Friday 22:00
    (utc(4, 23, 30), True),    # Saturday 00:30 belongs to Friday
    (utc(5, 1), False),        # Saturday 02:00
    (utc(5, 21, 30), False),   # Saturday 22:30
    (utc(3, 23, 30), False),   # Friday 00:30 would belong to Thursday
])
def test_past_midnight_belongs_to_the_day_it_starts(now, served):
    assert menu.is_served(dish(period([5], "22:00", "02:00")), None, now, STOCKHOLM) is served


def test_past_midnight_from_sunday_reaches_monday_and_midnight_end():
    sunday = dish(period([7], "23:00", "01:00"))
    assert menu.is_served(sunday, None, utc(6, 23, 30), STOCKHOLM) is True   # Monday 00:30
    until_midnight = dish(period([1], "18:00", "00:00"))
    assert menu.is_served(until_midnight, None, utc(7, 23) - SECOND, STOCKHOLM) is True
    assert menu.is_served(until_midnight, None, utc(7, 23), STOCKHOLM) is False


def test_the_location_time_zone_decides():
    assert menu.is_served(dish(LUNCH), None, utc(1, 17), "America/New_York") is True
    assert menu.is_served(dish(LUNCH), None, utc(1, 17), STOCKHOLM) is False
    for broken in (None, "", "Mars/Olympus"):
        assert menu.is_served(dish(LUNCH), None, utc(1, 10), broken) is True


@pytest.mark.parametrize("hour, minute, served", [(0, 59, False), (1, 0, True), (1, 29, True), (1, 30, False)])
def test_spring_gap_follows_the_wall_clock(hour, minute, served):
    # 2026-03-29 (Sunday) 01:59 CET is followed by 03:00 CEST.
    item = dish(period([7], "02:30", "03:30"))
    assert menu.is_served(item, None, utc(29, hour, minute, month=3), STOCKHOLM) is served


@pytest.mark.parametrize("hour, minute, served", [(0, 0, True), (0, 45, False), (1, 0, True), (1, 30, False)])
def test_autumn_double_hour_is_served_both_times(hour, minute, served):
    # 2026-10-25 (Sunday) 02:00-03:00 happens twice.
    item = dish(period([7], "02:00", "02:30"))
    assert menu.is_served(item, None, utc(25, hour, minute, month=10), STOCKHOLM) is served


def test_dynamodb_decimals_read_back_as_ints():
    item = dish({"days": [Decimal(2), Decimal(1)], "from": "11:00", "to": "14:00"})
    assert menu.serving_view(item) == [period([1, 2], "11:00", "14:00")]
    assert all(type(d) is int for d in menu.serving_view(item)[0]["days"])
    assert menu.is_served(item, None, utc(1, 11), STOCKHOLM) is True


def test_pause_and_validity_window_win_over_the_periods():
    now = utc(1, 11)
    assert menu.is_orderable(dish(LUNCH), None, now, STOCKHOLM) is True
    assert menu.is_orderable(dish(LUNCH, active=False), None, now, STOCKHOLM) is False
    assert menu.is_orderable(dish(LUNCH, availableUntil="2026-12-01T11:00:00Z"), None, now, STOCKHOLM) is False
    # No availableUntil: tills vidare.
    assert menu.is_orderable(dish(LUNCH), None, now + timedelta(weeks=520), STOCKHOLM) is True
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


# --- category inheritance -----------------------------------------------------------

def categories(**extra):
    return {"categories": [{"categoryId": "mains", "name": "Lunch", **extra}], "version": 1}


def test_a_dish_without_periods_follows_its_category():
    item = {"active": True, "category": "mains"}
    row = categories(serving=[LUNCH])
    assert menu.effective_serving(item, row) == [LUNCH]
    assert menu.is_orderable(item, row, utc(1, 11), STOCKHOLM) is True
    assert menu.is_orderable(item, row, utc(1, 17), STOCKHOLM) is False
    assert menu.is_orderable({**item, "category": "drinks"}, row, utc(1, 17), STOCKHOLM) is True
    for empty in (None, categories(), categories(serving=[])):
        assert menu.effective_serving(item, empty) is None


def test_the_dishes_own_periods_win_over_the_categorys():
    item = dish(DINNER, category="mains")
    assert menu.effective_serving(item, categories(serving=[LUNCH])) == [DINNER]
    assert menu.is_served(item, categories(serving=[LUNCH]), utc(4, 17), STOCKHOLM) is True
    # A broken category value does not matter to a dish with its own hours.
    assert menu.is_served(item, categories(serving="x"), utc(4, 17), STOCKHOLM) is True


@pytest.mark.parametrize("row", [categories(serving="x"), categories(serving=[{}]), {"categories": "x"}])
def test_a_broken_category_value_that_is_needed_raises(row):
    with pytest.raises(ValueError):
        menu.is_orderable({"active": True, "category": "mains"}, row, utc(1, 11), STOCKHOLM)


# --- availability (businessHours shape) ---------------------------------------------

def hours(*spans):
    return [{"opensAt": a, "closesAt": b} for a, b in spans]


def test_without_periods_availability_is_null():
    assert menu.availability(None) is None


def test_availability_has_all_seven_days():
    out = menu.availability([LUNCH, DINNER])
    assert list(out) == ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    assert out["monday"] == hours(("11:00", "14:00"))
    assert out["friday"] == hours(("11:00", "14:00"), ("17:00", "22:00"))
    assert out["saturday"] == hours(("17:00", "22:00")) and out["sunday"] == []


@pytest.mark.parametrize("periods, expected", [
    ([("22:00", "02:00")], [("22:00", "02:00")]),                       # past midnight, start day
    ([("18:00", "00:00")], [("18:00", "00:00")]),
    ([("17:00", "22:00"), ("11:00", "14:00")], [("11:00", "14:00"), ("17:00", "22:00")]),
    ([("11:00", "14:00"), ("14:00", "16:00")], [("11:00", "16:00")]),   # touching
    ([("11:00", "15:00"), ("12:00", "13:00")], [("11:00", "15:00")]),   # inside
    ([("11:00", "15:00"), ("13:00", "17:00")], [("11:00", "17:00")]),
    ([("22:00", "02:00"), ("20:00", "23:00")], [("20:00", "02:00")]),
    ([("22:00", "02:00"), ("23:00", "00:00")], [("22:00", "02:00")]),
    ([("01:00", "03:00"), ("22:00", "02:00")], [("01:00", "03:00"), ("22:00", "02:00")]),  # no cross-day merge
    ([("00:00", "12:00"), ("12:00", "00:00")], [("00:00", "23:59")]),   # 24 h
])
def test_availability_merges_a_days_periods(periods, expected):
    out = menu.availability([period([1], a, b) for a, b in periods])
    assert out["monday"] == hours(*expected) and out["tuesday"] == []
    assert all(span["opensAt"] != span["closesAt"] for span in out["monday"])


@pytest.mark.parametrize("periods, monday, tuesday", [
    ([("00:00", "23:00"), ("22:00", "02:00")], [("00:00", "23:59")], [("00:00", "02:00")]),
    ([("10:00", "02:00"), ("01:00", "11:00")], [("01:00", "00:00")], [("00:00", "02:00")]),
    ([("10:00", "22:00"), ("22:00", "10:00")], [("10:00", "00:00")], [("00:00", "10:00")]),   # 24 h
    ([("06:00", "20:00"), ("18:00", "07:00")], [("06:00", "00:00")], [("00:00", "07:00")]),
])
def test_a_span_too_long_for_one_interval_goes_on_the_next_day(periods, monday, tuesday):
    out = menu.availability([period([1], a, b) for a, b in periods])
    assert out["monday"] == hours(*monday) and out["tuesday"] == hours(*tuesday)
    assert out["wednesday"] == []


def test_the_rest_of_a_long_sunday_span_reaches_monday_and_can_carry_on():
    out = menu.availability([period([7], "00:00", "23:00"), period([7], "22:00", "02:00"),
                             period([1], "01:00", "20:00"), period([1], "19:00", "03:00")])
    assert out["sunday"] == hours(("00:00", "23:59"))
    assert out["monday"] == hours(("00:00", "23:59"))
    assert out["tuesday"] == hours(("00:00", "03:00"))


def _served_minutes(periods):
    monday = datetime(2026, 12, 7, tzinfo=timezone.utc)
    return {m for m in range(7 * 1440)
            if menu.is_served(dish(*periods), None, monday + timedelta(minutes=m), "UTC")}


def _shown_minutes(week):
    """The minutes the public shape covers, and those it leaves open: the
    23:59 of a day reading 00:00-23:59 (the whole day convention)."""
    shown, either = set(), set()
    for day, spans in enumerate(week.values()):
        for span in spans:
            start, end = (int(v[:2]) * 60 + int(v[3:]) for v in (span["opensAt"], span["closesAt"]))
            assert start != end
            if (start, end) == (0, 1439):
                either.add(day * 1440 + 1439)
            end = end if end > start else end + 1440
            shown.update((day * 1440 + m) % (7 * 1440) for m in range(start, end))
    return shown, either


@pytest.mark.parametrize("seed", range(60))
def test_availability_and_is_served_agree_for_every_minute_of_the_week(seed):
    rng = random.Random(seed)

    def clock():
        minute = rng.choice([0, 1439, rng.randrange(1440), rng.randrange(24) * 60])
        return f"{minute // 60:02d}:{minute % 60:02d}"

    periods = []
    count = rng.randint(1, menu.SERVING_MAX)
    while len(periods) < count:
        start, end = clock(), clock()
        if start != end:
            periods.append(period(sorted(rng.sample(range(1, 8), rng.randint(1, 7))), start, end))
    served = _served_minutes(periods)
    shown, either = _shown_minutes(menu.availability(periods))
    assert shown - either == served - either
