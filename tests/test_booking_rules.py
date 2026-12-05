"""Booking rules (special days, online table rules, combinations), the
bot check and the request guard - unit level. End-to-end behaviour
(availability, bookings, moves) is in test_reservations.py."""

from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from botocore.exceptions import ClientError

from shared import booking_rules as rules
from shared import bot_check, request_guard

TODAY = date(2026, 10, 12)


# --- special days ----------------------------------------------------------------------

def test_special_days_are_sorted_normalized_and_past_days_dropped():
    days = rules.validate_special_days([
        {"date": "2026-12-31", "kind": "hours", "note": "  Nyårsafton  ",
         "intervals": [{"opensAt": "19:00", "closesAt": "23:59"}, {"opensAt": "11:00", "closesAt": "14:00"}]},
        {"date": "2026-12-24", "kind": "closed", "note": "Julafton"},
        {"date": "2026-10-11", "kind": "closed"},
        {"date": "2026-10-12", "kind": "no_online", "note": ""},
    ], today=TODAY)
    assert days == [
        {"date": "2026-10-12", "kind": "no_online"},
        {"date": "2026-12-24", "kind": "closed", "note": "Julafton"},
        {"date": "2026-12-31", "kind": "hours", "note": "Nyårsafton",
         "intervals": [{"opensAt": "11:00", "closesAt": "14:00"}, {"opensAt": "19:00", "closesAt": "23:59"}]},
    ]


def test_no_special_days_is_none():
    assert rules.validate_special_days(None) is None
    assert rules.validate_special_days([]) is None
    assert rules.validate_special_days([{"date": "2026-10-01", "kind": "closed"}], today=TODAY) is None


@pytest.mark.parametrize("value, message", [
    ("2026-12-24", "must be a list"),
    ([{"date": "2026-12-24"}], "kind must be closed, closed_hours, hours or no_online"),
    ([{"date": "24/12", "kind": "closed"}], "YYYY-MM-DD"),
    ([{"date": "2026-02-30", "kind": "closed"}], "real calendar dates"),
    ([{"date": "2026-12-24", "kind": "closed"}, {"date": "2026-12-24", "kind": "hours"}], "more than once"),
    ([{"date": "2026-12-24", "kind": "hours"}], "at least one opening interval"),
    ([{"date": "2026-12-24", "kind": "hours", "intervals": [{"opensAt": "20:00", "closesAt": "18:00"}]}],
     "must precede"),
    ([{"date": "2026-12-24", "kind": "hours", "intervals": [
        {"opensAt": "10:00", "closesAt": "15:00"}, {"opensAt": "14:00", "closesAt": "18:00"}]}], "overlap"),
    ([{"date": "2026-12-24", "kind": "hours", "intervals": [{"opensAt": "24:00", "closesAt": "25:00"}]}],
     "HH:MM"),
    ([{"date": "2026-12-24", "kind": "closed", "intervals": [{"opensAt": "10:00", "closesAt": "12:00"}]}],
     "only kind hours"),
    ([{"date": "2026-12-24", "kind": "closed", "note": "x" * 81}], "at most 80"),
    ([{"date": "2026-12-24", "kind": "closed", "note": 5}], "must be text"),
    ([{"date": "2026-12-24", "kind": "closed", "reason": "x"}], "unsupported fields: reason"),
    ([{"date": "2029-01-01", "kind": "closed"}], "within two years"),
])
def test_invalid_special_days_are_refused(value, message):
    with pytest.raises(ValueError, match=message):
        rules.validate_special_days(value, today=TODAY)


def test_the_day_intervals_follow_a_special_day():
    week = {"friday": [{"opensAt": "11:00", "closesAt": "22:00"}]}
    special = {"date": "2026-12-25", "kind": "hours", "intervals": [{"opensAt": "17:00", "closesAt": "21:00"}]}
    assert rules.day_intervals(week, "friday", None) == week["friday"]
    assert rules.day_intervals(week, "friday", {"kind": "closed"}) == []
    assert rules.day_intervals(week, "friday", special) == special["intervals"]
    assert rules.day_intervals(week, "friday", {"kind": "no_online"}) == week["friday"]
    assert rules.day_status(None) is None
    assert rules.day_status({"date": "2026-12-24", "kind": "closed", "note": "Jul"}) == {
        "kind": "closed", "note": "Jul"}


def test_the_guest_site_gets_the_next_60_days():
    days = rules.validate_special_days([
        {"date": "2026-10-12", "kind": "closed"},
        {"date": "2026-12-11", "kind": "no_online"},
        {"date": "2026-12-12", "kind": "closed"},
    ])
    assert rules.public_special_days(days, TODAY) == [
        {"date": "2026-10-12", "kind": "closed"},
        {"date": "2026-12-11", "kind": "no_online"},
    ]
    assert rules.public_special_days(None, TODAY) == []


# --- online table rules ---------------------------------------------------------------------

def test_table_rules_accept_numbers_from_json_and_dynamodb():
    assert rules.validate_table_rules({
        "t1": {"minParty": 1, "maxParty": Decimal(4), "online": True},
        "t2": {"minParty": Decimal("2"), "maxParty": 2, "online": False},
    }) == {"t1": {"minParty": 1, "maxParty": 4, "online": True},
           "t2": {"minParty": 2, "maxParty": 2, "online": False}}
    assert rules.validate_table_rules({}) is None
    assert rules.validate_table_rules(None) is None


@pytest.mark.parametrize("value, message", [
    ([], "object keyed by table id"),
    ({"t1": {"minParty": 3, "maxParty": 2, "online": True}}, "must not be larger"),
    ({"t1": {"minParty": 0, "maxParty": 2, "online": True}}, "between 1 and 50"),
    ({"t1": {"minParty": True, "maxParty": 2, "online": True}}, "between 1 and 50"),
    ({"t1": {"minParty": Decimal("1.5"), "maxParty": 2, "online": True}}, "between 1 and 50"),
    ({"t1": {"minParty": 1, "maxParty": 2, "online": "yes"}}, "true or false"),
    ({"t1": {"minParty": 1, "maxParty": 2}}, "need minParty, maxParty and online"),
    ({"t#1": {"minParty": 1, "maxParty": 2, "online": True}}, "table ids"),
])
def test_invalid_table_rules_are_refused(value, message):
    with pytest.raises(ValueError, match=message):
        rules.validate_table_rules(value)


def test_combinations_are_sorted_and_unique():
    assert rules.validate_table_combinations([
        {"tableIds": ["t4", "t3"], "minParty": 5, "maxParty": 8},
        {"tableIds": ["t1", "t2", "t5"], "minParty": 7, "maxParty": 12},
    ]) == [
        {"tableIds": ["t1", "t2", "t5"], "minParty": 7, "maxParty": 12},
        {"tableIds": ["t3", "t4"], "minParty": 5, "maxParty": 8},
    ]


@pytest.mark.parametrize("value, message", [
    ({}, "must be a list"),
    ([{"tableIds": ["t1"], "minParty": 1, "maxParty": 2}], "2 to 6 tables"),
    ([{"tableIds": [f"t{i}" for i in range(7)], "minParty": 1, "maxParty": 2}], "2 to 6 tables"),
    ([{"tableIds": ["t1", "t1"], "minParty": 1, "maxParty": 2}], "more than once"),
    ([{"tableIds": ["t1", "t2"], "minParty": 1, "maxParty": 4},
      {"tableIds": ["t2", "t1"], "minParty": 3, "maxParty": 4}], "same tables more than once"),
    ([{"tableIds": ["t1", "t2"], "minParty": 1}], "need tableIds, minParty and maxParty"),
])
def test_invalid_combinations_are_refused(value, message):
    with pytest.raises(ValueError, match=message):
        rules.validate_table_combinations(value)


@pytest.mark.parametrize("seats, smallest", [(1, 1), (2, 1), (3, 2), (4, 2), (6, 3), (8, 4), (10, 5)])
def test_default_online_range_is_half_the_seats_up_to_all(seats, smallest):
    assert rules.table_rule(None, "t", seats) == {"minParty": smallest, "maxParty": seats, "online": True}


def test_a_rule_never_offers_more_guests_than_seats():
    rule = rules.table_rule({"t": {"minParty": 1, "maxParty": 8, "online": True}}, "t", 4)
    assert rule == {"minParty": 1, "maxParty": 4, "online": True}


def test_online_options_best_fit_first():
    free = {"a": 2, "b": 4, "c": 6, "d": 4}
    combos = [{"tableIds": ["b", "d"], "minParty": 5, "maxParty": 8},
              {"tableIds": ["a", "x"], "minParty": 3, "maxParty": 4}]
    assert rules.online_options(free, 4, None, combos) == [
        {"tableIds": ["b"], "seats": 4}, {"tableIds": ["d"], "seats": 4}, {"tableIds": ["c"], "seats": 6}]
    # A combination whose tables aren't all free isn't offered (x is taken).
    assert rules.online_options(free, 5, None, combos) == [
        {"tableIds": ["c"], "seats": 6}, {"tableIds": ["b", "d"], "seats": 8}]
    # Combination ranges are capped by their seats too.
    assert rules.online_options({"b": 4, "d": 4}, 9, None,
                                [{"tableIds": ["b", "d"], "minParty": 5, "maxParty": 12}]) == []
    # A table switched off online is only bookable through a combination.
    off = {"b": {"minParty": 1, "maxParty": 4, "online": False}}
    assert rules.online_options({"b": 4}, 2, off, []) == []


# --- bot check -------------------------------------------------------------------------------

def _ev(waf=None):
    return {"headers": {} if waf is None else {"X-Booqy-Waf": waf}}


def test_bot_check_passes_a_post_that_came_through_the_waf(monkeypatch):
    monkeypatch.setenv("SITE_WAF_SECRET", "edge-secret")
    monkeypatch.setenv("BOT_CHECK_ENFORCED", "true")
    assert bot_check.passed(_ev("edge-secret")) is True
    bot_check.verify(_ev("edge-secret"), "booking")


def test_bot_check_refuses_a_missing_or_wrong_header_when_enforced(monkeypatch):
    monkeypatch.setenv("SITE_WAF_SECRET", "edge-secret")
    monkeypatch.setenv("BOT_CHECK_ENFORCED", "true")
    for event in (_ev(), _ev(""), _ev("guess"), {"headers": None}, None):
        with pytest.raises(ValueError, match=bot_check.FAILED):
            bot_check.verify(event, "booking")


def test_bot_check_lets_everything_through_until_enforced(monkeypatch, caplog):
    monkeypatch.setenv("SITE_WAF_SECRET", "edge-secret")
    monkeypatch.delenv("BOT_CHECK_ENFORCED", raising=False)
    with caplog.at_level("WARNING", logger="shared.bot_check"):
        bot_check.verify(_ev(), "order")
    assert "not_through_waf" in caplog.text and '"order"' in caplog.text


def test_bot_check_without_a_secret_never_passes_and_is_unavailable_when_enforced(monkeypatch):
    monkeypatch.delenv("SITE_WAF_SECRET", raising=False)
    assert bot_check.passed(_ev("")) is False
    assert bot_check.passed(_ev("anything")) is False
    monkeypatch.setenv("BOT_CHECK_ENFORCED", "true")
    with pytest.raises(bot_check.Unavailable):
        bot_check.verify(_ev("anything"), "booking")


# --- request guard ---------------------------------------------------------------------------

class _BrokenTable:
    def update_item(self, **kwargs):
        raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "UpdateItem")


def test_the_guard_fails_open_when_its_table_is_unavailable(monkeypatch):
    monkeypatch.setenv("REQUEST_GUARD_TABLE_NAME", "guard")
    monkeypatch.setattr(request_guard, "table", lambda name: _BrokenTable())
    request_guard.check([("ip", "203.0.113.5", 1, 600)], datetime(2026, 10, 12, tzinfo=timezone.utc))


def test_the_guard_is_off_without_a_table(monkeypatch):
    monkeypatch.delenv("REQUEST_GUARD_TABLE_NAME", raising=False)
    monkeypatch.setattr(request_guard, "table", lambda name: pytest.fail("used"))
    request_guard.check([("ip", "203.0.113.5", 1, 600)], datetime(2026, 10, 12, tzinfo=timezone.utc))


class _CountingTable:
    """update_item with the guard's condition; ``full`` keys are at their limit."""

    def __init__(self, full=()):
        self.full = set(full)
        self.rows = {}

    def update_item(self, Key, UpdateExpression, ConditionExpression, ExpressionAttributeValues, **kwargs):
        key = Key["PK"]
        if ":minus" in ExpressionAttributeValues:
            if self.rows.get(key, 0) <= 0:
                raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
            self.rows[key] -= 1
            return
        if key.split("#")[0] in self.full:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        self.rows[key] = self.rows.get(key, 0) + 1


NOW = datetime(2026, 10, 12, 12, tzinfo=timezone.utc)
CONTACT = [("phone", "+46701234567", 5, 86400), ("email", "anna@example.se", 5, 86400)]


def test_the_guard_gives_back_what_it_counted(monkeypatch):
    monkeypatch.setenv("REQUEST_GUARD_TABLE_NAME", "guard")
    counters = _CountingTable()
    monkeypatch.setattr(request_guard, "table", lambda name: counters)
    counted = request_guard.check(CONTACT, NOW)
    assert len(counted) == 2 and sorted(counters.rows.values()) == [1, 1]
    request_guard.refund(counted)
    assert sorted(counters.rows.values()) == [0, 0]
    # A counter that has expired (or is at zero) is left alone.
    request_guard.refund(counted)
    assert sorted(counters.rows.values()) == [0, 0]


def test_a_limit_gives_back_the_attempts_counted_before_it(monkeypatch):
    monkeypatch.setenv("REQUEST_GUARD_TABLE_NAME", "guard")
    counters = _CountingTable(full={"email"})
    monkeypatch.setattr(request_guard, "table", lambda name: counters)
    with pytest.raises(request_guard.Limited) as limited:
        request_guard.check(CONTACT, NOW)
    assert limited.value.kind == "email"
    assert 0 < limited.value.retry_after <= 86400
    assert list(counters.rows.values()) == [0]  # the phone's attempt was given back


def test_the_guard_counts_nothing_without_a_table(monkeypatch):
    monkeypatch.delenv("REQUEST_GUARD_TABLE_NAME", raising=False)
    assert request_guard.check(CONTACT, NOW) == []
    request_guard.refund(["phone#x#86400#1"])


# --- booking time rules ------------------------------------------------------------------

ALL_DAYS = list(rules.WEEKDAYS)


def window(name="Lunchbuffé", **extra):
    w = {"id": "lunch", "name": name, "weekdays": ALL_DAYS[:5], "startTime": "11:00",
         "endTime": "14:00", "durationMinutes": 60, "extension": {"allowed": False}, "priority": 0}
    w.update(extra)
    return w


def time_rules(*windows, **extra):
    value = {"defaultMinutes": 90, "extension": {"allowed": True, "maxMinutes": 30},
             "windows": list(windows)}
    value.update(extra)
    return rules.validate_booking_time_rules(value)


MONDAY = date(2026, 10, 19)
SATURDAY = date(2026, 10, 24)


def minute(clock):
    return rules.minute_of_day(clock)


def test_time_rules_are_normalized_with_defaults():
    value = time_rules(window(weekdays=["friday", "monday"], name="  Lunch   buffé "))
    assert value["lastSeatingMinutes"] == 120
    assert value["windows"][0]["weekdays"] == ["monday", "friday"]
    assert value["windows"][0]["name"] == "Lunch buffé"
    assert value["windows"][0]["extension"] == {"allowed": False, "maxMinutes": 0}
    assert rules.validate_booking_time_rules(None) is None


def test_a_window_without_id_gets_one():
    w = window()
    del w["id"]
    assert len(time_rules(w)["windows"][0]["id"]) == 32


@pytest.mark.parametrize("bad, message", [
    ({"defaultMinutes": 100}, "steps of 15"),
    ({"defaultMinutes": 0}, "between 15 and 480"),
    ({"defaultMinutes": 495}, "between 15 and 480"),
    ({"extension": {"allowed": True}}, "maxMinutes"),
    ({"extension": {"allowed": "yes"}}, "allowed"),
    ({"lastSeatingMinutes": 50}, "steps of 15"),
    ({"surprise": 1}, "unsupported"),
    ({"windows": [window(startTime="22:00", endTime="01:00")]}, "cross midnight"),
    ({"windows": [window(startTime="11:10")]}, "steps of 15"),
    ({"windows": [window(weekdays=[])]}, "weekdays"),
    ({"windows": [window(weekdays=["funday"])]}, "weekdays"),
    ({"windows": [window(name=" ")]}, "name"),
    ({"windows": [window(dateFrom="2026-12-01", dateTo="2026-11-01")]}, "dateFrom"),
    ({"windows": [window(dateFrom="2026-02-30")]}, "real calendar date"),
    ({"windows": [window(durationMinutes=45, extension={"allowed": True, "maxMinutes": 20})]},
     "steps of 15"),
    ({"windows": [window(id="a"), window(id="a", name="Brunch", weekdays=["sunday"])]}, "unique"),
    ({"windows": [window(id=f"w{i}", weekdays=["sunday"], startTime=f"{i:02d}:00",
                         endTime=f"{i:02d}:30") for i in range(21)]}, "more than 20"),
])
def test_invalid_time_rules_are_refused(bad, message):
    value = {"defaultMinutes": 90, "extension": {"allowed": True, "maxMinutes": 30}, **bad}
    with pytest.raises(ValueError, match=message):
        rules.validate_booking_time_rules(value)


def test_overlapping_windows_with_the_same_priority_are_refused():
    with pytest.raises(ValueError, match="same priority"):
        time_rules(window(), window(id="b", name="Brunch", startTime="13:00", endTime="15:00"))


def test_overlaps_that_resolve_are_accepted():
    time_rules(window(), window(id="b", name="Brunch", startTime="13:00", endTime="15:00", priority=1))
    # dated beats recurring, so the same priority is fine
    time_rules(window(), window(id="b", name="Jul", dateFrom="2026-12-01", dateTo="2026-12-23"))
    # touching windows don't overlap; different weekdays or dates neither
    time_rules(window(), window(id="b", name="Middag", startTime="14:00", endTime="17:00"))
    time_rules(window(), window(id="b", name="Helg", weekdays=["saturday"]))
    time_rules(window(id="a", dateTo="2026-11-30"), window(id="b", name="Jul", dateFrom="2026-12-01"))


def test_resolution_uses_the_local_start_with_inclusive_start_and_exclusive_end():
    value = time_rules(window())
    buffet = {"windowId": "lunch", "name": "Lunchbuffé", "durationMinutes": 60,
              "extensionAllowed": False, "maxExtensionMinutes": 0}
    default = {"durationMinutes": 90, "extensionAllowed": True, "maxExtensionMinutes": 30}
    assert rules.resolve_booking_rule(value, 120, MONDAY, minute("10:45")) == default
    assert rules.resolve_booking_rule(value, 120, MONDAY, minute("11:00")) == buffet
    assert rules.resolve_booking_rule(value, 120, MONDAY, minute("13:45")) == buffet
    assert rules.resolve_booking_rule(value, 120, MONDAY, minute("14:00")) == default
    assert rules.resolve_booking_rule(value, 120, SATURDAY, minute("12:00")) == default


def test_dated_window_beats_recurring_then_priority_decides():
    value = time_rules(
        window(),
        window(id="vip", name="Kvällsmeny", priority=5, durationMinutes=120),
        window(id="jul", name="Julbord", dateFrom="2026-10-19", dateTo="2026-10-19",
               durationMinutes=150, extension={"allowed": True, "maxMinutes": 60}),
    )
    assert rules.resolve_booking_rule(value, 120, MONDAY, minute("12:00"))["name"] == "Julbord"
    assert rules.resolve_booking_rule(value, 120, date(2026, 10, 20), minute("12:00"))["name"] == "Kvällsmeny"


def test_date_range_bounds_are_inclusive():
    value = time_rules(window(dateFrom="2026-10-19", dateTo="2026-10-20"))
    assert rules.resolve_booking_rule(value, 120, date(2026, 10, 20), minute("12:00"))["durationMinutes"] == 60
    assert rules.resolve_booking_rule(value, 120, date(2026, 10, 21), minute("12:00"))["durationMinutes"] == 90


def test_without_rules_the_old_duration_applies_and_nothing_extends():
    assert rules.resolve_booking_rule(None, 120, MONDAY, 600) == {
        "durationMinutes": 120, "extensionAllowed": False, "maxExtensionMinutes": 0}
    assert rules.last_seating_minutes(None) == 120
    assert rules.max_duration_minutes(None, 120) == rules.shortest_duration_minutes(None, 120) == 120


def test_longest_and_shortest_durations():
    value = time_rules(window(), window(id="b", name="Middag", startTime="17:00", endTime="22:00",
                                        durationMinutes=150))
    assert rules.max_duration_minutes(value, 120) == 150
    assert rules.shortest_duration_minutes(value, 120) == 60


def test_an_extension_may_not_run_into_a_window_without_extension():
    value = time_rules(window())
    # 09:30 + 90 min ends 11:00: extending to 11:15 runs into the buffet.
    assert rules.blocking_window(value, MONDAY, minute("11:00"), minute("11:15"))["name"] == "Lunchbuffé"
    assert rules.blocking_window(value, MONDAY, minute("10:30"), minute("11:00")) is None
    assert rules.blocking_window(value, SATURDAY, minute("11:00"), minute("11:30")) is None
    open_window = time_rules(window(extension={"allowed": True, "maxMinutes": 15}))
    assert rules.blocking_window(open_window, MONDAY, minute("11:00"), minute("11:15")) is None


# --- opening hours past midnight -----------------------------------------------------

def _week(**days):
    return {d: days.get(d, []) for d in rules.WEEKDAYS}


def test_week_problem_accepts_same_day_and_past_midnight_hours():
    assert rules.week_problem(_week(monday=[{"opensAt": "11:00", "closesAt": "22:00"}])) is None
    assert rules.week_problem(_week(
        saturday=[{"opensAt": "11:00", "closesAt": "14:00"}, {"opensAt": "18:00", "closesAt": "02:00"}],
        sunday=[{"opensAt": "02:00", "closesAt": "04:00"}],
        friday=[{"opensAt": "18:00", "closesAt": "00:00"}],
    )) is None


@pytest.mark.parametrize("hours, problem", [
    (_week(monday=[{"opensAt": "10:00", "closesAt": "10:00"}]), ("monday", "same")),
    (_week(monday=[{"opensAt": "18:00", "closesAt": "02:00"}, {"opensAt": "22:00", "closesAt": "23:00"}]),
     ("monday", "overlap")),
    (_week(friday=[{"opensAt": "18:00", "closesAt": "00:00"}, {"opensAt": "23:00", "closesAt": "23:30"}]),
     ("friday", "overlap")),
    (_week(saturday=[{"opensAt": "18:00", "closesAt": "02:00"}], sunday=[{"opensAt": "01:30", "closesAt": "05:00"}]),
     ("saturday", "next_day")),
    (_week(sunday=[{"opensAt": "18:00", "closesAt": "02:00"}], monday=[{"opensAt": "01:00", "closesAt": "05:00"}]),
     ("sunday", "next_day")),
])
def test_week_problem_names_the_day(hours, problem):
    assert rules.week_problem(hours) == problem


SAT, SUN, MON = date(2026, 11, 21), date(2026, 11, 22), date(2026, 11, 23)
LATE = _week(saturday=[{"opensAt": "18:00", "closesAt": "02:00"}],
             sunday=[{"opensAt": "12:00", "closesAt": "20:00"}])


def test_date_spans_carry_the_hours_after_midnight_into_the_next_date():
    assert rules.date_spans(LATE, {}, SAT) == [(18 * 60, 26 * 60)]
    assert rules.date_spans(LATE, {}, SUN) == [(-6 * 60, 2 * 60), (12 * 60, 20 * 60)]
    assert rules.date_spans(LATE, {}, MON) == []


def test_date_intervals_cut_at_midnight_for_bookings():
    assert rules.date_intervals(LATE, {}, SAT) == [{"opensAt": "18:00", "closesAt": "23:59"}]
    assert rules.date_intervals(LATE, {}, SUN) == [
        {"opensAt": "00:00", "closesAt": "02:00"}, {"opensAt": "12:00", "closesAt": "20:00"}]
    # closing at midnight adds nothing to the next date
    midnight = _week(friday=[{"opensAt": "17:00", "closesAt": "00:00"}])
    assert rules.date_intervals(midnight, {}, date(2026, 11, 20)) == [{"opensAt": "17:00", "closesAt": "23:59"}]
    assert rules.date_intervals(midnight, {}, SAT) == []


def test_special_days_decide_whose_evening_runs_past_midnight():
    closed_saturday = {SAT.isoformat(): {"date": SAT.isoformat(), "kind": "closed"}}
    assert rules.date_intervals(LATE, closed_saturday, SUN) == [{"opensAt": "12:00", "closesAt": "20:00"}]
    closed_sunday = {SUN.isoformat(): {"date": SUN.isoformat(), "kind": "closed"}}
    assert rules.date_intervals(LATE, closed_sunday, SUN) == [{"opensAt": "00:00", "closesAt": "02:00"}]


def test_a_special_day_cuts_the_previous_evening_at_its_first_opening():
    early_sunday = {SUN.isoformat(): {"date": SUN.isoformat(), "kind": "hours",
                                      "intervals": [{"opensAt": "00:30", "closesAt": "03:00"}]}}
    # open straight through: one span, no start time twice
    assert rules.date_spans(LATE, early_sunday, SUN) == [(-6 * 60, 3 * 60)]
    assert rules.date_intervals(LATE, early_sunday, SUN) == [{"opensAt": "00:00", "closesAt": "03:00"}]
    later_sunday = {SUN.isoformat(): {"date": SUN.isoformat(), "kind": "hours",
                                      "intervals": [{"opensAt": "01:00", "closesAt": "01:30"},
                                                    {"opensAt": "12:00", "closesAt": "14:00"}]}}
    assert rules.date_intervals(LATE, later_sunday, SUN) == [
        {"opensAt": "00:00", "closesAt": "01:30"}, {"opensAt": "12:00", "closesAt": "14:00"}]
    midnight_sunday = {SUN.isoformat(): {"date": SUN.isoformat(), "kind": "hours",
                                         "intervals": [{"opensAt": "00:00", "closesAt": "04:00"}]}}
    assert rules.date_intervals(LATE, midnight_sunday, SUN) == [{"opensAt": "00:00", "closesAt": "04:00"}]
