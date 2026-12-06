"""Special day kind `closed_hours`: periods that are fully booked online
(shared/booking_rules.py), their public form and the consumers that ignore or
tell them. End-to-end booking behaviour is in test_reservations.py."""

from datetime import date, datetime, timezone

import pytest

from shared import booking_rules as rules
from shared import catering
from shared import insights as ins
from shared import orders
from shared import google_business_real as real
from shared.features import google_business as gbp
from shared.features.phone_agent import tools as phone

SUNDAY = date(2026, 12, 6)
MONDAY = date(2026, 12, 7)
SATURDAY = date(2026, 12, 5)


def week(*intervals, **days):
    base = {d: [{"opensAt": a, "closesAt": b} for a, b in intervals] for d in rules.WEEKDAYS}
    base.update({d: [{"opensAt": a, "closesAt": b} for a, b in v] for d, v in days.items()})
    return base


def closed(day, *periods, **extra):
    return {"date": day.isoformat(), "kind": "closed_hours",
            "intervals": [{"opensAt": a, "closesAt": b} for a, b in periods], **extra}


def spans(hours, day, *special):
    """The online guest's view."""
    return rules.date_spans(hours, rules.special_days_by_date(special), day, online=True)


def test_closed_periods_are_validated_like_opening_hours():
    entry = closed(SUNDAY, ("19:00", "20:00"), ("12:00", "13:00"), note=" Privatfest ")
    assert rules.validate_special_days([entry]) == [
        closed(SUNDAY, ("12:00", "13:00"), ("19:00", "20:00"), note="Privatfest")]


@pytest.mark.parametrize("periods, message", [
    ((), "at least one"),
    ((("20:00", "18:00"),), "must precede"),
    ((("22:00", "02:00"),), "must precede"),
    ((("12:00", "15:00"), ("14:00", "16:00")), "overlap"),
])
def test_invalid_closed_periods_are_refused(periods, message):
    with pytest.raises(ValueError, match=message):
        rules.validate_special_days([closed(SUNDAY, *periods)])


@pytest.mark.parametrize("hours, periods, expected", [
    (("11:00", "22:00"), [("17:00", "22:00")], [(660, 1020)]),
    (("11:00", "22:00"), [("13:00", "14:00"), ("18:00", "19:00")], [(660, 780), (840, 1080), (1140, 1320)]),
    (("11:00", "22:00"), [("08:00", "23:00")], []),
    (("11:00", "22:00"), [("07:00", "09:00")], [(660, 1320)]),
    (("22:00", "02:00"), [("17:00", "22:00")], [(1320, 1560)]),
    (("18:00", "02:00"), [("20:00", "21:00")], [(1080, 1200), (1260, 1560)]),
    (("18:00", "02:00"), [("22:00", "23:59")], [(1080, 1320)]),
    (("18:00", "00:00"), [("22:00", "23:59")], [(1080, 1320)]),
    (("18:00", "02:00"), [("17:00", "23:59")], []),
])
def test_closed_periods_are_taken_out_of_the_weekday_hours(hours, periods, expected):
    # Saturday night is closed, so only Sunday's own hours remain
    assert spans(week(hours, saturday=[]), SUNDAY, closed(SUNDAY, *periods)) == expected


@pytest.mark.parametrize("hours", [("11:00", "22:00"), ("18:00", "02:00")])
def test_staff_see_the_normal_hours_on_a_day_with_booked_periods(hours):
    weekly, entry = week(hours), closed(SUNDAY, ("00:00", "23:59"))
    for day in (SATURDAY, SUNDAY, MONDAY):
        assert rules.date_spans(weekly, rules.special_days_by_date([entry]), day) == rules.date_spans(weekly, {}, day)
    assert rules.day_intervals(weekly, "sunday", entry) == weekly["sunday"]
    assert rules.day_intervals(weekly, "sunday", entry, online=True) == []


def test_closed_periods_cut_the_previous_evenings_hours_after_midnight():
    hours = week(("18:00", "02:00"))
    assert spans(hours, SUNDAY, closed(SUNDAY, ("00:00", "01:00"))) == [(60, 120), (1080, 1560)]
    assert spans(hours, SUNDAY, closed(SUNDAY, ("00:00", "23:59"))) == []
    assert spans(hours, SUNDAY, closed(SUNDAY, ("01:00", "18:00"))) == [(-360, 60), (1080, 1560)]
    # the evening before ends where the next date's closed period begins (last seating counts from there)
    assert spans(hours, SATURDAY, closed(SUNDAY, ("00:00", "01:00")))[-1] == (1080, 1440)
    assert spans(hours, SATURDAY, closed(SUNDAY, ("01:00", "03:00")))[-1] == (1080, 1500)


def test_a_period_ending_2359_removes_that_evenings_tail_on_the_next_date():
    hours = week(("18:00", "02:00"))
    assert spans(hours, MONDAY, closed(SUNDAY, ("22:00", "23:59"))) == [(1080, 1560)]


@pytest.mark.parametrize("hours, periods, public", [
    (("11:00", "22:00"), [("17:00", "22:00")],
     {"kind": "hours", "intervals": [{"opensAt": "11:00", "closesAt": "17:00"}]}),
    (("22:00", "02:00"), [("17:00", "22:00")],
     {"kind": "hours", "intervals": [{"opensAt": "22:00", "closesAt": "02:00"}]}),
    (("18:00", "00:00"), [("18:00", "19:00")],
     {"kind": "hours", "intervals": [{"opensAt": "19:00", "closesAt": "00:00"}]}),
    (("11:00", "22:00"), [("00:00", "23:59")], {"kind": "closed"}),
])
def test_the_public_form_uses_only_kinds_live_sites_know(hours, periods, public):
    entry = closed(SUNDAY, *periods, note="Privatfest")
    expected = {**public, "closedIntervals": entry["intervals"], "note": "Privatfest"}
    assert rules.day_status(entry, week(hours), rules.special_days_by_date([entry])) == expected
    assert rules.public_special_days([entry], SUNDAY, week(hours)) == [{"date": SUNDAY.isoformat(), **expected}]


def test_a_weekday_that_is_closed_anyway_is_published_closed():
    entry = closed(SUNDAY, ("17:00", "22:00"))
    assert rules.day_status(entry, week(("11:00", "22:00"), sunday=[])) == {
        "kind": "closed", "closedIntervals": entry["intervals"]}


def test_ordering_ignores_the_booked_periods():
    location = {"businessHours": week(("11:00", "22:00")), "timezone": "Europe/Stockholm",
                "specialDays": [closed(SUNDAY, ("17:00", "22:00"))]}
    local = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    assert orders._spans_today(location, local) == [(660, 1320)]


def test_insights_open_minutes_ignore_the_booked_periods():
    location = {"businessHours": week(("18:00", "02:00")),
                "specialDays": [closed(SUNDAY, ("00:00", "01:00"), ("20:00", "23:59"))]}
    for day in (SUNDAY, MONDAY):
        assert ins.open_intervals(location, day.isoformat()) == [(0, 120), (1080, 1440)]


@pytest.mark.parametrize("weekly, periods", [
    (("11:00", "22:00"), [("17:00", "22:00")]),
    (("11:00", "22:00"), [("00:00", "23:59")]),
    (("18:00", "02:00"), [("00:00", "17:00")]),
])
def test_google_never_hears_of_booked_periods(weekly, periods):
    plain = {"businessHours": week(weekly), "specialDays": [{"date": SATURDAY.isoformat(), "kind": "no_online"}]}
    booked = {**plain, "specialDays": plain["specialDays"] + [closed(SUNDAY, *periods, note="Privatfest")]}
    assert gbp.map_hours(booked, SATURDAY) == gbp.map_hours(plain, SATURDAY)
    assert gbp.map_hours(booked, SATURDAY)["specialHours"]["specialHourPeriods"] == []


@pytest.mark.parametrize("periods, told", [
    ([("17:00", "22:00")], "fully booked part of the day"),
    ([("00:00", "23:59")], "fully booked"),
])
def test_the_phone_assistant_hears_fully_booked_not_closed(periods, told):
    entry = closed(SUNDAY, *periods)
    public = rules.public_special_days([entry], SUNDAY, week(("11:00", "22:00")))[0]
    assert phone._special_day(public) == {
        "date": "2026-12-06", "weekday": "Sunday", "kind": told,
        "fullyBookedBetween": [{"from": periods[0][0], "to": periods[0][1]}]}


@pytest.mark.parametrize("periods", [[("00:00", "23:59")], [("11:00", "22:00")]])
def test_catering_ignores_booked_periods(periods):
    location = {"businessHours": week(("11:00", "22:00")), "timezone": "Europe/Stockholm",
                "specialDays": [closed(SUNDAY, *periods)]}
    assert catering.closed_day(location, SUNDAY.isoformat()) is False
    settings = catering.validate_settings({"advanceDays": 1})
    now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    assert catering.check_date(settings, location, SUNDAY.isoformat(), now, 20) == SUNDAY


@pytest.mark.parametrize("odd", [{"opensAt": "11:00"}, "11:00-22:00", {"opensAt": None, "closesAt": "22:00"}])
def test_odd_weekly_hours_never_hide_the_other_special_days(odd):
    hours = week(("11:00", "22:00"))
    hours["sunday"] = [odd]
    entry = closed(SUNDAY, ("17:00", "22:00"), note="Privatfest")
    other = {"date": MONDAY.isoformat(), "kind": "closed"}
    assert rules.public_special_days([entry, other], SUNDAY, hours) == [
        {"date": SUNDAY.isoformat(), "kind": "closed", "closedIntervals": entry["intervals"], "note": "Privatfest"},
        {"date": MONDAY.isoformat(), "kind": "closed"}]


def _online(location, day=SUNDAY):
    from shared import availability as engine
    now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    slots = engine.candidate_slots({"date": day.isoformat()}, location, now)
    free, booked = engine.split_booked({"date": day.isoformat()}, location, slots)
    assert sorted(slot["startTime"] for slot in free + [s for s in slots if s["startTime"] in booked]) == [
        slot["startTime"] for slot in slots]
    return [slot["startTime"] for slot in free], booked


def _location(minutes, *periods, **time_rules):
    from zoneinfo import ZoneInfo
    return {"businessHours": week(("11:00", "23:00")), "durationMinutes": minutes,
            "bookingTimeRules": rules.validate_booking_time_rules(
                {"defaultMinutes": minutes, "extension": {"allowed": False, "maxMinutes": 0},
                 **time_rules}) if time_rules else None, "timezone": ZoneInfo("Europe/Stockholm"),
            "specialDays": rules.special_days_by_date([closed(SUNDAY, *periods)])}


def test_the_owners_after_work_group():
    # 2 hour bookings, booked 17:00-20:00: 15:00 is the last start before, 20:00 the first after.
    free, booked = _online(_location(120, ("17:00", "20:00")))
    assert booked == ["15:30", "16:00", "16:30", "17:00", "17:30", "18:00", "18:30", "19:00", "19:30"]
    assert "15:00" in free and "20:00" in free and free[-1] == "21:00"


def test_a_shorter_table_fits_closer_to_the_booked_period():
    free, booked = _online(_location(90, ("17:00", "20:00")))
    assert "15:30" in free and booked[0] == "16:00" and booked[-1] == "19:30"


def test_the_last_seating_counts_from_the_real_closing_only():
    # No start later than 3 h before closing (23:00); the booked period is no closing.
    free, booked = _online(_location(120, ("17:00", "20:00"), lastSeatingMinutes=180))
    assert "15:00" in free and free[-1] == "20:00" and booked[0] == "15:30"
