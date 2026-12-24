"""finance-rollup: pulls cost, counts usage, allocates cost over the
customers active that day and writes the day rows. DynamoDB is moto; Cost
Explorer, Logs Insights, SNS and Lambda are fakes."""

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from shared import dynamo as shared_dynamo

APP = Path(__file__).parents[1] / "functions" / "finance-rollup" / "app.py"
REGION = "eu-north-1"
NOW = datetime(2026, 10, 20, 4, 30, tzinfo=timezone.utc)
A, B, GONE, NEW = "01aaaaaaaaaaaaaaaaaaaaaaaa", "01bbbbbbbbbbbbbbbbbbbbbbbb", "01gggggggggggggggggggggggg", "01nnnnnnnnnnnnnnnnnnnnnnnn"
LOC_A, LOC_B = "loc-a", "loc-b"
ALLOCATION = {"baseline": ["Amazon Route 53", "Tax"], "email": ["Amazon Simple Email Service"],
              "sms": ["Amazon Simple Notification Service"]}


def _table(res, name, gsis=()):
    attrs = [{"AttributeName": "PK", "AttributeType": "S"}, {"AttributeName": "SK", "AttributeType": "S"}]
    indexes = []
    for index, hash_key, range_key in gsis:
        attrs += [{"AttributeName": hash_key, "AttributeType": "S"}, {"AttributeName": range_key, "AttributeType": "S"}]
        indexes.append({"IndexName": index, "KeySchema": [{"AttributeName": hash_key, "KeyType": "HASH"},
                                                           {"AttributeName": range_key, "KeyType": "RANGE"}],
                        "Projection": {"ProjectionType": "ALL"}})
    res.create_table(TableName=name, BillingMode="PAY_PER_REQUEST",
                     KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
                     AttributeDefinitions=attrs, **({"GlobalSecondaryIndexes": indexes} if indexes else {}))
    return res.Table(name)


class FakeCE:
    def __init__(self, by_day=None, error=None):
        self.by_day, self.error, self.calls = by_day or {}, error, []

    def get_cost_and_usage(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        results = []
        for day, services in self.by_day.items():
            # (service, record type) keys; a plain service is usage
            results.append({"TimePeriod": {"Start": day}, "Groups": [
                {"Keys": list(s) if isinstance(s, tuple) else [s, "Usage"],
                 "Metrics": {"UnblendedCost": {"Amount": str(v), "Unit": "USD"}}} for s, v in services.items()]})
        return {"ResultsByTime": results}


class FakeLogs:
    def __init__(self, counts=None, missing=()):
        self.counts, self.missing, self.started = counts or {}, set(missing), []

    def start_query(self, **kwargs):
        groups = kwargs["logGroupNames"]
        self.started.append(groups)
        if any(g in self.missing for g in groups):
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "no group"}}, "StartQuery")
        return {"queryId": "q-" + str(len(self.started))}

    def get_query_results(self, queryId):
        rows = []
        for key, n in self.counts.items():
            tenant_id, loc = key if isinstance(key, tuple) else (key, "-")
            rows.append([{"field": "tenant", "value": tenant_id}, {"field": "loc", "value": loc}, {"field": "n", "value": str(n)}])
        return {"status": "Complete", "results": rows}

    def stop_query(self, queryId):
        return {}


class FakeClient:
    def __init__(self):
        self.calls = []

    def publish(self, **kwargs):
        self.calls.append(kwargs)

    def invoke(self, **kwargs):
        self.calls.append(kwargs)


class Context:
    invoked_function_arn = "arn:aws:lambda:eu-north-1:123456789012:function:dev-finance-rollup:live"

    def __init__(self, remaining=(600_000,)):
        self.remaining = list(remaining)

    def get_remaining_time_in_millis(self):
        return self.remaining.pop(0) if len(self.remaining) > 1 else self.remaining[0]


@pytest.fixture
def env(monkeypatch):
    values = {"ENVIRONMENT": "dev", "AWS_ACCESS_KEY_ID": "t", "AWS_SECRET_ACCESS_KEY": "t", "AWS_SESSION_TOKEN": "t",
              "AWS_DEFAULT_REGION": REGION, "FINANCE_TABLE_NAME": "test-finance", "TENANT_TABLE_NAME": "test-tenant",
              "TENANT_LIST_INDEX_NAME": "GSI1", "LOCATION_TABLE_NAME": "test-location",
              "RESERVATION_TABLE_NAME": "test-reservation", "ORDER_TABLE_NAME": "test-order",
              "LAMBDA_LOG_GROUPS": json.dumps(["/aws/lambda/dev-a", "/aws/lambda/dev-b"]),
              "COST_DAYS": "3", "USAGE_DAYS": "2", "COST_ALLOCATION": json.dumps(ALLOCATION),
              "ALERT_TOPIC_ARN": "arn:aws:sns:eu-north-1:123456789012:alerts"}
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    with mock_aws():
        shared_dynamo._resource = None
        shared_dynamo._client = None
        res = boto3.resource("dynamodb", region_name=REGION)
        tables = {"finance": _table(res, "test-finance"), "tenant": _table(res, "test-tenant", [("GSI1", "GSI1PK", "GSI1SK")]),
                  "location": _table(res, "test-location"), "reservation": _table(res, "test-reservation"),
                  "order": _table(res, "test-order")}
        for plan_id, price in (("starter", "990"), ("growth", "1990")):
            tables["tenant"].put_item(Item={"PK": f"PLAN#{plan_id}", "SK": "PLAN", "GSI1PK": "PLAN", "GSI1SK": plan_id,
                                            "planId": plan_id, "priceSek": Decimal(price)})
        for tenant_id, extra in ((A, {"createdAt": "2026-09-01T10:00:00Z", "planId": "growth",
                                      "billing": {"status": "active", "startsAt": "2026-09-01"}}),
                                 (B, {"createdAt": "2026-10-01T10:00:00Z", "planId": "starter", "status": "suspended",
                                      "billing": {"status": "active", "startsAt": "2026-10-01", "priceSek": Decimal("890")}}),
                                 (GONE, {"createdAt": "2026-01-01T10:00:00Z", "status": "offboarded",
                                         "offboardedAt": "2026-10-18T08:00:00Z"}),
                                 (NEW, {"createdAt": "2026-10-19T12:00:00Z", "status": "provisioning"})):
            tables["tenant"].put_item(Item={"PK": f"TENANT#{tenant_id}", "SK": "PROFILE", "GSI1PK": "TENANT",
                                            "GSI1SK": tenant_id, "tenantId": tenant_id, "status": "active",
                                            "name": tenant_id[:4], **extra})
        for tenant_id, loc in ((A, LOC_A), (B, LOC_B)):
            tables["location"].put_item(Item={"PK": f"TENANT#{tenant_id}", "SK": f"LOCATION#{loc}", "locationId": loc})
        # A: 3 bookings on the 18th (one hold excluded), 2 orders (one unpaid excluded)
        for i, status in enumerate(("reserved", "arrived", "held", "cancelled_no_charge")):
            tables["reservation"].put_item(Item={"PK": f"LOCATION#{LOC_A}", "SK": f"RESERVATION#2026-10-18#r{i}", "status": status})
        for i, status in enumerate(("confirmed", "completed", "pending_payment")):
            tables["order"].put_item(Item={"PK": f"LOCATION#{LOC_A}", "SK": f"ORDER#2026-10-18#o{i}", "status": status})
        tables["reservation"].put_item(Item={"PK": f"LOCATION#{LOC_B}", "SK": "RESERVATION#2026-10-19#r9", "status": "reserved"})
        # counters the senders wrote
        tables["finance"].put_item(Item={"PK": f"TENANT#{A}", "SK": "DAY#2026-10-18", "emails": 30, "sms": 0,
                                         "smsParts": 10, "invoicedSek": Decimal("1990"),
                                         "smsRevenueSek": Decimal("5.00")})   # from before SMS were included
        tables["finance"].put_item(Item={"PK": f"TENANT#{B}", "SK": "DAY#2026-10-18", "emails": 10, "sms": 5, "smsParts": 7})
        tables["finance"].put_item(Item={"PK": f"TENANT#{A}", "SK": f"LOC#{LOC_A}#DAY#2026-10-18", "emails": 30, "smsParts": 4})

        spec = importlib.util.spec_from_file_location("finance_rollup_app", APP)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        monkeypatch.setattr(module, "now_utc", lambda: NOW)
        fakes = {"ce": FakeCE({"2026-10-18": {"AWS Lambda": "6", "Amazon Route 53": "2", "Amazon Simple Email Service": "1",
                                              "Amazon Simple Notification Service": "0.5"},
                               "2026-10-19": {"AWS Lambda": "1"}}),
                 "logs": FakeLogs({(A, LOC_A): 240, (A, "-"): 60, (B, LOC_B): 100, ("stray", "-"): 7}),
                 "sns": FakeClient(), "lambda": FakeClient()}
        module._clients[("ce", "us-east-1")] = fakes["ce"]
        module._clients[("logs", None)] = fakes["logs"]
        module._clients[("sns", None)] = fakes["sns"]
        module._clients[("lambda", None)] = fakes["lambda"]
        monkeypatch.setattr(module.time, "sleep", lambda s: None)
        # Riksbank USD/SEK: Friday the 16th and Monday the 19th (none at the weekend)
        fx = {"urls": [], "rows": [{"date": "2026-10-16", "value": 10.2}, {"date": "2026-10-19", "value": 10.4}],
              "error": None}

        def http_json(url):
            fx["urls"].append(url)
            if fx["error"]:
                raise fx["error"]
            return fx["rows"]
        monkeypatch.setattr(module, "_http_json", http_json)
        yield {"app": module, "t": tables, "fx": fx, **fakes}
        shared_dynamo._resource = None
        shared_dynamo._client = None


def _row(env, pk, sk):
    return env["t"]["finance"].get_item(Key={"PK": pk, "SK": sk}).get("Item")


MONTH_SO_FAR = [f"2026-10-{d:02d}" for d in range(1, 20)]


def test_nightly_run_allocates_cost_and_counts_usage(env):
    out = env["app"].handler({}, Context())
    # every cost day is new, so the whole month so far is allocated (usage days included)
    assert out["days"] == MONTH_SO_FAR and out["warnings"] == []
    # Cost Explorer: the month so far, daily, by service and record type, nothing filtered out
    call = env["ce"].calls[0]
    assert call["TimePeriod"] == {"Start": "2026-10-01", "End": "2026-10-20"} and call["Granularity"] == "DAILY"
    assert "Filter" not in call and [g["Key"] for g in call["GroupBy"]] == ["SERVICE", "RECORD_TYPE"]
    cost = _row(env, "PLATFORM", "COST#2026-10-18")
    assert cost["usd"] == Decimal("9.5") and cost["byServiceUsd"]["AWS Lambda"] == Decimal("6")
    assert cost["byRecordTypeUsd"] == {"Usage": Decimal("9.5")} and "sek" not in cost and "usdToSek" not in cost
    # the rate is the Friday's on a Sunday, and only recorded
    assert cost["usdSek"] == Decimal("10.2") and cost["usdSekDate"] == "2026-10-16" and cost["usdSekSource"] == "Riksbank SEKUSDPMI"
    assert _row(env, "PLATFORM", "COST#2026-10-17")["usd"] == Decimal("0")

    a = _row(env, f"TENANT#{A}", "DAY#2026-10-18")
    b = _row(env, f"TENANT#{B}", "DAY#2026-10-18")
    # usage
    assert a["requests"] == 300 and a["bookings"] == 3 and a["orders"] == 2 and a["emails"] == 30
    assert b["requests"] == 100 and b["bookings"] == 0 and b["orders"] == 0 and b["sms"] == 5
    # allocation in USD: Lambda 6 by requests (4.5 / 1.5), Route 53 2 equally (1 / 1),
    # SES 1 by emails (0.75 / 0.25), SNS 0.5 by sms (0 / 0.5)
    assert a["costSplitUsd"] == {"requests": Decimal("4.5"), "baseline": Decimal("1"), "email": Decimal("0.75"), "sms": Decimal("0")}
    assert b["costSplitUsd"] == {"requests": Decimal("1.5"), "baseline": Decimal("1"), "email": Decimal("0.25"), "sms": Decimal("0.5")}
    assert a["costUsd"] == Decimal("6.25") and b["costUsd"] == Decimal("3.25")
    assert "costSek" not in a and "costSplitSek" not in a
    assert a["mrrSek"] == Decimal("1990") and b["mrrSek"] == Decimal("890") and a["planId"] == "growth"
    # SMS are included in the monthly price: counted and costed, never revenue
    assert "smsRevenueSek" not in a and "smsRevenueSek" not in b and a["smsParts"] == 10 and b["smsParts"] == 7
    # per location: A has one location that took 240 of its 300 requests and all its bookings; the
    # whole tenant cost lands on it (only location); the senders' counter on the row is kept
    loc = _row(env, f"TENANT#{A}", f"LOC#{LOC_A}#DAY#2026-10-18")
    assert loc["requests"] == 240 and loc["bookings"] == 3 and loc["orders"] == 2 and loc["emails"] == 30
    assert loc["costUsd"] == Decimal("6.25") and loc["locationId"] == LOC_A
    assert loc["smsParts"] == 4 and "smsRevenueSek" not in loc
    assert a["invoicedSek"] == Decimal("1990")  # untouched revenue field
    # the offboarded and the provisioning tenants are not customers on the 18th
    assert _row(env, f"TENANT#{GONE}", "DAY#2026-10-18") is None
    assert _row(env, f"TENANT#{NEW}", "DAY#2026-10-18") is None

    platform = _row(env, "PLATFORM", "DAY#2026-10-18")
    assert platform["activeTenants"] == 2 and platform["costUsd"] == Decimal("9.5") and "costSek" not in platform
    assert platform["usdSek"] == Decimal("10.2") and platform["usdSekDate"] == "2026-10-16"
    assert platform["mrrSek"] == Decimal("2880") and platform["requests"] == 400 and platform["bookings"] == 3
    assert platform["invoicedSek"] == Decimal("1990") and platform["emails"] == 40
    assert platform["smsParts"] == 17 and "smsRevenueSek" not in platform
    job = _row(env, "PLATFORM", "JOB#latest")
    assert job["done"] == MONTH_SO_FAR and job["warnings"] == []
    assert env["sns"].calls == []
    # an empty table has nothing to migrate
    assert _row(env, "PLATFORM", "MIGRATION#cost-usd") is not None


def test_only_days_whose_cost_changed_are_allocated_again(env):
    env["app"].handler({}, Context())
    # the next night AWS has restated the 1st (the month's tax grows there) and nothing else
    env["ce"].by_day["2026-10-01"] = {("Tax", "Tax"): "1.2"}
    out = env["app"].handler({}, Context())
    assert out["days"] == ["2026-10-01", "2026-10-18", "2026-10-19"]
    cost = _row(env, "PLATFORM", "COST#2026-10-01")
    assert cost["usd"] == Decimal("1.2") and cost["byRecordTypeUsd"] == {"Tax": Decimal("1.2")}
    # Tax is baseline: equally over the three customers active on the 1st (A, B and GONE)
    assert _row(env, f"TENANT#{A}", "DAY#2026-10-01")["costUsd"] == Decimal("0.4")
    assert _row(env, "PLATFORM", "DAY#2026-10-01")["costUsd"] == Decimal("1.2")


def test_credits_and_refunds_count_like_in_aws_billing(env):
    env["ce"].by_day["2026-10-19"] = {"AWS Lambda": "3", ("AWS Lambda", "Credit"): "-1", ("Tax", "Tax"): "0.5"}
    env["app"].handler({"from": "2026-10-19", "to": "2026-10-19"}, Context())
    cost = _row(env, "PLATFORM", "COST#2026-10-19")
    assert cost["usd"] == Decimal("2.5") and cost["byServiceUsd"]["AWS Lambda"] == Decimal("2")
    assert cost["byRecordTypeUsd"] == {"Usage": Decimal("3"), "Credit": Decimal("-1"), "Tax": Decimal("0.5")}
    assert _row(env, "PLATFORM", "DAY#2026-10-19")["costUsd"] == Decimal("2.5")


def test_whole_previous_month_is_pulled_until_it_closes(env):
    app = env["app"]
    usage, cost = app.window({}, app.date(2026, 11, 5))
    assert usage == ["2026-11-03", "2026-11-04"] and cost[0] == "2026-10-01" and cost[-1] == "2026-11-04"
    usage, cost = app.window({}, app.date(2026, 11, 11))
    assert cost[0] == "2026-11-01" and cost[-1] == "2026-11-10"
    usage, cost = app.window({}, app.date(2026, 11, 1))
    assert cost[0] == "2026-10-01" and cost[-1] == "2026-10-31"


def test_rate_falls_back_to_the_last_stored_one(env):
    env["t"]["finance"].put_item(Item={"PK": "PLATFORM", "SK": "COST#2026-09-30", "usd": Decimal("1"),
                                       "usdSek": Decimal("9.9"), "usdSekDate": "2026-09-30"})
    from urllib.error import URLError
    env["fx"]["error"] = URLError("down")
    out = env["app"].handler({"from": "2026-10-19", "to": "2026-10-19"}, Context())
    assert any("Riksbank" in w for w in out["warnings"])
    platform = _row(env, "PLATFORM", "DAY#2026-10-19")
    assert platform["costUsd"] == Decimal("1") and platform["usdSek"] == Decimal("9.9")
    assert "usdSek" not in _row(env, "PLATFORM", "COST#2026-10-19")   # never recorded as that day's rate


def test_a_re_pull_without_a_rate_keeps_the_stored_one(env):
    app = env["app"]
    app.handler({}, Context())
    before = _row(env, "PLATFORM", "COST#2026-10-18")
    from urllib.error import URLError
    env["fx"]["error"] = URLError("down")
    env["ce"].by_day["2026-10-18"] = {"AWS Lambda": "7"}       # AWS restated it
    app.handler({}, Context())
    after = _row(env, "PLATFORM", "COST#2026-10-18")
    assert after["usd"] == Decimal("7")
    for key in ("usdSek", "usdSekDate", "usdSekSource"):
        assert after[key] == before[key]
    # a kept rate is not a change: only a new amount allocates the day again
    cost = {"services": {"AWS Lambda": Decimal("7")}, "recordTypes": {"Usage": Decimal("7")}}
    assert not app.store_cost("2026-10-18", cost, None)
    assert _row(env, "PLATFORM", "COST#2026-10-18")["usdSek"] == Decimal("10.2")


def test_migration_recomputes_the_sek_history_in_usd_once(env):
    # a day the old code wrote in SEK at the fixed rate, older than the log retention
    t = env["t"]["finance"]
    t.put_item(Item={"PK": "PLATFORM", "SK": "COST#2026-09-02", "usd": Decimal("1"), "sek": Decimal("10.50"),
                     "usdToSek": Decimal("10.5"), "byServiceUsd": {"AWS Lambda": Decimal("1")}})
    t.put_item(Item={"PK": "PLATFORM", "SK": "DAY#2026-09-02", "costSek": Decimal("10.50")})
    t.put_item(Item={"PK": f"TENANT#{A}", "SK": "DAY#2026-09-02", "requests": 120, "costSek": Decimal("10.50"),
                     "costSplitSek": {"requests": Decimal("10.50")}})
    t.put_item(Item={"PK": f"TENANT#{A}", "SK": f"LOC#{LOC_A}#DAY#2026-09-02", "requests": 100, "costSek": Decimal("10.50")})
    env["ce"].by_day["2026-09-02"] = {"AWS Lambda": "1.1"}       # AWS restated it since
    out = env["app"].handler({}, Context())
    assert out["migration"] is True and out["days"][0] == "2026-09-01" and out["days"][-1] == "2026-10-19"
    assert env["ce"].calls[0]["TimePeriod"] == {"Start": "2026-09-01", "End": "2026-10-20"}
    row = _row(env, f"TENANT#{A}", "DAY#2026-09-02")
    # exact USD from Cost Explorer; the request count stored earlier is kept (logs expired)
    assert row["costUsd"] == Decimal("1.1") and row["requests"] == 120
    assert "costSek" not in row and "costSplitSek" not in row
    loc = _row(env, f"TENANT#{A}", f"LOC#{LOC_A}#DAY#2026-09-02")
    assert loc["requests"] == 100 and loc["costUsd"] == Decimal("1.1") and "costSek" not in loc
    cost = _row(env, "PLATFORM", "COST#2026-09-02")
    assert cost["usd"] == Decimal("1.1") and "usdToSek" not in cost and "sek" not in cost
    assert "costSek" not in _row(env, "PLATFORM", "DAY#2026-09-02")
    assert _row(env, "PLATFORM", "MIGRATION#cost-usd")["from"] == "2026-09-01"
    # the next night is an ordinary one
    out = env["app"].handler({}, Context())
    assert out["migration"] is False and out["days"] == ["2026-10-18", "2026-10-19"]


def test_migration_continues_across_runs(env):
    env["t"]["finance"].put_item(Item={"PK": "PLATFORM", "SK": "DAY#2026-10-02", "costSek": Decimal("1")})
    out = env["app"].handler({}, Context([10_000]))
    assert out["handedOver"] and _row(env, "PLATFORM", "MIGRATION#cost-usd") is None
    payload = json.loads(env["lambda"].calls[0]["Payload"])
    assert payload["migration"] is True and payload["from"] == "2026-10-02"
    out = env["app"].handler(payload, Context())
    assert not out["handedOver"] and _row(env, "PLATFORM", "MIGRATION#cost-usd") is not None


def test_offboarded_tenant_counts_until_its_last_day(env):
    # GONE was offboarded on the 18th: a customer on the 17th, gone on the 18th
    env["app"].handler({"from": "2026-10-17", "to": "2026-10-19"}, Context())
    gone = _row(env, f"TENANT#{GONE}", "DAY#2026-10-17")
    assert gone is not None and gone["active"] is True and gone["mrrSek"] == Decimal("0")
    assert _row(env, f"TENANT#{GONE}", "DAY#2026-10-18") is None
    assert _row(env, "PLATFORM", "DAY#2026-10-17")["activeTenants"] == 3
    assert _row(env, "PLATFORM", "DAY#2026-10-18")["churnedTenants"] == 1
    # NEW was created on the 19th but is still provisioning: counted as new, not as a customer
    platform = _row(env, "PLATFORM", "DAY#2026-10-19")
    assert platform["newTenants"] == 1 and platform["activeTenants"] == 2 and platform["churnedTenants"] == 0


def test_cost_explorer_failure_is_a_warning_and_uses_stored_cost(env):
    env["t"]["finance"].put_item(Item={"PK": "PLATFORM", "SK": "COST#2026-10-19", "usdSek": Decimal("9"),
                                       "usdSekDate": "2026-10-19", "byServiceUsd": {"AWS Lambda": Decimal("2")}})
    env["fx"]["rows"] = []
    from botocore.exceptions import ClientError
    env["ce"].error = ClientError({"Error": {"Code": "AccessDeniedException",
                                             "Message": "User not enabled for cost explorer access"}}, "GetCostAndUsage")
    out = env["app"].handler({"from": "2026-10-19", "to": "2026-10-19"}, Context())
    assert any("Cost Explorer" in w for w in out["warnings"])
    assert env["sns"].calls == []                  # a Rebuild's passing failure stays on the job row
    platform = _row(env, "PLATFORM", "DAY#2026-10-19")
    assert platform["costUsd"] == Decimal("2") and platform["usdSek"] == Decimal("9")  # as stored


def _next_day(env, monkeypatch):
    monkeypatch.setattr(env["app"], "now_utc", lambda: NOW + timedelta(days=1))


def test_a_nightly_warning_is_mailed_only_when_it_was_there_yesterday(env, monkeypatch):
    env["app"].handler({}, Context())
    from urllib.error import URLError
    env["fx"].update(error=URLError("down"), urls=[])
    env["app"].handler({}, Context())
    env["app"].handler({}, Context())                    # the same day again does not count
    assert len(env["fx"]["urls"]) == 6 and env["sns"].calls == []      # three attempts each
    _next_day(env, monkeypatch)
    env["app"].handler({}, Context())
    [mail] = env["sns"].calls
    assert "1 warning(s)" in mail["Subject"] and "Riksbank" in mail["Message"]


def test_a_day_stored_without_cost_by_a_rebuild_is_mailed_at_once(env):
    from botocore.exceptions import ClientError
    env["ce"].error = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "GetCostAndUsage")
    env["app"].handler({"from": "2026-10-17", "to": "2026-10-19"}, Context())
    [mail] = env["sns"].calls
    assert all(f"no cost known for 2026-10-{d}" in mail["Message"] for d in (17, 18, 19))
    assert "Cost Explorer:" not in mail["Message"]
    env["app"].handler({"from": "2026-09-10", "to": "2026-09-10"}, Context())      # a later Rebuild too
    assert len(env["sns"].calls) == 2 and "2026-09-10" in env["sns"].calls[1]["Message"]


def test_an_unreadable_invoice_is_mailed_once(env, invoicing, monkeypatch):
    def broken(summary, month, pulled_at):
        raise ValueError("no TotalAmount")
    monkeypatch.setattr(env["app"], "invoice_row", broken)
    env["app"].pull_invoices = lambda today, warnings, real=env["app"].pull_invoices: real(
        __import__("datetime").date(2026, 12, 13), warnings)
    env["app"].handler({}, Context())
    [mail] = env["sns"].calls
    assert "could not be read" in mail["Message"]
    env["app"].handler({}, Context())
    assert len(env["sns"].calls) == 1


def test_a_continuation_carries_the_warnings_to_the_last_run(env):
    env["ce"].error = None
    from urllib.error import URLError
    env["fx"]["error"] = URLError("down")
    env["app"].handler({"from": "2026-10-17", "to": "2026-10-19", "scheduled": True}, Context([10_000]))
    payload = json.loads(env["lambda"].calls[0]["Payload"])
    assert payload["scheduled"] is True and payload["warnings"][0][0] == "fx"
    env["fx"]["error"] = None
    out = env["app"].handler(payload, Context())
    assert any("Riksbank" in w for w in out["warnings"])


def test_a_failed_log_query_on_a_new_day_stores_nothing(env, monkeypatch):
    from botocore.exceptions import ClientError

    def fail(**kwargs):
        raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "StartQuery")

    monkeypatch.setattr(env["logs"], "start_query", fail)
    out = env["app"].handler({"from": "2026-10-19", "to": "2026-10-19"}, Context())
    assert out["days"] == []
    assert any(w.startswith("2026-10-19:") and "not stored" in w for w in out["warnings"])
    assert _row(env, f"TENANT#{A}", "DAY#2026-10-19") is None
    assert _row(env, "PLATFORM", "DAY#2026-10-19") is None


def test_a_failed_log_query_keeps_the_stored_counts_instead_of_a_partial_one(env, monkeypatch):
    first = env["app"].handler({"from": "2026-10-18", "to": "2026-10-18"}, Context())
    assert first["days"] == ["2026-10-18"]
    stored = _row(env, f"TENANT#{A}", "DAY#2026-10-18")["requests"]
    assert stored == 300
    from botocore.exceptions import ClientError

    def fail(**kwargs):
        raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "StartQuery")

    monkeypatch.setattr(env["logs"], "start_query", fail)
    out = env["app"].handler({"from": "2026-10-18", "to": "2026-10-18"}, Context())
    assert out["days"] == []
    assert any(w.startswith("2026-10-18:") and "not stored" in w for w in out["warnings"])
    assert _row(env, f"TENANT#{A}", "DAY#2026-10-18")["requests"] == stored


def test_a_tenant_whose_locations_cannot_be_read_fails_the_day_instead_of_storing_zeros(env, monkeypatch):
    from botocore.exceptions import ClientError

    def fail(tenant_id):
        raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "x"}}, "Query")

    monkeypatch.setattr(env["app"], "list_locations", fail)
    out = env["app"].handler({"from": "2026-10-18", "to": "2026-10-18"}, Context())
    assert out["days"] == [] and any(w.startswith("2026-10-18:") for w in out["warnings"])
    row = env["t"]["finance"].get_item(Key={"PK": f"TENANT#{A}", "SK": "DAY#2026-10-18"}).get("Item") or {}
    assert "bookings" not in row and "computedAt" not in row


def test_missing_log_group_is_skipped(env):
    env["logs"].missing = {"/aws/lambda/dev-b"}
    out = env["app"].handler({"from": "2026-10-18", "to": "2026-10-18"}, Context())
    assert out["warnings"] == []
    assert _row(env, f"TENANT#{A}", "DAY#2026-10-18")["requests"] == 300
    assert env["logs"].started[-2:] == [["/aws/lambda/dev-a"], ["/aws/lambda/dev-b"]]


def test_range_is_capped_at_yesterday_and_continues_near_timeout(env):
    out = env["app"].handler({"from": "2026-10-17", "to": "2026-10-25"}, Context([10_000]))
    assert out["days"] == ["2026-10-17"] and out["handedOver"] == ["2026-10-18", "2026-10-19"]
    payload = json.loads(env["lambda"].calls[0]["Payload"])
    assert payload == {"from": "2026-10-18", "to": "2026-10-19", "round": 1, "scheduled": False, "warnings": []}
    assert env["lambda"].calls[0]["InvocationType"] == "Event"
    assert env["sns"].calls == []  # the continuation reports, not this run


def test_no_customers_leaves_cost_unallocated(env):
    for tenant_id in (A, B, GONE, NEW):
        env["t"]["tenant"].delete_item(Key={"PK": f"TENANT#{tenant_id}", "SK": "PROFILE"})
    env["app"].handler({"from": "2026-10-18", "to": "2026-10-18"}, Context())
    platform = _row(env, "PLATFORM", "DAY#2026-10-18")
    assert platform["activeTenants"] == 0 and platform["unallocatedUsd"] == Decimal("9.5")


def test_cost_split_by_location(env):
    app = env["app"]
    split = app.split_by_location(Decimal("100"), {"x": {"requests": 30}, "y": {"requests": 10}})
    assert split == {"x": Decimal("75.0000"), "y": Decimal("25.0000")}
    split = app.split_by_location(Decimal("100"), {"x": {"requests": 0, "bookings": 1, "orders": 1}, "y": {"requests": 0, "bookings": 2}})
    assert split == {"x": Decimal("50.0000"), "y": Decimal("50.0000")}
    split = app.split_by_location(Decimal("90"), {"x": {}, "y": {}, "z": {}})
    assert split["x"] == Decimal("30.0000")
    assert app.split_by_location(Decimal("90"), {}) == {}


def test_allocation_falls_back_to_equal_split_without_usage(env):
    app = env["app"]
    totals = app.bucket_totals({"AWS Lambda": Decimal("1"), "Tax": Decimal("1")}, app._allocation())
    assert totals == {"baseline": Decimal("1"), "requests": Decimal("1"), "email": Decimal("0"), "sms": Decimal("0")}
    split = app.allocate(totals, {A: {"requests": 0}, B: {"requests": 0}})
    assert split[A]["total"] == Decimal("1") and split[B]["requests"] == Decimal("0.5")


def test_days_older_than_the_log_retention_are_not_queried(env):
    out = env["app"].handler({"from": "2026-09-01", "to": "2026-09-03"}, Context())
    assert out["days"] == ["2026-09-01", "2026-09-02", "2026-09-03"]
    assert env["logs"].started == []
    skipped = [w for w in out["warnings"] if w.startswith("request counts not available")]
    assert skipped == [w for w in skipped if "2026-09-01 to 2026-09-03 (3 day(s))" in w] and len(skipped) == 1
    assert not any(w.startswith("request count failed") for w in out["warnings"])


def test_logs_before_the_log_groups_existed_count_as_skipped(env, monkeypatch):
    from botocore.exceptions import ClientError

    def refuse(**kwargs):
        raise ClientError({"Error": {"Code": "MalformedQueryException", "Message":
                          "Query's end date and time is either before the log groups creation time or exceeds "
                          "the log groups log retention settings"}}, "StartQuery")

    monkeypatch.setattr(env["logs"], "start_query", refuse)
    out = env["app"].handler({"from": "2026-10-18", "to": "2026-10-18"}, Context())
    assert out["days"] == ["2026-10-18"]
    assert [w for w in out["warnings"] if "request count" in w] == [
        w for w in out["warnings"] if w.startswith("request counts not available for 2026-10-18 (1 day(s))")]
    assert _row(env, f"TENANT#{A}", "DAY#2026-10-18")["requests"] == 0


def test_mrr_follows_the_agreement_not_stripe(env):
    app = env["app"]
    plans = {"starter": Decimal("990")}
    assert app.mrr_on({"planId": "starter", "billing": {"status": "active", "startsAt": "2026-10-01"}}, plans, "2026-10-18") == Decimal("990.00")
    assert app.mrr_on({"planId": "starter", "billing": {"status": "active", "startsAt": "2026-10-01", "priceSek": 790}}, plans, "2026-10-18") == Decimal("790.00")
    assert app.mrr_on({"planId": "starter", "billing": {"status": "ending", "startsAt": "2026-10-01", "endsAt": "2026-10-24"}}, plans, "2026-10-25") == Decimal("0")
    assert app.mrr_on({"planId": "starter", "billing": {"status": "active", "startsAt": "2026-10-20"}}, plans, "2026-10-18") == Decimal("0")
    assert app.mrr_on({"planId": "starter", "billing": {"status": "ended"}}, plans, "2026-10-18") == Decimal("0")
    assert app.mrr_on({"planId": "starter"}, plans, "2026-10-18") == Decimal("0")
    # the Free plan: an agreement may run, nothing is charged
    assert app.mrr_on({"planId": "free", "billing": {"status": "active", "startsAt": "2026-10-01"}},
                      {**plans, "free": Decimal("0")}, "2026-10-18") == Decimal("0")
    assert app.mrr_on({"planId": "free", "billing": {"status": "active", "startsAt": "2026-10-01", "priceSek": 500}},
                      plans, "2026-10-18") == Decimal("0")


# --- AWS invoices -----------------------------------------------------------------------------

def _block(currency, before, tax, total, rate=None, vat=None, discounts="0"):
    block = {"CurrencyCode": currency, "TotalAmountBeforeTax": before, "TotalAmount": total,
             "AmountBreakdown": {"SubTotalAmount": before, "Discounts": {"TotalAmount": discounts},
                                 "Taxes": {"TotalAmount": tax,
                                           "Breakdown": [{"Description": "VAT", "Amount": tax, "Rate": vat}] if vat else []}}}
    if rate:
        block["CurrencyExchangeDetails"] = {"SourceCurrencyCode": "USD", "TargetCurrencyCode": currency, "Rate": rate}
    return block


def _invoice(invoice_id, billing_entity, usd, sek, rate, payment=True, invoice_type="INVOICE", month=11, vat="25"):
    summary = {"InvoiceId": invoice_id, "AccountId": "877653167825", "InvoiceType": invoice_type,
               "IssuedDate": datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc),
               "Entity": {"InvoicingEntity": "Amazon Web Services EMEA SARL" if billing_entity == "AWS" and payment
                          else "Amazon Web Services, Inc.", "BillingEntity": billing_entity},
               "BillingPeriod": {"Month": month, "Year": 2026},
               "BaseCurrencyAmount": _block("USD", *usd, vat=vat),
               "TaxCurrencyAmount": _block("SEK", *sek, rate=rate, vat=vat)}
    if payment:
        summary["DueDate"] = datetime(2026, 12, 30, tzinfo=timezone.utc)
        summary["PaymentCurrencyAmount"] = _block("SEK", *sek, rate=rate, vat=vat)
    return summary


# November 2026 as the Invoicing API returned it (the whole organization)
NOVEMBER = [
    _invoice("EUINSE26-509870", "AWS", ("146.30", "36.58", "182.88"), ("1485.42", "371.36", "1856.78"), "10.15326259038"),
    _invoice("IINSE26-19197", "AWS_MARKETPLACE", ("4.61", "1.15", "5.76"), ("47.78", "11.92", "59.70"), "10.3652260002",
             payment=False),
    _invoice("AMCSUS-IN-SE-2026-266", "AWS", ("1.90", "0.48", "2.38"), ("19.69", "4.98", "24.67"), "8.27", payment=False),
]


MANAGEMENT = "388343452097"      # the management account: lists every invoice of the organization


class FakeInvoicing:
    def __init__(self, by_month=None, error=None, page_size=2):
        self.by_month, self.error, self.page_size, self.calls = by_month or {}, error, page_size, []

    def list_invoice_summaries(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        period = kwargs["Filter"]["BillingPeriod"]
        items = self.by_month.get((period["Year"], period["Month"]), [])
        start = int(kwargs.get("NextToken") or 0)
        page = {"InvoiceSummaries": items[start:start + self.page_size]}
        if start + self.page_size < len(items):
            page["NextToken"] = str(start + self.page_size)
        return page


@pytest.fixture
def invoicing(env, monkeypatch):
    monkeypatch.setenv("AWS_INVOICE_ACCOUNT_ID", MANAGEMENT)
    fake = FakeInvoicing({(2026, 11): list(NOVEMBER)})
    env["app"]._clients[("invoicing", "us-east-1")] = fake
    return fake


def _invoice_rows(env, month):
    from boto3.dynamodb.conditions import Key
    return env["t"]["finance"].query(KeyConditionExpression=Key("PK").eq("PLATFORM")
                                     & Key("SK").begins_with(f"AWSINVOICE#{month}#"))["Items"]


def test_invoices_of_the_last_months_are_stored_exactly(env, invoicing):
    warnings = []
    from datetime import date
    assert env["app"].pull_invoices(date(2026, 12, 13), warnings) == 3 and warnings == []
    # the current month and the 3 before, all pages, by the receiving account
    periods = [(c["Filter"]["BillingPeriod"]["Year"], c["Filter"]["BillingPeriod"]["Month"]) for c in invoicing.calls]
    assert periods == [(2026, 12), (2026, 11), (2026, 11), (2026, 10), (2026, 9)]
    assert invoicing.calls[2]["NextToken"] == "2"
    assert all(c["Selector"] == {"ResourceType": "ACCOUNT_ID", "Value": MANAGEMENT} for c in invoicing.calls)

    rows = {r["invoiceId"]: r for r in _invoice_rows(env, "2026-11")}
    assert set(rows) == {"EUINSE26-509870", "IINSE26-19197", "AMCSUS-IN-SE-2026-266"}
    emea = rows["EUINSE26-509870"]
    assert emea["SK"] == "AWSINVOICE#2026-11#EUINSE26-509870" and emea["month"] == "2026-11"
    assert emea["sek"] == {"beforeTax": "1485.42", "discounts": "0", "tax": "371.36", "total": "1856.78"}
    assert emea["usd"]["total"] == "182.88" and emea["sekRate"] == "10.15326259038" and emea["vatRate"] == "25"
    assert emea["issuedDate"] == "2026-12-02" and emea["dueDate"] == "2026-12-30" and emea["paymentCurrency"] == "SEK"
    assert emea["invoicingEntity"] == "Amazon Web Services EMEA SARL" and emea["billingEntity"] == "AWS"
    assert emea["invoiceType"] == "INVOICE" and emea["accountId"] == "877653167825" and emea["pulledAt"]
    # without a payment currency the SEK comes from the tax currency
    market = rows["IINSE26-19197"]
    assert market["sek"]["total"] == "59.70" and "paymentCurrency" not in market and "dueDate" not in market
    assert emea["paid"] is True and market["paid"] is False
    # the exact month: summed in cents, no conversion
    total = sum(Decimal(r["sek"]["total"]) for r in rows.values())
    vat = sum(Decimal(r["sek"]["tax"]) for r in rows.values())
    assert (total, vat, total - vat) == (Decimal("1941.15"), Decimal("388.26"), Decimal("1552.89"))
    assert sum(Decimal(r["usd"]["total"]) for r in rows.values()) == Decimal("191.02")


def _management_november():
    """November 2026 exactly as ListInvoiceSummaries returned it from the
    management account (aws invoicing list-invoice-summaries, Selector
    ACCOUNT_ID=388343452097): both AWS Inc invoices appear twice, as the
    commercial invoice and as its tax document."""
    return json.loads((Path(__file__).parent / "fixtures" / "aws_invoices_2026_11.json").read_text(encoding="utf-8"))


def test_the_management_accounts_november_is_the_four_card_charges(env, invoicing):
    from datetime import date
    summaries = _management_november()
    assert len(summaries) == 6
    invoicing.by_month[(2026, 11)] = summaries
    warnings = []
    assert env["app"].pull_invoices(date(2026, 12, 13), warnings) == 4 and warnings == []
    rows = {r["invoiceId"]: r for r in _invoice_rows(env, "2026-11")}
    # the tax documents stay (Swedish VAT invoice numbers), their commercial copies go
    assert set(rows) == {"EUINSE26-509870", "EUINSE26-509869", "IINSE26-19197", "AMCSUS-IN-SE-2026-266"}
    assert rows["IINSE26-19197"]["commercialInvoiceId"] == "2945706569"
    assert rows["AMCSUS-IN-SE-2026-266"]["commercialInvoiceId"] == "2945714341"
    assert "commercialInvoiceId" not in rows["EUINSE26-509870"]
    # the four card charges: 1 856,78 + 25,39 + 24,67 + 59,70
    assert {k: r["sek"]["total"] for k, r in rows.items()} == {
        "EUINSE26-509870": "1856.78", "EUINSE26-509869": "25.39",
        "IINSE26-19197": "59.70", "AMCSUS-IN-SE-2026-266": "24.67"}
    total = sum(Decimal(r["sek"]["total"]) for r in rows.values())
    vat = sum(Decimal(r["sek"]["tax"]) for r in rows.values())
    assert (total, vat, total - vat) == (Decimal("1966.54"), Decimal("393.34"), Decimal("1573.20"))
    assert sum(Decimal(r["usd"]["total"]) for r in rows.values()) == Decimal("193.52")
    # all four are paid by card: the tax document takes the payment from its commercial invoice
    assert all(r["paid"] is True and r["paymentCurrency"] == "SEK" for r in rows.values())
    market = rows["IINSE26-19197"]
    assert market["accountId"] == "877653167825" and market["dueDate"] == "2026-12-01"
    assert market["sekRate"] == "10.3652260002" and market["vatRate"] == "0.25"
    assert rows["EUINSE26-509869"]["accountId"] == MANAGEMENT


def test_a_stored_commercial_copy_is_removed_once_its_tax_document_is_listed(env, invoicing):
    from datetime import date
    summaries = _management_november()
    commercial = [s for s in summaries if s["InvoiceId"] in ("2945706569", "2945714341")]
    invoicing.by_month[(2026, 11)] = commercial + [s for s in summaries if s["InvoiceId"].startswith("EUINSE")]
    env["app"].pull_invoices(date(2026, 12, 13), [])
    assert {"2945706569", "2945714341"} <= {r["invoiceId"] for r in _invoice_rows(env, "2026-11")}
    invoicing.by_month[(2026, 11)] = summaries
    env["app"].pull_invoices(date(2026, 12, 14), [])
    rows = _invoice_rows(env, "2026-11")
    assert len(rows) == 4 and sum(Decimal(r["sek"]["total"]) for r in rows) == Decimal("1966.54")


def test_a_tax_document_without_sek_takes_it_from_its_commercial_invoice(env, invoicing):
    from datetime import date
    summaries = _management_november()
    tax_doc = next(s for s in summaries if s["InvoiceId"] == "IINSE26-19197")
    commercial = next(s for s in summaries if s["InvoiceId"] == "2945706569")
    del tax_doc["TaxCurrencyAmount"]
    invoicing.by_month[(2026, 11)] = [commercial, tax_doc]
    env["app"].pull_invoices(date(2026, 12, 13), [])
    rows = _invoice_rows(env, "2026-11")
    assert [r["invoiceId"] for r in rows] == ["IINSE26-19197"]
    assert rows[0]["sek"] == {"beforeTax": "47.78", "discounts": "0", "tax": "11.92", "total": "59.70"}
    assert rows[0]["usd"]["total"] == "5.76" and rows[0]["paid"] is True


def test_a_copy_without_its_partner_is_kept(env, invoicing):
    from datetime import date
    summaries = _management_november()
    invoicing.by_month[(2026, 11)] = [s for s in summaries if s["InvoiceId"] in ("IINSE26-19197", "2945714341")]
    env["app"].pull_invoices(date(2026, 12, 13), [])
    rows = {r["invoiceId"]: r for r in _invoice_rows(env, "2026-11")}
    assert set(rows) == {"IINSE26-19197", "2945714341"}
    assert rows["IINSE26-19197"]["paid"] is False and rows["2945714341"]["paid"] is True


def test_a_reissued_invoice_replaces_the_old_one(env, invoicing):
    from datetime import date
    env["app"].pull_invoices(date(2026, 12, 13), [])
    corrected = _invoice("EUINSE26-600001", "AWS", ("146.30", "36.58", "182.88"), ("1485.42", "371.36", "1856.78"), "10.15")
    invoicing.by_month[(2026, 11)] = [corrected] + NOVEMBER[1:]
    env["app"].pull_invoices(date(2026, 12, 14), [])
    ids = {r["invoiceId"] for r in _invoice_rows(env, "2026-11")}
    assert ids == {"EUINSE26-600001", "IINSE26-19197", "AMCSUS-IN-SE-2026-266"}


def test_a_failed_cleanup_warns_for_its_month_and_the_other_months_go_on(env, invoicing, monkeypatch):
    from datetime import date
    from botocore.exceptions import ClientError
    finance = env["t"]["finance"]
    # a stale row in the current month, whose removal fails
    finance.put_item(Item={"PK": "PLATFORM", "SK": "AWSINVOICE#2026-12#OLD-1", "invoiceId": "OLD-1"})
    real_table = env["app"].dynamo.table

    class NoDelete:
        def __init__(self, table):
            self._table = table

        def __getattr__(self, name):
            return getattr(self._table, name)

        def delete_item(self, **kwargs):
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "DeleteItem")
    monkeypatch.setattr(env["app"].dynamo, "table", lambda name: NoDelete(real_table(name)))
    warnings = []
    assert env["app"].pull_invoices(date(2026, 12, 13), warnings) == 3
    # November (pulled after the failed December cleanup) is still stored
    assert len(_invoice_rows(env, "2026-11")) == 3
    assert len(warnings) == 1 and warnings[0].startswith("AWS invoices for 2026-12: could not remove stale rows")


def test_a_credit_memo_is_stored_negative_and_receipts_are_skipped(env, invoicing):
    from datetime import date
    memo = _invoice("CM-1", "AWS", ("10.00", "2.50", "12.50"), ("101.20", "25.30", "126.50"), "10.12",
                    invoice_type="CREDIT_MEMO")
    already_negative = _invoice("CM-2", "AWS", ("-1.00", "-0.25", "-1.25"), ("-10.00", "-2.50", "-12.50"), "10",
                                invoice_type="CREDIT_MEMO")
    receipt = _invoice("PR-1", "AWS", ("1", "0", "1"), ("10", "0", "10"), "10", invoice_type="PAYMENT_RECEIPT")
    invoicing.by_month[(2026, 11)] = [memo, already_negative, receipt]
    env["app"].pull_invoices(date(2026, 12, 13), [])
    rows = {r["invoiceId"]: r for r in _invoice_rows(env, "2026-11")}
    assert set(rows) == {"CM-1", "CM-2"}
    assert rows["CM-1"]["sek"] == {"beforeTax": "-101.20", "discounts": "0", "tax": "-25.30", "total": "-126.50"}
    assert rows["CM-1"]["usd"]["total"] == "-12.50" and rows["CM-1"]["invoiceType"] == "CREDIT_MEMO"
    assert rows["CM-2"]["sek"]["total"] == "-12.50"


def test_an_invoice_without_sek_keeps_only_usd(env, invoicing):
    from datetime import date
    usd_only = _invoice("US-1", "AWS", ("5.00", "0", "5.00"), ("5.00", "0", "5.00"), None, payment=False, vat=None)
    usd_only["TaxCurrencyAmount"]["CurrencyCode"] = "USD"
    invoicing.by_month[(2026, 11)] = [usd_only]
    env["app"].pull_invoices(date(2026, 12, 13), [])
    row = _invoice_rows(env, "2026-11")[0]
    assert "sek" not in row and "sekRate" not in row and row["usd"]["total"] == "5.00"


def test_invoices_are_skipped_without_the_account_id(env):
    from datetime import date
    fake = FakeInvoicing({(2026, 11): list(NOVEMBER)})
    env["app"]._clients[("invoicing", "us-east-1")] = fake
    assert env["app"].pull_invoices(date(2026, 12, 13), []) == 0 and fake.calls == []


def test_the_invoice_role_is_assumed_when_set(env, invoicing, monkeypatch):
    from datetime import date
    role = f"arn:aws:iam::{MANAGEMENT}:role/booqy-invoice-reader"
    monkeypatch.setenv("AWS_INVOICE_ROLE_ARN", role)

    class FakeSts:
        calls = []

        def assume_role(self, **kwargs):
            self.calls.append(kwargs)
            return {"Credentials": {"AccessKeyId": "a", "SecretAccessKey": "s", "SessionToken": "t"}}
    sts, made = FakeSts(), []
    env["app"]._clients[("sts", None)] = sts

    def client(service, **kwargs):
        made.append((service, kwargs))
        return invoicing
    monkeypatch.setattr(env["app"].boto3, "client", client)
    assert env["app"].pull_invoices(date(2026, 12, 13), []) == 3
    assert sts.calls == [{"RoleArn": role, "RoleSessionName": "finance-rollup"}]
    assert made == [("invoicing", {"region_name": "us-east-1", "aws_access_key_id": "a",
                                   "aws_secret_access_key": "s", "aws_session_token": "t"})]


def test_an_invoicing_failure_is_a_warning_and_the_rollup_goes_on(env, invoicing, monkeypatch):
    from botocore.exceptions import ClientError
    env["app"].pull_invoices(__import__("datetime").date(2026, 12, 13), [])
    invoicing.error = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "ListInvoiceSummaries")
    out = env["app"].handler({}, Context())
    assert out["days"] == MONTH_SO_FAR and out["invoices"] == 0
    assert any(w.startswith("AWS invoices for 2026-10") for w in out["warnings"])
    assert env["sns"].calls == []              # the first night: it may pass
    _next_day(env, monkeypatch)
    env["app"].handler({}, Context())
    assert len(env["sns"].calls) == 1          # still failing: one email for the run
    # a failed pull never deletes what an earlier run stored
    assert len(_invoice_rows(env, "2026-11")) == 3


def test_an_unexpected_invoicing_error_never_stops_the_rollup(env, invoicing, monkeypatch):
    def boom():
        raise RuntimeError("broken")
    monkeypatch.setattr(env["app"], "invoicing_client", boom)
    out = env["app"].handler({}, Context())
    assert out["days"] == MONTH_SO_FAR and "AWS invoices: broken" in out["warnings"]


def test_the_nightly_run_pulls_the_invoices(env, invoicing):
    out = env["app"].handler({}, Context())
    # 2026-10-20: October back to July, nothing for November yet
    assert out["invoices"] == 0 and out["warnings"] == []
    assert [c["Filter"]["BillingPeriod"]["Month"] for c in invoicing.calls] == [10, 9, 8, 7]
