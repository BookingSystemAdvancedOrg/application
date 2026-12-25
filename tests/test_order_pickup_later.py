"""Pickup later the same day (pickupAt): which times are offered, what the
server checks (hours, pause, last order, each dish's serving time), the ready
estimate through a normal and a late payment, and the kitchen's start.
NOW is Tuesday 14:00 in Stockholm, open 10:00-22:00, 20 minutes to prepare,
last order 15 minutes before closing."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from error_body import err
from shared import order_messages
from shared import orders as o
from test_orders import (LOC_A, MENU_TABLE, NOW, ORDER_TABLE, POLICY, WEEK, body_of, env, menu_item,  # noqa: F401
                         paid_session, place_and_pay, post_order, set_location, set_status, staff_event, stored,
                         stripe_event, webhook)

SIX = "2026-09-08T16:00:00Z"  # 18:00 in Stockholm


def at(env, when):
    env["monkeypatch"].setattr(o, "now_utc", lambda: when)


def offered(env):
    event = {"routeKey": "GET /locations/{locationId}/ordering", "pathParameters": {"locationId": LOC_A}}
    return body_of(env["m"]["get"].handler(event, None))


def pay(env, created):
    webhook(env, stripe_event("checkout.session.completed", paid_session(env, created["orderId"])))
    return stored(env, created["orderId"])


# --- the times ---------------------------------------------------------------------------

def test_quarters_from_the_kitchens_first_ready_time_to_the_last_order(env):
    times = offered(env)["pickupTimes"]
    # 14:00 + 20 min = 14:20 -> 14:30; the last order is 21:45.
    assert times[0] == "2026-09-08T12:30:00Z" and times[-1] == "2026-09-08T19:45:00Z"
    assert len(times) == 30 and SIX in times


def test_lunch_can_be_ordered_in_the_morning_before_opening(env):
    at(env, datetime(2026, 9, 8, 6, 0, tzinfo=timezone.utc))  # 08:00
    state = offered(env)
    assert state["open"] is False and state["reason"] == "closed"
    assert state["pickupTimes"][0] == "2026-09-08T08:30:00Z"  # the kitchen starts at 10:00, ready 10:20
    assert post_order(env)["statusCode"] == 409  # as soon as possible is still closed
    assert post_order(env, pickupAt="2026-09-08T10:00:00Z")["statusCode"] == 201


def test_only_today_is_offered(env):
    set_location(env, businessHours={d: [{"opensAt": "10:00", "closesAt": "02:00"}] for d in WEEK})
    assert offered(env)["pickupTimes"][-1] == "2026-09-08T21:45:00Z"  # 23:45, not after midnight
    response = post_order(env, pickupAt="2026-09-08T22:15:00Z")
    assert response["statusCode"] == 409 and body_of(response) == err("pickup_time_unavailable")


def test_the_break_between_lunch_and_dinner_is_not_offered(env):
    set_location(env, businessHours={d: [{"opensAt": "10:00", "closesAt": "15:00"},
                                         {"opensAt": "17:00", "closesAt": "22:00"}] for d in WEEK})
    times = offered(env)["pickupTimes"]
    assert times[:3] == ["2026-09-08T12:30:00Z", "2026-09-08T12:45:00Z", "2026-09-08T15:30:00Z"]


@pytest.mark.parametrize("change", [
    {"ordering": {**POLICY, "enabled": False}},
    {"ordering": None},
    {"businessHours": {d: [] for d in WEEK}},
])
def test_no_times_when_nothing_can_be_ordered_today(env, change):
    set_location(env, **change)
    assert not offered(env).get("pickupTimes")
    assert post_order(env, pickupAt=SIX)["statusCode"] == 409


# --- what the server refuses -----------------------------------------------------------------

@pytest.mark.parametrize("pickup_at, status, error", [
    ("2026-09-08T19:45:00Z", 201, None),                       # 21:45, at the last order
    ("2026-09-08T20:00:00Z", 409, "pickup_time_unavailable"),  # after the last order
    ("2026-09-08T12:15:00Z", 201, None),   # offered a few minutes ago, while the guest filled in the form
    ("2026-09-08T12:00:00Z", 409, "pickup_time_unavailable"),  # the kitchen cannot make it
    ("2026-09-08T16:07:00Z", 409, "pickup_time_unavailable"),  # not a quarter
    ("2026-09-09T16:00:00Z", 409, "pickup_time_unavailable"),  # tomorrow
    ("18:00", 400, "pickupAt must be a UTC date-time ending in Z"),
    (1800, 400, "pickupAt must be a UTC date-time ending in Z"),
])
def test_the_time_is_checked_on_the_server(env, pickup_at, status, error):
    response = post_order(env, pickupAt=pickup_at)
    assert response["statusCode"] == status, response["body"]
    if error:
        assert body_of(response) == err(error) and env["stripe"].calls == []


def test_a_dish_served_only_at_lunch(env):
    env["res"].Table(MENU_TABLE).put_item(Item={
        **menu_item(LOC_A, "pizza", "Margherita", "125"),
        "serving": [{"days": [Decimal(2)], "from": "11:00", "to": "15:00"}]})
    assert post_order(env)["statusCode"] == 201                                    # 14:00, now
    assert post_order(env, pickupAt="2026-09-08T12:45:00Z")["statusCode"] == 201   # 14:45
    for late in ("2026-09-08T13:00:00Z", SIX):                                     # 15:00, 18:00
        response = post_order(env, pickupAt=late)
        assert response["statusCode"] == 400 and body_of(response) == err("menu_item_unavailable")


def test_a_dinner_dish_can_be_ordered_before_it_is_served(env):
    env["res"].Table(MENU_TABLE).put_item(Item={
        **menu_item(LOC_A, "pizza", "Margherita", "125"),
        "serving": [{"days": [Decimal(2)], "from": "17:00", "to": "22:00"}]})
    assert post_order(env)["statusCode"] == 400
    assert post_order(env, pickupAt=SIX)["statusCode"] == 201


def test_a_pause_hides_the_times_the_kitchen_would_start_during_it(env):
    set_location(env, orderingPausedUntil="2026-09-08T13:00:00Z")  # 15:00
    state = offered(env)
    assert state["reason"] == "paused" and state["pickupTimes"][0] == "2026-09-08T13:30:00Z"
    response = post_order(env, pickupAt="2026-09-08T13:15:00Z")
    assert response["statusCode"] == 409 and body_of(response) == err("pickup_time_unavailable")
    assert post_order(env, pickupAt=SIX)["statusCode"] == 201


# --- the promise -----------------------------------------------------------------------------

def test_the_ready_estimate_follows_the_chosen_time(env):
    created = place_and_pay(env, pickupAt=SIX)
    item = stored(env, created["orderId"])
    assert item["status"] == "confirmed" and item["pickupAt"] == SIX and item["readyEstimate"] == SIX
    listed = body_of(env["m"]["staff"].handler(staff_event("GET"), None))["orders"][0]
    assert listed["pickupAt"] == SIX and listed["kitchenAt"] == "2026-09-08T15:40:00Z"
    _, text, _ = order_messages.email("order_confirmed", item, {"name": "Roma"}, {}, "https://x")
    assert "klar att hämta kl. 18:00" in text


def test_without_a_time_the_order_and_its_views_are_as_before(env):
    created = place_and_pay(env)
    item = stored(env, created["orderId"])
    assert "pickupAt" not in item and item["readyEstimate"] == "2026-09-08T12:20:00Z"
    listed = body_of(env["m"]["staff"].handler(staff_event("GET"), None))["orders"][0]
    assert "pickupAt" not in listed and "kitchenAt" not in listed
    _, text, _ = order_messages.email("order_confirmed", item, {"name": "Roma"}, {}, "https://x")
    assert "hämta kl." not in text


def test_a_pause_set_after_ordering_does_not_touch_the_order(env):
    created = body_of(post_order(env, pickupAt=SIX))
    set_location(env, orderingPausedUntil="2026-09-08T16:30:00Z")  # past the pickup time
    item = pay(env, created)
    assert item["status"] == "confirmed" and item["readyEstimate"] == SIX
    assert body_of(set_status(env, created["orderId"], "preparing"))["readyEstimate"] == SIX


@pytest.mark.parametrize("paid, estimate", [
    (datetime(2026, 9, 8, 15, 30, tzinfo=timezone.utc), SIX),                     # 17:30: in time
    (datetime(2026, 9, 8, 15, 48, tzinfo=timezone.utc), SIX),                     # a few minutes late
    (datetime(2026, 9, 8, 16, 10, tzinfo=timezone.utc), "2026-09-08T16:30:00Z"),  # after the chosen time
])
def test_a_payment_that_completes_late_the_same_day(env, paid, estimate):
    created = body_of(post_order(env, pickupAt=SIX))
    at(env, paid)
    item = pay(env, created)
    assert item["status"] == "confirmed" and "paidLate" not in item
    assert item["readyEstimate"] == estimate and item["notice"]["type"] == "order_confirmed"


def test_a_payment_after_the_day_is_never_cooked(env):
    created = body_of(post_order(env, pickupAt=SIX))
    at(env, NOW + timedelta(days=1))
    item = pay(env, created)
    assert item["paidLate"] is True and "readyEstimate" not in item and "notice" not in item


@pytest.mark.parametrize("started, estimate", [
    (NOW + timedelta(minutes=5), SIX),                                            # hours ahead
    (datetime(2026, 9, 8, 15, 45, tzinfo=timezone.utc), SIX),                     # just after the ticket came
    (datetime(2026, 9, 8, 15, 55, tzinfo=timezone.utc), "2026-09-08T16:15:00Z"),  # too late for 18:00
])
def test_the_start_sms_promises_the_chosen_time_while_it_can_be_kept(env, started, estimate):
    created = place_and_pay(env, pickupAt=SIX)
    at(env, started)
    assert body_of(set_status(env, created["orderId"], "preparing"))["readyEstimate"] == estimate
    text = order_messages.sms("order_started", stored(env, created["orderId"]), {"name": "Roma"}, {})
    assert f"Klar ca {o.local_now({}, o.parse_iso(estimate)):%H:%M}." in text


def test_the_same_request_with_another_time_is_another_order(env):
    first = post_order(env, requestId="a" * 32, pickupAt=SIX)
    assert body_of(post_order(env, requestId="a" * 32, pickupAt=SIX))["orderId"] == body_of(first)["orderId"]
    changed = post_order(env, requestId="a" * 32, pickupAt="2026-09-08T16:15:00Z")
    assert changed["statusCode"] == 409 and body_of(changed) == err("changed_retry")


def test_an_unknown_time_is_not_stored_when_null(env):
    created = body_of(post_order(env))
    raw = env["res"].Table(ORDER_TABLE).get_item(Key=o.order_key(LOC_A, "2026-09-08", created["orderId"]))["Item"]
    assert "pickupAt" not in raw
