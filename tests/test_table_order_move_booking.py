"""Flytta takes the seated party's booking along: the table they left can be
booked again, the one they moved to cannot (shared/departure.py move_table)."""

from datetime import timedelta

import pytest

from shared import table_orders as t
from test_table_order_api import (BOOKED, NOW, RESERVATION, booking, call, close_tab, env, guest_at, hold,  # noqa: F401
                                  holds, open_tab, put_booking, rid, two_tables, unseat)

FREE = "2" * 32  # the fixture's nameless drop-in at t2


def move(env, tab, table):
    return call(env, "POST", f"{tab['tabId']}/move",
                {"requestId": rid(), "expectedVersion": tab["version"], "tableId": table})


def seated(env, *others):
    """Åsa (17:30-19:30) at t3 with an open order; t2 is empty."""
    unseat(env, FREE)
    hold(env, "t3")
    return open_tab(env, "t3")[1]["tab"]


def test_the_booking_and_its_hold_follow_the_order(env):
    tab = seated(env)
    before = booking(env)
    status, body = move(env, tab, "t2")
    assert status == 200, body
    item = booking(env)
    assert item["tableIds"] == ["t2"] and item["tableLabels"] == ["2"] and item["seats"] == 4
    assert (item["startTime"], item["endTime"], item["endsAt"]) == (
        before["startTime"], before["endTime"], before["endsAt"])
    assert item["history"][-1]["action"] == "edited" and item["history"][-1]["fields"] == ["tableIds"]
    assert holds(env) == [("t2", BOOKED)]
    assert guest_at(env, "t2")["reservationId"] == BOOKED and guest_at(env, "t3") is None


def test_both_tables_locks_are_bumped(env):
    tab = seated(env)
    move(env, tab, "t2")
    locks = {x["SK"].rsplit("#", 1)[1] for x in env.res.Table("test-slots").scan()["Items"]
             if x["SK"].startswith("LOCK#")}
    assert locks == {"t2", "t3"}


def test_a_booking_on_the_target_before_the_party_ends_stops_the_move(env):
    tab = seated(env)
    hold(env, "t2", "e" * 32, start="19:00", end="21:00")
    status, body = move(env, tab, "t2")
    assert status == 409 and body["error"] == "table_taken"
    assert body["message"] == "Bord 2 är upptaget från 19:00. Välj ett annat bord."
    assert booking(env)["tableIds"] == ["t3"] and ("t3", BOOKED) in holds(env)
    assert next(x for x in call(env, "GET")[1]["tables"] if x["tableId"] == "t3")["tabId"] == tab["tabId"]


@pytest.mark.parametrize("start, end", [("16:00", "17:45"), ("19:30", "21:30")])
def test_a_booking_that_ended_or_starts_at_the_partys_end_does_not_block(env, start, end):
    tab = seated(env)
    hold(env, "t2", "e" * 32, start=start, end=end)
    assert move(env, tab, "t2")[0] == 200
    assert booking(env)["tableIds"] == ["t2"]


def test_a_party_past_its_end_can_still_move(env):
    tab = seated(env)
    env.clock["now"] = NOW + timedelta(hours=2)
    hold(env, "t2", "e" * 32, start="20:00", end="22:00")
    assert move(env, tab, "t2")[0] == 200
    assert booking(env)["tableIds"] == ["t2"]


def test_one_of_two_tables_moves_and_the_other_stays(env):
    unseat(env, FREE)
    two_tables(env)
    first = open_tab(env, "t3", reservationId=BOOKED)[1]["tab"]
    assert open_tab(env, "t4", reservationId=BOOKED)[0] == 201
    assert move(env, first, "t2")[0] == 200
    item = booking(env)
    assert item["tableIds"] == ["t2", "t4"] and item["seats"] == 8
    assert holds(env) == [("t2", BOOKED), ("t4", BOOKED)]


def test_the_table_another_order_of_the_party_stands_on_is_kept(env):
    """An order moved before bookings followed along stands on a table the
    booking never had; the rest of the party still orders at the booked one."""
    tab = seated(env)
    env.res.Table(RESERVATION).put_item(Item={**booking(env), "tableIds": ["t1"]})  # as if booked at t1
    unseat(env, "1" * 32)
    assert open_tab(env, "t1", reservationId=BOOKED)[0] == 201
    assert move(env, tab, "t2")[0] == 200
    assert booking(env)["tableIds"] == ["t1", "t2"]


def test_a_move_to_the_partys_own_other_table_leaves_the_booking_alone(env):
    unseat(env, FREE)
    two_tables(env)
    tab = open_tab(env, "t3", reservationId=BOOKED)[1]["tab"]
    before = booking(env)
    assert move(env, tab, "t4")[0] == 200
    assert booking(env) == before and holds(env) == [("t3", BOOKED), ("t4", BOOKED)]


def test_leaving_and_reopening_after_a_move_uses_the_new_table(env):
    tab = seated(env)
    moved = move(env, tab, "t2")[1]["tab"]
    status, closed = close_tab(env, moved)
    assert status == 200 and holds(env) == [] and booking(env)["leftAt"] == t.iso(NOW)
    status, _ = call(env, "POST", f"{tab['tabId']}/reopen", {"requestId": rid()})
    assert status == 200
    assert holds(env) == [("t2", BOOKED)] and "leftAt" not in booking(env)


def test_an_order_without_a_seated_booking_moves_alone(env):
    tab = seated(env)
    put_booking(env.res, BOOKED, "t3", status="reserved")
    assert move(env, tab, "t2")[0] == 200
    assert booking(env)["tableIds"] == ["t3"] and holds(env) == [("t3", BOOKED)]


def test_the_booking_changed_meanwhile_is_not_overwritten(env, monkeypatch):
    tab = seated(env)
    real = env.app.departure.move_table

    def edited_first(item, *args, **kwargs):
        ops = real(item, *args, **kwargs)
        env.res.Table(RESERVATION).put_item(Item={**booking(env), "version": 9})
        return ops

    monkeypatch.setattr(env.app.departure, "move_table", edited_first)
    status, body = move(env, tab, "t2")
    assert status == 409 and body["error"] == "changed_retry"
    assert booking(env)["tableIds"] == ["t3"]


def test_a_party_that_sat_down_early_does_not_take_a_table_booked_before_its_start(env):
    """In at 18:00 for 19:00: the target must be free from now, not from 19:00."""
    tab = seated(env)
    start = NOW + timedelta(hours=1)
    env.res.Table(RESERVATION).put_item(Item={
        **booking(env), "startTime": "19:00", "endTime": "21:00", "bookedFor": t.iso(start),
        "endsAt": t.iso(start + timedelta(hours=2))})
    hold(env, "t2", "e" * 32, start="18:30", end="19:00")
    status, body = move(env, tab, "t2")
    assert status == 409 and body["message"] == "Bord 2 är upptaget från 18:30. Välj ett annat bord."


def test_a_party_in_before_midnight_for_a_start_after_it(env):
    env.clock["now"] = NOW - timedelta(days=1) + timedelta(hours=5)  # 23:00 the evening before
    item = booking(env)
    ops = env.app.departure.move_table  # the date in the booking is tomorrow's
    hold(env, "t2", "e" * 32, start="17:00", end="18:00")
    with pytest.raises(env.app.departure.TableBooked) as taken:
        ops(item, "t3", [{"tableId": "t2", "label": "2", "seats": 4}], "sub", env.clock["now"],
            {"timezone": "Europe/Stockholm"})
    assert taken.value.clock == "17:00"


def test_after_the_partys_end_a_row_with_the_same_times_says_so(env):
    """The same start and end is the same row key: say why, never an endless changed_retry."""
    tab = seated(env)
    env.clock["now"] = NOW + timedelta(hours=2)
    hold(env, "t2", "e" * 32)
    status, body = move(env, tab, "t2")
    assert status == 409 and body["error"] == "table_taken"


def test_leaving_and_reopening_past_a_booking_that_had_ended_when_they_moved(env):
    tab = seated(env)
    hold(env, "t2", "e" * 32, start="16:00", end="17:45")
    moved = move(env, tab, "t2")[1]["tab"]
    assert close_tab(env, moved)[0] == 200
    assert call(env, "POST", f"{tab['tabId']}/reopen", {"requestId": rid()})[0] == 200
    assert ("t2", BOOKED) in holds(env) and "leftAt" not in booking(env)
