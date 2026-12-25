"""insights-rollup (nightly rows) and insights (GET /insights): only the
caller's own tenant, staff without amounts, today live, a backfill for a
location that has no rows yet. DynamoDB is moto."""

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from shared import dynamo as shared_dynamo
from tenant_support import (LOC_A, LOC_A2, LOC_B, OWNER_A_SUB, REGION, STAFF_A_SUB, TENANT_A, TENANT_B,
                            TENANT_TABLE, LOCATION_TABLE_DEFAULT, location_row, seed_tenancy, tenant_claims,
                            tenant_row)

ROOT = Path(__file__).parents[1] / "functions"
NOW = datetime(2026, 10, 21, 10, 0, tzinfo=timezone.utc)  # 12:00 in Stockholm, a Wednesday
TABLES = {
    "INSIGHTS_TABLE_NAME": "test-insights",
    "RESERVATION_TABLE_NAME": "test-reservation",
    "ORDER_TABLE_NAME": "test-order",
    "CATERING_REQUESTS_TABLE_NAME": "test-catering",
    "PUBLISHED_LAYOUT_SNAPSHOT_TABLE_NAME": "test-layout",
    "MARKETING_TABLE_NAME": "test-marketing",
}
HOURS = {d: [{"opensAt": "11:00", "closesAt": "22:00"}] for d in
         ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")}


def _load(name, module_name):
    spec = importlib.util.spec_from_file_location(module_name, ROOT / name / "app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _loc(tenant_id, location_id, **extra):
    return location_row(tenant_id, location_id, timezone="Europe/Stockholm", businessHours=HOURS,
                        createdAt="2026-10-01T08:00:00Z", **extra)


def booking(loc, day, rid, start="18:00", end="20:00", party=2, status="reserved", **extra):
    return {"PK": f"LOCATION#{loc}", "SK": f"RESERVATION#{day}#{rid}", "date": day, "startTime": start,
            "endTime": end, "partySize": party, "status": status, "tableIds": ["t1"], "source": "online",
            "createdAt": f"{day}T06:00:00Z", "customerPhone": "+46700000000", "customerName": "Gäst", **extra}


def paid_order(loc, day, oid, total, hour_utc=10):
    return {"PK": f"LOCATION#{loc}", "SK": f"ORDER#{day}#{oid}", "paymentStatus": "paid", "status": "completed",
            "mode": "pickup", "createdAt": f"{day}T{hour_utc:02d}:00:00Z", "totalAmount": total,
            "lines": [{"menuItemId": "m1", "name": "Pizza", "quantity": 1, "total": total}]}


@pytest.fixture
def env(monkeypatch):
    for key, value in {"ENVIRONMENT": "dev", "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                       "AWS_SESSION_TOKEN": "testing", "AWS_DEFAULT_REGION": REGION,
                       "USER_TABLE_NAME": "test-user", "TENANT_LIST_INDEX_NAME": "GSI1", **TABLES}.items():
        monkeypatch.setenv(key, value)
    with mock_aws():
        shared_dynamo._resource = None
        shared_dynamo._client = None
        res = boto3.resource("dynamodb", region_name=REGION)
        for name in TABLES.values():
            res.create_table(TableName=name, BillingMode="PAY_PER_REQUEST",
                             KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"},
                                        {"AttributeName": "SK", "KeyType": "RANGE"}],
                             AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                                                   {"AttributeName": "SK", "AttributeType": "S"}])
        seed_tenancy(monkeypatch,
                     tenant_a=tenant_row(TENANT_A, GSI1PK="TENANT", GSI1SK=TENANT_A),
                     tenant_b=tenant_row(TENANT_B, GSI1PK="TENANT", GSI1SK=TENANT_B),
                     locations_a=[_loc(TENANT_A, LOC_A), _loc(TENANT_A, LOC_A2, lunchUntil="16:00")],
                     locations_b=[_loc(TENANT_B, LOC_B)])
        # The tenant table needs the GSI1 the rollup lists tenants with.
        boto3.client("dynamodb", region_name=REGION).update_table(
            TableName=TENANT_TABLE,
            AttributeDefinitions=[{"AttributeName": "GSI1PK", "AttributeType": "S"},
                                  {"AttributeName": "GSI1SK", "AttributeType": "S"}],
            GlobalSecondaryIndexUpdates=[{"Create": {
                "IndexName": "GSI1", "KeySchema": [{"AttributeName": "GSI1PK", "KeyType": "HASH"},
                                                   {"AttributeName": "GSI1SK", "KeyType": "RANGE"}],
                "Projection": {"ProjectionType": "ALL"}}}])
        for loc in (LOC_A, LOC_A2, LOC_B):
            res.Table(TABLES["PUBLISHED_LAYOUT_SNAPSHOT_TABLE_NAME"]).put_item(Item={
                "PK": f"LOCATION#{loc}", "SK": "LAYOUT#v1", "version": 1, "isCurrent": True,
                "elements": [{"elementId": "t1", "type": "table", "seats": 4}]})
        reservations = res.Table(TABLES["RESERVATION_TABLE_NAME"])
        reservations.put_item(Item=booking(LOC_A, "2026-10-19", "r1", party=4))
        reservations.put_item(Item=booking(LOC_A, "2026-10-20", "r2", party=2, status="no_show"))
        reservations.put_item(Item=booking(LOC_A, "2026-10-21", "r3", start="12:00", end="14:00", party=3))
        reservations.put_item(Item=booking(LOC_B, "2026-10-20", "rb", party=8))
        orders = res.Table(TABLES["ORDER_TABLE_NAME"])
        orders.put_item(Item=paid_order(LOC_A, "2026-10-20", "o1", 25000))
        orders.put_item(Item=paid_order(LOC_A, "2026-10-21", "o2", 12000, hour_utc=9))
        orders.put_item(Item=paid_order(LOC_B, "2026-10-20", "ob", 99000))
        yield res
        shared_dynamo._resource = None
        shared_dynamo._client = None


@pytest.fixture
def rollup(env):
    module = _load("insights-rollup", "insights_rollup_app")
    module.now_utc = lambda: NOW
    return module


@pytest.fixture
def api(env):
    module = _load("insights", "insights_app")
    module.now_utc = lambda: NOW
    return module


def event(query, *, tenant_id=TENANT_A, role="owner_user"):
    sub = OWNER_A_SUB if role == "owner_user" else STAFF_A_SUB
    return {"routeKey": "GET /insights", "queryStringParameters": query,
            "requestContext": {"http": {"method": "GET", "path": "/insights"},
                               "authorizer": {"jwt": {"claims": tenant_claims(sub, f'["{role}"]', tenant_id)}}}}


def body(response):
    return json.loads(response["body"])


# --- insights-rollup ------------------------------------------------------------------

def test_a_failed_location_fails_the_run_after_the_others(rollup, env):
    real = rollup.roll_location

    def broken(tenant_id, location, *args):
        if location["locationId"] == LOC_A:
            raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "Query")
        return real(tenant_id, location, *args)

    rollup.roll_location = broken
    with pytest.raises(RuntimeError, match="1 location"):
        rollup.handler({}, None)
    assert env.Table(TABLES["INSIGHTS_TABLE_NAME"]).get_item(
        Key={"PK": f"LOCATION#{LOC_B}", "SK": "JOB#latest"}).get("Item")

def test_first_run_backfills_from_the_location_creation(rollup, env):
    summary = rollup.handler({}, None)
    rows = env.Table(TABLES["INSIGHTS_TABLE_NAME"]).query(
        KeyConditionExpression=boto3.dynamodb.conditions.Key("PK").eq(f"LOCATION#{LOC_A}")
        & boto3.dynamodb.conditions.Key("SK").begins_with("DAY#"))["Items"]
    days = sorted(r["date"] for r in rows)
    assert days[0] == "2026-10-01" and days[-1] == "2026-10-20"  # never today
    assert summary["failed"] == []
    job = env.Table(TABLES["INSIGHTS_TABLE_NAME"]).get_item(Key={"PK": f"LOCATION#{LOC_A}", "SK": "JOB#latest"})["Item"]
    assert (job["from"], job["to"]) == ("2026-10-01", "2026-10-20")
    row = next(r for r in rows if r["date"] == "2026-10-20")
    assert row["b"]["18|online"]["ns"] == 1
    assert "customerPhone" not in json.dumps(row, default=str) and "+4670" not in json.dumps(row, default=str)


def test_later_runs_recompute_only_the_last_days(rollup, env):
    rollup.handler({}, None)
    env.Table(TABLES["INSIGHTS_TABLE_NAME"]).delete_item(Key={"PK": f"LOCATION#{LOC_A}", "SK": "DAY#2026-10-02"})
    env.Table(TABLES["INSIGHTS_TABLE_NAME"]).delete_item(Key={"PK": f"LOCATION#{LOC_A}", "SK": "DAY#2026-10-19"})
    rollup.handler({}, None)
    table = env.Table(TABLES["INSIGHTS_TABLE_NAME"])
    assert "Item" not in table.get_item(Key={"PK": f"LOCATION#{LOC_A}", "SK": "DAY#2026-10-02"})
    assert "Item" in table.get_item(Key={"PK": f"LOCATION#{LOC_A}", "SK": "DAY#2026-10-19"})


def test_window_catches_up_after_missed_nights(rollup):
    location = {"timezone": "Europe/Stockholm", "createdAt": "2025-01-01T00:00:00Z"}
    v = rollup.ins.ROW_VERSION
    assert rollup.window(location, {"to": "2026-10-01", "v": v}, NOW, {}) == ("2026-10-02", "2026-10-20")
    assert rollup.window(location, {"to": "2026-10-19", "v": v}, NOW, {}) == ("2026-10-13", "2026-10-20")
    assert rollup.window(location, None, NOW, {})[0] == "2025-09-21"  # 395 days
    # rows built by older code are rebuilt from the start
    assert rollup.window(location, {"to": "2026-10-19"}, NOW, {})[0] == "2025-09-21"
    assert rollup.window(location, {"to": "2026-10-19", "v": v - 1}, NOW, {})[0] == "2025-09-21"
    assert rollup.window(location, {"to": "x"}, NOW, {"from": "2026-09-01", "to": "2026-12-01"}) \
        == ("2026-09-01", "2026-10-20")

    # a rebuild that stopped halfway resumes after its last chunk
    old = {"to": "2026-10-19", "v": v - 1, "rebuiltV": v, "rebuiltTo": "2026-06-30"}
    assert rollup.window(location, old, NOW, {}) == ("2026-07-01", "2026-10-20")


def test_monday_run_reaches_back_for_late_refunds(rollup):
    location = {"timezone": "Europe/Stockholm", "createdAt": "2025-01-01T00:00:00Z"}
    monday = datetime(2026, 10, 19, 10, 0, tzinfo=timezone.utc)
    job = {"to": "2026-10-17", "v": rollup.ins.ROW_VERSION}
    assert rollup.window(location, job, monday, {}) == ("2026-07-19", "2026-10-18")  # 92 days


def _job(env):
    return env.Table(TABLES["INSIGHTS_TABLE_NAME"]).get_item(
        Key={"PK": f"LOCATION#{LOC_A}", "SK": "JOB#latest"})["Item"]


def _make_old(env):
    table = env.Table(TABLES["INSIGHTS_TABLE_NAME"])
    job = _job(env)
    job.pop("v", None)
    table.put_item(Item=job)


def test_rows_from_older_code_are_rebuilt_once_and_to_never_moves_back(rollup, env):
    rollup.handler({}, None)
    assert _job(env)["v"] == rollup.ins.ROW_VERSION
    _make_old(env)
    rollup.handler({"from": "2026-10-10", "to": "2026-10-12"}, None)  # a range by hand does not count
    job = _job(env)
    assert "v" not in job and job["to"] == "2026-10-20"
    rollup.handler({}, None)
    job = _job(env)
    assert job["v"] == rollup.ins.ROW_VERSION and job["to"] == "2026-10-20" and "rebuiltTo" not in job
    assert rollup.window({"timezone": "Europe/Stockholm"}, job, NOW, {})[0] == "2026-10-13"  # nightly again


def test_a_rebuild_out_of_time_hands_over_and_keeps_to(rollup, env, monkeypatch):
    rollup.handler({}, None)
    _make_old(env)
    monkeypatch.setattr(rollup, "CHUNK_DAYS", 5)
    monkeypatch.setattr(rollup, "chunks", lambda a, b, size=5: list(_chunks(a, b, 5)))
    calls = []
    monkeypatch.setattr(rollup, "_continue", lambda context, event, after, round_no: calls.append(after))
    clock = iter([10 ** 9])  # time to start the location, none left after its first chunk
    monkeypatch.setattr(rollup, "_remaining_ms", lambda context: next(clock, 0))
    rollup.handler({"tenantId": TENANT_A}, None)
    job = _job(env)
    assert "v" not in job and job["to"] == "2026-10-20" and job["rebuiltTo"] < "2026-10-20"
    assert calls  # handed over; the next round starts with this location again


def _chunks(first, last, size):
    from datetime import date, timedelta
    d, end = date.fromisoformat(first), date.fromisoformat(last)
    while d <= end:
        stop = min(end, d + timedelta(days=size - 1))
        yield d.isoformat(), stop.isoformat()
        d = stop + timedelta(days=1)


# --- GET /insights -----------------------------------------------------------------------

def test_owner_gets_all_own_locations_with_today_live(rollup, api):
    rollup.handler({}, None)
    out = body(api.handler(event({"from": "2026-10-19", "to": "2026-10-21", "compare": "none"}), None))
    cur = out["current"]
    # LOC_A: 4 + 2 + 3 guests (today live), never tenant B's 8
    assert (cur["bookings"], cur["guests"]) == (3, 9)
    assert cur["orderRevenue"] == 37000
    assert {loc["locationId"] for loc in out["locations"]} == {LOC_A, LOC_A2}
    assert out["money"] is True and out["pending"] is False


def test_location_of_another_tenant_is_not_found(rollup, api):
    rollup.handler({}, None)
    response = api.handler(event({"from": "2026-10-19", "to": "2026-10-21", "locationId": LOC_B}), None)
    assert response["statusCode"] == 404


def test_compare_with_the_previous_period(rollup, api, env):
    env.Table(TABLES["RESERVATION_TABLE_NAME"]).put_item(
        Item=booking(LOC_A, "2026-10-14", "r0", party=2, status="no_show"))
    rollup.handler({}, None)
    out = body(api.handler(event({"from": "2026-10-21", "to": "2026-10-21", "locationId": LOC_A}), None))
    assert out["compare"] == {"mode": "previous", "from": "2026-10-14", "to": "2026-10-14"}
    assert out["previous"]["noShows"] == 1 and out["current"]["guests"] == 3


@pytest.mark.parametrize("first, last, mode, expected", [
    # A Wednesday, and Monday to Wednesday: the same weekdays a week before.
    ("2026-10-21", "2026-10-21", "previous", ("2026-10-14", "2026-10-14")),
    ("2026-10-19", "2026-10-21", "previous", ("2026-10-12", "2026-10-14")),
    ("2026-10-15", "2026-10-21", "previous", ("2026-10-08", "2026-10-14")),
    # 30 days go back five weeks.
    ("2026-09-22", "2026-10-21", "previous", ("2026-08-18", "2026-09-16")),
    ("2026-10-21", "2026-10-21", "year", ("2025-10-22", "2025-10-22")),
    ("2026-10-08", "2026-10-21", "year", ("2025-10-09", "2025-10-22")),
    # Longer periods keep the calendar dates: November against November.
    ("2026-11-01", "2026-11-30", "year", ("2025-11-01", "2025-11-30")),
    ("2028-02-01", "2028-02-29", "year", ("2027-02-01", "2027-02-28")),
    ("2028-02-29", "2028-02-29", "year", ("2027-03-02", "2027-03-02")),
    ("2028-02-29", "2028-02-29", "previous", ("2028-02-22", "2028-02-22")),
    ("2026-10-21", "2026-10-21", "none", None),
])
def test_compare_range_matches_weekdays(api, first, last, mode, expected):
    assert api.compare_range(first, last, mode) == expected


def test_staff_see_their_location_without_amounts(rollup, api):
    rollup.handler({}, None)
    out = body(api.handler(event({"from": "2026-10-19", "to": "2026-10-21"}, role="staff_user"), None))
    assert out["money"] is False
    assert [loc["locationId"] for loc in out["locations"]] == [LOC_A]
    text = json.dumps(out["current"])
    assert '"orderRevenue"' not in text and '"revenue"' not in text and '"avgOrder"' not in text
    assert out["current"]["orders"] == 2
    other = api.handler(event({"from": "2026-10-19", "to": "2026-10-21", "locationId": LOC_A2},
                              role="staff_user"), None)
    assert other["statusCode"] == 404


def test_owner_can_switch_staff_access_off(api, env):
    env.Table(TENANT_TABLE).update_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"},
                                        UpdateExpression="SET insights = :i",
                                        ExpressionAttributeValues={":i": {"staffAccess": "none"}})
    response = api.handler(event({"from": "2026-10-19", "to": "2026-10-21"}, role="staff_user"), None)
    assert response["statusCode"] == 403 and body(response)["error"] == "no_access"


def test_not_rolled_up_yet_is_computed_live_and_flagged(api):
    out = body(api.handler(event({"from": "2026-10-19", "to": "2026-10-21", "locationId": LOC_A}), None))
    assert out["pending"] is True and out["current"]["guests"] == 9


def test_service_filter_uses_each_locations_split(rollup, api):
    rollup.handler({}, None)
    lunch = body(api.handler(event({"from": "2026-10-19", "to": "2026-10-21", "locationId": LOC_A,
                                    "service": "lunch", "compare": "none"}), None))["current"]
    assert (lunch["bookings"], lunch["guests"]) == (1, 3)
    assert lunch["orders"] == 2  # 11:00 and 12:00 local


@pytest.mark.parametrize("query", [
    {"from": "2026-10-21"},
    {"from": "2026-10-22", "to": "2026-10-21"},
    {"from": "2024-01-01", "to": "2026-10-21"},
    {"from": "2026-10-01", "to": "2026-10-21", "service": "brunch"},
    {"from": "2026-10-01", "to": "2026-10-21", "compare": "lastweek"},
    {"from": "2026-10-01", "to": "2026-10-21", "ahead": "15"},
    {"from": "2026-10-01", "to": "2026-10-21", "ahead": "-1"},
])
def test_bad_queries_are_refused(api, query):
    assert api.handler(event(query), None)["statusCode"] == 400


def test_a_booking_made_today_shows_at_once(rollup, api, env):
    rollup.handler({}, None)  # last night's run; today is never stored
    query = {"from": "2026-10-21", "to": "2026-10-21", "locationId": LOC_A, "compare": "none"}
    before = body(api.handler(event(query), None))["current"]
    env.Table(TABLES["RESERVATION_TABLE_NAME"]).put_item(
        Item=booking(LOC_A, "2026-10-21", "walk", start="13:00", end="14:00", party=5, source="walk_in"))
    after = body(api.handler(event(query), None))["current"]
    assert (after["bookings"], after["guests"]) == (before["bookings"] + 1, before["guests"] + 5)
    assert after["sources"]["onsite"] == 1


def test_upcoming_counts_the_bookings_still_on_after_today(api, env):
    table = env.Table(TABLES["RESERVATION_TABLE_NAME"])
    table.put_item(Item=booking(LOC_A, "2026-10-22", "u1", party=4))
    table.put_item(Item=booking(LOC_A, "2026-10-22", "u2", party=2, status="cancelled_no_charge"))
    table.put_item(Item=booking(LOC_A, "2026-10-22", "u3", party=6, status="held"))
    table.put_item(Item=booking(LOC_A, "2026-10-24", "u4", party=3, source="phone"))
    table.put_item(Item=booking(LOC_A, "2026-10-30", "u5", party=9))  # past the window
    out = body(api.handler(event({"from": "2026-10-21", "to": "2026-10-21", "locationId": LOC_A,
                                  "ahead": "3"}), None))
    assert out["upcoming"] == [{"date": "2026-10-22", "bookings": 1, "guests": 4},
                               {"date": "2026-10-23", "bookings": 0, "guests": 0},
                               {"date": "2026-10-24", "bookings": 1, "guests": 3}]
    plain = body(api.handler(event({"from": "2026-10-21", "to": "2026-10-21", "locationId": LOC_A}), None))
    assert plain["upcoming"] == []


def test_a_day_after_today_is_counted_from_upcoming(api, env):
    """Fråga Booqy's "Hur många bokningar har vi imorgon?" asks for tomorrow's range
    with ahead: current never counts days after today, upcoming does."""
    env.Table(TABLES["RESERVATION_TABLE_NAME"]).put_item(Item=booking(LOC_A, "2026-10-22", "t1", party=3))
    out = body(api.handler(event({"from": "2026-10-22", "to": "2026-10-22", "locationId": LOC_A,
                                  "compare": "none", "ahead": "1"}), None))
    assert out["current"]["bookings"] == 0
    assert out["upcoming"] == [{"date": "2026-10-22", "bookings": 1, "guests": 3}]
