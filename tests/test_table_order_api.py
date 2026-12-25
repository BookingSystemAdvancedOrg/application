"""table-order end to end on moto: every endpoint, idempotent replay (a
double tap or retry never makes a second round or ticket), one open tab per
table, version conflicts, move, close / reopen, staff on their own location
only and the plan feature. The ticket facade (shared/tab_tickets.py) is a
recording fake injected into sys.modules, so this suite runs without it."""

import importlib.util
import json
import sys
import types
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

import shared as shared_pkg
from shared import dynamo as shared_dynamo
from shared import table_orders as t
from shared import tenant as shared_tenant
from tenant_support import (LOC_A, LOC_A2, LOC_B, REGION, TENANT_A, TENANT_B, TENANT_TABLE, features_on,
                            seed_tenancy, tenant_row, with_tenant_claims)

APP = Path(__file__).parents[1] / "functions" / "table-order" / "app.py"
TABLE = "test-table-order"
MENU = "test-menu"
LAYOUT = "test-layout"
RESERVATION = "test-reservation"
SLOTS = "test-slots"
NOW = datetime(2026, 11, 19, 17, 0, tzinfo=timezone.utc)  # 18:00 in Stockholm
TODAY = "2026-11-19"
COLLECTION = "/locations/{locationId}/table-orders"
ITEM = "/locations/{locationId}/table-orders/{proxy+}"


class FakeTickets(types.ModuleType):
    """shared/tab_tickets.py as the contract in docs/TABLE_ORDERS.md says."""

    def __init__(self):
        super().__init__("shared.tab_tickets")
        self.calls = []
        self.fail = False
        self.states = {}
        self.no_printer = False

    def menu_view(self, location_id, items, categories):
        return {"categories": categories,
                "items": [{"menuItemId": i["menuItemId"], "name": i["name"], "price": int(i["price"] * 100)}
                          for i in items],
                "stations": [{"stationId": "kok", "name": "Kök", "kind": "kok", "printers": 1}]}

    def resolve_item(self, location_id, line, config=None):
        if line.get("alcohol") or line.get("category") in ("drinks", "beer"):
            return "bar", "Bar"
        return "kok", "Kök"

    def _dispatch(self, kind, tenant_id, location_id, tab, round_, now):
        self.calls.append((kind, tab["tabId"], int(round_["round"]), list(round_["itemIds"])))
        if self.fail:
            raise RuntimeError("printer table down")
        stations = sorted({i["stationId"] for i in tab["items"] if i["itemId"] in round_["itemIds"]} or {"kok"})
        out = [{"stationId": s, "stationName": "Bar" if s == "bar" else "Kök", "printers": 1,
                "fallback": s == "bar" and self.no_printer} for s in stations]
        warnings = [{"code": "station_no_printer", "stationId": "bar"}] if self.no_printer and "bar" in stations else []
        return {"stations": out, "warnings": warnings}

    def dispatch_round(self, *args):
        return self._dispatch("round", *args)

    def dispatch_void(self, *args):
        return self._dispatch("void", *args)

    def dispatch_move(self, *args):
        return self._dispatch("move", *args)

    def round_ticket_states(self, location_id, tab_id):
        return self.states.get(tab_id, {})


def _pk_sk(name):
    return dict(TableName=name, BillingMode="PAY_PER_REQUEST",
                KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
                AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                                      {"AttributeName": "SK", "AttributeType": "S"}])


def dish(dish_id, name, price, category, **extra):
    return {"PK": f"LOCATION#{LOC_A}", "SK": f"MENU#{dish_id}", "menuItemId": dish_id, "name": name,
            "description": "", "price": Decimal(price), "category": category, "active": True, **extra}


def table_el(element_id, floor="f1", **extra):
    return {"elementId": element_id, "type": "table", "floorId": floor, "seats": Decimal(4), "shape": "square",
            "zone": "inside", **extra}


@pytest.fixture
def env(monkeypatch):
    for key, value in {"ENVIRONMENT": "dev", "AWS_ACCESS_KEY_ID": "t", "AWS_SECRET_ACCESS_KEY": "t",
                       "AWS_SESSION_TOKEN": "t", "AWS_DEFAULT_REGION": REGION, "TABLE_ORDER_TABLE_NAME": TABLE,
                       "MENU_TABLE_NAME": MENU, "PUBLISHED_LAYOUT_SNAPSHOT_TABLE_NAME": LAYOUT,
                       "RESERVATION_TABLE_NAME": RESERVATION, "PRINT_TABLE_NAME": "test-print",
                       "USER_TABLE_NAME": "test-user", "SLOT_OCCUPANCY_TABLE_NAME": SLOTS}.items():
        monkeypatch.setenv(key, value)
    clock = {"now": NOW}
    monkeypatch.setattr(t, "now_utc", lambda: clock["now"])
    fake = FakeTickets()
    monkeypatch.setitem(sys.modules, "shared.tab_tickets", fake)
    monkeypatch.setattr(shared_pkg, "tab_tickets", fake, raising=False)
    with mock_aws():
        shared_dynamo._resource = None
        shared_dynamo._client = None
        seed_tenancy(monkeypatch)
        ddb = boto3.client("dynamodb", region_name=REGION)
        for name in (TABLE, MENU, LAYOUT, RESERVATION, SLOTS):
            ddb.create_table(**_pk_sk(name))
        res = boto3.resource("dynamodb", region_name=REGION)
        menu = res.Table(MENU)
        for item in (dish("cola", "Cola", "45", "drinks"), dish("toast", "Toast Skagen", "145", "starters"),
                     dish("steak", "Oxfilé", "325", "mains", options=[
                         {"name": "Stekgrad", "required": True, "maxChoices": 1,
                          "choices": [{"name": "Medium", "price": Decimal(0)},
                                      {"name": "Rare", "price": Decimal("10")}]}]),
                     dish("cod", "Torskrygg", "295", "mains"), dish("brulee", "Crème brûlée", "95", "desserts"),
                     dish("ipa", "IPA", "89", "beer", alcohol=True), dish("water", "Kranvatten", "0", "drinks"),
                     dish("gone", "Slut", "100", "mains", active=False)):
            menu.put_item(Item=item)
        menu.put_item(Item={"PK": f"LOCATION#{LOC_A}", "SK": "CATEGORIES", "version": 1, "categories": [
            {"categoryId": "starters", "name": "Förrätter"}, {"categoryId": "mains", "name": "Varmrätter"},
            {"categoryId": "desserts", "name": "Efterrätter"}, {"categoryId": "drinks", "name": "Drycker"},
            {"categoryId": "beer", "name": "Öl"}]})
        layout = res.Table(LAYOUT)
        layout.put_item(Item={"PK": f"LOCATION#{LOC_A}", "SK": "LAYOUT#ACTIVATION", "currentVersion": Decimal(1),
                              "recordType": "layoutActivationState"})
        layout.put_item(Item={"PK": f"LOCATION#{LOC_A}", "SK": "LAYOUT#v1", "version": Decimal(1), "elements": [
            {"elementId": "f1", "type": "floor", "name": "Matsal", "level": Decimal(0)},
            table_el("t1"), table_el("t2"), table_el("t3"), table_el("t4", label="Baren")]})
        bookings = res.Table(RESERVATION)
        start = NOW - timedelta(minutes=30)
        bookings.put_item(Item={
            "PK": f"LOCATION#{LOC_A}", "SK": f"RESERVATION#{TODAY}#{'b' * 32}", "reservationId": "b" * 32,
            "locationId": LOC_A, "date": TODAY, "startTime": "17:30", "endTime": "19:30", "status": "arrived",
            "bookedFor": t.iso(start), "endsAt": t.iso(start + timedelta(hours=2)), "tableIds": ["t3"],
            "partySize": Decimal(4), "customerName": "Åsa Öberg"})
        bookings.put_item(Item={"PK": f"LOCATION#{LOC_A}", "SK": f"RID#{'b' * 32}", "date": TODAY})
        # Only a table where a guest has arrived takes a new order: t1, t2 and
        # t4 have a nameless drop-in.
        for table_id, number in (("t1", "1"), ("t2", "2"), ("t4", "4")):
            put_booking(res, number * 32, table_id, name="", party=0)
        spec = importlib.util.spec_from_file_location("table_order_app", APP)
        app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(app)
        yield types.SimpleNamespace(app=app, fake=fake, clock=clock, res=res)
        shared_tenant.reset_caches()


def put_booking(res, reservation_id, table_id, *, status="arrived", name="Bo", party=2, start=None, date=TODAY):
    start = start or NOW - timedelta(minutes=30)
    bookings = res.Table(RESERVATION)
    bookings.put_item(Item={
        "PK": f"LOCATION#{LOC_A}", "SK": f"RESERVATION#{date}#{reservation_id}", "reservationId": reservation_id,
        "locationId": LOC_A, "date": date, "startTime": "17:30", "endTime": "19:30", "status": status,
        "bookedFor": t.iso(start), "endsAt": t.iso(start + timedelta(hours=2)), "tableIds": [table_id],
        "partySize": Decimal(party), "customerName": name})
    bookings.put_item(Item={"PK": f"LOCATION#{LOC_A}", "SK": f"RID#{reservation_id}", "date": date})


def unseat(env, reservation_id, date=TODAY):
    env.res.Table(RESERVATION).delete_item(Key={"PK": f"LOCATION#{LOC_A}", "SK": f"RESERVATION#{date}#{reservation_id}"})


_seq = {"n": 0}


def rid():
    _seq["n"] += 1
    return f"{_seq['n']:032x}"


def call(env, method, proxy=None, body=None, query=None, role="owner_user", location=LOC_A, tenant=TENANT_A):
    params = {"locationId": location, **({"proxy": proxy} if proxy is not None else {})}
    event = {"version": "2.0", "routeKey": f"{method} {ITEM if proxy is not None else COLLECTION}",
             "pathParameters": params, "queryStringParameters": query,
             "body": json.dumps(body) if body is not None else None}
    response = env.app.handler(with_tenant_claims(event, tenant, role), None)
    return response["statusCode"], json.loads(response["body"])


def open_tab(env, table="t1", items=None, **extra):
    body = {"requestId": rid(), "tableId": table, "items": items if items is not None else [
        {"menuItemId": "cola", "quantity": 2}, {"menuItemId": "toast", "quantity": 1},
        {"menuItemId": "steak", "quantity": 2, "options": [{"group": "Stekgrad", "choice": "Rare"}]}], **extra}
    return call(env, "POST", body=body)


# --- open, pacing, replay ---------------------------------------------------------------

def test_open_sends_drinks_and_starters_and_holds_mains(env):
    status, body = open_tab(env)
    assert status == 201
    tab = body["tab"]
    assert tab["tableId"] == "t1" and tab["tableLabel"] == "1" and tab["floorName"] == "Matsal"
    assert {i["name"]: i["state"] for i in tab["items"]} == {"Cola": "sent", "Toast Skagen": "sent",
                                                             "Oxfilé": "held"}
    steak = next(i for i in tab["items"] if i["name"] == "Oxfilé")
    assert steak["unitPrice"] == 33500 and steak["options"] == [{"group": "Stekgrad", "choice": "Rare"}]
    assert tab["referenceTotal"] == 2 * 4500 + 14500 + 2 * 33500
    assert body["round"]["round"] == 1 and body["round"]["dispatched"] is True
    assert {s["stationId"] for s in body["round"]["stations"]} == {"kok", "bar"}
    assert tab["openedByName"] == "Owner" and body["warnings"] == []
    assert env.fake.calls == [("round", tab["tabId"], 1, body["round"]["itemIds"])]
    for hidden in ("tenantId", "ttl", "PK", "openedBy"):
        assert hidden not in tab


def test_a_double_tap_is_one_round_and_one_ticket(env):
    body = {"requestId": rid(), "tableId": "t1", "items": [{"menuItemId": "cola", "quantity": 1}]}
    first = call(env, "POST", body=body)
    second = call(env, "POST", body=body)
    assert first[0] == 201 and second[0] == 200 and second[1]["replayed"] is True
    assert second[1]["tab"]["tabId"] == first[1]["tab"]["tabId"] and len(second[1]["tab"]["rounds"]) == 1
    assert len(env.fake.calls) == 1
    tab_id = first[1]["tab"]["tabId"]
    add = {"requestId": rid(), "items": [{"menuItemId": "ipa", "quantity": 1}]}
    assert call(env, "POST", f"{tab_id}/items", add)[0] == 200
    again = call(env, "POST", f"{tab_id}/items", add)
    assert again[1]["replayed"] is True and len(again[1]["tab"]["rounds"]) == 2 and len(env.fake.calls) == 2


def test_one_open_tab_per_table_and_the_second_waiter_gets_the_tab(env):
    status, first = open_tab(env)
    status, body = open_tab(env, items=[{"menuItemId": "cola", "quantity": 1}])
    assert status == 409 and body["error"] == "table_has_open_order"
    assert body["message"] == "Bord 1 har redan en öppen beställning."
    assert body["tab"]["tabId"] == first["tab"]["tabId"]
    status, body = open_tab(env, table="t4", items=[])
    assert status == 201 and body["round"] is None and body["tab"]["version"] == 1
    status, body = open_tab(env, table="t4", items=[])
    assert body["message"] == "Baren har redan en öppen beställning."


def test_lock_conflict_inside_the_transaction_answers_with_the_tab(env, monkeypatch):
    status, first = open_tab(env)
    monkeypatch.setattr(env.app, "_open_conflict",
                        lambda *a, _calls=[]: None if not _calls.append(1) and len(_calls) == 1
                        else t.TabError("table_has_open_order", tab={"tabId": first["tab"]["tabId"]}))
    status, body = open_tab(env)
    assert status == 409 and body["tab"]["tabId"] == first["tab"]["tabId"]


def test_guest_and_covers_come_from_the_arrived_booking(env):
    status, body = open_tab(env, table="t3", items=[])
    tab = body["tab"]
    assert tab["guestName"] == "Åsa Öberg" and tab["covers"] == 4 and tab["reservationId"] == "b" * 32
    status, body = open_tab(env, table="t2", items=[], guestName="Walk in", covers=2)
    assert body["tab"]["guestName"] == "Walk in" and body["tab"]["reservationId"] == "2" * 32
    status, body = open_tab(env, table="t1", items=[], reservationId="c" * 32)
    assert status == 409 and body["error"] == "booking_not_found"


# --- only where a guest has arrived -----------------------------------------------------

def not_seated(result):
    status, body = result
    assert status == 409 and body == {"error": "table_not_seated", "message": (
        "Ingen gäst har kommit till bordet. Markera Anlänt i Bokningar eller lägg in en drop-in.")}, body


@pytest.mark.parametrize("status, minutes", [
    (None, 0),               # nobody booked
    ("reserved", -30),       # running, not arrived
    ("pending", -30),
    ("reserved", 60),        # upcoming
    ("no_show", -30),
    ("cancelled_by_restaurant", -30),
    ("arrived", -300),       # ended more than two hours ago
])
def test_no_new_order_on_a_table_without_an_arrived_guest(env, status, minutes):
    unseat(env, "1" * 32)
    if status:
        put_booking(env.res, "c" * 32, "t1", status=status, start=NOW + timedelta(minutes=minutes))
    not_seated(open_tab(env))
    assert env.fake.calls == [] and call(env, "GET")[1]["tabs"] == []


@pytest.mark.parametrize("status", ["reserved", "pending"])
def test_naming_a_booking_that_has_not_arrived_does_not_open_the_table(env, status):
    unseat(env, "1" * 32)
    put_booking(env.res, "c" * 32, "t1", status=status)
    not_seated(open_tab(env, reservationId="c" * 32))


def moved(result):
    status, body = result
    assert status == 409 and body == {"error": "guest_moved",
                                      "message": "Gästen sitter vid ett annat bord nu. Välj bord igen."}, body


def test_the_named_arrived_booking_must_include_the_table(env):
    unseat(env, "1" * 32)
    moved(open_tab(env, reservationId="b" * 32))  # Åsa sits at t3
    status, body = open_tab(env, table="t3", reservationId="b" * 32)
    assert status == 201 and body["tab"]["guestName"] == "Åsa Öberg"


def test_a_named_arrived_booking_opens_the_table_even_past_its_end(env):
    unseat(env, "1" * 32)
    put_booking(env.res, "c" * 32, "t1", start=NOW - timedelta(hours=6), name="Sen")
    status, body = open_tab(env, reservationId="c" * 32)
    assert status == 201 and body["tab"]["reservationId"] == "c" * 32 and body["tab"]["guestName"] == "Sen"


def test_a_named_booking_is_never_swapped_for_the_guest_seated_there(env):
    # Staff confirmed "Senare" (not arrived) or Åsa (arrived at t3); t1 has
    # another arrived guest: no order lands on that guest's tab.
    put_booking(env.res, "c" * 32, "t1", status="reserved", name="Senare")
    not_seated(open_tab(env, reservationId="c" * 32))
    moved(open_tab(env, reservationId="b" * 32))
    assert env.fake.calls == [] and call(env, "GET")[1]["tabs"] == []
    status, body = open_tab(env, reservationId="1" * 32)
    assert status == 201 and body["tab"]["reservationId"] == "1" * 32


def test_an_open_order_lives_on_when_the_arrival_is_undone(env):
    body = {"requestId": rid(), "tableId": "t1", "items": [{"menuItemId": "cola", "quantity": 1}]}
    tab = call(env, "POST", body=body)[1]["tab"]
    unseat(env, "1" * 32)
    status, replay = call(env, "POST", body=body)
    assert status == 200 and replay["replayed"] is True
    status, added = call(env, "POST", f"{tab['tabId']}/items", {"requestId": rid(), "items": [
        {"menuItemId": "ipa", "quantity": 1}]})
    assert status == 200
    unseat(env, "2" * 32)  # Flytta only onto a table where nobody else sits
    status, moved = call(env, "POST", f"{tab['tabId']}/move", {
        "requestId": rid(), "expectedVersion": added["tab"]["version"], "tableId": "t2"})
    assert status == 200
    status, closed = call(env, "POST", f"{tab['tabId']}/close", {
        "requestId": rid(), "expectedVersion": moved["tab"]["version"]})
    assert call(env, "POST", f"{tab['tabId']}/reopen", {"requestId": rid()})[0] == 200
    # A second order on a table that has one still answers with that tab.
    assert open_tab(env, table="t2")[1]["error"] == "table_has_open_order"


# --- past midnight -------------------------------------------------------------------

YESTERDAY = TODAY
AFTER_MIDNIGHT = datetime(2026, 11, 19, 23, 30, tzinfo=timezone.utc)  # 00:30 on the 20th in Stockholm
NEXT_DAY = "2026-11-20"


def last_night(env, reservation_id="c" * 32, table="t1", *, status="arrived", name="Natt",
               start=datetime(2026, 11, 19, 21, 0, tzinfo=timezone.utc)):  # 22:00-00:00 local
    unseat(env, "1" * 32)
    put_booking(env.res, reservation_id, table, status=status, name=name, start=start, date=YESTERDAY)


def guest_at(env, table):
    return next(x for x in call(env, "GET")[1]["tables"] if x["tableId"] == table)["guest"]


@pytest.mark.parametrize("extra", [{}, {"reservationId": "c" * 32}])
def test_last_nights_arrived_guest_can_still_get_a_first_order(env, extra):
    last_night(env)
    env.clock["now"] = AFTER_MIDNIGHT
    guest = guest_at(env, "t1")
    assert guest["reservationId"] == "c" * 32 and guest["status"] == "arrived" and "upcoming" not in guest
    status, body = open_tab(env, **extra)
    assert status == 201 and body["tab"]["reservationId"] == "c" * 32 and body["tab"]["guestName"] == "Natt"


def test_todays_arrived_guest_beats_last_nights(env):
    last_night(env)
    env.clock["now"] = AFTER_MIDNIGHT
    put_booking(env.res, "d" * 32, "t1", name="Idag", start=AFTER_MIDNIGHT - timedelta(minutes=10), date=NEXT_DAY)
    assert guest_at(env, "t1")["reservationId"] == "d" * 32
    # Last night's guest named: today's sits there now, so no tab for either.
    moved(open_tab(env, reservationId="c" * 32))
    status, body = open_tab(env)
    assert status == 201 and body["tab"]["reservationId"] == "d" * 32


def test_last_nights_guest_named_at_another_table_is_moved(env):
    last_night(env, table="t2")
    env.clock["now"] = AFTER_MIDNIGHT
    moved(open_tab(env, reservationId="c" * 32))


def test_a_named_booking_of_last_night_wins_over_another_from_last_night(env):
    last_night(env)
    put_booking(env.res, "d" * 32, "t1", name="Senare", start=datetime(2026, 11, 19, 22, 0, tzinfo=timezone.utc),
                date=YESTERDAY)
    env.clock["now"] = AFTER_MIDNIGHT
    assert open_tab(env, reservationId="c" * 32)[1]["tab"]["reservationId"] == "c" * 32


def test_last_nights_guest_is_gone_after_the_grace(env):
    last_night(env)
    env.clock["now"] = datetime(2026, 11, 20, 1, 0, tzinfo=timezone.utc)  # 02:00, ended 00:00
    assert guest_at(env, "t1") is None
    not_seated(open_tab(env))
    assert open_tab(env, reservationId="c" * 32)[1]["error"] == "booking_not_found"


@pytest.mark.parametrize("status, hour", [
    ("reserved", 21), ("pending", 21),  # 22:00-00:00: over
    ("completed", 22), ("no_show", 22)])
def test_only_arrived_bookings_carry_over_midnight(env, status, hour):
    last_night(env, status=status, start=datetime(2026, 11, 19, hour, 0, tzinfo=timezone.utc))
    env.clock["now"] = AFTER_MIDNIGHT
    assert guest_at(env, "t1") is None
    not_seated(open_tab(env))
    assert open_tab(env, reservationId="c" * 32)[1]["error"] == "booking_not_found"


@pytest.mark.parametrize("status", ["reserved", "pending"])
def test_a_booking_running_past_midnight_waits_at_its_table(env, status):
    """23:00-01:00, 00:30 now: the table is theirs, and needs Anlänt before an order."""
    last_night(env, status=status, start=datetime(2026, 11, 19, 22, 0, tzinfo=timezone.utc))
    env.clock["now"] = AFTER_MIDNIGHT
    guest = guest_at(env, "t1")
    assert guest["reservationId"] == "c" * 32 and guest["status"] == status
    not_seated(open_tab(env))
    not_seated(open_tab(env, reservationId="c" * 32))


# --- ordering without reservations ------------------------------------------------------

def without_reservations(env):
    env.res.Table(TENANT_TABLE).put_item(Item=tenant_row(TENANT_A, features={**features_on(), "reservations": False}))
    shared_tenant.reset_caches()


@pytest.mark.parametrize("status", [None, "reserved"])
def test_without_the_reservations_feature_no_arrived_guest_is_needed(env, status):
    without_reservations(env)
    unseat(env, "1" * 32)
    if status:
        put_booking(env.res, "c" * 32, "t1", status=status, name="Bokad")
    status_code, body = open_tab(env)
    assert status_code == 201
    assert body["tab"].get("reservationId") == ("c" * 32 if status else None)


def test_without_the_reservations_feature_a_named_booking_is_still_taken(env):
    without_reservations(env)
    put_booking(env.res, "c" * 32, "t2", status="reserved", name="Bokad")
    status, body = open_tab(env, reservationId="c" * 32)
    assert status == 201 and body["tab"]["reservationId"] == "c" * 32


def test_menu_prices_and_unavailable_dishes(env):
    status, body = open_tab(env, items=[{"menuItemId": "gone", "quantity": 1}])
    assert status == 409 and body == {"error": "menu_item_unavailable", "menuItemId": "gone",
                                      "message": "Slut går inte att beställa just nu."}
    status, body = open_tab(env, items=[{"menuItemId": "steak", "quantity": 1}])
    assert status == 400 and body["error"] == "option_required" and body["message"] == "Välj tillval för Oxfilé."
    status, body = open_tab(env, items=[{"menuItemId": "cola", "quantity": 1, "price": 1}])
    assert status == 400 and body["error"] == "invalid_request"
    status, body = open_tab(env, items=[{"menuItemId": "water", "quantity": 2}, {"menuItemId": "ipa", "quantity": 1}])
    assert status == 201 and body["tab"]["referenceTotal"] == 8900
    ipa = next(i for i in body["tab"]["items"] if i["name"] == "IPA")
    assert ipa["course"] == "drinks" and ipa["stationId"] == "bar" and ipa["alcohol"] is True


def test_tables_and_floor_errors(env):
    status, body = open_tab(env, table="nope")
    assert status == 409 and body["error"] == "table_not_found"
    env.res.Table(LAYOUT).delete_item(Key={"PK": f"LOCATION#{LOC_A}", "SK": "LAYOUT#ACTIVATION"})
    status, body = open_tab(env)
    assert status == 409 and body["message"] == "Det finns inga bord. Rita och publicera bord i Planritning."
    status, body = call(env, "POST", body={"requestId": rid(), "tableId": "t1", "items": []}, role="staff_user")
    assert body["message"] == "Det finns inga bord. Be ägaren publicera bord i Planritning."


# --- add, fire, edit, void --------------------------------------------------------------

def test_add_fire_and_ticket_states(env):
    status, body = open_tab(env)
    tab_id = body["tab"]["tabId"]
    env.fake.states[tab_id] = {1: [{"stationId": "kok", "stationName": "Kök", "status": "ready"}]}
    status, body = call(env, "POST", f"{tab_id}/items", {"requestId": rid(), "items": [
        {"menuItemId": "cod", "quantity": 1}, {"menuItemId": "brulee", "quantity": 2}]})
    assert status == 200
    items = {i["name"]: i["state"] for i in body["tab"]["items"]}
    # starters are ready on the kitchen display, so the cod goes now; desserts wait for the mains
    assert items["Torskrygg"] == "sent" and items["Crème brûlée"] == "held"
    assert body["tab"]["rounds"][0]["tickets"][0]["status"] == "ready"
    status, body = call(env, "POST", f"{tab_id}/send", {"requestId": rid(), "courses": ["mains"]})
    assert status == 200 and body["round"]["kind"] == "fire" and body["round"]["courses"] == ["mains"]
    assert [i["state"] for i in body["tab"]["items"] if i["name"] == "Oxfilé"] == ["sent"]
    status, body = call(env, "POST", f"{tab_id}/send", {"requestId": rid(), "courses": ["mains"]})
    assert status == 200 and body["round"] is None
    status, body = call(env, "POST", f"{tab_id}/send", {"requestId": rid()})
    assert body["round"]["courses"] == ["desserts"] and [c[0] for c in env.fake.calls] == ["round"] * 4


def test_a_dessert_ordered_after_the_mains_goes_to_the_kitchen(env):
    """The owner's case: mains printed and served (a printer kitchen marks
    nothing), then the guest orders dessert: it prints at once, no Vänta."""
    status, body = open_tab(env, items=[{"menuItemId": "cod", "quantity": 2}])
    tab_id = body["tab"]["tabId"]
    env.fake.states[tab_id] = {1: [{"stationId": "kok", "stationName": "Kök", "status": "sent"}]}
    status, body = call(env, "POST", f"{tab_id}/items", {"requestId": rid(), "items": [
        {"menuItemId": "brulee", "quantity": 2}]})
    assert status == 200 and body["round"]["courses"] == ["desserts"]
    assert [i["state"] for i in body["tab"]["items"] if i["name"] == "Crème brûlée"] == ["sent"]
    assert env.fake.calls[-1][2] == body["round"]["round"]
    # Still cooking on the kitchen screen: the dessert waits, and Skicka efterrätt prints it.
    env.fake.states[tab_id] = {1: [{"stationId": "kok", "stationName": "Kök", "status": "preparing"}]}
    status, body = call(env, "POST", f"{tab_id}/items", {"requestId": rid(), "items": [
        {"menuItemId": "brulee", "quantity": 1}]})
    assert status == 200 and body["round"] is None
    held = [i for i in body["tab"]["items"] if i["state"] == "held"]
    assert [i["name"] for i in held] == ["Crème brûlée"]
    status, body = call(env, "POST", f"{tab_id}/send", {"requestId": rid(), "courses": ["desserts"]})
    assert status == 200 and body["round"]["kind"] == "fire" and body["round"]["courses"] == ["desserts"]
    assert body["round"]["stations"][0]["stationName"] == "Kök"
    assert env.fake.calls[-1] == ("round", tab_id, body["round"]["round"], [held[0]["itemId"]])


def test_add_retries_when_another_waiter_wrote_in_between(env, monkeypatch):
    status, body = open_tab(env)
    tab_id = body["tab"]["tabId"]
    real = t.transact
    hits = []

    def racing(ops):
        if not hits:
            hits.append(1)
            env.res.Table(TABLE).update_item(Key=t.tab_key(LOC_A, TODAY, tab_id),
                                             UpdateExpression="SET version = version + :one",
                                             ExpressionAttributeValues={":one": 1})
        return real(ops)
    monkeypatch.setattr(t, "transact", racing)
    status, body = call(env, "POST", f"{tab_id}/items", {"requestId": rid(), "items": [
        {"menuItemId": "ipa", "quantity": 1}]})
    assert status == 200 and len(hits) == 1 and any(i["name"] == "IPA" for i in body["tab"]["items"])


def test_patch_edits_held_items_with_the_shown_version(env):
    status, body = open_tab(env)
    tab = body["tab"]
    steak = next(i for i in tab["items"] if i["state"] == "held")
    cola = next(i for i in tab["items"] if i["name"] == "Cola")
    status, body = call(env, "PATCH", tab["tabId"], {"requestId": rid(), "expectedVersion": tab["version"] - 1,
                                                     "covers": 3})
    assert status == 409 and body["error"] == "changed_retry" and body["tab"]["version"] == tab["version"]
    status, body = call(env, "PATCH", tab["tabId"], {"requestId": rid(), "expectedVersion": tab["version"],
                                                     "items": [{"itemId": cola["itemId"], "quantity": 5}]})
    assert status == 400
    status, body = call(env, "PATCH", tab["tabId"], {
        "requestId": rid(), "expectedVersion": tab["version"], "covers": 3, "note": "Firar",
        "items": [{"itemId": steak["itemId"], "quantity": 3, "note": "en utan sås"}]})
    assert status == 200 and body["tab"]["covers"] == 3 and body["tab"]["note"] == "Firar"
    assert next(i for i in body["tab"]["items"] if i["itemId"] == steak["itemId"])["quantity"] == 3
    status, body = call(env, "PATCH", tab["tabId"], {"requestId": rid(), "expectedVersion": body["tab"]["version"],
                                                     "items": [{"itemId": steak["itemId"], "hold": False}]})
    assert status == 200 and body["round"]["kind"] == "fire" and body["tab"]["referenceTotal"] == 9000 + 14500 + 3 * 33500


def test_void_part_of_a_sent_item(env):
    status, body = open_tab(env)
    tab = body["tab"]
    cola = next(i for i in tab["items"] if i["name"] == "Cola")
    status, body = call(env, "POST", f"{tab['tabId']}/void", {
        "requestId": rid(), "expectedVersion": tab["version"], "items": [{"itemId": cola["itemId"], "quantity": 1}],
        "reason": "wrong"})
    assert status == 200 and body["round"]["kind"] == "void" and env.fake.calls[-1][0] == "void"
    assert body["tab"]["referenceTotal"] == tab["referenceTotal"] - 4500
    status, body = call(env, "POST", f"{tab['tabId']}/void", {
        "requestId": rid(), "expectedVersion": tab["version"], "items": [{"itemId": cola["itemId"], "quantity": 1}],
        "reason": "wrong"})
    assert status == 409 and body["error"] == "changed_retry"


# --- move, close, reopen ---------------------------------------------------------------

def test_move_to_a_free_table_and_not_to_an_occupied_one(env):
    status, body = open_tab(env)
    tab = body["tab"]
    open_tab(env, table="t2", items=[])
    status, body = call(env, "POST", f"{tab['tabId']}/move", {"requestId": rid(), "expectedVersion": tab["version"],
                                                               "tableId": "t2"})
    assert status == 409 and body["error"] == "table_has_open_order" and body["message"].startswith("Bord 2")
    # Åsa Öberg's party is seated at t3: never onto another party's table.
    status, body = call(env, "POST", f"{tab['tabId']}/move", {"requestId": rid(), "expectedVersion": tab["version"],
                                                               "tableId": "t3"})
    assert status == 409 and body["error"] == "table_taken" and "bord 3" in body["message"]
    unseat(env, "b" * 32)
    status, body = call(env, "POST", f"{tab['tabId']}/move", {"requestId": rid(), "expectedVersion": tab["version"],
                                                               "tableId": "t3"})
    assert status == 200 and body["tab"]["tableId"] == "t3" and body["round"]["kind"] == "move"
    assert body["round"]["fromLabel"] == "1" and body["round"]["toLabel"] == "3"
    assert env.fake.calls[-1][0] == "move"
    status, listing = call(env, "GET")
    by_table = {x["tableId"]: x["tabId"] for x in listing["tables"]}
    assert by_table["t1"] is None and by_table["t3"] == tab["tabId"]
    # The guest went along with the order: t1 is empty until the next party sits down.
    not_seated(open_tab(env, table="t1", items=[]))
    put_booking(env.res, "c" * 32, "t1")
    assert open_tab(env, table="t1", items=[])[0] == 201


def test_close_refuses_held_items_then_closes_and_frees_the_table(env):
    status, body = open_tab(env)
    tab = body["tab"]
    status, body = call(env, "POST", f"{tab['tabId']}/close", {"requestId": rid(), "expectedVersion": tab["version"]})
    assert status == 409 and body["error"] == "held_items" and body["tab"]["tabId"] == tab["tabId"]
    close_body = {"requestId": rid(), "expectedVersion": tab["version"], "dropHeld": True}
    status, body = call(env, "POST", f"{tab['tabId']}/close", close_body)
    assert status == 200 and body["tab"]["status"] == "closed" and body["tab"]["closeReason"] == "paid_elsewhere"
    assert body["tab"]["closedByName"] == "Owner"
    again = call(env, "POST", f"{tab['tabId']}/close", close_body)
    assert again[0] == 200 and again[1]["replayed"] is True
    status, body = call(env, "POST", f"{tab['tabId']}/close", {"requestId": rid(), "expectedVersion": 99})
    assert status == 409
    status, listing = call(env, "GET")
    assert listing["tabs"] == [] and listing["closedToday"][0]["tabId"] == tab["tabId"]
    status, closed = call(env, "GET", "closed", query={"date": TODAY})
    assert [x["tabId"] for x in closed["tabs"]] == [tab["tabId"]]
    status, body = call(env, "POST", f"{tab['tabId']}/items", {"requestId": rid(), "items": [
        {"menuItemId": "cola", "quantity": 1}]})
    assert status == 409 and body["error"] == "tab_closed"
    row = env.res.Table(TABLE).get_item(Key=t.tab_key(LOC_A, TODAY, tab["tabId"]))["Item"]
    assert int(row["ttl"]) == t.epoch(NOW + timedelta(days=14))


def test_reopen_within_15_minutes_and_only_on_a_free_table(env):
    status, body = open_tab(env, items=[{"menuItemId": "cola", "quantity": 1}])
    tab = body["tab"]
    call(env, "POST", f"{tab['tabId']}/close", {"requestId": rid(), "expectedVersion": tab["version"]})
    env.clock["now"] = NOW + timedelta(minutes=5)
    status, body = call(env, "POST", f"{tab['tabId']}/reopen", {"requestId": rid()})
    assert status == 200 and body["tab"]["status"] == "open"
    call(env, "POST", f"{tab['tabId']}/close", {"requestId": rid(), "expectedVersion": body["tab"]["version"]})
    put_booking(env.res, "9" * 32, "t1", name="", party=0)  # the next guests sit down
    status, other = open_tab(env, items=[])
    assert status == 201
    status, body = call(env, "POST", f"{tab['tabId']}/reopen", {"requestId": rid()})
    assert status == 409 and body["error"] == "table_has_open_order"
    env.clock["now"] = NOW + timedelta(minutes=30)
    status, body = call(env, "POST", f"{tab['tabId']}/reopen", {"requestId": rid()})
    assert status == 409 and body["error"] == "reopen_expired"


# --- dispatch failures --------------------------------------------------------------------

def test_a_failed_dispatch_is_sent_again_by_retry_or_button(env):
    env.fake.fail = True
    body = {"requestId": rid(), "tableId": "t1", "items": [{"menuItemId": "cola", "quantity": 1}]}
    status, first = call(env, "POST", body=body)
    assert status == 201 and first["round"]["dispatched"] is False
    assert first["warnings"] == [{"code": "dispatch_failed", "text": "Bongen kunde inte skickas. Tryck Skicka igen."}]
    env.fake.fail = False
    status, again = call(env, "POST", body=body)
    assert again["replayed"] is True and again["round"]["dispatched"] is True
    status, button = call(env, "POST", f"{first['tab']['tabId']}/rounds/1/dispatch", {})
    assert status == 200 and button["round"]["dispatched"] is True and len(env.fake.calls) == 2
    assert call(env, "POST", f"{first['tab']['tabId']}/rounds/9/dispatch", {})[0] == 404


def test_bar_without_printer_warns_who_acts(env):
    env.fake.no_printer = True
    status, body = open_tab(env, items=[{"menuItemId": "ipa", "quantity": 1}])
    assert body["warnings"] == [{"code": "station_no_printer", "stationId": "bar",
                                 "text": "Bar har ingen skrivare, bongen skrevs ut i köket."}]


# --- reading ----------------------------------------------------------------------------

def test_list_polls_cheaply_and_shows_tables_and_guests(env):
    status, listing = call(env, "GET")
    assert status == 200 and listing["version"] == 0 and listing["tabs"] == []
    assert [x["label"] for x in listing["tables"]] == ["1", "2", "3", "Baren"]
    guest = next(x for x in listing["tables"] if x["tableId"] == "t3")["guest"]
    assert guest["name"] == "Åsa Öberg" and guest["partySize"] == 4 and guest["status"] == "arrived"
    assert call(env, "GET", query={"version": "0"})[1] == {"unchanged": True, "version": 0}
    open_tab(env)
    status, listing = call(env, "GET", query={"version": "0"})
    assert listing["version"] == 2 and len(listing["tabs"]) == 1 and listing["serverTime"] == "2026-11-19T17:00:00Z"
    assert next(x for x in listing["tables"] if x["tableId"] == "t1")["tabId"] == listing["tabs"][0]["tabId"]


def test_menu_lists_available_dishes_with_course(env):
    status, body = call(env, "GET", "menu")
    assert status == 200
    assert "gone" not in {i["menuItemId"] for i in body["items"]}
    assert {c["categoryId"]: c["course"] for c in body["categories"]}["beer"] == "drinks"


def test_get_one_tab_and_unknown_ids(env):
    status, body = open_tab(env)
    tab_id = body["tab"]["tabId"]
    status, got = call(env, "GET", tab_id)
    assert status == 200 and got["tab"]["tabId"] == tab_id and got["tab"]["rounds"][0]["tickets"] == []
    assert call(env, "GET", "f" * 32)[0] == 404
    assert call(env, "GET", "not-a-tab")[0] == 404
    assert call(env, "DELETE", tab_id)[0] == 405
    assert call(env, "GET", f"{tab_id}/close")[0] == 405
    status, body = call(env, "POST", f"{tab_id}/items", {"items": [{"menuItemId": "cola", "quantity": 1}]})
    assert status == 400 and body["message"] == t.MESSAGES["invalid_request"]


# --- access ------------------------------------------------------------------------------

def test_staff_only_on_their_location_and_other_tenants_see_nothing(env):
    assert call(env, "GET", role="staff_user")[0] == 200
    assert call(env, "GET", role="staff_user", location=LOC_A2)[0] == 404
    assert call(env, "GET", location=LOC_B)[0] == 404
    assert call(env, "GET", tenant=TENANT_B, location=LOC_A)[0] == 404
    status, body = open_tab(env)
    status, other = call(env, "GET", body["tab"]["tabId"], location=LOC_A2)
    assert status == 404


def test_the_ordering_feature_is_required(env):
    env.res.Table(TENANT_TABLE).put_item(Item=tenant_row(TENANT_A, features={**features_on(), "ordering": False}))
    shared_tenant.reset_caches()
    status, body = call(env, "GET")
    assert status == 403


# --- review: hardening ----------------------------------------------------------------------

def test_a_request_id_is_bound_to_its_tab_and_action(env):
    status, a = open_tab(env, table="t1", items=[])
    status, b = open_tab(env, table="t2", items=[])
    request = rid()
    add = {"requestId": request, "items": [{"menuItemId": "cola", "quantity": 1}]}
    assert call(env, "POST", f"{a['tab']['tabId']}/items", add)[0] == 200
    # the same requestId on the other table's tab must not answer with table 1's tab
    status, body = call(env, "POST", f"{b['tab']['tabId']}/items", add)
    assert status == 400 and body["error"] == "invalid_request"
    # nor as another action on the same tab
    status, body = call(env, "POST", f"{a['tab']['tabId']}/send", {"requestId": request})
    assert status == 400
    status, body = call(env, "POST", body={"requestId": request, "tableId": "t3", "items": []})
    assert status == 400
    assert call(env, "GET", b["tab"]["tabId"])[1]["tab"]["items"] == []


def test_every_change_to_a_closed_tab_is_refused(env):
    status, body = open_tab(env, items=[{"menuItemId": "cola", "quantity": 1},
                                        {"menuItemId": "cod", "quantity": 1, "hold": True}])
    tab = body["tab"]
    held = next(i for i in tab["items"] if i["state"] == "held")
    sent = next(i for i in tab["items"] if i["state"] == "sent")
    status, body = call(env, "POST", f"{tab['tabId']}/close",
                        {"requestId": rid(), "expectedVersion": tab["version"], "dropHeld": True})
    closed = body["tab"]
    v = closed["version"]
    assert next(i for i in closed["items"] if i["itemId"] == held["itemId"])["voidReason"] == "closed"
    for path, payload in (
            ("items", {"items": [{"menuItemId": "cola", "quantity": 1}]}),
            ("send", {}),
            ("void", {"expectedVersion": v, "items": [{"itemId": sent["itemId"], "quantity": 1}], "reason": "wrong"}),
            ("move", {"expectedVersion": v, "tableId": "t2"}),
            ("close", {"expectedVersion": v})):
        status, body = call(env, "POST", f"{tab['tabId']}/{path}", {"requestId": rid(), **payload})
        assert status == 409 and body["error"] in ("tab_closed",), (path, body)
    status, body = call(env, "PATCH", tab["tabId"], {"requestId": rid(), "expectedVersion": v, "covers": 3})
    assert status == 409 and body["error"] == "tab_closed"
    assert call(env, "GET", tab["tabId"])[1]["tab"]["version"] == v


def test_a_lock_left_by_an_expired_tab_does_not_block_the_table(env):
    status, body = open_tab(env, items=[])
    tab_id = body["tab"]["tabId"]
    # the tab row expired (TTL) but its lock row is still there
    env.res.Table(TABLE).delete_item(Key=t.tab_key(LOC_A, TODAY, tab_id))
    status, body = open_tab(env, items=[])
    assert status == 201 and body["tab"]["tabId"] != tab_id
    status, listing = call(env, "GET")
    assert next(x for x in listing["tables"] if x["tableId"] == "t1")["tabId"] == body["tab"]["tabId"]


def test_open_retries_a_transaction_conflict(env, monkeypatch):
    real = t.transact
    calls = []

    def flaky(ops):
        calls.append(1)
        if len(calls) == 1:
            raise t.TransactionFailed(["None", "TransactionConflict", "None", "None", "None"])
        return real(ops)
    monkeypatch.setattr(t, "transact", flaky)
    status, body = open_tab(env, items=[{"menuItemId": "cola", "quantity": 1}])
    assert status == 201 and len(calls) == 2 and len(env.fake.calls) == 1


def test_a_tab_open_past_midnight_is_listed_when_it_closes(env):
    status, body = open_tab(env, items=[{"menuItemId": "cola", "quantity": 1}])
    tab = body["tab"]
    env.clock["now"] = NOW + timedelta(days=1, hours=8)  # next day, 01:00 the day after
    status, body = call(env, "POST", f"{tab['tabId']}/close", {"requestId": rid(), "expectedVersion": tab["version"]})
    assert status == 200
    status, listing = call(env, "GET")
    assert [x["tabId"] for x in listing["closedToday"]] == [tab["tabId"]]
    day = t.local_date(None, env.clock["now"])
    status, closed = call(env, "GET", "closed", query={"date": day})
    assert [x["tabId"] for x in closed["tabs"]] == [tab["tabId"]]


def test_the_ticket_module_text_says_who_acts(env, monkeypatch):
    def no_printer(*args):
        return {"stations": [{"stationId": "bar", "stationName": "Dryck", "printers": 0, "fallback": False}],
                "warnings": [{"code": "station_no_printer", "stationId": "bar",
                              "text": "Dryck har ingen skrivare. Koppla en skrivare i Inställningar > Skrivare."}]}
    monkeypatch.setattr(env.fake, "dispatch_round", no_printer, raising=False)
    status, body = open_tab(env, items=[{"menuItemId": "ipa", "quantity": 1}])
    assert body["warnings"] == [{"code": "station_no_printer", "stationId": "bar",
                                 "text": "Dryck har ingen skrivare. Koppla en skrivare i Inställningar > Skrivare."}]


def test_a_tab_of_another_location_of_the_same_tenant_is_not_found(env):
    status, body = open_tab(env, items=[{"menuItemId": "cola", "quantity": 1}])
    tab = body["tab"]
    status, body = call(env, "GET", tab["tabId"], location=LOC_A2)
    assert status == 404
    status, body = call(env, "POST", f"{tab['tabId']}/close",
                        {"requestId": rid(), "expectedVersion": tab["version"]}, location=LOC_A2)
    assert status == 404


# --- serving periods ------------------------------------------------------------------

def test_serving_periods_limit_ordering_but_not_the_open_tab(env):
    # NOW is Thursday 18:00 in Stockholm.
    env.res.Table(MENU).put_item(Item=dish("buffe", "Buffé", "199", "mains", serving=[
        {"days": [Decimal(4)], "from": "17:00", "to": "19:00"}]))
    status, menu = call(env, "GET", "menu")
    assert status == 200 and "buffe" in {i["menuItemId"] for i in menu["items"]}
    body = {"requestId": rid(), "tableId": "t1", "items": [{"menuItemId": "buffe", "quantity": 1}]}
    status, opened = call(env, "POST", body=body)
    assert status == 201
    tab_id = opened["tab"]["tabId"]

    env.clock["now"] = NOW + timedelta(hours=1)  # 19:00: over
    status, menu = call(env, "GET", "menu")
    assert "buffe" not in {i["menuItemId"] for i in menu["items"]}
    status, refused = call(env, "POST", f"{tab_id}/items",
                           {"requestId": rid(), "items": [{"menuItemId": "buffe", "quantity": 1}]})
    assert status == 409 and refused["error"] == "menu_item_unavailable"
    status, replayed = call(env, "POST", body=body)
    assert status == 200 and replayed["replayed"] is True
    # What is already on the tab can still be fired.
    status, fired = call(env, "POST", f"{tab_id}/send", {"requestId": rid(), "courses": ["mains"]})
    assert status == 200


def test_category_serving_periods_limit_the_staff_menu_and_new_lines(env):
    # NOW is Thursday 18:00 in Stockholm.
    env.res.Table(MENU).put_item(Item={"PK": f"LOCATION#{LOC_A}", "SK": "CATEGORIES", "version": Decimal(1),
                                       "categories": [{"categoryId": "mains", "name": "Lunch", "serving": [
                                           {"days": [Decimal(4)], "from": "11:00", "to": "14:00"}]}]})
    env.res.Table(MENU).put_item(Item=dish("lunch", "Dagens", "119", "mains"))
    env.res.Table(MENU).put_item(Item=dish("sen", "Sen rätt", "99", "mains", serving=[
        {"days": [Decimal(4)], "from": "17:00", "to": "19:00"}]))
    status, menu = call(env, "GET", "menu")
    ids = {i["menuItemId"] for i in menu["items"]}
    assert status == 200 and "sen" in ids and "lunch" not in ids
    status, refused = call(env, "POST", body={"requestId": rid(), "tableId": "t1",
                                              "items": [{"menuItemId": "lunch", "quantity": 1}]})
    assert status == 409 and refused["error"] == "menu_item_unavailable"
    status, _ = call(env, "POST", body={"requestId": rid(), "tableId": "t1",
                                        "items": [{"menuItemId": "sen", "quantity": 1}]})
    assert status == 201


# --- paid and gone (shared/departure.py) --------------------------------------------

BOOKED = "b" * 32  # Åsa, arrived at t3, 17:30-19:30


def booking(env, reservation_id=BOOKED, date=TODAY):
    return env.res.Table(RESERVATION).get_item(
        Key={"PK": f"LOCATION#{LOC_A}", "SK": f"RESERVATION#{date}#{reservation_id}"})["Item"]


def hold(env, table_id, reservation_id=BOOKED, start="17:30", end="19:30"):
    env.res.Table(SLOTS).put_item(Item={
        "PK": f"LOCATION#{LOC_A}", "SK": f"SLOT#{TODAY}#{start}-{end}#{table_id}", "reservationId": reservation_id,
        "ttl": Decimal(int((NOW + timedelta(hours=3)).timestamp()))})


def holds(env):
    return sorted((x["SK"].rsplit("#", 1)[1], x["reservationId"])
                  for x in env.res.Table(SLOTS).scan()["Items"] if x["SK"].startswith("SLOT#"))


def guest_at(env, table_id):
    listed = call(env, "GET")[1]
    return next(x for x in listed["tables"] if x["tableId"] == table_id)["guest"]


def close_tab(env, tab):
    return call(env, "POST", f"{tab['tabId']}/close",
                {"requestId": rid(), "expectedVersion": tab["version"], "dropHeld": True})


def test_paying_frees_the_table_and_removes_the_guest(env):
    hold(env, "t3")
    tab = open_tab(env, "t3")[1]["tab"]
    assert tab["reservationId"] == BOOKED and guest_at(env, "t3")["name"] == "Åsa Öberg"
    status, _ = close_tab(env, tab)
    assert status == 200
    item = booking(env)
    assert item["status"] == "arrived" and item["leftAt"] == t.iso(NOW) and item["holdsReleased"] is True
    assert item["leftByTab"] == tab["tabId"] and item["history"][-1]["action"] == "left"
    assert holds(env) == [] and guest_at(env, "t3") is None
    # Nobody to order for any more.
    again = open_tab(env, "t3", reservationId=BOOKED)
    assert again[0] == 409 and again[1]["error"] == "table_not_seated"


def test_undoing_the_close_brings_the_guest_back(env):
    hold(env, "t3")
    tab = open_tab(env, "t3")[1]["tab"]
    close_tab(env, tab)
    status, body = call(env, "POST", f"{tab['tabId']}/reopen", {"requestId": rid()})
    assert status == 200 and body["tab"]["status"] == "open"
    item = booking(env)
    assert "leftAt" not in item and "holdsReleased" not in item and holds(env) == [("t3", BOOKED)]
    assert guest_at(env, "t3")["name"] == "Åsa Öberg"


def test_reopening_after_the_table_was_rebooked_leaves_the_booking_ended(env):
    hold(env, "t3")
    tab = open_tab(env, "t3")[1]["tab"]
    close_tab(env, tab)
    hold(env, "t3", "c" * 32, "18:30", "20:30")
    status, body = call(env, "POST", f"{tab['tabId']}/reopen", {"requestId": rid()})
    assert status == 200 and body["tab"]["status"] == "open"
    assert booking(env)["leftAt"] and holds(env) == [("t3", "c" * 32)]


def test_a_party_on_two_tables_leaves_when_the_last_order_is_paid(env):
    item = booking(env)
    env.res.Table(RESERVATION).put_item(Item={**item, "tableIds": ["t3", "t4"]})
    unseat(env, "4" * 32)
    hold(env, "t3")
    hold(env, "t4")
    first = open_tab(env, "t3", reservationId=BOOKED)[1]["tab"]
    second = open_tab(env, "t4", reservationId=BOOKED)[1]["tab"]
    assert close_tab(env, first)[0] == 200
    assert "leftAt" not in booking(env) and len(holds(env)) == 2
    assert close_tab(env, second)[0] == 200
    assert booking(env)["leftAt"] and holds(env) == []


def test_gone_without_an_order_and_back_again(env):
    hold(env, "t3")
    status, body = call(env, "POST", f"guests/{BOOKED}/left", {})
    assert status == 200 and body == {"reservationId": BOOKED, "left": True}
    assert holds(env) == [] and guest_at(env, "t3") is None
    assert call(env, "POST", f"guests/{BOOKED}/left", {})[0] == 200  # a double tap
    status, body = call(env, "POST", f"guests/{BOOKED}/returned", {})
    assert status == 200 and body["left"] is False
    assert holds(env) == [("t3", BOOKED)] and guest_at(env, "t3")["name"] == "Åsa Öberg"


def test_gone_is_refused_with_an_open_order_and_the_undo_when_rebooked(env):
    hold(env, "t3")
    tab = open_tab(env, "t3")[1]["tab"]
    status, body = call(env, "POST", f"guests/{BOOKED}/left", {})
    assert status == 409 and body["error"] == "guest_has_open_order" and holds(env) == [("t3", BOOKED)]
    close_tab(env, tab)
    hold(env, "t3", "c" * 32, "19:00", "21:00")
    status, body = call(env, "POST", f"guests/{BOOKED}/returned", {})
    assert status == 409 and body["error"] == "table_taken" and booking(env)["leftAt"]


def test_gone_needs_an_arrived_booking(env):
    put_booking(env.res, "d" * 32, "t3", status="reserved")
    status, body = call(env, "POST", f"guests/{'d' * 32}/left", {})
    assert status == 409 and body["error"] == "table_not_seated"
    assert call(env, "POST", f"guests/{'e' * 32}/left", {})[1]["error"] == "booking_not_found"
    assert call(env, "GET", f"guests/{BOOKED}/left")[0] == 405


def test_two_closes_of_one_party_at_the_same_moment_cannot_both_skip_leaving(env, monkeypatch):
    item = booking(env)
    env.res.Table(RESERVATION).put_item(Item={**item, "tableIds": ["t3", "t4"]})
    unseat(env, "4" * 32)
    hold(env, "t3")
    hold(env, "t4")
    first = open_tab(env, "t3", reservationId=BOOKED)[1]["tab"]
    second = open_tab(env, "t4", reservationId=BOOKED)[1]["tab"]
    real, raced = t.open_tab_of, []

    def look_then_lose(*args, **kwargs):
        seen = real(*args, **kwargs)
        if not raced:  # the other waiter commits between our look and our write
            raced.append(True)
            assert close_tab(env, second)[0] == 200
        return seen

    monkeypatch.setattr(t, "open_tab_of", look_then_lose)
    status, body = close_tab(env, first)
    assert status == 409 and body["error"] == "changed_retry"
    assert close_tab(env, body["tab"])[0] == 200
    assert booking(env)["leftAt"] and holds(env) == []


def two_tables(env):
    item = booking(env)
    env.res.Table(RESERVATION).put_item(Item={**item, "tableIds": ["t3", "t4"]})
    unseat(env, "4" * 32)
    hold(env, "t3")
    hold(env, "t4")


def test_an_order_opened_while_the_party_is_leaving_keeps_the_tables(env, monkeypatch):
    two_tables(env)
    first = open_tab(env, "t3", reservationId=BOOKED)[1]["tab"]
    real, raced = t.open_tab_of, []

    def look_then_lose(*args, **kwargs):
        seen = real(*args, **kwargs)
        if not raced:  # a colleague opens a second order between our look and our write
            raced.append(True)
            assert open_tab(env, "t4", reservationId=BOOKED)[0] == 201
        return seen

    monkeypatch.setattr(t, "open_tab_of", look_then_lose)
    status, body = close_tab(env, first)
    assert status == 409 and body["error"] == "changed_retry"
    assert close_tab(env, body["tab"])[0] == 200
    assert "leftAt" not in booking(env) and len(holds(env)) == 2


def test_reopening_the_first_closed_order_of_a_party_also_brings_it_back(env):
    two_tables(env)
    first = open_tab(env, "t3", reservationId=BOOKED)[1]["tab"]
    second = open_tab(env, "t4", reservationId=BOOKED)[1]["tab"]
    close_tab(env, first)
    close_tab(env, second)
    assert booking(env)["leftAt"]
    assert call(env, "POST", f"{first['tabId']}/reopen", {"requestId": rid()})[0] == 200
    assert "leftAt" not in booking(env) and len(holds(env)) == 2
