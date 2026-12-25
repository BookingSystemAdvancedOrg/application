"""Bokningar changes a seated party's tables where tables take orders: the
open orders go along (table-order guests/{reservationId}/move)."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from shared import table_orders as t
from shared import tenant as shared_tenant
from tenant_support import LOC_A, TENANT_A, TENANT_TABLE
from test_table_order_api import (AFTER_MIDNIGHT, BOOKED, NEXT_DAY, RESERVATION, SLOTS, TODAY,  # noqa: F401
                                  booking, call, env, hold, holds, open_tab, put_booking, two_tables, unseat)

FREE = "2" * 32  # the fixture's nameless drop-in at t2


def change(env, *tables, reservation_id=BOOKED, **who):
    return call(env, "POST", f"guests/{reservation_id}/move", {"tableIds": list(tables)}, **who)


def tab_of(env, tab):
    return call(env, "GET", tab["tabId"])[1]["tab"]


def seated(env):
    unseat(env, FREE)
    hold(env, "t3")
    return open_tab(env, "t3", reservationId=BOOKED)[1]["tab"]


def test_the_open_order_follows_and_the_kitchen_is_told(env):
    tab = seated(env)
    status, body = change(env, "t2")
    assert status == 200, body
    assert body["reservation"]["tableIds"] == ["t2"] and body["reservation"]["status"] == "arrived"
    assert body["warnings"] == [] and "tab" not in body
    after = tab_of(env, tab)
    assert after["tableId"] == "t2" and after["rounds"][-1]["kind"] == "move" and after["rounds"][-1]["dispatched"]
    assert holds(env) == [("t2", BOOKED)] and booking(env)["tableLabels"] == ["2"]
    assert set(t.open_locks(LOC_A, t.now_utc())) == {"t2"}


def test_the_same_request_again_changes_nothing(env):
    tab = seated(env)
    change(env, "t2")
    version, calls = tab_of(env, tab)["version"], len(env.fake.calls)
    assert change(env, "t2")[0] == 200
    assert tab_of(env, tab)["version"] == version and len(env.fake.calls) == calls


def test_a_party_without_an_order_changes_table(env):
    unseat(env, FREE)
    hold(env, "t3")
    assert change(env, "t2")[0] == 200
    assert booking(env)["tableIds"] == ["t2"] and holds(env) == [("t2", BOOKED)]


def test_an_order_on_a_kept_table_stays(env):
    tab = seated(env)
    assert change(env, "t2", "t3")[0] == 200
    assert tab_of(env, tab)["tableId"] == "t3" and booking(env)["tableIds"] == ["t2", "t3"]


def test_two_orders_do_not_fit_one_table(env):
    unseat(env, FREE)
    two_tables(env)
    first = open_tab(env, "t3", reservationId=BOOKED)[1]["tab"]
    open_tab(env, "t4", reservationId=BOOKED)
    status, body = change(env, "t2")
    assert status == 409 and body["error"] == "guest_has_orders"
    assert booking(env)["tableIds"] == ["t3", "t4"] and tab_of(env, first)["tableId"] == "t3"


def test_two_orders_take_two_new_tables(env):
    unseat(env, FREE)
    unseat(env, "1" * 32)
    two_tables(env)
    tabs = [open_tab(env, x, reservationId=BOOKED)[1]["tab"] for x in ("t3", "t4")]
    assert change(env, "t1", "t2")[0] == 200
    assert {tab_of(env, x)["tableId"] for x in tabs} == {"t1", "t2"}


@pytest.mark.parametrize("table, setup, message", [
    ("t1", lambda env: None, "Det sitter gäster vid bord 1. Välj ett annat bord."),
    ("t2", lambda env: hold(env, "t2", "e" * 32, start="19:00", end="21:00"),
     "Bord 2 är upptaget från 19:00. Välj ett annat bord."),
])
def test_a_taken_table_moves_nothing(env, table, setup, message):
    tab = seated(env)
    setup(env)
    status, body = change(env, table)
    assert status == 409 and (body["error"], body["message"]) == ("table_taken", message)
    assert booking(env)["tableIds"] == ["t3"] and tab_of(env, tab)["tableId"] == "t3"


def test_another_order_on_the_table_is_not_shown(env):
    seated(env)
    put_booking(env.res, FREE, "t2")
    open_tab(env, "t2", reservationId=FREE)
    unseat(env, FREE)
    status, body = change(env, "t2")
    assert status == 409 and body["error"] == "table_has_open_order" and "tab" not in body


def test_only_a_seated_party_is_moved(env):
    put_booking(env.res, "d" * 32, "t2", status="reserved")
    assert change(env, "t3", reservation_id="d" * 32)[1]["error"] == "table_not_seated"
    assert change(env, "t3", reservation_id="0" * 32)[1]["error"] == "booking_not_found"
    assert change(env)[0] == 400


def test_a_write_in_between_is_read_again(env, monkeypatch):
    tab = seated(env)
    real, raced = t.transact, []

    def lose_once(ops):
        if not raced:
            raced.append(1)
            raise t.TransactionFailed(["TransactionConflict"])
        return real(ops)

    monkeypatch.setattr(t, "transact", lose_once)
    assert change(env, "t2")[0] == 200 and tab_of(env, tab)["tableId"] == "t2"


def past_midnight(env):
    """Åsa at t3 from 22:30 to 01:30, now 00:30, with an order."""
    unseat(env, FREE)
    start = datetime(2026, 11, 19, 21, 30, tzinfo=timezone.utc)
    env.res.Table(RESERVATION).put_item(Item={
        **booking(env), "startTime": "22:30", "endTime": "01:30", "bookedFor": t.iso(start),
        "endsAt": t.iso(start + timedelta(hours=3))})
    for day, span in ((TODAY, "22:30-23:59"), (NEXT_DAY, "00:00-01:30")):
        row(env, "t3", day, span)
    env.clock["now"] = AFTER_MIDNIGHT
    return open_tab(env, "t3", reservationId=BOOKED)[1]["tab"]


def row(env, table, day, span, reservation_id=BOOKED):
    env.res.Table(SLOTS).put_item(Item={
        "PK": f"LOCATION#{LOC_A}", "SK": f"SLOT#{day}#{span}#{table}", "reservationId": reservation_id,
        "ttl": Decimal(int((AFTER_MIDNIGHT + timedelta(hours=3)).timestamp()))})


def test_a_party_past_midnight_moves_on_both_dates_with_its_order(env):
    tab = past_midnight(env)
    status, body = change(env, "t2")
    assert status == 200, body
    assert (body["reservation"]["date"], body["reservation"]["endTime"]) == (TODAY, "01:30")
    assert sorted(x["SK"] for x in env.res.Table(SLOTS).scan()["Items"] if x["SK"].startswith("SLOT#")) == [
        f"SLOT#{TODAY}#22:30-23:59#t2", f"SLOT#{NEXT_DAY}#00:00-01:30#t2"]
    assert tab_of(env, tab)["tableId"] == "t2"
    # The order's own Flytta takes the same way back.
    env.clock["now"] += timedelta(minutes=1)
    tab = tab_of(env, tab)
    status, body = call(env, "POST", f"{tab['tabId']}/move", {
        "requestId": "f" * 32, "expectedVersion": tab["version"], "tableId": "t3"})
    assert status == 200, body
    assert holds(env) == [("t3", BOOKED), ("t3", BOOKED)]


def test_a_table_booked_later_the_same_night_is_refused(env):
    tab = past_midnight(env)
    row(env, "t2", NEXT_DAY, "01:00-03:00", "e" * 32)
    status, body = change(env, "t2")
    assert status == 409 and body["message"] == "Bord 2 är upptaget från 01:00. Välj ett annat bord."
    assert booking(env)["tableIds"] == ["t3"] and tab_of(env, tab)["tableId"] == "t3"


def test_staff_with_only_bokningar_may_do_it_but_not_open_orders(env):
    seated(env)
    env.res.Table(TENANT_TABLE).update_item(
        Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"}, UpdateExpression="SET staffAccess = :a",
        ExpressionAttributeValues={":a": {"defaults": ["bokningar"], "users": {}}})
    shared_tenant.reset_caches()
    assert call(env, "GET", role="staff_user")[0] == 403
    assert change(env, "t2", role="staff_user")[0] == 200
