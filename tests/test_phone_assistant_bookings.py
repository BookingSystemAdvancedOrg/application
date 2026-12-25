"""Bookings the phone assistant (system sub agent:<l>) makes, changes and
cancels for the guest on the line: who counts as texted, and a cancel that is
the guest's own."""

from datetime import timedelta

import pytest

from shared import reservations as shared_r
from shared import tenant as shared_tenant
from tenant_support import TENANT_TABLE, USER_TABLE_DEFAULT, with_tenant_claims
from test_guarantee import confirmed_booking, g, staff_payment, stored  # noqa: F401
from test_reservations import (DAY, LOC_A, OWNER_A, TENANT_A, body_of, edit, env, event, free_tables_at,  # noqa: F401
                               guest_booking, staff_booking, stored_item)

AGENT = f"agent:{LOC_A}"


@pytest.fixture
def agent(env):
    env["res"].Table(USER_TABLE_DEFAULT).put_item(Item={
        "PK": f"USER#{AGENT}", "SK": "PROFILE", "tenantId": TENANT_A, "role": "staff", "locationId": LOC_A,
        "status": "system"})

    def call(function, method, path, body, reservation=None):
        e = event(method, path, reservation=reservation, body=body)
        with_tenant_claims(e, TENANT_A, "staff_user", AGENT)
        return env["m"][function].handler(e, None)
    return call


def assistant_booking(agent, **extra):
    response = agent("create", "POST", "/locations/{locationId}/reservations/manual", {
        "date": DAY, "startTime": "18:00", "tableIds": ["table-b"], "partySize": 2, "name": "Telefon",
        "phone": "0701112233", "source": "phone", **extra})
    assert response["statusCode"] == 201, response
    return body_of(response)["reservationId"]


def cancel(agent, rid, **extra):
    return agent("staff", "POST", "/locations/{locationId}/reservations/{reservationId}/status",
                 {"status": "cancelled", **extra}, rid)


@pytest.mark.parametrize("item, kind, texted", [
    ({"createdBy": AGENT}, "confirmed", True),
    ({"createdBy": AGENT}, "changed", True),
    ({"createdBy": AGENT}, "cancelled_by_guest", True),
    ({"createdBy": AGENT}, "reminder", False),
    ({"createdBy": AGENT, "customerEmail": "a@b.se"}, "confirmed", False),
    ({"createdBy": "staff-sub"}, "confirmed", False),
    ({}, "confirmed", False),
])
def test_the_rule_for_texts_the_sms_setting_does_not_stop(item, kind, texted):
    assert shared_r.always_texted(item, kind) is texted


def test_only_the_assistants_own_booking_counts_as_texted_with_sms_off(env, agent, monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    by_assistant = assistant_booking(agent)
    by_staff = body_of(staff_booking(env, tableIds=["table-c"]))["reservationId"]
    assert body_of(edit(env, by_assistant, {"partySize": 3}))["partyChange"]["notified"] is True
    assert body_of(edit(env, by_staff, {"partySize": 3}))["partyChange"]["notified"] is False
    env["res"].Table(TENANT_TABLE).update_item(
        Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"}, UpdateExpression="SET notifications = :n",
        ExpressionAttributeValues={":n": {"sms": True}})
    shared_tenant.reset_caches()
    assert body_of(edit(env, by_staff, {"partySize": 4}))["partyChange"]["notified"] is True


def test_the_guest_cancelling_by_phone_gets_the_receipt_not_the_apology(env, agent):
    rid = assistant_booking(agent)
    response = cancel(agent, rid, cancelledBy="guest")
    assert response["statusCode"] == 200, response
    item = stored_item(env, rid)
    assert item["status"] == "cancelled_no_charge" and item["notice"]["type"] == "cancelled_by_guest"
    assert item["cancelledAt"] == item["updatedAt"] and item["holdsReleased"] is True
    assert "table-b" in free_tables_at(env, "18:00")


def test_without_the_field_a_cancel_is_still_the_restaurants(env, agent):
    rid = assistant_booking(agent)
    assert cancel(agent, rid)["statusCode"] == 200
    item = stored_item(env, rid)
    assert item["status"] == "cancelled_by_restaurant" and item["notice"]["type"] == "cancelled_by_restaurant"
    assert "cancelledAt" not in item


def test_staff_cannot_cancel_in_the_guests_name(env, agent):
    rid = assistant_booking(agent)
    refused = env["m"]["staff"].handler(event(
        "POST", "/locations/{locationId}/reservations/{reservationId}/status", reservation=rid,
        body={"status": "cancelled", "cancelledBy": "guest"}, staff=OWNER_A), None)
    assert refused["statusCode"] == 400
    assert stored_item(env, rid)["status"] == "reserved"
    for body in ({"cancelledBy": "restaurant"}, {"status": "no_show", "cancelledBy": "guest"}):
        assert cancel(agent, rid, **body)["statusCode"] == 400


def test_staff_can_charge_the_late_fee_after_a_cancel_by_phone(g, agent):
    rid, _ = confirmed_booking(g)
    g["clock"].value = shared_r.parse_iso(stored(g, rid)["bookedFor"]) - timedelta(hours=2)
    assert cancel(agent, rid, cancelledBy="guest")["statusCode"] == 200
    assert "payment" not in stored(g, rid)  # never by itself
    charged = staff_payment(g, rid, action="charge")
    assert charged["statusCode"] == 200, charged
    assert stored(g, rid)["status"] == "cancelled_charged"
    assert stored(g, rid)["payment"]["kind"] == "late_cancel"


def test_the_card_page_of_a_pending_booking_is_closed(g, agent, monkeypatch):
    response = guest_booking(g)
    rid = body_of(response)["reservationId"]
    assert body_of(response)["status"] == "pending"
    closed = []
    monkeypatch.setattr(g["m"]["staff"].guarantee, "close_card_page", lambda item, **kw: closed.append(1) or "closed")
    assert cancel(agent, rid, cancelledBy="guest")["statusCode"] == 200
    assert closed == [1] and "notice" not in stored(g, rid)
