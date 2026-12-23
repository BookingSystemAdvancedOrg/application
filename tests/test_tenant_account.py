"""tenant-account: GET/PATCH /tenant and the Stripe onboarding link - always
the token's own tenant, never one named in the request."""

from error_body import err
import importlib.util
import io
import json
from pathlib import Path
from unittest.mock import Mock

import boto3
from boto3.dynamodb.conditions import Key
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from shared import dynamo as shared_dynamo
from shared import tenant as shared_tenant
from tenant_support import (LOC_A, LOC_A2, LOCATION_TABLE_DEFAULT, OWNER_A_SUB, REGION,
                            STAFF_A_SUB, TENANT_A, TENANT_B, TENANT_TABLE, USER_TABLE_DEFAULT,
                            location_row, seed_tenancy, tenant_claims, tenant_row)

USER_TABLE = USER_TABLE_DEFAULT

APP_PATH = Path(__file__).parents[1] / "functions" / "tenant-account" / "app.py"
ADMIN_URL = "https://admin.example.se"


def make_event(method="GET", path="/tenant", body=None, *, tenant_id=TENANT_A, role="owner_user"):
    sub = OWNER_A_SUB if role == "owner_user" else STAFF_A_SUB
    event = {
        "routeKey": f"{method} {path}",
        "requestContext": {
            "http": {"method": method, "path": path},
            "authorizer": {"jwt": {"claims": tenant_claims(sub, f'["{role}"]', tenant_id)}},
        },
    }
    if body is not None:
        event["body"] = body if isinstance(body, str) else json.dumps(body)
    return event


def body_of(response):
    return json.loads(response["body"])


@pytest.fixture
def app(monkeypatch):
    for key, value in {
        "ENVIRONMENT": "dev", "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_SESSION_TOKEN": "testing", "AWS_DEFAULT_REGION": REGION,
        "STRIPE_SECRET_ARN": "arn:aws:secretsmanager:eu-north-1:1:secret:stripe",
        "STRIPE_API_VERSION": "2026-07-29.dahlia", "ADMIN_APP_URL": ADMIN_URL + "/",
        "USER_TABLE_NAME": USER_TABLE,
    }.items():
        monkeypatch.setenv(key, value)
    with mock_aws():
        shared_dynamo._resource = None
        shared_dynamo._client = None
        seed_tenancy(
            monkeypatch,
            tenant_a=tenant_row(
                TENANT_A, slug="roma", planId="growth", locationCount=2, primaryDomain="www.roma.se",
                stripe={"accountId": "acct_A", "chargesEnabled": True, "taxRates": {"food": "txr_1"}},
                lastError="operator-only detail", onboardingExecutionArn="arn:secret",
                senderName="Roma",
            ),
            tenant_b=tenant_row(TENANT_B, stripe={"accountId": "acct_B"}),
        )
        tenants = boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE)
        tenants.put_item(Item={"PK": f"TENANT#{TENANT_A}", "SK": "DOMAIN#www.roma.se",
                               "domain": "www.roma.se", "kind": "custom", "status": "active",
                               "cnameTarget": "d1.cloudfront.net"})
        tenants.put_item(Item={"PK": f"TENANT#{TENANT_B}", "SK": "DOMAIN#www.other.se",
                               "domain": "www.other.se", "kind": "custom", "status": "active"})
        spec = importlib.util.spec_from_file_location("tenant_account_app", APP_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module._stripe_key = "sk_test_x"
        yield module, tenants
        shared_dynamo._resource = None
        shared_dynamo._client = None
        shared_tenant.reset_caches()


def test_get_returns_own_tenant_without_operator_fields(app):
    module, _ = app

    response = module.handler(make_event(), None)

    assert response["statusCode"] == 200 and response["headers"]["Cache-Control"] == "no-store"
    body = body_of(response)
    assert body["tenantId"] == TENANT_A and body["slug"] == "roma" and body["role"] == "owner_user"
    assert body["stripe"] == {"connected": True, "chargesEnabled": True, "payoutsEnabled": False,
                              "detailsSubmitted": False}
    assert body["domains"] == [{"domain": "www.roma.se", "kind": "custom", "status": "active",
                                "cnameTarget": "d1.cloudfront.net", "primary": True}]
    for secret in ("operator-only detail", "arn:secret", "txr_1", "acct_A", "www.other.se"):
        assert secret not in response["body"]


def test_free_plan_shows_its_end_date(app):
    module, _ = app
    assert body_of(module.handler(make_event(), None))["free"] is None
    tenants = boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE)
    key = {"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"}
    tenants.update_item(Key=key, UpdateExpression="SET planId = :p, billing = :b",
                        ExpressionAttributeValues={":p": "free", ":b": {"freeUntil": "2027-02-14", "priceSek": 500}})
    body = body_of(module.handler(make_event(), None))
    assert body["planId"] == "free" and body["free"] == {"until": "2027-02-14"}
    assert "500" not in json.dumps(body["free"])
    tenants.update_item(Key=key, UpdateExpression="REMOVE billing.freeUntil")
    assert body_of(module.handler(make_event(), None))["free"] == {"until": None}


def test_staff_can_read(app):
    module, _ = app
    assert body_of(module.handler(make_event(role="staff_user"), None))["role"] == "staff_user"


def test_owner_gets_all_own_locations_oldest_first(app):
    module, _ = app
    locations = boto3.resource("dynamodb", region_name=REGION).Table(LOCATION_TABLE_DEFAULT)
    locations.put_item(Item=location_row(TENANT_A, LOC_A, name="Hagastan", address="Gatan 1",
                                         timezone="Europe/Stockholm",
                                         createdAt="2026-10-05T10:00:00.000Z"))
    locations.put_item(Item=location_row(TENANT_A, LOC_A2, name="Södermalm",
                                         createdAt="2026-10-01T10:00:00.000Z"))

    body = body_of(module.handler(make_event(), None))

    assert body["locations"] == [
        {"locationId": LOC_A2, "name": "Södermalm", "address": None, "timezone": None},
        {"locationId": LOC_A, "name": "Hagastan", "address": "Gatan 1",
         "timezone": "Europe/Stockholm"},
    ]


def test_staff_get_only_their_assigned_location(app):
    module, _ = app

    body = body_of(module.handler(make_event(role="staff_user"), None))

    assert [loc["locationId"] for loc in body["locations"]] == [LOC_A]


@pytest.mark.parametrize("profile_change", [
    {"status": "disabled"},
    {"tenantId": TENANT_B},
    {"locationId": "loc-b-1"},
    {"locationId": ""},
])
def test_staff_without_a_usable_assignment_get_no_locations(app, profile_change):
    module, _ = app
    users = boto3.resource("dynamodb", region_name=REGION).Table(USER_TABLE)
    profile = users.get_item(Key={"PK": f"USER#{STAFF_A_SUB}", "SK": "PROFILE"})["Item"]
    users.put_item(Item={**profile, **profile_change})

    body = body_of(module.handler(make_event(role="staff_user"), None))

    assert body["locations"] == []


def test_other_tenants_locations_are_never_listed(app):
    module, _ = app

    body = body_of(module.handler(make_event(tenant_id=TENANT_B), None))

    assert [loc["locationId"] for loc in body["locations"]] == ["loc-b-1"]


def test_tenant_comes_only_from_the_token(app):
    module, _ = app
    event = make_event(tenant_id=TENANT_B)
    event["queryStringParameters"] = {"tenantId": TENANT_A}
    event["headers"] = {"x-tenant-id": TENANT_A}

    assert body_of(module.handler(event, None))["tenantId"] == TENANT_B


def test_suspended_tenant_is_refused(app):
    module, tenants = app
    tenants.put_item(Item=tenant_row(TENANT_A, status="suspended"))
    shared_tenant.reset_caches()

    response = module.handler(make_event(), None)

    assert response["statusCode"] == 403 and body_of(response) == err("tenant_inactive")


def test_owner_edits_only_self_service_fields(app):
    module, tenants = app

    response = module.handler(make_event("PATCH", body={
        "senderName": " Roma Bar ", "replyToEmail": "Hej@Roma.SE", "branding": {"color": "#aa0000"}}), None)

    assert response["statusCode"] == 200
    assert body_of(response)["senderName"] == "Roma Bar"
    row = tenants.get_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"})["Item"]
    assert row["replyToEmail"] == "hej@roma.se" and row["branding"] == {"color": "#aa0000"}
    assert row["updatedBy"] == OWNER_A_SUB and row["planId"] == "growth"


def test_empty_value_removes_the_field(app):
    module, tenants = app
    assert module.handler(make_event("PATCH", body={"senderName": ""}), None)["statusCode"] == 200
    assert "senderName" not in tenants.get_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"})["Item"]


@pytest.mark.parametrize(("body", "error"), [
    ({"planId": "growth"}, "unsupported fields: planId"),
    ({"status": "active", "senderName": "x"}, "unsupported fields: status"),
    ({}, "nothing to update"),
    ({"senderName": "Way too long name"}, "senderName must be 1-11 letters, digits or spaces"),
    ({"senderName": "Röma!"}, "senderName must be 1-11 letters, digits or spaces"),
    ({"replyToEmail": "nope"}, "replyToEmail must be a valid email address"),
    ({"branding": "red"}, "branding must be an object of at most 4 KB"),
    ({"branding": {"x": "y" * 5000}}, "branding must be an object of at most 4 KB"),
    ("[]", "request body must be a JSON object"),
    ("{", "request body must be valid JSON"),
    ({"notifications": "on"}, "notifications must be an object"),
    ({"notifications": {"email": True}}, "unsupported notifications fields: email"),
    ({"notifications": {"sms": "yes"}}, "notifications.sms must be true or false"),
    ({"notifications": {"reminderHours": 5}}, "notifications.reminderHours must be one of 0, 2, 3, 6, 12, 24, 48"),
    ({"notifications": {"reminderHours": True}}, "notifications.reminderHours must be one of 0, 2, 3, 6, 12, 24, 48"),
])
def test_invalid_edits_are_rejected(app, body, error):
    module, tenants = app
    before = tenants.get_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"})["Item"]

    response = module.handler(make_event("PATCH", body=body), None)

    assert response["statusCode"] == 400 and body_of(response) == err(error)
    assert tenants.get_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"})["Item"] == before


def test_update_never_asks_for_the_whole_row(app, monkeypatch):
    """IAM allows only ReturnValues NONE/UPDATED_* on this table."""
    module, tenants = app
    spy = Mock(wraps=tenants)
    monkeypatch.setattr(module, "table", lambda _: spy)

    module.handler(make_event("PATCH", body={"senderName": "Roma"}), None)

    assert spy.update_item.call_args.kwargs["ReturnValues"] == "NONE"
    names = set(spy.update_item.call_args.kwargs["ExpressionAttributeNames"].values())
    assert names <= {"senderName", "replyToEmail", "branding", "notifications"}


@pytest.mark.parametrize(("method", "path"), [("PATCH", "/tenant"),
                                              ("POST", "/tenant/stripe/account-link")])
def test_staff_cannot_change_anything(app, method, path):
    module, _ = app
    response = module.handler(make_event(method, path, body={"senderName": "x"}, role="staff_user"), None)
    assert response["statusCode"] == 403 and body_of(response) == err("owner_only")


def test_account_link_is_for_the_callers_stripe_account(app, monkeypatch):
    module, _ = app
    sent = []

    def fake_urlopen(request, timeout):
        sent.append(request)
        return io.BytesIO(b'{"url": "https://connect.stripe.com/x", "expires_at": "2026-10-09T10:00:00Z"}')

    monkeypatch.setattr(module.urllib.request, "urlopen", fake_urlopen)

    response = module.handler(make_event("POST", "/tenant/stripe/account-link"), None)

    assert response["statusCode"] == 200 and body_of(response)["url"] == "https://connect.stripe.com/x"
    (request,) = sent
    assert request.full_url == "https://api.stripe.com/v2/core/account_links"
    payload = json.loads(request.data)
    assert payload["account"] == "acct_A"
    onboarding = payload["use_case"]["account_onboarding"]
    assert onboarding["configurations"] == ["merchant"]
    assert onboarding["return_url"] == f"{ADMIN_URL}/installningar?stripe=return"


def test_account_link_without_stripe_account_is_409(app):
    module, tenants = app
    tenants.put_item(Item=tenant_row(TENANT_A))
    shared_tenant.reset_caches()

    response = module.handler(make_event("POST", "/tenant/stripe/account-link"), None)

    assert response["statusCode"] == 409 and body_of(response) == err("no_stripe_account")


def test_stripe_failure_is_sanitized_503(app, monkeypatch):
    module, _ = app

    def boom(request, timeout):
        raise module.urllib.error.URLError("secret detail")

    monkeypatch.setattr(module.urllib.request, "urlopen", boom)

    response = module.handler(make_event("POST", "/tenant/stripe/account-link"), None)

    assert response["statusCode"] == 503 and "secret detail" not in response["body"]


def test_dynamodb_failure_is_sanitized_503(app, monkeypatch):
    module, _ = app
    failing = Mock()
    failing.get_item.side_effect = ClientError({"Error": {"Code": "InternalServerError",
                                                         "Message": "secret detail"}}, "GetItem")
    monkeypatch.setattr(shared_dynamo, "table", lambda _: failing)

    response = module.handler(make_event(), None)

    assert response["statusCode"] == 503 and "secret detail" not in response["body"]


def test_trailing_slash_path_is_not_a_route(app):
    """http.route does not strip a trailing slash (the old _route did): pinned on purpose,
    API Gateway only sends the routes in the table."""
    module, _ = app
    assert module.handler(make_event("GET", "/tenant/"), None)["statusCode"] == 404


def test_unknown_route_and_method(app):
    module, _ = app
    assert module.handler(make_event("GET", "/tenant/other"), None)["statusCode"] == 404
    response = module.handler(make_event("DELETE", "/tenant"), None)
    assert response["statusCode"] == 405 and response["headers"]["Allow"] == "GET, PATCH"


def test_no_token_is_401(app):
    module, _ = app
    event = make_event()
    del event["requestContext"]["authorizer"]
    assert module.handler(event, None)["statusCode"] == 401


def test_branding_with_decimal_numbers_is_stored(app):
    module, tenants = app

    response = module.handler(make_event("PATCH", body='{"branding": {"opacity": 0.5, "logo": {"w": 120}}}'), None)

    assert response["statusCode"] == 200
    assert body_of(response)["branding"] == {"opacity": 0.5, "logo": {"w": 120}}


@pytest.mark.parametrize("raw", ['{"branding": {"x": NaN}}', '{"branding": {"x": Infinity}}',
                                 '{"branding": {"": 1}}'])
def test_unstorable_branding_is_400(app, raw):
    module, _ = app
    assert module.handler(make_event("PATCH", body=raw), None)["statusCode"] == 400


def test_get_after_patch_and_after_external_change_is_fresh(app):
    module, tenants = app
    module.handler(make_event(), None)  # warm the per-container cache
    module.handler(make_event("PATCH", body={"senderName": "Nya"}), None)
    assert body_of(module.handler(make_event(), None))["senderName"] == "Nya"

    # e.g. an operator raised the plan / onboarding saved the Stripe account
    row = tenants.get_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"})["Item"]
    row["locationCount"] = 3
    tenants.put_item(Item=row)
    assert body_of(module.handler(make_event(), None))["locationCount"] == 3


def test_account_link_sees_a_stripe_account_saved_a_moment_ago(app, monkeypatch):
    module, tenants = app
    tenants.put_item(Item=tenant_row(TENANT_A))  # no Stripe account yet
    shared_tenant.reset_caches()
    assert module.handler(make_event("POST", "/tenant/stripe/account-link"), None)["statusCode"] == 409

    tenants.put_item(Item=tenant_row(TENANT_A, stripe={"accountId": "acct_new"}))  # onboarding saved it
    monkeypatch.setattr(module.urllib.request, "urlopen",
                        lambda request, timeout: io.BytesIO(b'{"url": "https://connect.stripe.com/y"}'))

    assert module.handler(make_event("POST", "/tenant/stripe/account-link"), None)["statusCode"] == 200


def test_notification_settings_default_and_merge(app):
    module, tenants = app
    assert body_of(module.handler(make_event(), None))["notifications"] == {
        "sms": False, "staffEmails": True, "reminderHours": 24}

    first = module.handler(make_event("PATCH", body={"notifications": {"sms": True}}), None)
    second = module.handler(make_event("PATCH", body={"notifications": {"reminderHours": 2}}), None)

    assert first["statusCode"] == 200 and second["statusCode"] == 200
    assert body_of(second)["notifications"] == {"sms": True, "staffEmails": True, "reminderHours": 2}
    row = tenants.get_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"})["Item"]
    assert row["notifications"] == {"sms": True, "staffEmails": True, "reminderHours": 2}


def test_statistik_staff_access_defaults_to_operations_and_is_owner_only(app):
    module, tenants = app
    assert body_of(module.handler(make_event(), None))["insights"] == {"staffAccess": "operations"}
    assert body_of(module.handler(make_event(role="staff_user"), None))["insights"] == {"staffAccess": "operations"}

    changed = module.handler(make_event("PATCH", body={"insights": {"staffAccess": "none"}}), None)
    assert changed["statusCode"] == 200 and body_of(changed)["insights"] == {"staffAccess": "none"}
    row = tenants.get_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"})["Item"]
    assert row["insights"] == {"staffAccess": "none"}

    assert module.handler(make_event("PATCH", body={"insights": {"staffAccess": "all"}}), None)["statusCode"] == 400
    assert module.handler(make_event("PATCH", body={"insights": {"x": 1}}), None)["statusCode"] == 400
    staff = module.handler(make_event("PATCH", body={"insights": {"staffAccess": "operations"}}, role="staff_user"),
                           None)
    assert staff["statusCode"] == 403


def test_owner_accepts_the_current_dpa_and_it_is_recorded(app):
    module, tenants = app
    before = body_of(module.handler(make_event(), None))["dpa"]
    assert before["acceptedVersion"] is None and before["upToDate"] is False

    response = module.handler(make_event("POST", "/tenant/dpa/accept",
                                         body={"version": module.dpa.CURRENT_VERSION}), None)

    assert response["statusCode"] == 200
    status = body_of(response)["dpa"]
    assert status["upToDate"] is True and status["acceptedVersion"] == module.dpa.CURRENT_VERSION
    (record,) = tenants.query(
        KeyConditionExpression=Key("PK").eq(f"DPA#{TENANT_A}"))["Items"]
    assert record["version"] == module.dpa.CURRENT_VERSION and record["acceptedAt"] == status["acceptedAt"]
    assert record["acceptedBy"] == {"sub": OWNER_A_SUB, "email": "owner@a.example", "name": "Owner A"}
    profile = tenants.get_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"})["Item"]
    assert profile["dpa"]["acceptedBySub"] == OWNER_A_SUB
    assert profile["senderName"] == "Roma"  # the rest of the profile is untouched


def test_accepting_an_old_dpa_version_is_409(app):
    module, _ = app
    response = module.handler(make_event("POST", "/tenant/dpa/accept", body={"version": "1999-v0"}), None)
    assert response["statusCode"] == 409 and body_of(response)["currentVersion"] == module.dpa.CURRENT_VERSION


def test_the_previous_dpa_is_accepted_until_the_current_one_is(app):
    """Admin ships its text after the backend: a new restaurant can go live meanwhile."""
    module, tenants = app
    dpa, key = module.dpa, {"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"}
    tenants.update_item(Key=key, UpdateExpression="SET dpaRequired = :t", ExpressionAttributeValues={":t": True})

    def accept(version):
        return module.handler(make_event("POST", "/tenant/dpa/accept", body={"version": version}), None)

    response = accept(dpa.PREVIOUS_VERSION)
    assert response["statusCode"] == 200, response
    status = body_of(response)["dpa"]
    assert status["acceptedVersion"] == dpa.PREVIOUS_VERSION and status["upToDate"] is False
    assert dpa.blocks_public(tenants.get_item(Key=key)["Item"]) is False
    (record,) = tenants.query(KeyConditionExpression=Key("PK").eq(f"DPA#{TENANT_A}"))["Items"]
    assert record["version"] == dpa.PREVIOUS_VERSION and record["SK"].startswith(f"{dpa.PREVIOUS_VERSION}#")

    assert body_of(accept(dpa.CURRENT_VERSION))["dpa"]["upToDate"] is True
    assert accept(dpa.PREVIOUS_VERSION)["statusCode"] == 409  # an old tab takes nothing back
    assert tenants.get_item(Key=key)["Item"]["dpa"]["version"] == dpa.CURRENT_VERSION


def test_staff_cannot_accept_the_dpa(app):
    module, _ = app
    response = module.handler(make_event("POST", "/tenant/dpa/accept", role="staff_user",
                                         body={"version": module.dpa.CURRENT_VERSION}), None)
    assert response["statusCode"] == 403


def test_dpa_accept_rejects_extra_fields(app):
    module, _ = app
    response = module.handler(make_event("POST", "/tenant/dpa/accept",
                                         body={"version": module.dpa.CURRENT_VERSION, "acceptedBy": "x"}), None)
    assert response["statusCode"] == 400


def _console(method, body=None, path="/tenant"):
    call = {"operator": "lamo", "tenantId": TENANT_A, "method": method, "path": path}
    if body is not None:
        call["body"] = body
    return {"booqyConsole": call}


def test_console_reads_and_edits_staff_permissions_only(app):
    module, tenants = app
    got = module.handler(_console("GET"), None)
    assert got["statusCode"] == 200
    version = body_of(got)["staffAccess"]["version"]
    edit = {"staffAccess": {"version": version, "users": {"staff-1": {"add": ["personal"], "remove": []}}}}
    response = module.handler(_console("PATCH", edit), None)
    assert response["statusCode"] == 200, response
    stored = tenants.get_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"})["Item"]["staffAccess"]
    assert stored["users"]["staff-1"]["add"] == ["personal"] and stored["updatedBy"] == "operator:lamo"
    # nothing else of the account
    assert module.handler(_console("PATCH", {"senderName": "X"}), None)["statusCode"] == 403
    assert module.handler(_console("POST", {}, "/tenant/terms/accept"), None)["statusCode"] == 403


def test_console_accepts_the_dpa_for_a_dev_twin_outside_prod_only(app, monkeypatch):
    module, tenants = app
    accept = _console("POST", {"version": module.dpa.CURRENT_VERSION}, "/tenant/dpa/accept")
    monkeypatch.setenv("ENVIRONMENT", "prod")
    assert module.handler(accept, None)["statusCode"] == 403
    monkeypatch.setenv("ENVIRONMENT", "dev")
    response = module.handler(accept, None)
    assert response["statusCode"] == 200, response
    stored = tenants.get_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"})["Item"]["dpa"]
    assert stored["acceptedBySub"] == "operator:lamo"


def test_get_shows_the_payment_methods_of_the_stripe_account(app):
    module, tenants = app
    tenants.update_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"},
                        UpdateExpression="SET stripe.paymentMethods = :m",
                        ExpressionAttributeValues={":m": {"card": "active", "swish": "inactive",
                                                          "klarna": "unrequested"}})
    shared_tenant.reset_caches()
    body = body_of(module.handler(make_event(), None))
    assert body["stripe"]["paymentMethods"] == {"card": "active", "swish": "inactive", "klarna": "unrequested"}


def test_get_shows_this_months_sms_used_and_limit(app, monkeypatch):
    from shared import sms_quota
    module, tenants = app
    # No counter yet, no finance table: 0 used of the contract default.
    usage = body_of(module.handler(make_event(), None))["smsUsage"]
    assert usage["used"] == 0 and usage["limit"] == 300 and usage["fellBack"] == 0
    assert usage["month"] == sms_quota.month_key() and usage["resetsOn"] > usage["month"]
    boto3.client("dynamodb", region_name=REGION).create_table(
        TableName="test-finance", BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"}, {"AttributeName": "SK", "AttributeType": "S"}])
    monkeypatch.setenv("FINANCE_TABLE_NAME", "test-finance")
    finance = boto3.resource("dynamodb", region_name=REGION).Table("test-finance")
    finance.put_item(Item={**sms_quota.key(TENANT_A, sms_quota.month_key()), "used": 240, "fellBack": 2})
    finance.put_item(Item={**sms_quota.key(TENANT_B, sms_quota.month_key()), "used": 7})
    tenants.update_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"},
                        UpdateExpression="SET entitlements.limits = :l", ExpressionAttributeValues={":l": {"smsPerMonth": 600}})
    shared_tenant.reset_caches()
    usage = body_of(module.handler(make_event(), None))["smsUsage"]
    assert (usage["used"], usage["limit"], usage["fellBack"]) == (240, 600, 2)  # its own row, not tenant B's
