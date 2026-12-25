"""Bookings that run past midnight: a place open 18:00 to 02:00 offers 22:30,
23:00 and 23:30, shows their real end, and keeps the table after midnight
against a new booking under either date (docs/RESERVATIONS.md "Past midnight")."""

import random
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from boto3.dynamodb.conditions import Key

from error_body import err
from shared import availability, calendar_invite, guarantee, messages, table_orders
from shared import reservations as shared_r
from test_guest_change import booked, confirm, item_of, let_go, options, pick, slot_rows
from test_last_start_before_midnight import open_hours
from test_reservations import (DAY, LOC_A, OCCUPANCY_TABLE, RESERVATION_TABLE, SNAPSHOT_TABLE, STAFF_A,  # noqa: F401
                               body_of, edit, env, event, free_tables_at, guest_booking, guest_cancel,
                               load, set_location, set_status, staff_booking, stored_item, table_element,
                               without_table_orders)
from tenant_support import STAFF_A_SUB, USER_TABLE_DEFAULT

NEXT = "2026-09-21"
STOCKHOLM_SUMMER = timezone(timedelta(hours=2))


@pytest.fixture
def late(env):
    """Open 18:00 to 02:00 every day, 2 hour bookings."""
    open_hours(env, "18:00", "02:00")
    return env


def local(day, hour, minute=0):
    return datetime.fromisoformat(day).replace(hour=hour, minute=minute, tzinfo=STOCKHOLM_SUMMER)


def slots_of(env, day=DAY, **query):
    response = env["m"]["avail"].handler(
        {"requestContext": {"http": {"method": "GET"}}, "pathParameters": {"locationId": LOC_A},
         "queryStringParameters": {"date": day, **query}}, None)
    assert response["statusCode"] == 200, response
    return {s["startTime"]: s for s in body_of(response)["slots"]}


def keys(env, *days):
    return [row["SK"] for day in days or (DAY, NEXT) for row in slot_rows(env, day)]


def lock_versions(env):
    rows = env["res"].Table(OCCUPANCY_TABLE).query(
        KeyConditionExpression=Key("PK").eq(f"LOCATION#{LOC_A}") & Key("SK").begins_with("LOCK#"))["Items"]
    return {row["SK"]: int(row["version"]) for row in rows}


def book(env, start, day=DAY, tables=("table-b",), party=3, **extra):
    return guest_booking(env, start=start, tables=tables, party=party, date=day, **extra)


# --- what is offered ---------------------------------------------------------------------------

def test_the_evening_offers_its_last_starts_with_their_real_end(late):
    slots = slots_of(late)
    assert [(t, s["endTime"], s["durationMinutes"]) for t, s in slots.items()][-4:] == [
        ("22:00", "23:59", 119), ("22:30", "00:30", 120), ("23:00", "01:00", 120), ("23:30", "01:30", 120)]
    assert slots_of(late, partySize="3")["23:30"]["endTime"] == "01:30"
    # After midnight the start belongs to the next date, once, with the same closing.
    assert list(slots_of(late, NEXT))[0] == "00:00" and "00:30" not in slots_of(late, NEXT)


@pytest.mark.parametrize("closes, last", [("00:00", "22:00"), ("01:00", "23:00"), ("00:30", "22:30"), ("23:59", "21:30")])
def test_the_whole_booking_fits_before_closing(env, closes, last):
    open_hours(env, "18:00", closes)
    assert list(slots_of(env))[-1] == last


def test_the_closed_day_after_keeps_the_hours_of_the_evening(late):
    set_location(late, specialDays=[{"date": NEXT, "kind": "closed"}])
    assert "23:30" in slots_of(late) and list(slots_of(late, NEXT)) == ["00:00"]


def test_a_fully_booked_period_after_midnight_binds_guests_not_staff(late):
    set_location(late, specialDays=[
        {"date": NEXT, "kind": "closed_hours", "intervals": [{"opensAt": "00:00", "closesAt": "01:00"}]}])
    online, staff = slots_of(late), slots_of(late, staff="true")
    assert "22:00" in online and not {"22:30", "23:00", "23:30"} & set(online)
    assert {"22:30", "23:00", "23:30"} <= set(staff)
    assert book(late, "22:30")["statusCode"] == 400


# --- the table is kept on both dates ------------------------------------------------------------

def test_a_booking_past_midnight_keeps_its_table_under_both_dates(late):
    rid, _ = booked(late, start="22:30")
    item = stored_item(late, rid)
    assert (item["date"], item["startTime"], item["endTime"]) == (DAY, "22:30", "00:30")
    assert (item["bookedFor"], item["endsAt"]) == ("2026-09-20T20:30:00Z", "2026-09-20T22:30:00Z")
    assert keys(late) == [f"SLOT#{DAY}#22:30-23:59#table-b", f"SLOT#{NEXT}#00:00-00:30#table-b"]
    assert lock_versions(late) == {f"LOCK#{DAY}#table-b": 1, f"LOCK#{NEXT}#table-b": 1}
    for start in ("21:00", "22:00", "22:30", "23:30"):
        assert free_tables_at(late, start) == ["table-a", "table-c"], start
    assert "table-b" in free_tables_at(late, "20:30")
    assert free_tables_at(late, "00:00", day=NEXT) == ["table-a", "table-c"]
    assert book(late, "00:00", NEXT)["statusCode"] == 409
    assert "table-b" in free_tables_at(late, "18:00", day=NEXT)


def test_a_booking_after_midnight_blocks_the_evening_before(late):
    assert book(late, "00:00", NEXT)["statusCode"] == 201
    assert "table-b" in free_tables_at(late, "22:00")  # to midnight
    for start in ("22:30", "23:00", "23:30"):
        assert free_tables_at(late, start) == ["table-a", "table-c"], start
        assert book(late, start)["statusCode"] == 409


def test_a_booking_to_midnight_leaves_the_next_date_alone(late):
    booked(late, start="22:00")
    assert keys(late) == [f"SLOT#{DAY}#22:00-23:59#table-b"]
    assert list(lock_versions(late)) == [f"LOCK#{DAY}#table-b"]
    assert book(late, "00:00", NEXT)["statusCode"] == 201


# --- races between the two dates ----------------------------------------------------------------

def race(env, monkeypatch, first, second):
    """``second`` runs entirely between the first one's check and its commit."""
    real, results = shared_r.transact, []

    def interleaved(items):
        monkeypatch.setattr(shared_r, "transact", real)
        results.append(second())
        return real(items)

    monkeypatch.setattr(shared_r, "transact", interleaved)
    results.insert(0, first())
    monkeypatch.setattr(shared_r, "transact", real)
    return [x["statusCode"] for x in results]


def no_overlaps(env):
    """Every live row of a table, on one time line, never overlaps another booking's."""
    rows = []
    for row in slot_rows(env, DAY) + slot_rows(env, NEXT):
        got = availability.validate_occupancy(row, LOC_A, DAY)
        rows.append((got["tableId"], got["startMinute"], got["endMinute"], row["reservationId"]))
    for a in rows:
        for b in rows:
            assert a[0] != b[0] or a[3] == b[3] or a[2] <= b[1] or b[2] <= a[1], (a, b)
    return rows


STARTS = [(DAY, "22:30"), (DAY, "23:30"), (NEXT, "00:00")]


@pytest.mark.parametrize("one", STARTS)
@pytest.mark.parametrize("two", STARTS)
def test_two_bookings_on_either_side_of_midnight_never_both_win(late, monkeypatch, one, two):
    codes = race(late, monkeypatch, lambda: book(late, one[1], one[0]),
                 lambda: book(late, two[1], two[0], email="b@example.se", phone="070-222 33 44"))
    assert sorted(codes) == [201, 409]
    assert len({rid for *_, rid in no_overlaps(late)}) == 1


def test_two_different_tables_across_midnight_both_win(late, monkeypatch):
    codes = race(late, monkeypatch, lambda: book(late, "23:00"),
                 lambda: book(late, "00:00", NEXT, tables=("table-c",), party=4))
    assert codes == [201, 201]


def test_a_hold_and_a_staff_booking_race_across_midnight(late, monkeypatch):
    def hold():
        return late["m"]["create"].handler(event("POST", "/locations/{locationId}/holds", body={
            "date": DAY, "startTime": "23:00", "tableIds": ["table-b"], "partySize": 3}), None)
    codes = race(late, monkeypatch, hold, lambda: staff_booking(late, date=NEXT, startTime="00:00"))
    assert codes == [409, 201]
    no_overlaps(late)


def test_an_extension_past_midnight_races_a_booking_after_it(late, monkeypatch):
    rid, _ = booked(late, start="22:00")
    codes = race(late, monkeypatch, lambda: edit(late, rid, {"endTime": "00:30"}),
                 lambda: staff_booking(late, date=NEXT, startTime="00:00"))
    assert codes == [409, 201]
    assert stored_item(late, rid)["endTime"] == "23:59"
    no_overlaps(late)


def test_a_move_races_a_booking_after_midnight(late, monkeypatch):
    rid, _ = booked(late, start="19:00")
    codes = race(late, monkeypatch, lambda: edit(late, rid, {"startTime": "23:30"}),
                 lambda: staff_booking(late, date=NEXT, startTime="00:00"))
    assert codes == [409, 201]
    assert keys(late, DAY) == [f"SLOT#{DAY}#19:00-21:00#table-b"]


@pytest.mark.parametrize("seed", range(4))
def test_any_order_of_changes_keeps_rows_and_bookings_in_step(late, monkeypatch, seed):
    """Bookings, moves, extensions, table swaps and cancels around midnight, some
    of them between another one's check and its commit: no table is ever double-booked
    and the slot rows are exactly those of the live bookings."""
    pick_one, real, made, codes = random.Random(seed).choice, shared_r.transact, [], []
    starts = [(DAY, t) for t in ("21:00", "21:30", "22:00", "22:30", "23:00", "23:30")] + [(NEXT, "00:00")]
    ends = ("22:45", "23:59", "00:00", "00:15", "00:45", "01:30", "02:00")

    def change():
        kind = pick_one(("book", "book", "cancel", "move", "extend", "table")) if made else "book"
        day, start = pick_one(starts)
        rid, table_ids = made and pick_one(made), [pick_one(("table-a", "table-b", "table-c"))]
        if kind == "book":
            response = staff_booking(late, date=day, startTime=start, tableIds=table_ids, partySize=2)
            if response["statusCode"] == 201:
                made.append(body_of(response)["reservationId"])
        elif kind == "cancel":
            response = set_status(late, rid, "cancelled")
        else:
            response = edit(late, rid, {"move": {"date": day, "startTime": start}, "table": {"tableIds": table_ids},
                                        "extend": {"endTime": pick_one(ends), "overrideRule": True}}[kind])
        assert response["statusCode"] < 500, (kind, response)
        codes.append((kind, response["statusCode"]))

    def interleaved(items):
        monkeypatch.setattr(shared_r, "transact", real)
        change()
        return real(items)

    for _ in range(40):
        monkeypatch.setattr(shared_r, "transact", pick_one((real, real, interleaved)))
        change()
        monkeypatch.setattr(shared_r, "transact", real)
        no_overlaps(late)
        live = [x for x in (shared_r.load(LOC_A, rid) for rid in made) if x["status"] == "reserved"]
        assert {(x["SK"], x["reservationId"]) for x in slot_rows(late) + slot_rows(late, NEXT)} == {
            (shared_r.slot_key(LOC_A, *row)["SK"], x["reservationId"]) for x in live for row in shared_r.item_rows(x)}
    assert {("book", 201), ("book", 409), ("move", 200), ("extend", 200)} <= set(codes)


# --- giving the table back -----------------------------------------------------------------------

def test_a_cancel_frees_both_dates(late):
    rid, token = booked(late, start="23:00")
    assert guest_cancel(late, rid, token)["statusCode"] == 200
    assert keys(late) == []
    assert "table-b" in free_tables_at(late, "00:00", day=NEXT) and "table-b" in free_tables_at(late, "23:00")


def test_a_late_guest_arrives_after_midnight_leaves_and_comes_back(late):
    without_table_orders(late)
    rid, _ = booked(late, start="23:00")
    late["clock"].value = local(NEXT, 0, 10)
    assert set_status(late, rid, "arrived")["statusCode"] == 200
    assert set_status(late, rid, "left")["statusCode"] == 200
    assert keys(late) == []
    assert set_status(late, rid, "arrived")["statusCode"] == 200
    assert len(keys(late)) == 2
    # Given away for the rest of the night: no way back.
    assert set_status(late, rid, "left")["statusCode"] == 200
    walk_in = staff_booking(late, date=NEXT, startTime="00:10", source="walk_in")
    assert walk_in["statusCode"] == 201, walk_in
    assert set_status(late, rid, "arrived")["statusCode"] == 409


def test_a_no_show_after_midnight_and_the_guest_who_came_after_all(late):
    rid, _ = booked(late, start="23:30")
    late["clock"].value = local(DAY, 23, 40)
    assert body_of(set_status(late, rid, "no_show"))  # inside the grace period
    assert stored_item(late, rid)["status"] == "reserved"
    late["clock"].value = local(NEXT, 0, 20)
    assert set_status(late, rid, "no_show")["statusCode"] == 200
    assert keys(late) == []
    late["clock"].value = local(NEXT, 1, 0)
    assert set_status(late, rid, "arrived")["statusCode"] == 200
    assert len(keys(late)) == 2


def test_an_expired_hold_frees_both_dates_and_half_of_it_may_be_taken_over(late):
    response = late["m"]["create"].handler(event("POST", "/locations/{locationId}/holds", body={
        "date": DAY, "startTime": "23:00", "tableIds": ["table-b"], "partySize": 3}), None)
    hold = body_of(response)
    assert hold["endTime"] == "01:00" and all("holdExpiresAt" in x for x in slot_rows(late) + slot_rows(late, NEXT))
    assert "table-b" not in free_tables_at(late, "00:00", day=NEXT)
    late["clock"].value += timedelta(minutes=16)
    assert "table-b" in free_tables_at(late, "00:00", day=NEXT)
    assert book(late, "00:00", NEXT)["statusCode"] == 201
    shared_r.transact(guarantee.expire_items(shared_r.load(LOC_A, hold["holdId"]), late["clock"].value))
    assert keys(late) == [f"SLOT#{NEXT}#00:00-02:00#table-b"]


def test_a_hold_becomes_the_booking_on_both_dates(late):
    hold = body_of(late["m"]["create"].handler(event("POST", "/locations/{locationId}/holds", body={
        "date": DAY, "startTime": "23:00", "tableIds": ["table-b"], "partySize": 3}), None))
    response = late["m"]["create"].handler(event(
        "POST", "/locations/{locationId}/reservations", headers={"X-Manage-Token": hold["manageToken"]},
        body={"date": DAY, "startTime": "23:00", "tableIds": ["table-b"], "partySize": 3, "name": "Anna",
              "email": "a@example.se", "phone": "070-123 45 67", "acceptTerms": True, "holdId": hold["holdId"]}), None)
    assert response["statusCode"] == 201, response
    late["clock"].value += timedelta(hours=1)
    rows = slot_rows(late) + slot_rows(late, NEXT)
    assert len(rows) == 2 and not any("holdExpiresAt" in x for x in rows)
    assert book(late, "00:00", NEXT)["statusCode"] == 409


# --- changes --------------------------------------------------------------------------------------

def test_staff_change_the_tables_and_party(late):
    rid, _ = booked(late, start="23:00")
    assert edit(late, rid, {"tableIds": ["table-c"], "partySize": 5})["statusCode"] == 200
    assert keys(late) == [f"SLOT#{DAY}#23:00-23:59#table-c", f"SLOT#{NEXT}#00:00-01:00#table-c"]
    # After midnight the booking keeps its own time while it runs, under its own date.
    late["clock"].value = local(NEXT, 0, 15)
    assert edit(late, rid, {"tableIds": ["table-b"], "partySize": 4})["statusCode"] == 200
    assert (stored_item(late, rid)["endTime"], stored_item(late, rid)["date"]) == ("01:00", DAY)
    late["clock"].value = local(NEXT, 1, 5)
    assert edit(late, rid, {"tableIds": ["table-c"]})["statusCode"] == 400


def test_a_seated_guest_past_midnight_changes_table_from_now(late):
    """Bokningar's table change (docs/RESERVATIONS.md): the rest of the night counts, on both dates."""
    without_table_orders(late)
    rid, _ = booked(late, start="23:00")
    late["clock"].value = local(DAY, 23, 5)
    assert set_status(late, rid, "arrived")["statusCode"] == 200
    # Taken after midnight: refused, though it is free until then.
    assert book(late, "00:00", NEXT, tables=("table-c",), email="b@example.se", phone="070-999 88 77")["statusCode"] == 201
    response = edit(late, rid, {"tableIds": ["table-c"]})
    assert response["statusCode"] == 409 and body_of(response) == err("table_taken")
    taken = f"SLOT#{NEXT}#00:00-02:00#table-c"
    assert edit(late, rid, {"tableIds": ["table-a"], "partySize": 2})["statusCode"] == 200
    assert keys(late) == [f"SLOT#{DAY}#23:00-23:59#table-a", f"SLOT#{NEXT}#00:00-01:00#table-a", taken]
    # Still seated after midnight, and past the end.
    late["clock"].value = local(NEXT, 0, 15)
    assert edit(late, rid, {"tableIds": ["table-b"]})["statusCode"] == 200
    assert keys(late) == [f"SLOT#{DAY}#23:00-23:59#table-b", f"SLOT#{NEXT}#00:00-01:00#table-b", taken]
    late["clock"].value = local(NEXT, 1, 10)
    assert edit(late, rid, {"tableIds": ["table-a"]})["statusCode"] == 200
    assert (stored_item(late, rid)["date"], stored_item(late, rid)["endTime"]) == (DAY, "01:00")


def test_a_move_over_midnight_and_back(late):
    rid, _ = booked(late, start="23:00")
    assert edit(late, rid, {"date": NEXT, "startTime": "00:00"})["statusCode"] == 200
    assert keys(late) == [f"SLOT#{NEXT}#00:00-02:00#table-b"]
    assert edit(late, rid, {"date": DAY, "startTime": "23:30"})["statusCode"] == 200
    assert keys(late) == [f"SLOT#{DAY}#23:30-23:59#table-b", f"SLOT#{NEXT}#00:00-01:30#table-b"]
    assert edit(late, rid, {"startTime": "18:00"})["statusCode"] == 200
    assert keys(late) == [f"SLOT#{DAY}#18:00-20:00#table-b"]


def test_a_move_that_shares_the_row_after_midnight(late):
    """23:00 with one hour and 22:00 with two and a half: the same end."""
    open_hours(late, "18:00", "02:00", windows=[{
        "id": "w", "name": "Sent", "weekdays": ["sunday"], "startTime": "23:00", "endTime": "23:30",
        "durationMinutes": Decimal(90), "priority": Decimal(0),
        "extension": {"allowed": False, "maxMinutes": Decimal(0)}}])
    rid, token = booked(late, start="22:30")
    assert edit(late, rid, {"startTime": "23:00"})["statusCode"] == 200
    assert keys(late) == [f"SLOT#{DAY}#23:00-23:59#table-b", f"SLOT#{NEXT}#00:00-00:30#table-b"]
    response, hold = pick(late, rid, token, startTime="22:30")
    assert response["statusCode"] == 201, response
    answer, _ = confirm(late, rid, token, hold["holdId"])
    assert answer["statusCode"] == 200, answer
    assert keys(late) == [f"SLOT#{DAY}#22:30-23:59#table-b", f"SLOT#{NEXT}#00:00-00:30#table-b"]
    assert {x["reservationId"] for x in slot_rows(late) + slot_rows(late, NEXT)} == {rid}
    assert not any("holdExpiresAt" in x for x in slot_rows(late) + slot_rows(late, NEXT))


def test_the_guest_changes_to_a_time_past_midnight(late):
    rid, token = booked(late, start="19:00")
    _, view = options(late, rid, token)
    assert {s["startTime"] for s in view["slots"]} >= {"22:30", "23:00", "23:30"}
    _, hold = pick(late, rid, token, startTime="23:30")
    assert hold["endTime"] == "01:30" and hold["durationMinutes"] == 120
    assert book(late, "00:00", NEXT)["statusCode"] == 409
    assert let_go(late, rid, token, hold["holdId"])[0]["statusCode"] == 200
    assert keys(late) == [f"SLOT#{DAY}#19:00-21:00#table-b"]
    _, hold = pick(late, rid, token, startTime="23:30")
    assert confirm(late, rid, token, hold["holdId"])[0]["statusCode"] == 200
    assert (item_of(late, rid)["date"], item_of(late, rid)["endTime"]) == (DAY, "01:30")
    assert keys(late) == [f"SLOT#{DAY}#23:30-23:59#table-b", f"SLOT#{NEXT}#00:00-01:30#table-b"]


def test_an_end_is_extended_and_shortened_across_midnight(late):
    rid, _ = booked(late, start="22:00")
    for end, extended in (("00:30", 30), ("01:00", 60), ("00:15", 15), ("23:30", 0), ("00:00", 0)):
        response = edit(late, rid, {"endTime": end})
        assert response["statusCode"] == 200, response
        item = stored_item(late, rid)
        assert (item["endTime"], item["extendedMinutes"]) == ("23:59" if end == "00:00" else end, extended)
        assert len(keys(late)) == (2 if end in ("00:30", "01:00", "00:15") else 1)
    refused = edit(late, rid, {"endTime": "02:15", "overrideRule": True})
    assert refused["statusCode"] == 409 and body_of(refused) == err("after_closing")
    assert edit(late, rid, {"endTime": "02:00", "overrideRule": True})["statusCode"] == 200
    assert stored_item(late, rid)["endsAt"] == "2026-09-21T00:00:00Z"


def test_a_place_that_closes_at_midnight_never_extends_past_it(env):
    open_hours(env, "17:00", "00:00")
    rid, _ = booked(env, start="22:00")
    assert edit(env, rid, {"endTime": "00:15", "overrideRule": True})["statusCode"] == 409


def test_an_extension_stops_at_a_window_after_midnight(late):
    open_hours(late, "18:00", "02:00", windows=[{
        "id": "w", "name": "Natt", "weekdays": ["monday"], "startTime": "00:00", "endTime": "02:00",
        "durationMinutes": Decimal(60), "priority": Decimal(0),
        "extension": {"allowed": False, "maxMinutes": Decimal(0)}}])
    rid, _ = booked(late, start="22:00")
    assert edit(late, rid, {"endTime": "00:30"})["statusCode"] == 409
    assert edit(late, rid, {"endTime": "00:30", "overrideRule": True})["statusCode"] == 200


# --- bookings stored before this -------------------------------------------------------------------

def old_booking(env, status="reserved", **extra):
    """A 22:30 booking as the release before stored it: cut at 23:59, one row, no lock on the next date."""
    rid, token = booked(env, start="22:00")
    item = {**stored_item(env, rid), "startTime": "22:30", "endTime": "23:59", "bookedFor": "2026-09-20T20:30:00Z",
            "endsAt": "2026-09-20T21:59:00Z", "status": status, **extra}
    env["res"].Table(RESERVATION_TABLE).put_item(Item=item)
    occupancy = env["res"].Table(OCCUPANCY_TABLE)
    row = slot_rows(env)[0]
    occupancy.delete_item(Key={"PK": row["PK"], "SK": row["SK"]})
    occupancy.put_item(Item={**row, "SK": f"SLOT#{DAY}#22:30-23:59#table-b"})
    return rid, token


def test_an_old_booking_stays_as_it_is(late):
    rid, token = old_booking(late)
    assert "table-b" in free_tables_at(late, "00:00", day=NEXT)
    assert edit(late, rid, {"partySize": 4, "tableIds": ["table-c"]})["statusCode"] == 200
    assert (stored_item(late, rid)["startTime"], stored_item(late, rid)["endTime"]) == ("22:30", "23:59")
    assert keys(late) == [f"SLOT#{DAY}#22:30-23:59#table-c"]
    assert guest_cancel(late, rid, token)["statusCode"] == 200
    assert keys(late) == []


def test_an_old_booking_is_extended_past_midnight_only_when_the_table_is_free(late):
    rid, _ = old_booking(late)
    assert edit(late, rid, {"endTime": "00:30"})["statusCode"] == 200  # its own rule's two hours
    assert keys(late) == [f"SLOT#{DAY}#22:30-23:59#table-b", f"SLOT#{NEXT}#00:00-00:30#table-b"]
    assert edit(late, rid, {"endTime": "23:59"})["statusCode"] == 200
    assert book(late, "00:00", NEXT)["statusCode"] == 201
    assert edit(late, rid, {"endTime": "00:30"})["statusCode"] == 409


# --- drop-ins ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("closes, end", [("02:00", "01:10"), ("23:00", "23:59"), ("00:00", "23:59")])
def test_a_drop_in_passes_midnight_only_when_the_evening_does(env, closes, end):
    open_hours(env, "18:00", closes)
    env["clock"].value = local(DAY, 23, 12)
    slot = slots_of(env, walkIn="true")["23:10"]
    assert slot["endTime"] == end
    response = staff_booking(env, startTime="23:10", source="walk_in")
    assert response["statusCode"] == 201, response
    assert len(keys(env)) == (2 if end == "01:10" else 1)


def test_a_drop_in_is_extended_through_the_night_but_not_around_the_clock(late):
    late["clock"].value = local(DAY, 23, 12)
    rid = body_of(staff_booking(late, startTime="23:10", source="walk_in"))["reservationId"]
    assert edit(late, rid, {"endTime": "02:30", "overrideRule": True})["statusCode"] == 200
    assert edit(late, rid, {"endTime": "22:00", "overrideRule": True})["statusCode"] == 409


# --- the nights the clocks change -------------------------------------------------------------------------

@pytest.mark.parametrize("day, now", [
    ("2026-10-24", datetime(2026, 10, 10, 12, tzinfo=timezone.utc)),  # 03:00 becomes 02:00
    ("2027-03-27", datetime(2027, 3, 15, 12, tzinfo=timezone.utc)),   # 02:00 becomes 03:00
])
def test_the_night_the_clocks_change(late, day, now):
    late["clock"].value = now
    following = availability.next_date(day)
    slots = slots_of(late, day)
    assert [(t, slots[t]["endTime"]) for t in ("22:30", "23:00", "23:30")] == [
        ("22:30", "00:30"), ("23:00", "01:00"), ("23:30", "01:30")]
    # 02:00 is the minute the clocks change (skipped or repeated): no booking ends there.
    assert "00:00" not in slots_of(late, following)
    response = book(late, "23:30", day)
    assert response["statusCode"] == 201, response
    item = stored_item(late, body_of(response)["reservationId"], day=day)
    length = shared_r.parse_iso(item["endsAt"]) - shared_r.parse_iso(item["bookedFor"])
    assert length == timedelta(hours=2)
    assert [x["SK"] for x in slot_rows(late, following)] == [f"SLOT#{following}#00:00-01:30#table-b"]
    rid = body_of(book(late, "22:00", day, tables=("table-a",), party=2, email="x@example.se",
                       phone="070-999 88 77"))["reservationId"]
    assert edit(late, rid, {"endTime": "01:00"})["statusCode"] == 200
    assert edit(late, rid, {"endTime": "02:00", "overrideRule": True})["statusCode"] == 400


def test_a_booking_across_the_change_itself_is_not_offered(env):
    open_hours(env, "18:00", "05:00")
    for now, day in ((datetime(2026, 10, 10, 12, tzinfo=timezone.utc), "2026-10-25"),
                     (datetime(2027, 3, 15, 12, tzinfo=timezone.utc), "2027-03-28")):
        env["clock"].value = now
        night = {t: s["endTime"] for t, s in slots_of(env, day).items() if t < "05:00"}
        assert "01:30" not in night and night["03:00"] == "05:00"


# --- a new floor plan at midnight -----------------------------------------------------------------------------

def schedule_plan(env, tables, cutover="2026-09-20T22:00:00Z"):
    """Version 2 takes over at local midnight after DAY."""
    snap = env["res"].Table(SNAPSHOT_TABLE)
    pk = f"LOCATION#{LOC_A}"
    current = snap.get_item(Key={"PK": pk, "SK": "LAYOUT#v1"})["Item"]
    snap.put_item(Item={**current, "effectiveTo": cutover, "expiresAt": cutover})
    snap.put_item(Item={**current, "SK": "LAYOUT#v2", "version": Decimal(2), "isCurrent": False,
                        "effectiveFrom": cutover, "effectiveTo": None, "expiresAt": None,
                        "createdAt": "2026-08-29T09:00:00Z",
                        "elements": [table_element(t, s) for t, s in tables]})
    token = availability._activation_token(LOC_A, 1, 2, 1, cutover)
    name = availability._schedule_name(token)
    snap.put_item(Item={
        "PK": pk, "SK": "LAYOUT#ACTIVATION", "recordType": "layoutActivationState", "currentVersion": Decimal(1),
        "revision": Decimal(2), "updatedBy": "owner", "updatedAt": "2026-09-01T10:00:00Z", "pendingVersion": Decimal(2),
        "pendingStatus": "scheduled", "activationToken": token, "cutoverAt": cutover, "scheduleName": name,
        "scheduleArn": f"arn:aws:scheduler:eu-north-1:123456789012:schedule/default/{name}"})


def test_the_last_evening_of_a_floor_plan_books_tables_both_plans_have(late):
    schedule_plan(late, (("table-b", "4"), ("table-new", "4")))
    assert free_tables_at(late, "22:00") == ["table-a", "table-b", "table-c"]
    slot = slots_of(late)["23:00"]
    assert slot["layoutVersion"] == 1 and [t["tableId"] for t in slot["tables"]] == ["table-b"]
    assert book(late, "23:00")["statusCode"] == 201
    assert free_tables_at(late, "00:00", day=NEXT) == ["table-new"]


def test_a_drop_in_is_still_seated_when_tonight_has_the_last_of_the_tables(late):
    schedule_plan(late, (("table-new", "4"),))
    late["clock"].value = local(DAY, 23, 12)
    slot = slots_of(late, walkIn="true")["23:10"]
    assert slot["endTime"] == "23:59" and len(slot["tables"]) == 3


# --- manual blocks -----------------------------------------------------------------------------------------------

@pytest.fixture
def blocks(late, monkeypatch):
    late["res"].Table(USER_TABLE_DEFAULT).update_item(  # block-table checks the profile's own sub
        Key={"PK": f"USER#{STAFF_A_SUB}", "SK": "PROFILE"}, UpdateExpression="SET cognitoSub = :s",
        ExpressionAttributeValues={":s": STAFF_A_SUB})
    app = load("block-table", "midnight_block")
    monkeypatch.setattr(app, "_utc_now", late["clock"])

    def call(start, day=DAY, blocked=True):
        e = event("POST", "/locations/{locationId}/tables/{tableId}/block", staff=STAFF_A,
                  body={"date": day, "startTime": start, "blocked": blocked})
        e["pathParameters"]["tableId"] = "table-b"
        return app.handler(e, None)
    return call


def test_a_block_past_midnight_holds_and_frees_both_dates(late, blocks):
    response = blocks("23:00")
    assert response["statusCode"] == 201, response
    assert body_of(response)["endTime"] == "01:00"
    assert blocks("23:00")["statusCode"] == 200  # asked twice
    assert keys(late) == [f"SLOT#{DAY}#23:00-23:59#table-b", f"SLOT#{NEXT}#00:00-01:00#table-b"]
    assert book(late, "00:00", NEXT)["statusCode"] == 409
    unavailable = {x["tableId"]: x["reason"] for x in slots_of(late, NEXT, partySize="3")["00:00"]["unavailable"]}
    assert unavailable["table-b"] == "blocked"
    assert blocks("23:00", blocked=False)["statusCode"] == 204
    assert keys(late) == []


def test_a_block_is_never_left_half(late, blocks):
    assert blocks("23:00")["statusCode"] == 201
    assert blocks("00:00", NEXT, blocked=False)["statusCode"] == 204  # its half after midnight
    assert keys(late) == []


def test_a_block_whose_other_half_is_gone_can_still_be_removed(late, blocks):
    assert blocks("23:00")["statusCode"] == 201
    late["res"].Table(OCCUPANCY_TABLE).delete_item(
        Key={"PK": f"LOCATION#{LOC_A}", "SK": f"SLOT#{NEXT}#00:00-01:00#table-b"})
    assert blocks("23:00", blocked=False)["statusCode"] == 204
    assert keys(late) == []


def test_a_block_and_a_booking_across_midnight(late, blocks):
    assert book(late, "00:00", NEXT)["statusCode"] == 201
    assert blocks("23:00")["statusCode"] == 409
    assert blocks("22:00")["statusCode"] == 201


# --- what people read --------------------------------------------------------------------------------------------------

def test_messages_and_calendar_show_the_real_end(late):
    rid, _ = booked(late, start="22:30")
    item = stored_item(late, rid)
    assert messages._times(item) == "22:30-00:30"
    assert messages._times({"startTime": "22:00", "endTime": "23:59"}) == "22:00-00:00"
    start, end = calendar_invite.times({**item, "bookedFor": None})  # from the clock times alone
    assert (start, end) == calendar_invite.times(item) and end - start == timedelta(hours=2)


def test_the_table_map_keeps_last_evenings_guest_after_midnight(late):
    rid, _ = booked(late, start="23:00")
    item = stored_item(late, rid)
    now = local(NEXT, 0, 20)
    guests = table_orders.guests_by_table([item], now, {"timezone": "Europe/Stockholm"})
    assert guests["table-b"]["endsAt"] == "2026-09-20T23:00:00Z" and guests["table-b"]["endTime"] == "01:00"
    assert not table_orders.guests_by_table([item], local(NEXT, 1, 1), {"timezone": "Europe/Stockholm"})


@pytest.mark.parametrize("day, closes, expected", [
    (DAY, "02:00", "2026-09-21T00:00:00Z"), ("2026-10-24", "02:30", "2026-10-25T00:30:00Z"), (DAY, "00:00", None)])
def test_when_the_evening_closes(day, closes, expected):
    location = {"timezone": "Europe/Stockholm",
                "businessHours": {d: [{"opensAt": "18:00", "closesAt": closes}] for d in
                                  ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")}}
    got = shared_r.evening_closes_at(location, day)
    assert (shared_r.iso(got) if got else None) == expected
