"""shared/menu.py: scheduled dish visibility (issue 1)."""

from datetime import datetime, timedelta, timezone

import pytest

from shared import menu

START = "2026-11-01T10:00:00Z"
END = "2026-11-01T13:00:00Z"
T_START = datetime(2026, 11, 1, 10, tzinfo=timezone.utc)
T_END = datetime(2026, 11, 1, 13, tzinfo=timezone.utc)
SECOND = timedelta(seconds=1)


def dish(**extra):
    return {"active": True, **extra}


@pytest.mark.parametrize("now, visible", [
    (T_START - SECOND, False),
    (T_START, True),          # start inclusive
    (T_END - SECOND, True),
    (T_END, False),           # end exclusive (D1)
])
def test_window_boundaries(now, visible):
    assert menu.is_available(dish(availableFrom=START, availableUntil=END), now) is visible


def test_toggle_off_wins_inside_the_window():
    assert menu.is_available(dish(active=False, availableFrom=START, availableUntil=END), T_START) is False
    assert menu.is_available({}, T_START) is False


def test_open_ended_bounds():
    assert menu.is_available(dish(), T_START) is True
    assert menu.is_available(dish(availableFrom=START), T_START - SECOND) is False
    assert menu.is_available(dish(availableFrom=START), T_START + timedelta(days=999)) is True
    assert menu.is_available(dish(availableUntil=END), datetime(2000, 1, 1, tzinfo=timezone.utc)) is True
    assert menu.is_available(dish(availableUntil=END), T_END) is False


@pytest.mark.parametrize("start, end, hours", [
    # Stockholm 2026-03-29 01:00 CET .. 04:00 CEST: 02:00-03:00 does not exist, so 2 h.
    ("2026-03-29T00:00:00Z", "2026-03-29T02:00:00Z", 2),
    # Stockholm 2026-10-25 01:00 CEST .. 04:00 CET: 02:00-03:00 happens twice, so 4 h.
    ("2026-10-24T23:00:00Z", "2026-10-25T03:00:00Z", 4),
])
def test_window_across_dst_counts_real_hours(start, end, hours):
    item = dish(availableFrom=start, availableUntil=end)
    begin = menu.parse_utc(start)
    assert menu.is_available(item, begin + timedelta(hours=hours) - SECOND) is True
    assert menu.is_available(item, begin + timedelta(hours=hours)) is False


def test_validate_normalizes_and_clears():
    assert menu.validate_schedule({"availableFrom": "2026-11-01T10:00:00.900Z", "availableUntil": None}) == {
        "availableFrom": "2026-11-01T10:00:00Z", "availableUntil": None}
    assert menu.validate_schedule({"name": "x"}) == {}


@pytest.mark.parametrize("value", [
    "2026-11-01T10:00:00", "2026-11-01T11:00:00+01:00", "2026-11-01", "2026-11-01Z", "tomorrow", 5, True,
    "2026-02-30T10:00:00Z",
])
def test_validate_rejects_non_utc_values(value):
    with pytest.raises(ValueError, match="availableFrom must be a UTC date-time"):
        menu.validate_schedule({"availableFrom": value})


def test_end_must_be_after_start_also_against_stored_bounds():
    with pytest.raises(ValueError, match="availableUntil must be after availableFrom"):
        menu.validate_schedule({"availableFrom": END, "availableUntil": START})
    with pytest.raises(ValueError, match="availableUntil must be after availableFrom"):
        menu.validate_schedule({"availableFrom": START, "availableUntil": START})
    with pytest.raises(ValueError, match="availableUntil must be after availableFrom"):
        menu.validate_schedule({"availableUntil": START}, {"availableFrom": END})
    # Clearing the stored start makes any end valid.
    assert menu.validate_schedule({"availableFrom": None, "availableUntil": START}, {"availableFrom": END}) == {
        "availableFrom": None, "availableUntil": START}


def test_malformed_stored_bound_raises():
    with pytest.raises(ValueError):
        menu.is_available(dish(availableFrom="bad"), T_START)


# --- inactiveUntil: a pause that ends by itself ------------------------------------------

PAUSE_END = "2026-11-02T05:00:00Z"
T_PAUSE_END = datetime(2026, 11, 2, 5, tzinfo=timezone.utc)
PAUSE_ERR = "inactiveUntil must be a future UTC date-time within 366 days, or null"


def off(**extra):
    return {"active": False, **extra}


@pytest.mark.parametrize("now, available", [
    (T_PAUSE_END - SECOND, False),     # still paused
    (T_PAUSE_END, True),               # lapsed at the boundary
    (T_PAUSE_END + timedelta(days=30), True),
])
def test_timed_pause_returns_the_dish_by_itself(now, available):
    assert menu.is_available(off(inactiveUntil=PAUSE_END), now) is available
    assert menu.effective_active(off(inactiveUntil=PAUSE_END), now) is available
    assert menu.is_paused(off(inactiveUntil=PAUSE_END), now) is (not available)


def test_pause_without_a_time_is_indefinite():
    far = T_PAUSE_END + timedelta(days=5000)
    assert menu.is_available(off(), far) is False
    assert menu.is_available(off(inactiveUntil=None), far) is False
    assert menu.is_paused({}, far) is True


def test_active_dish_ignores_a_stale_pause_value():
    assert menu.is_available(dish(inactiveUntil="2099-01-01T00:00:00Z"), T_START) is True
    assert menu.is_paused(dish(inactiveUntil="2099-01-01T00:00:00Z"), T_START) is False


def test_lapsed_pause_still_obeys_the_window():
    item = off(inactiveUntil=PAUSE_END, availableFrom="2026-11-03T10:00:00Z", availableUntil="2026-11-03T13:00:00Z")
    after_pause = T_PAUSE_END + timedelta(hours=1)
    assert menu.effective_active(item, after_pause) is True
    assert menu.is_available(item, after_pause) is False           # before the window opens
    assert menu.is_available(item, datetime(2026, 11, 3, 10, tzinfo=timezone.utc)) is True
    assert menu.is_available(item, datetime(2026, 11, 3, 13, tzinfo=timezone.utc)) is False


def test_a_pause_beats_the_window_while_it_lasts():
    item = off(inactiveUntil=PAUSE_END, availableFrom=START, availableUntil="2026-11-09T00:00:00Z")
    assert menu.is_available(item, T_PAUSE_END - SECOND) is False


@pytest.mark.parametrize("bad", ["2026-11-02 05:00", "2026-11-02T05:00:00+01:00", "soon", 5, ""])
def test_malformed_stored_pause_raises(bad):
    with pytest.raises(ValueError):
        menu.is_available(off(inactiveUntil=bad), T_START)


def test_pause_end_is_compared_in_utc_not_local_time():
    # 05:00 Stockholm (CET, UTC+1) on 2026-11-02 is 04:00Z.
    item = off(inactiveUntil="2026-11-02T04:00:00Z")
    assert menu.is_available(item, datetime(2026, 11, 2, 3, 59, 59, tzinfo=timezone.utc)) is False
    assert menu.is_available(item, datetime(2026, 11, 2, 4, 0, tzinfo=timezone.utc)) is True
    # An aware non-UTC "now" compares correctly too.
    cet = timezone(timedelta(hours=1))
    assert menu.is_available(item, datetime(2026, 11, 2, 5, 0, tzinfo=cet)) is True
    assert menu.is_available(item, datetime(2026, 11, 2, 4, 59, tzinfo=cet)) is False


NOW = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)


def test_validate_pause_accepts_a_future_time_and_normalises_it():
    assert menu.validate_pause({"active": False, "inactiveUntil": "2026-11-02T05:00:00.000Z"}, None, NOW) == {
        "inactiveUntil": PAUSE_END}


def test_validate_pause_upper_bound_is_366_days():
    limit = NOW + timedelta(days=366)
    ok = limit.isoformat(timespec="seconds").replace("+00:00", "Z")
    assert menu.validate_pause({"active": False, "inactiveUntil": ok}, None, NOW) == {"inactiveUntil": ok}
    over = (limit + SECOND).isoformat(timespec="seconds").replace("+00:00", "Z")
    with pytest.raises(ValueError, match="366 days"):
        menu.validate_pause({"active": False, "inactiveUntil": over}, None, NOW)


@pytest.mark.parametrize("bad", [
    "2026-11-01T11:59:59Z",          # past
    "2026-11-01T12:00:00Z",          # exactly now is not the future
    "2026-11-05T12:00:00",           # naive
    "2026-11-05T12:00:00+01:00",     # offset
    "2026-11-05",                    # date only
    12345, True, ["2026-11-05T12:00:00Z"], {},
])
def test_validate_pause_refuses_bad_values(bad):
    with pytest.raises(ValueError, match="inactiveUntil must be a future UTC date-time"):
        menu.validate_pause({"active": False, "inactiveUntil": bad}, None, NOW)


def test_validate_pause_clears_when_the_result_is_active():
    stored = off(inactiveUntil=PAUSE_END)
    assert menu.validate_pause({"active": True}, stored, NOW) == {"inactiveUntil": None}
    assert menu.validate_pause({"active": True, "inactiveUntil": None}, stored, NOW) == {"inactiveUntil": None}
    assert menu.validate_pause({"active": True}, dish(), NOW) == {}
    with pytest.raises(ValueError, match="needs active to be false"):
        menu.validate_pause({"active": True, "inactiveUntil": PAUSE_END}, stored, NOW)
    # active comes from the stored dish when the body leaves it out
    with pytest.raises(ValueError, match="needs active to be false"):
        menu.validate_pause({"inactiveUntil": PAUSE_END}, dish(), NOW)


def test_validate_pause_switching_off_without_a_time_means_indefinitely():
    assert menu.validate_pause({"active": False}, off(inactiveUntil=PAUSE_END), NOW) == {"inactiveUntil": None}
    assert menu.validate_pause({"active": False}, dish(), NOW) == {}
    assert menu.validate_pause({"active": False, "inactiveUntil": None}, dish(), NOW) == {"inactiveUntil": None}


def test_validate_pause_unrelated_put_keeps_the_stored_value():
    stored = off(inactiveUntil=PAUSE_END)
    assert menu.validate_pause({}, stored, NOW) == {}
    assert menu.validate_pause({"inactiveUntil": "2026-11-03T05:00:00Z"}, stored, NOW) == {
        "inactiveUntil": "2026-11-03T05:00:00Z"}
