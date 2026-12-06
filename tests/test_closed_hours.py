"""Special day kind `closed_hours`: the weekday's hours minus closed periods
(shared/booking_rules.py), its public form and the consumers that read it.
End-to-end booking behaviour is in test_reservations.py."""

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
    return rules.date_spans(hours, rules.special_days_by_date(special), day)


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


def test_ordering_follows_the_closed_periods():
    location = {"businessHours": week(("11:00", "22:00")), "timezone": "Europe/Stockholm",
                "specialDays": [closed(SUNDAY, ("17:00", "22:00"))]}
    local = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    assert orders._spans_today(location, local) == [(660, 1020)]


def test_insights_open_minutes_follow_the_closed_periods():
    location = {"businessHours": week(("18:00", "02:00")),
                "specialDays": [closed(SUNDAY, ("00:00", "01:00"), ("20:00", "23:59"))]}
    assert ins.open_intervals(location, SUNDAY.isoformat()) == [(60, 120), (1080, 1200)]
    # closed until midnight and after: Sunday evening leaves nothing behind on Monday
    assert ins.open_intervals(location, MONDAY.isoformat()) == [(1080, 1440)]


def test_google_gets_the_remaining_hours():
    location = {"businessHours": week(("11:00", "22:00")), "specialDays": [
        closed(SUNDAY, ("17:00", "22:00"), note="Privatfest"), closed(MONDAY, ("00:00", "23:59"))]}
    special = gbp.map_hours(location, SATURDAY)["specialHours"]["specialHourPeriods"]
    assert [(p["startDate"]["day"], p["closed"], p.get("openTime"), p.get("closeTime")) for p in special] == [
        (6, False, {"hours": 11}, {"hours": 17}), (7, True, None, None)]


def test_google_also_gets_the_evening_the_next_dates_closure_ends_early():
    location = {"businessHours": week(("18:00", "02:00")), "specialDays": [closed(SUNDAY, ("00:00", "17:00"))]}
    special = gbp.map_hours(location, SATURDAY)["specialHours"]["specialHourPeriods"]
    assert [(p["startDate"]["day"], p["openTime"], p["closeTime"]) for p in special] == [
        (5, {"hours": 18}, {"hours": 0}), (6, {"hours": 18}, {"hours": 2})]


def test_the_phone_assistant_hears_the_closed_periods():
    entry = closed(SUNDAY, ("17:00", "22:00"))
    public = rules.public_special_days([entry], SUNDAY, week(("11:00", "22:00")))[0]
    assert phone._special_day(public) == {
        "date": "2026-12-06", "weekday": "Sunday", "kind": "closed part of the day",
        "closedBetween": [{"from": "17:00", "to": "22:00"}],
        "hours": [{"open": "11:00", "close": "17:00"}]}


@pytest.mark.parametrize("weekly, periods, refused", [
    (("11:00", "22:00"), [("00:00", "23:59")], True),
    (("11:00", "22:00"), [("11:00", "22:00")], True),
    (("11:00", "22:00"), [("17:00", "22:00")], False),
    (("18:00", "02:00"), [("17:00", "23:59")], True),
])
def test_catering_refuses_a_date_the_closed_periods_leave_nothing_of(weekly, periods, refused):
    location = {"businessHours": week(weekly), "timezone": "Europe/Stockholm",
                "specialDays": [closed(SUNDAY, *periods)]}
    assert catering.closed_day(location, SUNDAY.isoformat()) is refused
    settings = catering.validate_settings({"advanceDays": 1})
    now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    if refused:
        with pytest.raises(catering.Unavailable, match="catering_closed_day"):
            catering.check_date(settings, location, SUNDAY.isoformat(), now, 20)
    else:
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
    assert catering.closed_day({"businessHours": hours, "specialDays": [entry]}, SUNDAY.isoformat())


def _google(location, today=SATURDAY):
    """The special periods as the real client sends them."""
    special = real.special_periods(gbp.map_hours(location, today)["specialHours"])
    return [(p["startDate"]["day"], p["endDate"]["day"], p.get("openTime"), p.get("closeTime")) for p in special]


def test_google_ends_an_overnight_remainder_on_the_next_date():
    location = {"businessHours": week(("18:00", "02:00")),
                "specialDays": [closed(SUNDAY, ("19:00", "20:00"))]}
    assert _google(location) == [(6, 6, {"hours": 18}, {"hours": 19}), (6, 7, {"hours": 20}, {"hours": 2})]


@pytest.mark.parametrize("first_closed, end", [("00:00", {"hours": 0}), ("01:00", {"hours": 1})])
def test_google_cuts_the_evening_of_a_no_online_date_too(first_closed, end):
    location = {"businessHours": week(("18:00", "02:00")), "specialDays": [
        {"date": SATURDAY.isoformat(), "kind": "no_online"}, closed(SUNDAY, (first_closed, "17:00"))]}
    assert _google(location)[0] == (5, 6, {"hours": 18}, end)


def test_google_still_sends_nothing_for_an_uncut_no_online_date():
    location = {"businessHours": week(("18:00", "02:00")), "specialDays": [
        {"date": SATURDAY.isoformat(), "kind": "no_online"}, closed(SUNDAY, ("19:00", "20:00"))]}
    assert [p[0] for p in _google(location)] == [6, 6]


@pytest.mark.parametrize("periods, over", [
    ([("11:00", "22:00")], True),
    ([("14:00", "23:59")], True),
    ([("12:00", "13:00")], False),
])
def test_the_phone_assistant_knows_when_closed_periods_end_todays_service(periods, over):
    executor = phone.Executor.__new__(phone.Executor)
    executor.today, executor.now_time = SUNDAY, "15:00"
    executor.location = {"businessHours": week(("11:00", "22:00")), "specialDays": [closed(SUNDAY, *periods)]}
    assert executor._service_over() is over


def test_a_guest_changing_a_booking_sees_the_closed_times_too():
    from shared import availability as engine
    location = {"businessHours": week(("11:00", "23:00")), "durationMinutes": 120,
                "timezone": __import__("zoneinfo").ZoneInfo("Europe/Stockholm"),
                "specialDays": rules.special_days_by_date([closed(SUNDAY, ("17:00", "20:00"))])}
    now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    slots = engine.candidate_slots({"date": SUNDAY.isoformat()}, location, now)
    times = engine.closed_times({"date": SUNDAY.isoformat()}, location, now, slots)
    assert times[0] == "15:30" and times[-1] == "19:30"
    assert not set(times) & {slot["startTime"] for slot in slots}
