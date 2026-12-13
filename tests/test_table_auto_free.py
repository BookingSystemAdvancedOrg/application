"""Tables free themselves when the stay is over (shared/table_auto_free.py),
on moto with the table-order fixtures: an empty order is closed as Stäng does,
an unpaid one is parked and stays listed, a seated booking without an order
is marked as left, and a second run changes nothing."""

from datetime import timedelta

from shared import table_auto_free as auto
from shared import table_orders as t
from tenant_support import LOC_A
from test_table_order_api import (BOOKED, NOW, RESERVATION, TODAY, booking, call, close_tab, env, guest_at,  # noqa: F401
                                  hold, holds, open_tab, put_booking, rid)

LOCATION = {"locationId": LOC_A, "timezone": "Europe/Stockholm"}
AFTER = NOW + timedelta(hours=2)  # every seated booking (17:30-19:30 local) ended half an hour ago


def listed(env):
    return call(env, "GET")[1]


def test_an_unpaid_order_is_parked_and_the_table_freed(env):
    hold(env, "t3")
    tab = open_tab(env, "t3")[1]["tab"]
    env.clock["now"] = AFTER
    assert auto.sweep(LOCATION, AFTER) == {"closed": 0, "parked": 1, "left": 4}
    item = booking(env)
    assert item["leftAt"] == t.iso(AFTER) and "leftByTab" not in item and holds(env) == []
    body = listed(env)
    table = next(x for x in body["tables"] if x["tableId"] == "t3")
    assert table["tabId"] is None and table["guest"] is None
    parked = next(x for x in body["tabs"] if x["tabId"] == tab["tabId"])
    assert parked["status"] == "open" and parked["parkedAt"] == t.iso(AFTER) and parked["referenceTotal"] > 0
    # Nothing twice.
    assert auto.sweep(LOCATION, AFTER + timedelta(minutes=15)) == {"closed": 0, "parked": 0, "left": 0}
    # Staff settle it with Stäng; nothing is voided until then.
    status, closed = close_tab(env, parked)
    assert status == 200 and closed["tab"]["status"] == "closed"
    assert all(x["tabId"] != tab["tabId"] for x in listed(env)["tabs"])


def test_an_order_with_nothing_to_pay_is_closed_like_stang(env):
    tab = open_tab(env, "t3", items=[{"menuItemId": "water", "quantity": 1}])[1]["tab"]
    assert tab["referenceTotal"] == 0
    env.clock["now"] = AFTER
    assert auto.sweep(LOCATION, AFTER) == {"closed": 1, "parked": 0, "left": 4}
    assert booking(env)["leftByTab"] == tab["tabId"]
    body = listed(env)
    assert body["tabs"] == [] and body["closedToday"][0]["tabId"] == tab["tabId"]


def test_a_seated_booking_without_an_order_leaves_at_its_end(env):
    hold(env, "t3")
    assert auto.sweep(LOCATION, NOW) == {"closed": 0, "parked": 0, "left": 0}
    assert auto.sweep(LOCATION, AFTER) == {"closed": 0, "parked": 0, "left": 4}
    assert booking(env)["leftAt"] == t.iso(AFTER) and holds(env) == []


def test_an_extended_stay_is_kept(env):
    item = booking(env)
    env.res.Table(RESERVATION).put_item(Item={**item, "endsAt": t.iso(AFTER + timedelta(minutes=30))})
    auto.sweep(LOCATION, AFTER)
    assert "leftAt" not in booking(env)


def test_yesterdays_drop_in_with_an_open_order_is_freed_on_the_first_run(env):
    yesterday = "2026-11-18"
    put_booking(env.res, "d" * 32, "t2", date=yesterday, start=NOW - timedelta(hours=26))
    env.res.Table(RESERVATION).delete_item(Key={"PK": f"LOCATION#{LOC_A}", "SK": f"RESERVATION#{TODAY}#{'2' * 32}"})
    env.clock["now"] = NOW - timedelta(hours=25)
    tab = open_tab(env, "t2", reservationId="d" * 32)[1]["tab"]
    env.clock["now"] = NOW
    done = auto.sweep(LOCATION, NOW)
    assert done["parked"] == 1 and booking(env, "d" * 32, yesterday)["leftAt"]
    assert next(x for x in listed(env)["tabs"] if x["tabId"] == tab["tabId"])["parkedAt"]


def test_a_parked_order_can_go_back_to_a_table(env):
    tab = open_tab(env, "t3")[1]["tab"]
    env.clock["now"] = AFTER
    auto.sweep(LOCATION, AFTER)
    parked = next(x for x in listed(env)["tabs"] if x["tabId"] == tab["tabId"])
    status, body = call(env, "POST", f"{tab['tabId']}/move",
                        {"requestId": rid(), "expectedVersion": parked["version"], "tableId": "t3"})
    assert status == 200 and "parkedAt" not in body["tab"]
    assert next(x for x in listed(env)["tables"] if x["tableId"] == "t3")["tabId"] == tab["tabId"]


def test_the_list_names_the_next_booking_on_a_table(env):
    put_booking(env.res, "e" * 32, "t3", status="reserved", start=NOW + timedelta(hours=2))
    table = next(x for x in listed(env)["tables"] if x["tableId"] == "t3")
    assert table["guest"]["reservationId"] == BOOKED
    assert table["nextStartsAt"] == t.iso(NOW + timedelta(hours=2))
    assert "nextStartsAt" not in next(x for x in listed(env)["tables"] if x["tableId"] == "t1")
    assert guest_at(env, "t3")["endsAt"] == t.iso(NOW + timedelta(minutes=90))


def test_a_parked_order_takes_nothing_until_it_is_on_a_table(env):
    """Ej betald has no table lock: adds and sends are refused, Flytta puts it back."""
    hold(env, "t3")
    tab = open_tab(env, "t3")[1]["tab"]
    env.clock["now"] = AFTER
    auto.sweep(LOCATION, AFTER)
    parked = next(x for x in listed(env)["tabs"] if x["tabId"] == tab["tabId"])
    status, body = call(env, "POST", f"{tab['tabId']}/items",
                        {"requestId": rid(), "items": [{"menuItemId": "cola", "quantity": 1}]})
    assert status == 409 and body["error"] == "tab_parked"
    status, body = call(env, "POST", f"{tab['tabId']}/send", {"requestId": rid(), "courses": ["mains"]})
    assert status == 409 and body["error"] == "tab_parked"
    held = next(i for i in parked["items"] if i["state"] == "held")
    status, body = call(env, "PATCH", tab["tabId"], {"requestId": rid(), "expectedVersion": parked["version"],
                                                     "items": [{"itemId": held["itemId"], "hold": False}]})
    assert status == 409 and body["error"] == "tab_parked"
    after = next(x for x in listed(env)["tabs"] if x["tabId"] == tab["tabId"])
    assert after["version"] == parked["version"] and len(after["items"]) == len(parked["items"])
    # The table stays free: nothing re-attaches the parked order to it.
    assert next(x for x in listed(env)["tables"] if x["tableId"] == "t3")["tabId"] is None
