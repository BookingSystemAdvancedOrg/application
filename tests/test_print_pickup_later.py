"""Kitchen tickets of an order for later the same day: they show and print
at pickupAt minus prepMinutes, at once when the kitchen starts earlier, and
never for an order that is already made or cancelled."""

import json
from datetime import timedelta

import pytest

from shared import print_ticket as t
from shared import printing as p
from test_printing import (LOC_A, MAC, NOW, ORDER_ID, add_printer, api, device_call, env, order, print_once,  # noqa: F401
                           stream)

PICKUP = "2026-07-08T18:30:00Z"   # 20:30 in Stockholm, two hours after NOW
KITCHEN = NOW + timedelta(minutes=100)  # 20 minutes before


def later(**extra):
    return order(**{"pickupAt": PICKUP, "readyEstimate": PICKUP, "prepMinutes": 20, **extra})


def pay(env, **extra):
    new = later(**extra)
    env["res"].Table("test-order").put_item(Item=new)
    stream(env, later(status="pending_payment"), new)
    return new


def move(env, status):
    new = later(status=status)
    env["res"].Table("test-order").put_item(Item=new)
    stream(env, later(), new)


def tickets(env):
    return api(env, "GET", "tickets")[1]["tickets"]


def job_ready(env, device_id, secret):
    return json.loads(device_call(env, "POST", device_id, secret, body={"printerMAC": MAC})["body"])["jobReady"]


def test_the_ticket_shows_and_prints_when_the_kitchen_should_start(env):
    device_id, secret = add_printer(env, autoPrint=True)
    pay(env)
    assert tickets(env) == [] and job_ready(env, device_id, secret) is False
    status = api(env, "GET", "status")[1]
    assert status["unprinted"] == 0 and status["orders"] == {} and status["tickets"] == {}

    env["clock"]["now"] = KITCHEN - timedelta(minutes=1)
    assert tickets(env) == [] and job_ready(env, device_id, secret) is False
    env["clock"]["now"] = KITCHEN
    (ticket,) = tickets(env)
    assert ticket["pickupAt"] == PICKUP and ticket["kitchenAt"] == p.iso(KITCHEN)
    assert "HÄMTAS 20:30" in print_once(env, device_id, secret).decode("cp1252")


def test_an_order_for_now_goes_to_the_kitchen_at_once(env):
    device_id, secret = add_printer(env, autoPrint=True)
    stream(env, order(status="pending_payment"), order())
    (ticket,) = tickets(env)
    assert "kitchenAt" not in ticket and "pickupAt" not in ticket
    text = print_once(env, device_id, secret).decode("cp1252")
    assert "klar ca 18:50" in text and "HÄMTAS" not in text


def test_a_payment_after_the_kitchens_start_prints_at_once(env):
    device_id, secret = add_printer(env, autoPrint=True)
    env["clock"]["now"] = KITCHEN + timedelta(minutes=30)
    pay(env, readyEstimate="2026-07-08T19:00:00Z")
    assert len(tickets(env)) == 1
    text = print_once(env, device_id, secret).decode("cp1252")
    assert "HÄMTAS 20:30" in text and "klar ca 21:00" in text  # the new promise too


def test_a_waiting_ticket_is_not_a_stuck_printer(env):
    add_printer(env, autoPrint=True)
    pay(env)
    env["clock"]["now"] = KITCHEN - timedelta(minutes=1)
    assert p.sweep(env["clock"]["now"])["stuck"] == 0
    env["clock"]["now"] = KITCHEN + timedelta(minutes=2)
    assert p.sweep(env["clock"]["now"])["stuck"] == 0
    env["clock"]["now"] = KITCHEN + timedelta(minutes=6)
    assert p.sweep(env["clock"]["now"])["stuck"] == 1


def test_starting_early_sends_the_ticket_to_the_kitchen_now(env):
    device_id, secret = add_printer(env, autoPrint=True)
    pay(env)
    move(env, "preparing")
    assert len(tickets(env)) == 1
    print_once(env, device_id, secret)
    env["clock"]["now"] = KITCHEN + timedelta(minutes=5)
    assert job_ready(env, device_id, secret) is False  # never a second time


@pytest.mark.parametrize("status", ["ready", "completed"])
def test_an_order_made_early_never_prints(env, status):
    device_id, secret = add_printer(env, autoPrint=True)
    pay(env)
    move(env, status)
    env["clock"]["now"] = KITCHEN
    assert job_ready(env, device_id, secret) is False


def test_an_order_for_later_handed_over_early_has_no_open_ticket(env):
    pay(env)
    move(env, "completed")
    assert [x["status"] for x in tickets(env)] == ["ready"]


def test_an_order_made_early_never_prints_even_if_the_stream_missed_it(env):
    device_id, secret = add_printer(env, autoPrint=True)
    pay(env)
    env["res"].Table("test-order").put_item(Item=later(status="ready"))
    env["clock"]["now"] = KITCHEN
    assert job_ready(env, device_id, secret) is False


def test_cancelled_before_its_time_never_reaches_the_kitchen(env):
    device_id, secret = add_printer(env, autoPrint=True)
    pay(env)
    move(env, "cancelled")
    env["clock"]["now"] = KITCHEN
    assert job_ready(env, device_id, secret) is False  # no ticket, and no MAKULERAD slip for one never printed
    assert [x["status"] for x in tickets(env)] == ["cancelled"]


def test_printing_by_hand_before_its_time_replaces_the_waiting_print(env):
    device_id, secret = add_printer(env, autoPrint=True)
    pay(env)
    assert api(env, "POST", "jobs", {"orderId": ORDER_ID})[0] == 202
    assert len(tickets(env)) == 1  # the kitchen has it now
    assert "HÄMTAS 20:30" in print_once(env, device_id, secret).decode("cp1252")
    env["clock"]["now"] = KITCHEN + timedelta(minutes=1)
    assert job_ready(env, device_id, secret) is False


def test_a_simulated_printer_waits_too(env):
    sim = api(env, "POST", "devices", {"name": "Köket", "protocol": "sim"})[1]["device"]["deviceId"]
    api(env, "PUT", "settings", {**p.get_settings(LOC_A), "autoPrint": True})
    pay(env)
    assert api(env, "GET", f"devices/{sim}/simulated")[1]["tickets"] == []
    env["clock"]["now"] = KITCHEN + timedelta(minutes=6)
    assert p.sweep(env["clock"]["now"])["stuck"] == 0
    (paper,) = api(env, "GET", f"devices/{sim}/simulated")[1]["tickets"]
    assert any("HÄMTAS 20:30" in row["text"] for row in paper["lines"])


def test_a_ticket_ordered_just_after_midnight_stays_a_day_from_its_start(env):
    pay(env)
    env["clock"]["now"] = KITCHEN + timedelta(hours=23)
    assert len(tickets(env)) == 1


def test_the_order_ticket_names_the_pickup_time():
    text = t.order_ticket(later(), {}).decode("cp1252")
    assert "HÄMTAS 20:30" in text and "Beställd 18:30" in text and "klar ca" not in text


def replace_printer(env, old):
    assert api(env, "DELETE", f"devices/{old}")[0] == 200
    return add_printer(env, autoPrint=True)


def test_a_printer_replaced_during_the_day_prints_the_waiting_order(env):
    old, _ = add_printer(env, autoPrint=True)
    pay(env)
    device_id, secret = replace_printer(env, old)
    assert job_ready(env, device_id, secret) is False
    env["clock"]["now"] = KITCHEN
    assert "HÄMTAS 20:30" in print_once(env, device_id, secret).decode("cp1252")
    assert job_ready(env, device_id, secret) is False


def test_a_printer_moved_away_and_back_still_prints_the_waiting_order_once(env):
    device_id, secret = add_printer(env, autoPrint=True)
    pay(env)
    for on in (False, True):
        assert api(env, "PUT", "settings", {**p.get_settings(LOC_A), "autoPrint": on})[0] == 200
        assert len([j for j in p.order_jobs(LOC_A, ORDER_ID) if j["status"] == p.PENDING]) == int(on)
    env["clock"]["now"] = KITCHEN
    print_once(env, device_id, secret)
    assert job_ready(env, device_id, secret) is False


def test_a_printer_change_never_revives_an_order_that_is_started_or_cancelled(env):
    old, _ = add_printer(env, autoPrint=True)
    pay(env)
    move(env, "cancelled")
    device_id, secret = replace_printer(env, old)
    env["clock"]["now"] = KITCHEN
    assert job_ready(env, device_id, secret) is False


def two_stations(env):
    device_id, secret = add_printer(env, autoPrint=True)
    lines = [{"name": "Pizza", "quantity": 1, "unitPrice": 12500, "category": "mains"},
             {"name": "Cola", "quantity": 1, "unitPrice": 3550, "category": "drinks"}]
    pay(env, lines=lines)
    assert len(p.order_jobs(LOC_A, ORDER_ID)) == 2
    return device_id, secret


def test_printing_one_station_by_hand_keeps_the_other_stations_waiting_print(env):
    device_id, secret = two_stations(env)
    assert api(env, "POST", "jobs", {"orderId": ORDER_ID, "stationId": "kok"})[0] == 202
    assert [x["stationId"] for x in tickets(env)] == ["kok"]
    assert "Pizza" in print_once(env, device_id, secret).decode("cp1252")
    assert job_ready(env, device_id, secret) is False
    env["clock"]["now"] = KITCHEN
    assert "Cola" in print_once(env, device_id, secret).decode("cp1252")
    assert job_ready(env, device_id, secret) is False


def test_a_hand_print_that_fails_keeps_the_waiting_print(env):
    device_id, secret = add_printer(env, autoPrint=True)
    pay(env)
    assert api(env, "POST", "jobs", {"orderId": ORDER_ID, "stationId": "finnsinte"})[0] == 404
    env["clock"]["now"] = KITCHEN
    assert "HÄMTAS 20:30" in print_once(env, device_id, secret).decode("cp1252")
