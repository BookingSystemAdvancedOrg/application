"""The guest changes party size, time or table from the manage link
(shared/guest_change.py, routes on create-pending-reservation): a pick
holds the new table(s) for 15 minutes, invisible to every other guest, the
booking stays as it is until the guest confirms, and the confirm swaps
everything in one version-guarded transaction. Races: two guests on one
table, hold expiry, double confirm, staff edits during the hold."""

from datetime import timedelta
from decimal import Decimal

import pytest
from boto3.dynamodb.conditions import Key

from shared import messages
from shared import reservations as shared_r
from shared import tenant as shared_tenant
from test_guarantee import START, confirmed_booking, g  # noqa: F401 (fixture)
from test_reservations import (DAY, LOC_A, LOCATION_TABLE, NOW, OCCUPANCY_TABLE, OWNER_A,  # noqa: F401
                               RESERVATION_TABLE, TENANT_A, body_of, edit, env, event, free_tables_at,
                               guest_booking, guest_cancel, guest_get, load, location_item, set_location)
from tenant_support import tenant_row

BASE = "/locations/{locationId}/reservations/{reservationId}/change"
NEXT_DAY = "2026-09-21"


def _event(method, path, rid, token, *, hold=None, body=None, query=None):
    e = event(method, path, reservation=rid, body=body, query=query, headers={"x-manage-token": token})
    if hold:
        e["pathParameters"]["holdId"] = hold
    return e


def pick(env, rid, token, **body):
    response = env["m"]["create"].handler(_event("POST", BASE, rid, token, body=body), None)
    return response, body_of(response)


def confirm(env, rid, token, hold):
    response = env["m"]["create"].handler(_event("POST", BASE + "/{holdId}/confirm", rid, token, hold=hold), None)
    return response, body_of(response)


def let_go(env, rid, token, hold):
    response = env["m"]["create"].handler(_event("DELETE", BASE + "/{holdId}", rid, token, hold=hold), None)
    return response, body_of(response)


def options(env, rid, token, **query):
    response = env["m"]["create"].handler(_event("GET", BASE, rid, token, query=query), None)
    return response, body_of(response)


def booked(env, party=3, tables=("table-b",), start="18:00"):
    response = guest_booking(env, party=party, tables=tables, start=start)
    assert response["statusCode"] == 201, response
    body = body_of(response)
    return body["reservationId"], body["manageToken"]


def item_of(env, rid):
    return shared_r.load(LOC_A, rid)


def slot_rows(env, day=DAY):
    return env["res"].Table(OCCUPANCY_TABLE).query(
        KeyConditionExpression=Key("PK").eq(f"LOCATION#{LOC_A}") & Key("SK").begins_with(f"SLOT#{day}#"))["Items"]


def markers(env):
    return env["res"].Table(RESERVATION_TABLE).query(
        KeyConditionExpression=Key("PK").eq(f"LOCATION#{LOC_A}") & Key("SK").begins_with("PENDING#"))["Items"]


# --- the happy path --------------------------------------------------------------------------

def test_a_new_time_and_table_is_held_then_swapped_in_one_write(env):
    rid, token = booked(env)
    response, hold = pick(env, rid, token, startTime="19:00", tableIds=["table-c"], partySize=5)
    assert response["statusCode"] == 201, hold
    assert hold["holdMinutes"] == 15 and hold["startTime"] == "19:00" and hold["tableIds"] == ["table-c"]
    assert hold["partySize"] == 5 and hold["cardRequired"] is False and hold["fees"] is None
    assert hold["feeText"] == ""

    # Held: the booking is untouched, the new table is taken for everyone else.
    before = item_of(env, rid)
    assert before["startTime"] == "18:00" and before["partySize"] == 3 and before["version"] == 1
    assert before["changeHold"]["holdId"] == hold["holdId"]
    assert "table-c" not in free_tables_at(env, "19:00")
    assert "table-b" not in free_tables_at(env, "18:00")
    assert body_of(guest_get(env, rid, token))["changeHold"]["holdId"] == hold["holdId"]

    response, body = confirm(env, rid, token, hold["holdId"])
    assert response["statusCode"] == 200, body
    assert body["changed"] is True and body["startTime"] == "19:00" and body["partySize"] == 5
    after = item_of(env, rid)
    assert after["status"] == "reserved" and after["version"] == 2 and after["tableIds"] == ["table-c"]
    assert after["endTime"] == "21:00" and "changeHold" not in after
    assert after["notice"]["type"] == "changed_by_guest"
    entry = after["history"][-1]
    assert entry["action"] == "guest_changed" and entry["by"] == "guest"
    assert (entry["previousStartTime"], entry["previousPartySize"], entry["previousTableIds"]) == ("18:00", 3, ["table-b"])
    # The old table is free again; the new one is the booking's, no longer expiring.
    assert "table-b" in free_tables_at(env, "18:00")
    assert "table-c" not in free_tables_at(env, "19:00")
    rows = slot_rows(env)
    assert [(r["SK"], r["reservationId"]) for r in rows] == [(f"SLOT#{DAY}#19:00-21:00#table-c", rid)]
    assert "holdExpiresAt" not in rows[0]
    applied = item_of(env, hold["holdId"])
    assert applied["status"] == "expired" and applied["appliedAt"] and markers(env) == []
    # Staff never see the hold; the booking is listed once.
    staff = body_of(env["m"]["get"].handler(event("GET", "/locations/{locationId}/reservations",
                                                  query={"date": DAY}, staff=OWNER_A), None))
    assert [i["reservationId"] for i in staff["items"]] == [rid]


def test_a_party_only_change_on_the_same_table_claims_nothing_and_keeps_the_end(env):
    rid, token = booked(env)
    _, hold = pick(env, rid, token, partySize=4)
    assert item_of(env, hold["holdId"])["claimedTableIds"] == []
    assert hold["endTime"] == "20:00"
    response, body = confirm(env, rid, token, hold["holdId"])
    assert response["statusCode"] == 200 and body["partySize"] == 4
    after = item_of(env, rid)
    assert after["endTime"] == "20:00" and after["tableIds"] == ["table-b"]
    assert [r["reservationId"] for r in slot_rows(env)] == [rid]


def test_a_later_time_on_the_same_table_overlapping_its_own_booking_works(env):
    rid, token = booked(env)
    _, hold = pick(env, rid, token, startTime="18:30")
    assert item_of(env, hold["holdId"])["claimedTableIds"] == ["table-b"]
    assert confirm(env, rid, token, hold["holdId"])[0]["statusCode"] == 200
    rows = slot_rows(env)
    assert [r["SK"] for r in rows] == [f"SLOT#{DAY}#18:30-20:30#table-b"] and rows[0]["reservationId"] == rid


def test_a_move_to_another_day_moves_the_row_and_the_pointer(env):
    rid, token = booked(env)
    _, hold = pick(env, rid, token, date=NEXT_DAY)
    assert confirm(env, rid, token, hold["holdId"])[0]["statusCode"] == 200
    after = item_of(env, rid)
    assert after["date"] == NEXT_DAY and after["SK"] == f"RESERVATION#{NEXT_DAY}#{rid}"
    old = env["res"].Table(RESERVATION_TABLE).get_item(
        Key={"PK": f"LOCATION#{LOC_A}", "SK": f"RESERVATION#{DAY}#{rid}"}).get("Item")
    assert old is None and slot_rows(env) == []
    assert [r["reservationId"] for r in slot_rows(env, NEXT_DAY)] == [rid]
    assert body_of(guest_get(env, rid, token))["date"] == NEXT_DAY


def test_options_count_the_bookings_own_table_as_free(env):
    rid, token = booked(env)
    public = body_of(env["m"]["avail"].handler(
        {"requestContext": {"http": {"method": "GET"}}, "pathParameters": {"locationId": LOC_A},
         "queryStringParameters": {"date": DAY, "partySize": "3"}}, None))
    slot = next(s for s in public["slots"] if s["startTime"] == "18:30")
    assert ["table-b"] not in [o["tableIds"] for o in slot["options"]]
    response, body = options(env, rid, token, partySize="3")
    assert response["statusCode"] == 200
    slot = next(s for s in body["slots"] if s["startTime"] == "18:30")
    assert ["table-b"] in [o["tableIds"] for o in slot["options"]] and body["cardRequired"] is False
    assert options(env, rid, "x" * 43)[0]["statusCode"] == 404


def test_a_change_cannot_land_in_a_booked_period_and_sees_the_public_day(env):
    rid, token = booked(env, start="12:00")
    periods = [{"opensAt": "17:00", "closesAt": "22:00"}]
    set_location(env, specialDays=[{"date": DAY, "kind": "closed_hours", "intervals": periods}])
    response, body = options(env, rid, token)
    assert response["statusCode"] == 200
    assert body["day"] == {"kind": "hours", "intervals": [{"opensAt": "10:00", "closesAt": "17:00"}],
                           "closedIntervals": periods}
    assert max(s["startTime"] for s in body["slots"]) == "15:00"
    assert body["closedTimes"][0] == "15:30"
    assert pick(env, rid, token, startTime="18:00")[0]["statusCode"] == 400


# --- abandon, expiry, replace ----------------------------------------------------------------

def test_letting_go_releases_the_hold_and_keeps_the_booking(env):
    rid, token = booked(env)
    _, hold = pick(env, rid, token, startTime="19:00", tableIds=["table-c"], partySize=5)
    response, body = let_go(env, rid, token, hold["holdId"])
    assert response["statusCode"] == 200 and body == {"released": True}
    assert "table-c" in free_tables_at(env, "19:00") and markers(env) == []
    after = item_of(env, rid)
    assert "changeHold" not in after and after["startTime"] == "18:00" and after["version"] == 1
    assert let_go(env, rid, token, hold["holdId"])[1] == {"released": False}
    assert confirm(env, rid, token, hold["holdId"])[1]["error"] == "hold_expired"


def test_an_expired_hold_frees_the_table_and_the_booking_stays(env):
    rid, token = booked(env)
    _, hold = pick(env, rid, token, startTime="19:00", tableIds=["table-c"], partySize=5)
    env["clock"].value = NOW + timedelta(minutes=16)
    assert "table-c" in free_tables_at(env, "19:00")  # free again without any sweep
    response, body = confirm(env, rid, token, hold["holdId"])
    assert response["statusCode"] == 409 and body["error"] == "hold_expired"
    after = item_of(env, rid)
    assert after["startTime"] == "18:00" and after["tableIds"] == ["table-b"] and after["version"] == 1
    assert "notice" in after and after["notice"]["type"] == "confirmed"  # no change notice
    # Another guest may now take the table over.
    assert guest_booking(env, start="19:00", tables=("table-c",), party=5)["statusCode"] == 201


def test_the_sweep_expires_a_change_hold_and_leaves_the_booking(env):
    rid, token = booked(env)
    _, hold = pick(env, rid, token, startTime="19:00", tableIds=["table-c"], partySize=5)
    reminders = load("reservation-reminders", "res_reminders_change")
    assert reminders.expire_pending(LOC_A, NOW + timedelta(minutes=16)) == 1
    assert item_of(env, hold["holdId"])["status"] == "expired" and markers(env) == []
    assert [r["reservationId"] for r in slot_rows(env)] == [rid]
    assert item_of(env, rid)["startTime"] == "18:00"


def test_a_new_pick_lets_the_previous_hold_go(env):
    rid, token = booked(env)
    _, first = pick(env, rid, token, startTime="12:00", tableIds=["table-c"], partySize=5)
    _, second = pick(env, rid, token, startTime="19:00", tableIds=["table-c"], partySize=5)
    assert item_of(env, first["holdId"])["status"] == "expired"
    assert item_of(env, rid)["changeHold"]["holdId"] == second["holdId"]
    assert "table-c" in free_tables_at(env, "12:00") and "table-c" not in free_tables_at(env, "19:00")
    assert confirm(env, rid, token, first["holdId"])[1]["error"] == "hold_expired"
    assert confirm(env, rid, token, second["holdId"])[0]["statusCode"] == 200


# --- races --------------------------------------------------------------------------------------

def test_another_guest_cannot_take_a_held_table(env):
    rid, token = booked(env)
    pick(env, rid, token, startTime="19:00", tableIds=["table-c"], partySize=5)
    other = guest_booking(env, start="19:30", tables=("table-c",), party=5)
    assert other["statusCode"] == 409 and body_of(other)["error"] == "table_taken"
    hold = env["m"]["create"].handler(event("POST", "/locations/{locationId}/holds", body={
        "date": DAY, "startTime": "19:00", "tableIds": ["table-c"], "partySize": 5}), None)
    assert hold["statusCode"] == 409


def test_two_guests_picking_the_same_table_at_once_cannot_both_win(env, monkeypatch):
    rid, token = booked(env)
    rid2, token2 = booked(env, party=2, tables=("table-a",), start="12:00")
    real = shared_r.transact
    state = {"raced": False}

    def other_first(items):
        if not state["raced"]:
            state["raced"] = True
            monkeypatch.setattr(shared_r, "transact", real)
            assert pick(env, rid2, token2, startTime="19:00", tableIds=["table-c"], partySize=4)[0]["statusCode"] == 201
        return real(items)

    monkeypatch.setattr(shared_r, "transact", other_first)
    response, body = pick(env, rid, token, startTime="19:00", tableIds=["table-c"], partySize=5)
    assert response["statusCode"] == 409 and body["error"] == "table_taken"
    assert "changeHold" not in item_of(env, rid)


def test_a_double_confirm_changes_the_booking_once(env):
    rid, token = booked(env)
    _, hold = pick(env, rid, token, partySize=4)
    assert confirm(env, rid, token, hold["holdId"])[0]["statusCode"] == 200
    response, body = confirm(env, rid, token, hold["holdId"])
    assert response["statusCode"] == 200 and body["partySize"] == 4
    after = item_of(env, rid)
    assert after["version"] == 2 and [h["action"] for h in after["history"]].count("guest_changed") == 1


def test_two_confirms_at_the_same_instant_change_it_once(env, monkeypatch):
    rid, token = booked(env)
    _, hold = pick(env, rid, token, startTime="19:00", tableIds=["table-c"], partySize=5)
    real = shared_r.transact
    state = {"raced": False}

    def other_first(items):
        if not state["raced"]:
            state["raced"] = True
            monkeypatch.setattr(shared_r, "transact", real)
            assert confirm(env, rid, token, hold["holdId"])[0]["statusCode"] == 200
        return real(items)

    monkeypatch.setattr(shared_r, "transact", other_first)
    response, body = confirm(env, rid, token, hold["holdId"])
    assert response["statusCode"] == 200 and body["startTime"] == "19:00"
    after = item_of(env, rid)
    assert after["version"] == 2 and [r["reservationId"] for r in slot_rows(env)] == [rid]


def test_a_staff_edit_during_the_hold_wins_and_the_hold_is_let_go(env):
    rid, token = booked(env)
    _, hold = pick(env, rid, token, startTime="19:00", tableIds=["table-c"], partySize=5)
    assert edit(env, rid, {"notes": "Fönsterbord"})["statusCode"] == 200
    response, body = confirm(env, rid, token, hold["holdId"])
    assert response["statusCode"] == 409 and body["error"] == "changed_retry"
    after = item_of(env, rid)
    assert after["notes"] == "Fönsterbord" and after["startTime"] == "18:00" and after["partySize"] == 3
    assert item_of(env, hold["holdId"])["status"] == "expired" and "table-c" in free_tables_at(env, "19:00")


def test_a_staff_edit_racing_the_confirm_loses_nothing(env, monkeypatch):
    rid, token = booked(env)
    _, hold = pick(env, rid, token, startTime="19:00", tableIds=["table-c"], partySize=5)
    real = shared_r.transact
    state = {"raced": False}

    def staff_first(items):
        if not state["raced"]:
            state["raced"] = True
            monkeypatch.setattr(shared_r, "transact", real)
            assert edit(env, rid, {"partySize": 4})["statusCode"] == 200
        return real(items)

    monkeypatch.setattr(shared_r, "transact", staff_first)
    response, body = confirm(env, rid, token, hold["holdId"])
    assert response["statusCode"] == 409 and body["error"] == "changed_retry"
    after = item_of(env, rid)
    assert after["partySize"] == 4 and after["startTime"] == "18:00" and after["tableIds"] == ["table-b"]
    assert [r["reservationId"] for r in slot_rows(env)] == [rid]


def test_a_cancel_during_the_hold_keeps_the_cancellation(env):
    rid, token = booked(env)
    _, hold = pick(env, rid, token, startTime="19:00", tableIds=["table-c"], partySize=5)
    assert guest_cancel(env, rid, token)["statusCode"] == 200
    assert confirm(env, rid, token, hold["holdId"])[1]["error"] == "changed_retry"
    assert item_of(env, rid)["status"] == "cancelled_no_charge"


# --- rules ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("body, status, error", [
    ({}, 400, "nothing to change"),
    ({"partySize": 3}, 400, "nothing to change"),
    ({"tableIds": ["table-c"], "partySize": 1}, 400, "tableIds are not offered online for this party size"),
    ({"date": "2026-12-24"}, 400, "date must not be more than"),
    ({"startTime": "18:10"}, 400, "startTime is not a bookable time for this date"),
    ({"partySize": 9}, 400, "the selected tables seat"),
    ({"bogus": 1}, 400, "unsupported"),
])
def test_the_online_booking_rules_apply(env, body, status, error):
    rid, token = booked(env)
    response, out = pick(env, rid, token, **body)
    assert response["statusCode"] == status and error in out["error"], out
    assert item_of(env, rid)["version"] == 1


def test_only_with_the_manage_token(env):
    rid, _ = booked(env)
    assert pick(env, rid, "x" * 43, partySize=4)[0]["statusCode"] == 404


def test_closed_inside_the_lead_time_and_for_walk_ins_and_cancelled_bookings(env):
    rid, token = booked(env)
    env["clock"].value = START - timedelta(minutes=29)
    assert pick(env, rid, token, partySize=4)[1]["error"] == "change_closed"
    assert body_of(guest_get(env, rid, token))["changeable"] is False
    env["clock"].value = NOW
    assert body_of(guest_get(env, rid, token))["changeable"] is True
    guest_cancel(env, rid, token)
    assert pick(env, rid, token, partySize=4)[1]["error"] == "not_changeable"


def test_the_guest_and_the_restaurant_hear_about_it(env):
    rid, token = booked(env)
    _, hold = pick(env, rid, token, startTime="19:00", tableIds=["table-c"], partySize=5)
    confirm(env, rid, token, hold["holdId"])
    item = item_of(env, rid)
    tenant, location = tenant_row(TENANT_A), location_item(TENANT_A, LOC_A)
    assert messages.guest_sms("changed_by_guest", item, tenant, location, None).endswith(
        "Din ändring är sparad: söndag 20 september kl 19:00, 5 personer.")
    subject, text, _ = messages.guest_email("changed_by_guest", item, tenant, location, "https://x.se/b")
    assert "Din ändring är sparad" in text and "https://x.se/b" in text
    subject, text = messages.staff_email("changed_by_guest", item, tenant, location, None)
    assert subject.startswith("Ändrad bokning 2026-09-20 19:00, 5 personer")
    assert "Tidigare: 2026-09-20 18:00, 3 personer" in text
    en = {**item, "language": "en"}
    assert "Your change is saved" in messages.guest_sms("changed_by_guest", en, tenant, location, None)


# --- the card guarantee ------------------------------------------------------------------------

def test_a_card_on_file_is_restamped_for_the_new_party(g):
    rid, token = confirmed_booking(g, party=3)
    _, hold = pick(g, rid, token, partySize=4)
    assert hold["cardRequired"] is False and hold["fees"]["noShowFee"] == 80000
    assert hold["feeText"] == "Avgift vid uteblivet besök: 800 kr."
    assert confirm(g, rid, token, hold["holdId"])[0]["statusCode"] == 200
    after = item_of(g, rid)
    assert after["guarantee"]["noShowFee"] == 80000 and after["guarantee"]["lateCancelFee"] == 40000
    assert after["stripePaymentMethodId"] == "pm_card"
    entry = after["history"][-1]
    assert (entry["previousNoShowFee"], entry["noShowFee"]) == (60000, 80000)
    assert "800 kr" in messages.guest_sms("changed_by_guest", after, tenant_row(TENANT_A),
                                          location_item(TENANT_A, LOC_A), None)


def test_inside_the_late_cancel_cutoff_a_card_booking_cannot_be_changed(g):
    rid, token = confirmed_booking(g, party=3)
    g["clock"].value = START - timedelta(hours=23)
    response, body = pick(g, rid, token, partySize=2)
    assert response["statusCode"] == 409 and body["error"] == "change_closed"


def _policy(env, **fields):
    policy = {"enabled": True, "minPartySize": 4, "noShowFeePerPerson": 200, "lateCancelFeePerPerson": 100,
              "cancelCutoffHours": 24, **fields}
    env["res"].Table(LOCATION_TABLE).update_item(
        Key={"PK": f"TENANT#{TENANT_A}", "SK": f"LOCATION#{LOC_A}"}, UpdateExpression="SET guarantee = :g",
        ExpressionAttributeValues={":g": {k: Decimal(v) if isinstance(v, int) and not isinstance(v, bool) else v
                                          for k, v in policy.items()}})
    shared_tenant.reset_caches()


def test_growing_past_the_threshold_needs_the_card_before_the_swap(g):
    _policy(g)
    rid, token = booked(g, party=3)
    assert item_of(g, rid)["status"] == "reserved" and "guarantee" not in item_of(g, rid)
    _, hold = pick(g, rid, token, partySize=4)
    assert hold["cardRequired"] is True and hold["fees"]["noShowFee"] == 80000
    assert hold["feeText"] == "Avgift vid uteblivet besök: 800 kr."
    g["stripe"].rid = hold["holdId"]
    g["stripe"].setup_status = "requires_payment_method"

    response, body = confirm(g, rid, token, hold["holdId"])
    assert response["statusCode"] == 202 and body["cardRequired"] is True
    assert body["setup"]["clientSecret"] == "seti_1_secret_abc" and body["setup"]["stripeAccount"] == "acct_roma"
    (setup,) = [c for c in g["stripe"].calls if c["path"] == "/v1/setup_intents"]
    assert setup["params"]["metadata"]["purpose"] == "change"
    assert setup["params"]["metadata"]["changeOf"] == rid
    assert setup["params"]["metadata"]["reservationId"] == hold["holdId"]
    customer = [c for c in g["stripe"].calls if c["path"] == "/v1/customers"][0]
    assert customer["params"]["name"] == "Anna Svensson"
    assert item_of(g, rid)["partySize"] == 3  # nothing changed yet

    assert confirm(g, rid, token, hold["holdId"])[0]["statusCode"] == 202  # card not done yet
    g["stripe"].setup_status = "succeeded"
    response, body = confirm(g, rid, token, hold["holdId"])
    assert response["statusCode"] == 200, body
    after = item_of(g, rid)
    assert after["status"] == "reserved" and after["partySize"] == 4
    assert after["stripePaymentMethodId"] == "pm_card" and after["setupIntentId"] == "seti_1"
    assert after["guarantee"]["noShowFee"] == 80000 and "cardNeeded" not in after
    assert after["guaranteeCard"]["last4"] == "4242"
    assert [h["action"] for h in after["history"][-2:]] == ["guest_changed", "guarantee_confirmed"]
    assert len([c for c in g["stripe"].calls if c["path"] == "/v1/setup_intents"]) == 1


def test_a_time_change_of_a_booking_under_the_threshold_needs_no_card(g):
    _policy(g)
    rid, token = booked(g, party=3)
    _, hold = pick(g, rid, token, startTime="19:00")
    assert hold["cardRequired"] is False
    assert confirm(g, rid, token, hold["holdId"])[0]["statusCode"] == 200


def test_the_webhook_never_swaps_a_change_hold(g):
    from test_guarantee import stripe_event
    _policy(g)
    rid, token = booked(g, party=3)
    _, hold = pick(g, rid, token, partySize=4)
    g["stripe"].rid = hold["holdId"]
    confirm(g, rid, token, hold["holdId"])
    webhook = load("stripe-webhook", "res_webhook_change")
    result = webhook._setup_succeeded(  # noqa: SLF001
        stripe_event("setup_intent.succeeded", {})["data"]["object"] | {
            "id": "seti_1", "status": "succeeded", "customer": "cus_1", "payment_method": "pm_card",
            "metadata": {"reservationId": hold["holdId"], "locationId": LOC_A, "purpose": "change"}},
        "acct_roma", NOW)
    assert result == "ignored" and item_of(g, rid)["partySize"] == 3


def test_two_picks_of_one_booking_at_once_leave_one_hold(env, monkeypatch):
    """Both read the same (no) previous hold: the pointer is written only
    over it, so the second loses and its table rows roll back."""
    rid, token = booked(env)
    real = shared_r.transact
    state = {"raced": False}

    def other_first(items):
        if not state["raced"]:
            state["raced"] = True
            monkeypatch.setattr(shared_r, "transact", real)
            # Another day: no shared table lock, only the booking's pointer.
            other = pick(env, rid, token, date=NEXT_DAY, startTime="19:00", tableIds=["table-c"], partySize=5)
            assert other[0]["statusCode"] == 201
        return real(items)

    monkeypatch.setattr(shared_r, "transact", other_first)
    response, body = pick(env, rid, token, startTime="19:00", tableIds=["table-c"], partySize=5)
    assert response["statusCode"] == 409 and body["error"] == "changed_retry"
    held = item_of(env, rid)["changeHold"]["holdId"]
    assert item_of(env, held)["date"] == NEXT_DAY
    assert "table-c" in free_tables_at(env, "19:00") and slot_rows(env) == [
        r for r in slot_rows(env) if r["reservationId"] == rid]
    assert len(markers(env)) == 1
