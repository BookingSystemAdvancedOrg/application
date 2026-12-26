"""Orders per pickup time (ordering.maxPerSlot): counted in the transaction
that writes the order, given back when it fails or is cancelled, full times
not offered. NOW is Tuesday 14:00 in Stockholm, 20 minutes to prepare: as
soon as possible is ready in the 14:15 slot."""

from datetime import timedelta

import pytest
from botocore.exceptions import ClientError

from error_body import err
from shared import orders as o
from test_order_pickup_later import SIX, offered
from test_orders import (LOC_A, NOW, ORDER_TABLE, POLICY, WEEK, body_of, env, order_request,  # noqa: F401
                         paid_session, place_and_pay, post_order, set_location, set_status, stored, stripe_event,
                         webhook)

ASAP = "2026-09-08T12:15:00Z"
FULL = err("pickup_time_unavailable")


def limit(env, most):
    set_location(env, ordering={**POLICY, "maxPerSlot": most})


def count(env, slot=SIX, day="2026-09-08"):
    row = env["res"].Table(ORDER_TABLE).get_item(Key={"PK": o.location_pk(LOC_A), "SK": f"SLOTS#{day}"}).get("Item")
    return int((row or {}).get(slot, 0))


def expire(env, order_id):
    return webhook(env, stripe_event("checkout.session.expired",
                                     paid_session(env, order_id, payment_status="unpaid", status="expired")))


def test_policy_takes_a_whole_limit_or_none():
    assert "maxPerSlot" not in o.validate_policy({**POLICY, "maxPerSlot": None})
    assert o.validate_policy({**POLICY, "maxPerSlot": 4})["maxPerSlot"] == 4
    for bad in (0, 501, 1.5, "4", True):
        with pytest.raises(ValueError):
            o.validate_policy({**POLICY, "maxPerSlot": bad})


def test_no_limit_takes_every_order_and_still_counts(env):
    for _ in range(3):
        assert post_order(env, pickupAt=SIX)["statusCode"] == 201
    assert count(env) == 3 and SIX in offered(env)["pickupTimes"]
    limit(env, 3)  # turned on mid-service: right at once
    assert SIX not in offered(env)["pickupTimes"]
    assert body_of(post_order(env, pickupAt=SIX)) == FULL


def test_a_full_time_is_not_offered_and_is_refused(env):
    limit(env, 1)
    oid = body_of(post_order(env, pickupAt=SIX))["orderId"]
    assert stored(env, oid)["slotAt"] == SIX
    times = offered(env)["pickupTimes"]
    assert SIX not in times and "2026-09-08T16:15:00Z" in times
    calls = len(env["stripe"].calls)
    response = post_order(env, pickupAt=SIX)
    assert response["statusCode"] == 409 and body_of(response) == FULL
    assert len(env["stripe"].calls) == calls and count(env) == 1


def test_as_soon_as_possible_is_full_and_the_first_free_time_is_offered(env):
    limit(env, 1)
    assert offered(env)["open"] is True
    oid = body_of(post_order(env))["orderId"]
    assert stored(env, oid)["slotAt"] == ASAP
    state = offered(env)
    assert state["open"] is False and state["reason"] == "full"
    assert state["pickupTimes"][0] == "2026-09-08T12:30:00Z"
    assert body_of(post_order(env)) == FULL
    assert post_order(env, pickupAt="2026-09-08T12:30:00Z")["statusCode"] == 201


def test_the_last_place_goes_to_one_of_two(env, monkeypatch):
    """Both saw a free place: the count in the transaction decides."""
    limit(env, 1)
    monkeypatch.setattr(o, "full_slots", lambda location, slots: set())
    assert post_order(env, pickupAt=SIX)["statusCode"] == 201
    response = post_order(env, pickupAt=SIX)
    assert response["statusCode"] == 409 and body_of(response) == FULL
    assert count(env) == 1 and len([i for i in o.list_day(LOC_A, "2026-09-08")]) == 1


def test_a_failed_checkout_and_an_expired_one_give_the_place_back_once(env):
    from shared import stripe_client
    limit(env, 1)
    env["stripe"].fail = stripe_client.StripeError(400, {"message": "bad", "code": "x"})
    assert post_order(env, pickupAt=SIX)["statusCode"] == 503
    assert count(env) == 0
    env["stripe"].fail = None
    oid = body_of(post_order(env, pickupAt=SIX))["orderId"]
    assert count(env) == 1
    expire(env, oid)
    expire(env, oid)
    assert stored(env, oid)["status"] == "failed" and count(env) == 0
    assert SIX in offered(env)["pickupTimes"]


def test_a_cancelled_order_gives_the_place_back_and_a_collected_one_does_not(env):
    limit(env, 2)
    first, second = (place_and_pay(env, pickupAt=SIX)["orderId"] for _ in range(2))
    assert count(env) == 2
    set_status(env, first, "cancelled")
    assert count(env) == 1 and stored(env, first)["status"] == "cancelled"
    assert set_status(env, first, "cancelled")["statusCode"] == 409
    set_status(env, second, "completed")
    assert count(env) == 1


def test_the_order_a_guest_replaces_frees_its_place_first(env):
    limit(env, 1)
    old = body_of(post_order(env, pickupAt=SIX))
    env["stripe"].sessions = getattr(env["stripe"], "sessions", {})
    response = post_order(env, pickupAt=SIX, replacesOrderId=old["orderId"], replacesOrderToken=old["statusToken"])
    assert response["statusCode"] == 201, response
    assert stored(env, old["orderId"])["status"] == "failed" and count(env) == 1


def test_an_order_from_before_the_count_is_cancelled_as_before(env):
    oid = place_and_pay(env, pickupAt=SIX)["orderId"]
    item = stored(env, oid)
    env["res"].Table(ORDER_TABLE).update_item(Key={"PK": item["PK"], "SK": item["SK"]},
                                              UpdateExpression="REMOVE slotAt")
    assert set_status(env, oid, "cancelled")["statusCode"] == 200
    assert count(env) == 1  # nothing to give back


def test_after_midnight_counts_on_the_slots_own_day(env):
    set_location(env, businessHours={d: [{"opensAt": "10:00", "closesAt": "02:00"}] for d in WEEK})
    env["monkeypatch"].setattr(o, "now_utc", lambda: NOW + timedelta(hours=9, minutes=50))  # 23:50
    assert post_order(env)["statusCode"] == 201
    assert count(env, "2026-09-08T22:00:00Z", "2026-09-09") == 1


def test_a_conflict_on_the_days_row_is_tried_again(monkeypatch):
    calls = []

    def conflict(**kwargs):
        calls.append(1)
        if len(calls) < 3:
            raise ClientError({"Error": {"Code": "TransactionCanceledException"}, "CancellationReasons": [
                {"Code": "None"}, {"Code": "TransactionConflict"}]}, "TransactWriteItems")
    monkeypatch.setattr(o.time, "sleep", lambda s: None)
    monkeypatch.setattr(o.dynamo, "client", lambda: type("C", (), {"transact_write_items": staticmethod(conflict)}))
    o._transact([])
    assert len(calls) == 3
