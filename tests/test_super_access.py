"""Booqy super users (docs/SUPER-ACCESS.md), proven over every restaurant route.

tests/fixtures/tenant_jwt_routes.json is the list of routes behind the tenant
pool's JWT authorizer (infrastructure/network/api-gateway/*.tf). A route that
is not in shared/super_policy.RULES is refused by the real Lambda handler; a
new Lambda in the list without the gate fails here.
"""

import ast
import importlib.util
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from shared import super_access, super_context, super_policy
from shared import tenant as shared_tenant
from tenant_support import (LOC_A, LOC_B, REGION, TENANT_A, TENANT_B, TENANT_TABLE, USER_TABLE_DEFAULT,
                            features_on, location_row, seed_tenancy, tenant_row)
from shared import contracts

ROOT = Path(__file__).parents[1]
ROUTES = json.loads((ROOT / "tests" / "fixtures" / "tenant_jwt_routes.json").read_text())
ACCESS_LOG = TENANT_TABLE + "-access-log"
SUPER_SUB = "super-sub-1"
OPERATOR = "op@booqy.se"
ALLOWED = sorted(r for r in ROUTES if r in super_policy.RULES)
DENIED = sorted(r for r in ROUTES if r not in super_policy.RULES)

# Routes that must never open, whatever the allowlist says later.
NEVER = re.compile(
    r"stripe|billing|gift-cards|accounting|personalliggare|/payment|refund|invoice|mark-paid|offer/send|"
    r"offer/version|/offer$|restaurant-sign|guarantee-link|/dpa/|/terms/|site-builder|events/\{eventId\}/orders|"
    r"/cancel$.*events|^(POST|PUT|PATCH|DELETE) /users/|guests/erase|exports|connection/(start|callback)")
NEVER_EXCEPT = {  # matched by the words above, but about neither money nor accounts
    f"POST /locations/{{locationId}}/waitlist/{{entryId}}/offer",       # offers a free table
}


def _iso(delta):
    return (datetime.now(timezone.utc) + delta).isoformat(timespec="seconds").replace("+00:00", "Z")


def access_block(**session):
    return {"version": 1,
            "grants": {OPERATOR: {"name": "Op", "grantedBy": "boss@booqy.se", "grantedAt": _iso(timedelta(days=-1))}},
            "sessions": {SUPER_SUB: {"operator": OPERATOR, "name": "Op", "reason": "setup help",
                                     "openedAt": _iso(timedelta(minutes=-1)), "expiresAt": _iso(timedelta(hours=2)),
                                     **session}}}


def super_claims(tenant_id=TENANT_A):
    return {"sub": SUPER_SUB, "tenant_id": tenant_id, "role": "super_user", "cognito:groups": "[super_user]"}


def event_for(route, *, body=None, params=None, query=None, claims=None):
    method, template = route.split(" ", 1)
    values = {"locationId": LOC_A, "proxy": "items", **(params or {})}
    path = re.sub(r"\{(\w+)\+?\}", lambda m: values.get(m.group(1), f"{m.group(1)}-1"), template)
    names = re.findall(r"\{(\w+)\+?\}", template)
    event = {"routeKey": route, "rawPath": path,
             "pathParameters": {n: values.get(n, f"{n}-1") for n in names},
             "requestContext": {"http": {"method": method, "path": path},
                                "authorizer": {"jwt": {"claims": claims or super_claims()}}}}
    if body is not None:
        event["body"] = json.dumps(body)
    if query:
        event["queryStringParameters"] = query
    return event


def env_names():
    found = set()
    for path in [*ROOT.glob("functions/*/*.py"), *ROOT.glob("shared/**/*.py")]:
        found |= set(re.findall(r"environ(?:\.get\(|\[)\s*[\"']([A-Z][A-Z0-9_]+)[\"']", path.read_text()))
    return found


@pytest.fixture
def world(monkeypatch):
    for name in env_names():
        if not name.startswith("AWS_"):
            value = "7" if re.search(r"DAYS|SECONDS|MINUTES|LIMIT|MAX|TTL|HOURS|COUNT", name) else f"test-{name.lower()}"
            monkeypatch.setenv(name, value)
    for key, value in {"ENVIRONMENT": "dev", "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                       "AWS_DEFAULT_REGION": REGION, "AWS_REGION": REGION}.items():
        monkeypatch.setenv(key, value)
    with mock_aws():
        seed_tenancy(monkeypatch, tenant_a=tenant_row(TENANT_A, features=features_on(*contracts.NEW_FEATURE_KEYS),
                                                      booqyAccess=access_block()))
        monkeypatch.setenv("USER_TABLE_NAME", USER_TABLE_DEFAULT)
        boto3.client("dynamodb", region_name=REGION).create_table(
            TableName=ACCESS_LOG, BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                                  {"AttributeName": "SK", "AttributeType": "S"}])
        yield boto3.resource("dynamodb", region_name=REGION)
    shared_tenant.reset_caches()
    super_context.clear()


def load(function):
    spec = importlib.util.spec_from_file_location(
        "super_" + function.replace("-", "_"), ROOT / "functions" / function / "app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def log_rows(world, tenant_id=TENANT_A):
    items = world.Table(ACCESS_LOG).scan()["Items"]
    return [i for i in items if i["PK"] == f"TENANT#{tenant_id}"]


def body_of(response):
    return json.loads(response.get("body") or "null")


def money_keys(value, rule):
    if isinstance(value, dict):
        for key, item in value.items():
            if super_access.is_money_key(key, rule.keep):
                yield key
            yield from money_keys(item, rule)
    elif isinstance(value, list):
        for item in value:
            yield from money_keys(item, rule)


# --- the whole surface -----------------------------------------------------------

def test_every_allowlisted_route_exists():
    assert sorted(set(super_policy.RULES) - set(ROUTES)) == []


def test_money_account_and_legal_routes_are_not_allowlisted():
    assert [r for r in ALLOWED if NEVER.search(r) and r not in NEVER_EXCEPT] == []
    assert len(DENIED) >= 80


@pytest.mark.parametrize("function", sorted(set(ROUTES.values())))
def test_every_restaurant_lambda_has_the_gate_outermost(function):
    tree = ast.parse((ROOT / "functions" / function / "app.py").read_text())
    handler = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "handler"][-1]
    assert ast.unparse(handler.decorator_list[0]) == "super_access.guard"


@pytest.mark.parametrize("function", sorted({ROUTES[r] for r in DENIED}))
def test_the_real_handler_refuses_every_denied_route(world, function):
    module = load(function)
    routes = [r for r in DENIED if ROUTES[r] == function]
    for route in routes:
        response = module.handler(event_for(route, body={}), None)
        assert (response["statusCode"], body_of(response)) == (403, {"error": "super_forbidden"}), route
    rows = log_rows(world)
    assert sorted(r["routeKey"] for r in rows) == routes
    assert {r["outcome"] for r in rows} == {"refused"} and {r["operator"] for r in rows} == {OPERATOR}


# A body and sub-path the rule accepts, where an empty one would be refused.
SAMPLES = {
    "POST /locations/{locationId}/reservations/{reservationId}/status": {"body": {"status": "arrived"}},
    "PUT /locations/{locationId}/orders/{proxy+}": {"params": {"proxy": "o1/status"}, "body": {"status": "ready"}},
    "PUT /tenant/setup/skips": {"body": {"step": "menu"}},
}


def sample(route):
    rule = super_policy.RULES[route]
    given = SAMPLES.get(route, {})
    params = dict(given.get("params") or {})
    if rule.sub is not None and "proxy" not in params:
        pattern = rule.sub[0]
        params["proxy"] = "items" if pattern == "**" else pattern.replace("{}", "x1")
    method = route.split(" ", 1)[0]
    return event_for(route, params=params, body=given.get("body", None if method == "GET" else {}))


@pytest.mark.parametrize("route", ALLOWED)
def test_an_allowed_route_passes_the_gate_and_loses_money(world, route):
    seen = {}

    @super_access.guard
    def handler(event, context=None):
        seen["super"] = super_context.active()["operator"]
        return {"statusCode": 200, "body": json.dumps(
            {"name": "x", "revenueOre": 5, "stripeAccountId": "acct", "rows": [{"refundedAmount": 1, "seats": 2}]})}

    response = handler(sample(route), None)
    assert response["statusCode"] == 200, body_of(response)
    assert seen == {"super": OPERATOR} and super_context.active() is None
    shown = body_of(response)
    rule = super_policy.RULES[route]
    assert list(money_keys(shown, rule)) == []
    assert shown["rows"][0]["seats"] == 2
    assert [(r["routeKey"], r["outcome"]) for r in log_rows(world)] == [(route, "allowed")]


@pytest.mark.parametrize("function", sorted({ROUTES[r] for r in ALLOWED}))
def test_the_real_handler_never_answers_with_money(world, function):
    module = load(function)
    for route in [r for r in ALLOWED if ROUTES[r] == function]:
        try:
            response = module.handler(sample(route), None)
        except Exception:  # noqa: BLE001 - this world has only the tenancy tables
            continue
        finally:
            assert super_context.active() is None, route
        try:
            shown = json.loads(response.get("body") or "null")
        except ValueError:
            shown = None
        assert list(money_keys(shown, super_policy.RULES[route])) == [] or response["statusCode"] >= 400, route
        assert not (response["statusCode"] == 403 and (shown or {}).get("error") in
                    ("no_tenant", "owner_only", "no_access")), (route, shown)


# --- the session -----------------------------------------------------------------

def ok_handler(event, context=None):
    return {"statusCode": 200, "body": "{}"}


def call(event):
    return super_access.guard(ok_handler)(event, None)


def set_access(world, block):
    world.Table(TENANT_TABLE).update_item(
        Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"}, UpdateExpression="SET booqyAccess = :b",
        ExpressionAttributeValues={":b": block})


@pytest.mark.parametrize("block", [
    {},
    {**access_block(), "grants": {}},                                   # grant removed
    {**access_block(), "sessions": {}},                                 # session closed
    access_block(expiresAt="2020-01-01T00:00:00Z"),                     # expired
    access_block(expiresAt="not a date"),
])
def test_no_live_session_no_access_from_the_next_request(world, block):
    assert call(event_for("GET /locations"))["statusCode"] == 200
    set_access(world, block)
    response = call(event_for("GET /locations"))
    assert body_of(response) == {"error": "super_session_ended"}


def test_a_session_never_reaches_another_restaurant(world):
    response = call(event_for("GET /locations", claims=super_claims(TENANT_B)))
    assert body_of(response) == {"error": "super_session_ended"}


def test_group_alone_makes_a_super_user(world):
    claims = {"sub": SUPER_SUB, "tenant_id": TENANT_A, "role": "owner_user", "cognito:groups": "[owner_user super_user]"}
    assert super_access.is_super(claims)
    assert call(event_for("GET /tenant/gift-cards", claims=claims))["statusCode"] == 403


def test_no_log_no_request(world, monkeypatch):
    boto3.client("dynamodb", region_name=REGION).delete_table(TableName=ACCESS_LOG)
    response = call(event_for("GET /locations"))
    assert (response["statusCode"], body_of(response)) == (503, {"error": "super_unavailable"})


def test_ordinary_users_pass_straight_through(world):
    claims = {"sub": "s", "tenant_id": TENANT_A, "role": "owner_user", "cognito:groups": "[owner_user]"}
    assert call(event_for("GET /tenant/gift-cards", claims=claims))["statusCode"] == 200
    assert log_rows(world) == []


@pytest.mark.parametrize("proxy", ["../billing", "items/..", "a//b", "items%2f..", "devices/d1/rotate", "devices"])
def test_proxy_paths_cannot_be_bent(world, proxy):
    event = event_for("POST /locations/{locationId}/print/{proxy+}", params={"proxy": proxy}, body={})
    assert call(event)["statusCode"] == 403


@pytest.mark.parametrize("route,body", [
    ("PATCH /tenant", {"replyToEmail": "me@booqy.se"}),
    ("PATCH /tenant", {"staffAccess": {}}),
    ("PATCH /tenant", {"notifications": {"staffEmails": False}}),
    ("PUT /locations/{locationId}", {"email": "me@booqy.se"}),
    ("PUT /locations/{locationId}", {"guarantee": {"enabled": True}}),
    ("PUT /locations/{locationId}", {"ordering": {"deliveryFee": 10}}),
    ("POST /locations/{locationId}/reservations/{reservationId}/status", {"status": "no_show"}),
    ("PATCH /locations/{locationId}/reservations/{reservationId}", {"waiveCard": True}),
    ("PUT /locations/{locationId}/orders/{proxy+}", {"status": "cancelled"}),
    ("PUT /tenant/setup/skips", {"step": "stripe"}),
    ("PUT /locations/{locationId}/catering/settings", {"notifyEmail": "me@booqy.se"}),
    ("PUT /tenant/phone-agent/config", {"minutesCapPerMonth": 9999}),
])
def test_forbidden_fields_and_values(world, route, body):
    params = {"proxy": "o1/status"} if "orders" in route else None
    assert body_of(call(event_for(route, body=body, params=params))) == {"error": "super_forbidden"}


def test_money_query_parameters_are_refused(world):
    event = event_for("GET /insights", query={"sort": "revenue"})
    assert call(event)["statusCode"] == 403


def test_a_non_json_answer_is_not_passed_on(world):
    response = super_access.guard(lambda e, c=None: {"statusCode": 200, "body": "name,revenue\nx,1"})(
        event_for("GET /locations"), None)
    assert body_of(response) == {"error": "super_forbidden"}


def test_money_writers_refuse_while_a_super_request_runs(world):
    from shared import feature_hooks, signing, stripe_client

    def reach(what):
        def handler(event, context=None):
            what()
            return {"statusCode": 200, "body": "{}"}
        return super_access.guard(handler)(event_for("GET /locations"), None)

    for what in (lambda: stripe_client.request("GET", "/v1/balance"),
                 lambda: feature_hooks.call("checkout.resolve", {}),
                 lambda: signing.create_order({}, {}, b"", [])):
        assert body_of(reach(what)) == {"error": "super_forbidden"}


def test_a_super_account_is_not_staff_on_public_routes(monkeypatch):
    import base64
    from shared import staff_token
    monkeypatch.setenv("TENANT_USER_POOL_ID", "eu-north-1_pool")
    monkeypatch.setenv("TENANT_APP_CLIENT_ID", "client")
    claims = {"iss": "https://cognito-idp.eu-north-1.amazonaws.com/eu-north-1_pool", "token_use": "access",
              "client_id": "client", "sub": "s"}

    def token(extra):
        return "h." + base64.urlsafe_b64encode(json.dumps({**claims, **extra}).encode()).decode() + ".s"

    assert staff_token._from_tenant_pool(token({"cognito:groups": ["owner_user"]}))
    assert not staff_token._from_tenant_pool(token({"cognito:groups": ["super_user"]}))


# --- real handlers ---------------------------------------------------------------

def test_the_account_shows_no_subscription_or_payment_state(world):
    world.Table(TENANT_TABLE).update_item(
        Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"},
        UpdateExpression="SET stripe = :s, billing = :b, planId = :p",
        ExpressionAttributeValues={":s": {"accountId": "acct_1", "chargesEnabled": True},
                                   ":b": {"collectionMethod": "send_invoice"}, ":p": "free"})
    response = load("tenant-account").handler(event_for("GET /tenant"), None)
    shown = body_of(response)
    assert response["statusCode"] == 200, shown
    assert shown["billing"] is None and shown["free"] is None and shown["staffAccess"] is None
    assert shown["stripe"] == {"connected": False, "chargesEnabled": False, "payoutsEnabled": False,
                               "detailsSubmitted": False}
    assert shown["support"]["name"] == "Op" and "acct_1" not in response["body"]


def test_the_owner_and_the_super_user_see_who_has_access(world):
    app = load("tenant-account")
    app.handler(event_for("GET /tenant"), None)
    owner = {"sub": "owner-a-sub", "tenant_id": TENANT_A, "role": "owner_user", "cognito:groups": "[owner_user]"}
    for claims in (owner, super_claims()):
        shown = body_of(app.handler(event_for("GET /tenant/booqy-access", claims=claims), None))
        assert shown["grants"][0]["name"] == "Op" and shown["sessions"][0]["reason"] == "setup help"
        assert {"routeKey": "GET /tenant", "outcome": "allowed", "name": "Op"}.items() <= shown["log"][-1].items()
        assert OPERATOR not in json.dumps(shown)


def test_staff_do_not_see_the_access_log(world):
    staff = {"sub": "staff-a-sub", "tenant_id": TENANT_A, "role": "staff_user", "cognito:groups": "[staff_user]"}
    response = load("tenant-account").handler(event_for("GET /tenant/booqy-access", claims=staff), None)
    assert response["statusCode"] == 403


def test_a_super_user_lists_the_restaurants_people_but_changes_none(world):
    app = load("manage-user")
    response = app.handler(event_for("GET /list-users"), None)
    assert response["statusCode"] == 200, response["body"]
    assert "staff@a.example" in response["body"] and "owner@b.example" not in response["body"]
    for route in ("POST /users/{proxy+}", "PUT /users/{proxy+}", "DELETE /users/{proxy+}"):
        assert app.handler(event_for(route, params={"proxy": "invite"}, body={}), None)["statusCode"] == 403


def test_a_location_of_another_restaurant_stays_invisible(world):
    response = load("get-location").handler(
        event_for("GET /locations/{locationId}", params={"locationId": LOC_B}), None)
    assert response["statusCode"] == 404


def test_saving_catering_settings_keeps_stored_money(world):
    from shared import catering
    stored = {**catering.DEFAULT_SETTINGS, "cleaningFee": 450, "paymentTermsDays": 30, "terms": "Villkor"}
    stored = catering.validate_settings(stored)
    key = {"PK": f"TENANT#{TENANT_A}", "SK": f"LOCATION#{LOC_A}"}
    table = world.Table("test-location")
    table.put_item(Item=location_row(TENANT_A, LOC_A, cateringSettings=stored))
    response = load("catering-settings").handler(
        event_for("PUT /locations/{locationId}/catering/settings", body={"minPortions": 12}), None)
    assert response["statusCode"] == 200, response["body"]
    saved = table.get_item(Key=key)["Item"]["cateringSettings"]
    assert (saved["minPortions"], saved["cleaningFee"], saved["paymentTermsDays"], saved["terms"]) \
        == (12, 450, 30, "Villkor")
    assert "cleaningFee" not in response["body"]


# --- found in the adversarial review ---------------------------------------------

def test_more_money_names_are_redacted_and_phone_number_is_refused(world):
    rule = super_policy.RULES["GET /locations/{locationId}/catering/requests/{requestId}"]
    shown = super_access.redact({"request": {"subtotal": 1, "tipOre": 2, "receiptUrl": "x", "lines": [{"quantity": 4}]}}, rule)
    assert shown == {"request": {"lines": [{"quantity": 4}]}}
    assert body_of(call(event_for("PUT /locations/{locationId}", body={"phoneNumber": "+46701234567"}))) \
        == {"error": "super_forbidden"}


def test_table_guest_moves_are_allowed_by_the_real_path(world):
    event = event_for("POST /locations/{locationId}/table-orders/{proxy+}", params={"proxy": "guests/r1/left"}, body={})
    assert call(event)["statusCode"] == 200


def test_a_handler_stop_is_logged_as_refused(world):
    def stops(event, context=None):
        super_access.refuse("something")
    response = super_access.guard(stops)(event_for("GET /locations"), None)
    assert response["statusCode"] == 403
    assert sorted(r["outcome"] for r in log_rows(world)) == ["allowed", "refused"]


def test_catering_settings_keep_acceptance_and_vat_choices(world):
    from shared import catering
    stored = catering.validate_settings({**catering.DEFAULT_SETTINGS, "allowSimpleAcceptance": False,
                                         "defaultServiceIncluded": True})
    table = world.Table("test-location")
    table.put_item(Item=location_row(TENANT_A, LOC_A, cateringSettings=stored))
    response = load("catering-settings").handler(event_for(
        "PUT /locations/{locationId}/catering/settings",
        body={"allowSimpleAcceptance": True, "defaultServiceIncluded": False}), None)
    assert response["statusCode"] == 200, response["body"]
    saved = table.get_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": f"LOCATION#{LOC_A}"})["Item"]["cateringSettings"]
    assert (saved["allowSimpleAcceptance"], saved["defaultServiceIncluded"]) == (False, True)


def test_has_money_finds_nested_spend_rules():
    assert super_access.has_money({"all": [{"minSpendSek": 2000}]})
    assert not super_access.has_money({"visits": {"min": 3}})
