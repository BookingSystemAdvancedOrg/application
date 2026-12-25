from error_body import err
import base64
import importlib.util
import json
from pathlib import Path
from unittest.mock import Mock, call

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from moto import mock_aws

from shared import dynamo as shared_dynamo
from tenant_support import (LOCATION_TABLE_DEFAULT, REGION, TENANT_A, TENANT_B, TENANT_TABLE,
                            create_tables, location_row, tenant_row)


APP_PATH = (
    Path(__file__).parents[1]
    / "functions"
    / "manage-user"
    / "app.py"
)
TABLE_NAME = "test-user"
USER_POOL_ID = "eu-north-1_test-pool"
CALLER_SUB = "caller-sub"
TARGET_SUB = "target-sub"
CREATED_AT = "2026-08-21T10:00:00Z"

GROUP_TO_ROLE = {
    "staff_user": "staff",
    "owner_user": "owner_user",
}
ROLE_TO_GROUP = {role: group for group, role in GROUP_TO_ROLE.items()}

COGNITO_METHODS = [
    "admin_add_user_to_group",
    "admin_create_user",
    "admin_delete_user",
    "admin_disable_user",
    "admin_enable_user",
    "admin_get_user",
    "admin_list_groups_for_user",
    "admin_remove_user_from_group",
    "admin_update_user_attributes",
]

NO_BODY = object()


def client_error(code, operation, message="sensitive AWS detail"):
    return ClientError(
        {"Error": {"Code": code, "Message": message}},
        operation,
    )


def make_event(
    *,
    method="POST",
    proxy="invite",
    body=NO_BODY,
    groups='["owner_user"]',
    sub=CALLER_SUB,
    base64_encoded=False,
    tenant_id=TENANT_A,
):
    claims = {"sub": sub, "cognito:groups": groups}
    role = next((r for r in ("owner_user", "staff_user") if r in (groups or "")), None)
    if tenant_id is not None:
        claims["tenant_id"] = tenant_id
    if role is not None:
        claims["role"] = role
    event = {
        "requestContext": {
            "http": {"method": method},
            "authorizer": {
                "jwt": {
                    "claims": claims
                }
            },
        },
        "pathParameters": {"proxy": proxy},
    }

    if body is not NO_BODY:
        raw_body = body if isinstance(body, str) else json.dumps(body)
        if base64_encoded:
            raw_body = base64.b64encode(raw_body.encode("utf-8")).decode()
        event["body"] = raw_body
        event["isBase64Encoded"] = base64_encoded

    return event


def invite_body(group="staff_user", location_id="location-id"):
    body = {
        "name": "Test User",
        "email": "test.user@example.com",
        "phone": "+46701234567",
        "group": group,
    }
    if location_id is not None:
        body["locationId"] = location_id
    return body


def user_item(
    *,
    sub=TARGET_SUB,
    role="staff",
    location_id="location-id",
    status="active",
    name="Test User",
    email="test.user@example.com",
    phone="+46701234567",
    tenant_id=TENANT_A,
):
    return {
        "PK": f"USER#{sub}",
        "SK": "PROFILE",
        "cognitoSub": sub,
        "tenantId": tenant_id,
        "role": role,
        "locationId": location_id,
        "name": name,
        "email": email,
        "phone": phone,
        "status": status,
        "createdBy": CALLER_SUB,
        "createdAt": CREATED_AT,
    }


def confirmed(item):
    """A row the list already knows has logged in: no Cognito lookup."""
    return {**item, "inviteConfirmed": True}


def public_user(item):
    return {
        field: item[field]
        for field in (
            "cognitoSub",
            "role",
            "locationId",
            "name",
            "email",
            "phone",
            "status",
            "createdBy",
            "createdAt",
        )
    }


def listed_user(item, avatar_url=None):
    """A user as GET /list-users and GET /users/{sub} show it."""
    return {**public_user(item), "avatarUrl": avatar_url}


def set_create_response(cognito, sub=TARGET_SUB):
    cognito.admin_create_user.return_value = {
        "User": {
            "Username": sub,
            "Attributes": [
                {"Name": "sub", "Value": sub},
                {"Name": "email", "Value": "test.user@example.com"},
                {"Name": "name", "Value": "Test User"},
                {"Name": "phone_number", "Value": "+46701234567"},
            ],
        }
    }


def put_user(user_table, item=None):
    user_table.put_item(Item=item or user_item())


def get_user(user_table, sub=TARGET_SUB):
    return user_table.get_item(
        Key={"PK": f"USER#{sub}", "SK": "PROFILE"},
        ConsistentRead=True,
    ).get("Item")


def response_body(response):
    raw_body = response.get("body", "")
    return None if raw_body == "" else json.loads(raw_body)


def assert_response(response, status_code, body=NO_BODY):
    assert response["statusCode"] == status_code
    assert response["headers"]["Cache-Control"] == "no-store"
    if body is not NO_BODY:
        assert response_body(response) == body


@pytest.fixture
def app_state(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "dev")
    monkeypatch.setenv("USER_TABLE_NAME", TABLE_NAME)
    monkeypatch.setenv("COGNITO_USER_POOL_ID", USER_POOL_ID)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-north-1")

    with mock_aws():
        shared_dynamo._resource = None
        shared_dynamo._client = None

        resource = boto3.resource("dynamodb", region_name="eu-north-1")
        create_tables(monkeypatch, user_table=TABLE_NAME)
        resource.Table(TENANT_TABLE).put_item(Item=tenant_row(TENANT_A))
        resource.Table(TENANT_TABLE).put_item(Item=tenant_row(TENANT_B))
        for loc in ("location-id", "new-location"):
            resource.Table(LOCATION_TABLE_DEFAULT).put_item(Item=location_row(TENANT_A, loc))
        resource.Table(LOCATION_TABLE_DEFAULT).put_item(Item=location_row(TENANT_B, "b-location"))
        user_table = resource.Table(TABLE_NAME)

        spec = importlib.util.spec_from_file_location(
            "manage_user_app",
            APP_PATH,
        )
        app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(app)

        cognito = Mock(spec_set=COGNITO_METHODS)
        set_create_response(cognito)
        cognito.admin_list_groups_for_user.return_value = {
            "Groups": [{"GroupName": "staff_user"}],
        }
        cognito.admin_get_user.return_value = {
            "Enabled": True,
            "UserAttributes": [
                {"Name": "name", "Value": "Test User"},
                {
                    "Name": "email",
                    "Value": "test.user@example.com",
                },
                {"Name": "email_verified", "Value": "true"},
                {
                    "Name": "phone_number",
                    "Value": "+46701234567",
                },
                {
                    "Name": "phone_number_verified",
                    "Value": "true",
                },
            ],
        }

        monkeypatch.setattr(
            app,
            "_get_cognito_client",
            lambda: cognito,
            raising=False,
        )
        monkeypatch.setattr(
            app,
            "_cognito_client",
            cognito,
            raising=False,
        )
        monkeypatch.setattr(
            app,
            "_utc_now",
            lambda: CREATED_AT,
            raising=False,
        )

        yield app, user_table, cognito

        shared_dynamo._resource = None
        shared_dynamo._client = None


def test_missing_claims_returns_401_before_dispatch_or_aws(app_state):
    app, user_table, cognito = app_state
    event = make_event(proxy="unknown")
    del event["requestContext"]["authorizer"]

    response = app.handler(event, None)

    assert_response(
        response,
        401,
        err("no JWT claims on this request"),
    )
    assert user_table.scan()["Items"] == []
    assert cognito.mock_calls == []


@pytest.mark.parametrize("claims", [None, [], "invalid"])
def test_malformed_claims_return_401_without_aws(app_state, claims):
    app, user_table, cognito = app_state
    event = make_event()
    event["requestContext"]["authorizer"]["jwt"]["claims"] = claims

    response = app.handler(event, None)

    assert response["statusCode"] == 401
    assert user_table.scan()["Items"] == []
    assert cognito.mock_calls == []


def test_missing_subject_returns_401_without_aws(app_state):
    app, user_table, cognito = app_state

    response = app.handler(make_event(sub=""), None)

    assert_response(response, 401, err("JWT is missing a subject"))
    assert user_table.scan()["Items"] == []
    assert cognito.mock_calls == []


@pytest.mark.parametrize(
    ("groups", "error"),
    [('["staff_user"]', "no_access"), ('["unknown"]', "no_tenant"), ("", "no_tenant"), (None, "no_tenant")],
)
def test_wrong_caller_group_returns_403_before_body_or_aws(
    app_state,
    groups,
    error,
):
    app, user_table, cognito = app_state

    response = app.handler(
        make_event(groups=groups, body="not JSON"),
        None,
    )

    assert_response(response, 403, err(error))
    assert user_table.scan()["Items"] == []
    assert cognito.mock_calls == []


def test_unknown_route_returns_404_without_aws(app_state):
    app, user_table, cognito = app_state

    response = app.handler(make_event(proxy="unknown/path"), None)

    assert_response(response, 404, err("not found"))
    assert user_table.scan()["Items"] == []
    assert cognito.mock_calls == []


@pytest.mark.parametrize(
    ("method", "proxy", "allowed"),
    [
        ("GET", "invite", "POST"),
        ("PATCH", TARGET_SUB, "GET, PUT, DELETE"),
        ("PUT", f"{TARGET_SUB}/deactivate", "POST"),
        ("PUT", f"{TARGET_SUB}/reactivate", "POST"),
        ("POST", f"{TARGET_SUB}/group", "PUT"),
        ("POST", "", "GET"),
    ],
)
def test_known_route_wrong_method_returns_405(
    app_state,
    method,
    proxy,
    allowed,
):
    app, user_table, cognito = app_state

    response = app.handler(make_event(method=method, proxy=proxy), None)

    assert_response(response, 405, err("method not allowed"))
    assert response["headers"]["Allow"] == allowed
    assert user_table.scan()["Items"] == []
    assert cognito.mock_calls == []


def test_owner_can_get_self_without_calling_cognito(app_state):
    app, user_table, cognito = app_state
    stored = user_item(
        sub=CALLER_SUB,
        role="owner_user",
        location_id="",
    )
    put_user(user_table, stored)

    response = app.handler(
        make_event(method="GET", proxy=CALLER_SUB),
        None,
    )

    assert_response(response, 200, listed_user(stored))
    assert cognito.mock_calls == []


def test_owner_can_get_staff_after_live_group_check(app_state):
    app, user_table, cognito = app_state
    stored = user_item()
    put_user(user_table, stored)

    response = app.handler(
        make_event(method="GET", proxy=TARGET_SUB),
        None,
    )

    assert_response(response, 200, listed_user(stored))
    cognito.admin_list_groups_for_user.assert_called_once_with(
        UserPoolId=USER_POOL_ID,
        Username=TARGET_SUB,
    )
    assert get_user(user_table) == stored


@pytest.mark.parametrize("role", ["owner_user"])
def test_owner_cannot_get_another_privileged_user(app_state, role):
    app, user_table, cognito = app_state
    stored = user_item(role=role, location_id="")
    put_user(user_table, stored)

    response = app.handler(
        make_event(method="GET", proxy=TARGET_SUB),
        None,
    )

    assert_response(response, 403, err("forbidden"))
    assert cognito.mock_calls == []
    assert get_user(user_table) == stored


@pytest.mark.parametrize("live_group", ["owner_user"])
def test_owner_single_get_denies_a_staff_mirror_with_privileged_live_group(
    app_state,
    live_group,
):
    app, user_table, cognito = app_state
    stored = user_item()
    put_user(user_table, stored)
    cognito.admin_list_groups_for_user.return_value = {
        "Groups": [{"GroupName": live_group}],
    }

    response = app.handler(
        make_event(method="GET", proxy=TARGET_SUB),
        None,
    )

    assert_response(response, 403, err("forbidden"))
    cognito.admin_list_groups_for_user.assert_called_once_with(
        UserPoolId=USER_POOL_ID,
        Username=TARGET_SUB,
    )
    assert get_user(user_table) == stored


def test_get_user_returns_404_without_calling_cognito(app_state):
    app, _, cognito = app_state

    response = app.handler(
        make_event(method="GET", proxy=TARGET_SUB),
        None,
    )

    assert_response(response, 404, err("user not found"))
    assert cognito.mock_calls == []


def test_get_user_uses_the_exact_key_and_a_consistent_read(
    app_state,
    monkeypatch,
):
    app, user_table, cognito = app_state
    stored = user_item(sub=CALLER_SUB, role="owner_user", location_id="")
    put_user(user_table, stored)
    table_spy = Mock(wraps=user_table)
    monkeypatch.setattr(app, "table", lambda _: table_spy)

    response = app.handler(
        make_event(
            method="GET",
            proxy=CALLER_SUB,
            groups='["owner_user"]',
        ),
        None,
    )

    assert_response(response, 200, listed_user(stored))
    table_spy.get_item.assert_called_once_with(
        Key={"PK": f"USER#{CALLER_SUB}", "SK": "PROFILE"},
        ConsistentRead=True,
    )
    table_spy.put_item.assert_not_called()
    table_spy.delete_item.assert_not_called()
    assert cognito.mock_calls == []


def test_owner_list_contains_staff_and_self_but_not_other_privileged_users(
    app_state,
):
    app, user_table, cognito = app_state
    caller = user_item(
        sub=CALLER_SUB,
        role="owner_user",
        location_id="",
        name="Owner Caller",
    )
    staff = user_item(sub="staff-target", name="Staff Member")
    other_owner = user_item(
        sub="owner-target",
        role="owner_user",
        location_id="",
        name="Other Owner",
    )
    super_user = user_item(
        sub="super-target",
        role="owner_user",
        location_id="",
        name="Super User",
    )
    for stored in (caller, staff, other_owner, super_user):
        put_user(user_table, confirmed(stored))

    response = app.handler(
        make_event(method="GET", proxy=""),
        None,
    )

    assert_response(
        response,
        200,
        {"items": [listed_user(caller), listed_user(staff)]},
    )
    # Listing deliberately trusts the directory mirror and avoids one
    # AdminListGroupsForUser request for every returned staff member.
    assert cognito.mock_calls == []


def test_owner_list_skips_system_principals(app_state):
    """The phone agent's `USER#agent:<l>` row (status "system", no Cognito
    user, CONTRACTS.md 4) must not turn the tenant's user list into a 409."""
    app, user_table, cognito = app_state
    caller = user_item(sub=CALLER_SUB, role="owner_user", location_id="", name="Owner Caller")
    staff = user_item(sub="staff-target", name="Staff Member")
    for stored in (caller, staff):
        put_user(user_table, confirmed(stored))
    user_table.put_item(
        Item={
            "PK": "USER#agent:location-id",
            "SK": "PROFILE",
            "tenantId": TENANT_A,
            "role": "staff",
            "locationId": "location-id",
            "name": "Telefonassistent",
            "status": "system",
        }
    )
    # a system-status row under another key shape is skipped as well
    user_table.put_item(
        Item={**user_item(sub="robot-target", name="Robot"), "status": "system"}
    )

    response = app.handler(make_event(method="GET", proxy=""), None)

    assert_response(
        response,
        200,
        {"items": [listed_user(caller), listed_user(staff)]},
    )
    assert cognito.mock_calls == []


def test_owner_list_returns_an_empty_array_when_no_visible_users_exist(
    app_state,
):
    app, user_table, cognito = app_state
    put_user(
        user_table,
        user_item(
            sub="another-owner",
            role="owner_user",
            location_id="",
        ),
    )

    response = app.handler(make_event(method="GET", proxy=""), None)

    assert_response(response, 200, {"items": []})
    assert cognito.mock_calls == []


def test_list_users_reads_every_scan_page_consistently(
    app_state,
    monkeypatch,
):
    app, _, cognito = app_state
    first = user_item(sub="first", name="Zulu")
    second = user_item(sub="second", name="Alpha")
    last_key = {"PK": "USER#first", "SK": "PROFILE"}
    scanning_table = Mock()
    scanning_table.query.side_effect = [
        {"Items": [confirmed(first)], "LastEvaluatedKey": last_key},
        {"Items": [confirmed(second)]},
    ]
    monkeypatch.setattr(app, "table", lambda _: scanning_table)

    response = app.handler(
        make_event(method="GET", proxy="", groups='["owner_user"]'),
        None,
    )

    assert_response(
        response,
        200,
        {"items": [listed_user(second), listed_user(first)]},
    )
    # The tenant's own users via the byTenant index - never a Scan.
    first_call, second_call = scanning_table.query.call_args_list
    assert first_call.kwargs["IndexName"] == "byTenant"
    assert "ExclusiveStartKey" not in first_call.kwargs
    assert second_call.kwargs["ExclusiveStartKey"] == last_key
    assert cognito.mock_calls == []


@pytest.mark.parametrize(
    "scan_response",
    [
        None,
        {},
        {"Items": None},
        {"Items": [None]},
        {"Items": [], "LastEvaluatedKey": {}},
        {"Items": [], "LastEvaluatedKey": "invalid"},
        {"Items": [], "LastEvaluatedKey": {"PK": "USER#target-sub"}},
        {
            "Items": [],
            "LastEvaluatedKey": {"PK": "", "SK": "PROFILE"},
        },
        {
            "Items": [],
            "LastEvaluatedKey": {
                "PK": "USER#target-sub",
                "SK": "PROFILE",
                "extra": "invalid",
            },
        },
    ],
)
def test_malformed_list_response_returns_sanitized_503(
    app_state,
    monkeypatch,
    scan_response,
):
    app, _, cognito = app_state
    scanning_table = Mock()
    scanning_table.query.return_value = scan_response
    monkeypatch.setattr(app, "table", lambda _: scanning_table)

    response = app.handler(
        make_event(method="GET", proxy="", groups='["owner_user"]'),
        None,
    )

    assert_response(
        response,
        503,
        err("user service unavailable"),
    )
    assert cognito.mock_calls == []


def test_list_users_rejects_a_repeated_last_evaluated_key(
    app_state,
    monkeypatch,
):
    app, _, cognito = app_state
    last_key = {"PK": "USER#target-sub", "SK": "PROFILE"}
    scanning_table = Mock()
    scanning_table.query.side_effect = [
        {"Items": [], "LastEvaluatedKey": last_key},
        {"Items": [], "LastEvaluatedKey": dict(last_key)},
    ]
    monkeypatch.setattr(app, "table", lambda _: scanning_table)

    response = app.handler(
        make_event(method="GET", proxy="", groups='["owner_user"]'),
        None,
    )

    assert_response(
        response,
        503,
        err("user service unavailable"),
    )
    assert scanning_table.query.call_count == 2
    assert cognito.mock_calls == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("PK", "USER#different"),
        ("SK", "OTHER"),
        ("cognitoSub", ""),
        ("role", "unknown"),
        ("locationId", ""),
        ("status", "unknown"),
        ("name", None),
    ],
)
def test_inconsistent_user_in_list_returns_409(
    app_state,
    monkeypatch,
    field,
    value,
):
    app, _, cognito = app_state
    inconsistent = {**user_item(), field: value}
    scanning_table = Mock()
    scanning_table.query.return_value = {"Items": [inconsistent]}
    monkeypatch.setattr(app, "table", lambda _: scanning_table)

    response = app.handler(
        make_event(method="GET", proxy="", groups='["owner_user"]'),
        None,
    )

    assert_response(
        response,
        409,
        err("user record is inconsistent"),
    )
    assert cognito.mock_calls == []


def test_list_dynamodb_failure_is_sanitized_and_does_not_call_cognito(
    app_state,
    monkeypatch,
):
    app, _, cognito = app_state
    scanning_table = Mock()
    scanning_table.query.side_effect = client_error(
        "InternalServerError",
        "Scan",
    )
    monkeypatch.setattr(app, "table", lambda _: scanning_table)

    response = app.handler(
        make_event(method="GET", proxy="", groups='["owner_user"]'),
        None,
    )

    assert_response(
        response,
        503,
        err("user service unavailable"),
    )
    assert "sensitive AWS detail" not in response["body"]
    assert cognito.mock_calls == []


@pytest.mark.parametrize(
    "read_result",
    [None, {"Item": []}],
)
def test_malformed_single_user_read_returns_sanitized_503(
    app_state,
    monkeypatch,
    read_result,
):
    app, _, cognito = app_state
    reading_table = Mock()
    reading_table.get_item.return_value = read_result
    monkeypatch.setattr(app, "table", lambda _: reading_table)

    response = app.handler(
        make_event(
            method="GET",
            proxy=TARGET_SUB,
            groups='["owner_user"]',
        ),
        None,
    )

    assert_response(
        response,
        503,
        err("user service unavailable"),
    )
    assert cognito.mock_calls == []


@pytest.mark.parametrize(
    "body",
    [NO_BODY, "", "{", "[]", "null"],
)
def test_body_routes_reject_missing_or_invalid_json(app_state, body):
    app, user_table, cognito = app_state
    event = make_event(body=body)

    response = app.handler(event, None)

    assert response["statusCode"] == 400
    assert response["headers"]["Cache-Control"] == "no-store"
    assert user_table.scan()["Items"] == []
    assert cognito.mock_calls == []


def test_invalid_base64_body_returns_400_without_aws(app_state):
    app, user_table, cognito = app_state
    event = make_event(body="not-base64")
    event["isBase64Encoded"] = True

    response = app.handler(event, None)

    assert response["statusCode"] == 400
    assert user_table.scan()["Items"] == []
    assert cognito.mock_calls == []


@pytest.mark.parametrize("field", ["PK", "SK", "cognitoSub", "role", "status"])
def test_profile_rejects_server_controlled_fields(app_state, field):
    app, user_table, cognito = app_state
    put_user(user_table)

    response = app.handler(
        make_event(
            method="PUT",
            proxy=TARGET_SUB,
            body={field: "caller-controlled"},
        ),
        None,
    )

    assert response["statusCode"] == 400
    assert get_user(user_table) == user_item()
    assert cognito.mock_calls == []


def test_owner_can_invite_staff(app_state):
    app, user_table, cognito = app_state

    response = app.handler(make_event(body=invite_body()), None)

    assert_response(response, 201)
    assert get_user(user_table)["role"] == "staff"
    cognito.admin_add_user_to_group.assert_called_once()


@pytest.mark.parametrize("group", ["owner_user"])
def test_owner_cannot_invite_privileged_user(app_state, group):
    app, user_table, cognito = app_state

    response = app.handler(
        make_event(body=invite_body(group=group, location_id=None)),
        None,
    )

    assert_response(response, 403, err("forbidden"))
    assert user_table.scan()["Items"] == []
    assert cognito.mock_calls == []


@pytest.mark.parametrize(
    "body",
    [
        invite_body(location_id=None),
        invite_body(location_id=""),
        invite_body(group="owner_user", location_id="location-id"),
        invite_body(group="unknown", location_id=None),
    ],
)
def test_invite_validates_group_location_invariants(app_state, body):
    app, user_table, cognito = app_state

    response = app.handler(
        make_event(body=body, groups='["owner_user"]'),
        None,
    )

    assert response["statusCode"] == 400
    assert user_table.scan()["Items"] == []
    assert cognito.mock_calls == []


def test_invite_uses_conditional_put(app_state, monkeypatch):
    app, user_table, _ = app_state
    table_spy = Mock(wraps=user_table)
    monkeypatch.setattr(app, "table", lambda _: table_spy)

    response = app.handler(make_event(body=invite_body()), None)

    assert response["statusCode"] == 201
    assert table_spy.put_item.call_args.kwargs["ConditionExpression"] == (
        "attribute_not_exists(PK) AND attribute_not_exists(SK)"
    )


def test_duplicate_cognito_username_returns_409_without_write(app_state):
    app, user_table, cognito = app_state
    cognito.admin_create_user.side_effect = client_error(
        "UsernameExistsException",
        "AdminCreateUser",
    )

    response = app.handler(make_event(body=invite_body()), None)

    assert response["statusCode"] == 409
    assert user_table.scan()["Items"] == []
    cognito.admin_add_user_to_group.assert_not_called()
    cognito.admin_delete_user.assert_not_called()
    assert "sensitive AWS detail" not in response["body"]


def test_ambiguous_create_transport_failure_does_not_delete_user(app_state):
    app, user_table, cognito = app_state
    cognito.admin_create_user.side_effect = EndpointConnectionError(
        endpoint_url="https://cognito-idp.eu-north-1.amazonaws.com",
    )

    response = app.handler(make_event(body=invite_body()), None)

    assert_response(response, 503, err("user service unavailable"))
    assert user_table.scan()["Items"] == []
    cognito.admin_add_user_to_group.assert_not_called()
    cognito.admin_delete_user.assert_not_called()


def test_group_add_failure_deletes_new_cognito_user(app_state):
    app, user_table, cognito = app_state
    cognito.admin_add_user_to_group.side_effect = client_error(
        "InternalErrorException",
        "AdminAddUserToGroup",
    )

    response = app.handler(make_event(body=invite_body()), None)

    assert response["statusCode"] == 503
    assert user_table.scan()["Items"] == []
    assert cognito.mock_calls[:3] == [
        call.admin_create_user(**cognito.admin_create_user.call_args.kwargs),
        call.admin_add_user_to_group(
            UserPoolId=USER_POOL_ID,
            Username=TARGET_SUB,
            GroupName="staff_user",
        ),
        call.admin_delete_user(
            UserPoolId=USER_POOL_ID,
            Username=TARGET_SUB,
        ),
    ]
    assert "sensitive AWS detail" not in response["body"]


def test_conditional_put_collision_preserves_record_and_compensates(
    app_state,
):
    app, user_table, cognito = app_state
    existing = user_item(name="Existing")
    put_user(user_table, existing)

    response = app.handler(make_event(body=invite_body()), None)

    assert response["statusCode"] == 409
    assert get_user(user_table) == existing
    cognito.admin_delete_user.assert_called_once_with(
        UserPoolId=USER_POOL_ID,
        Username=TARGET_SUB,
    )


def test_dynamodb_invite_failure_deletes_new_cognito_user(
    app_state,
    monkeypatch,
):
    app, user_table, cognito = app_state
    failing_table = Mock(wraps=user_table)
    failing_table.put_item.side_effect = client_error(
        "ValidationException",
        "PutItem",
    )
    monkeypatch.setattr(app, "table", lambda _: failing_table)

    response = app.handler(make_event(body=invite_body()), None)

    assert_response(response, 503, err("user service unavailable"))
    assert user_table.scan()["Items"] == []
    cognito.admin_delete_user.assert_called_once_with(
        UserPoolId=USER_POOL_ID,
        Username=TARGET_SUB,
    )


def test_profile_put_updates_only_supplied_fields(app_state):
    app, user_table, cognito = app_state
    put_user(user_table)

    response = app.handler(
        make_event(
            method="PUT",
            proxy=TARGET_SUB,
            body={"name": "Changed Name"},
        ),
        None,
    )
    result = response_body(response)

    assert_response(response, 200)
    assert result["name"] == "Changed Name"
    assert result["email"] == "test.user@example.com"
    assert result["phone"] == "+46701234567"
    assert "PK" not in result and "SK" not in result
    assert get_user(user_table)["name"] == "Changed Name"
    cognito.admin_update_user_attributes.assert_called_once_with(
        UserPoolId=USER_POOL_ID,
        Username=TARGET_SUB,
        UserAttributes=[{"Name": "name", "Value": "Changed Name"}],
    )


def test_location_only_profile_update_does_not_call_cognito(app_state):
    app, user_table, cognito = app_state
    put_user(user_table)

    response = app.handler(
        make_event(
            method="PUT",
            proxy=TARGET_SUB,
            body={"locationId": "new-location"},
        ),
        None,
    )

    assert_response(response, 200)
    assert get_user(user_table)["locationId"] == "new-location"
    cognito.admin_update_user_attributes.assert_not_called()


def test_self_profile_update_is_allowed(app_state):
    app, user_table, cognito = app_state
    put_user(
        user_table,
        user_item(
            sub=CALLER_SUB,
            role="owner_user",
            location_id="",
        ),
    )

    response = app.handler(
        make_event(
            method="PUT",
            proxy=CALLER_SUB,
            groups='["owner_user"]',
            body={"name": "Self Updated"},
        ),
        None,
    )

    assert_response(response, 200)
    assert get_user(user_table, CALLER_SUB)["name"] == "Self Updated"
    cognito.admin_update_user_attributes.assert_called_once()


def test_owner_cannot_update_privileged_profile(app_state):
    app, user_table, cognito = app_state
    put_user(
        user_table,
        user_item(role="owner_user", location_id=""),
    )

    response = app.handler(
        make_event(
            method="PUT",
            proxy=TARGET_SUB,
            body={"name": "Forbidden Change"},
        ),
        None,
    )

    assert_response(response, 403, err("forbidden"))
    assert get_user(user_table)["name"] == "Test User"
    assert cognito.mock_calls == []


def test_profile_target_not_found_returns_404(app_state):
    app, _, cognito = app_state

    response = app.handler(
        make_event(
            method="PUT",
            proxy=TARGET_SUB,
            body={"name": "Missing"},
        ),
        None,
    )

    assert_response(response, 404, err("user not found"))
    assert cognito.mock_calls == []


def test_profile_cognito_failure_leaves_dynamodb_unchanged(app_state):
    app, user_table, cognito = app_state
    original = user_item()
    put_user(user_table, original)
    cognito.admin_update_user_attributes.side_effect = client_error(
        "InternalErrorException",
        "AdminUpdateUserAttributes",
    )

    response = app.handler(
        make_event(
            method="PUT",
            proxy=TARGET_SUB,
            body={"name": "Must Not Persist"},
        ),
        None,
    )

    assert response["statusCode"] == 503
    assert get_user(user_table) == original
    assert "sensitive AWS detail" not in response["body"]


@pytest.mark.parametrize("actual_group", ["owner_user"])
@pytest.mark.parametrize(
    ("method", "proxy", "body", "initial_status"),
    [
        ("PUT", TARGET_SUB, {"name": "Must Not Change"}, "active"),
        ("POST", f"{TARGET_SUB}/deactivate", NO_BODY, "active"),
        ("POST", f"{TARGET_SUB}/reactivate", NO_BODY, "disabled"),
        ("DELETE", TARGET_SUB, NO_BODY, "active"),
    ],
)
def test_owner_is_denied_when_cognito_group_diverges_from_staff_record(
    app_state,
    method,
    proxy,
    body,
    initial_status,
    actual_group,
):
    app, user_table, cognito = app_state
    original = user_item(status=initial_status)
    put_user(user_table, original)
    cognito.admin_list_groups_for_user.return_value = {
        "Groups": [{"GroupName": actual_group}],
    }

    response = app.handler(
        make_event(method=method, proxy=proxy, body=body),
        None,
    )

    assert_response(response, 403, err("forbidden"))
    assert get_user(user_table) == original
    assert cognito.mock_calls == [
        call.admin_list_groups_for_user(
            UserPoolId=USER_POOL_ID,
            Username=TARGET_SUB,
        ),
    ]
    cognito.admin_update_user_attributes.assert_not_called()
    cognito.admin_disable_user.assert_not_called()
    cognito.admin_enable_user.assert_not_called()
    cognito.admin_delete_user.assert_not_called()


def test_profile_dynamodb_failure_restores_cognito_attributes(
    app_state,
    monkeypatch,
):
    app, user_table, cognito = app_state
    original = user_item()
    put_user(user_table, original)
    failing_table = Mock(wraps=user_table)
    failing_table.put_item.side_effect = client_error(
        "ValidationException",
        "PutItem",
    )
    monkeypatch.setattr(app, "table", lambda _: failing_table)

    response = app.handler(
        make_event(
            method="PUT",
            proxy=TARGET_SUB,
            body={"name": "Must Roll Back"},
        ),
        None,
    )

    assert_response(response, 503, err("user service unavailable"))
    assert get_user(user_table) == original
    assert cognito.admin_update_user_attributes.call_args_list == [
        call(
            UserPoolId=USER_POOL_ID,
            Username=TARGET_SUB,
            UserAttributes=[
                {"Name": "name", "Value": "Must Roll Back"},
            ],
        ),
        call(
            UserPoolId=USER_POOL_ID,
            Username=TARGET_SUB,
            UserAttributes=[
                {"Name": "name", "Value": "Test User"},
            ],
        ),
    ]


@pytest.mark.parametrize(
    ("action", "initial_status", "expected_status", "cognito_method"),
    [
        ("deactivate", "active", "disabled", "admin_disable_user"),
        ("reactivate", "disabled", "active", "admin_enable_user"),
    ],
)
def test_status_actions_update_cognito_and_dynamodb(
    app_state,
    action,
    initial_status,
    expected_status,
    cognito_method,
):
    app, user_table, cognito = app_state
    put_user(user_table, user_item(status=initial_status))
    cognito.admin_get_user.return_value["Enabled"] = not (
        expected_status == "active"
    )

    response = app.handler(
        make_event(proxy=f"{TARGET_SUB}/{action}"),
        None,
    )

    assert_response(response, 200)
    assert response_body(response)["status"] == expected_status
    assert get_user(user_table)["status"] == expected_status
    getattr(cognito, cognito_method).assert_called_once_with(
        UserPoolId=USER_POOL_ID,
        Username=TARGET_SUB,
    )


@pytest.mark.parametrize("action", ["deactivate", "reactivate"])
def test_owner_cannot_change_privileged_status(app_state, action):
    app, user_table, cognito = app_state
    put_user(
        user_table,
        user_item(role="owner_user", location_id=""),
    )

    response = app.handler(
        make_event(proxy=f"{TARGET_SUB}/{action}"),
        None,
    )

    assert_response(response, 403, err("forbidden"))
    assert cognito.mock_calls == []


def test_self_deactivation_is_forbidden(app_state):
    app, user_table, cognito = app_state
    put_user(
        user_table,
        user_item(
            sub=CALLER_SUB,
            role="owner_user",
            location_id="",
        ),
    )

    response = app.handler(
        make_event(
            proxy=f"{CALLER_SUB}/deactivate",
            groups='["owner_user"]',
        ),
        None,
    )

    assert_response(response, 403, err("forbidden"))
    assert cognito.mock_calls == []


def test_self_reactivation_is_forbidden(app_state):
    app, user_table, cognito = app_state
    put_user(
        user_table,
        user_item(
            sub=CALLER_SUB,
            role="owner_user",
            location_id="",
            status="disabled",
        ),
    )

    response = app.handler(
        make_event(
            proxy=f"{CALLER_SUB}/reactivate",
            groups='["owner_user"]',
        ),
        None,
    )

    assert_response(response, 403, err("forbidden"))
    assert get_user(user_table, CALLER_SUB)["status"] == "disabled"
    cognito.admin_enable_user.assert_not_called()


def test_status_target_not_found_returns_404(app_state):
    app, _, cognito = app_state

    response = app.handler(
        make_event(proxy=f"{TARGET_SUB}/deactivate"),
        None,
    )

    assert_response(response, 404, err("user not found"))
    assert cognito.mock_calls == []


def test_status_cognito_transport_error_is_sanitized(app_state):
    app, user_table, cognito = app_state
    original = user_item()
    put_user(user_table, original)
    cognito.admin_disable_user.side_effect = EndpointConnectionError(
        endpoint_url="https://cognito-idp.eu-north-1.amazonaws.com",
    )

    response = app.handler(
        make_event(proxy=f"{TARGET_SUB}/deactivate"),
        None,
    )

    assert_response(response, 503, err("user service unavailable"))
    assert get_user(user_table) == original


def test_status_dynamodb_failure_reverses_cognito_change(
    app_state,
    monkeypatch,
):
    app, user_table, cognito = app_state
    original = user_item()
    put_user(user_table, original)
    failing_table = Mock(wraps=user_table)
    failing_table.put_item.side_effect = client_error(
        "ValidationException",
        "PutItem",
    )
    monkeypatch.setattr(app, "table", lambda _: failing_table)

    response = app.handler(
        make_event(proxy=f"{TARGET_SUB}/deactivate"),
        None,
    )

    assert_response(response, 503, err("user service unavailable"))
    assert get_user(user_table) == original
    assert cognito.mock_calls == [
        call.admin_list_groups_for_user(
            UserPoolId=USER_POOL_ID,
            Username=TARGET_SUB,
        ),
        call.admin_get_user(
            UserPoolId=USER_POOL_ID,
            Username=TARGET_SUB,
        ),
        call.admin_disable_user(
            UserPoolId=USER_POOL_ID,
            Username=TARGET_SUB,
        ),
        call.admin_enable_user(
            UserPoolId=USER_POOL_ID,
            Username=TARGET_SUB,
        ),
    ]


def test_owner_cannot_promote_staff_to_owner(app_state):
    """Owners are added from the operator console (Booqy Console) only."""
    app, user_table, cognito = app_state
    original = user_item()
    put_user(user_table, original)

    response = app.handler(
        make_event(
            method="PUT",
            proxy=f"{TARGET_SUB}/group",
            body={"group": "owner_user"},
            groups='["owner_user"]',
        ),
        None,
    )

    assert_response(response, 403, err("forbidden"))
    assert get_user(user_table) == original
    cognito.admin_add_user_to_group.assert_not_called()
    cognito.admin_remove_user_from_group.assert_not_called()


def test_same_staff_group_can_change_location_without_membership_calls(
    app_state,
):
    app, user_table, cognito = app_state
    put_user(user_table)

    response = app.handler(
        make_event(
            method="PUT",
            proxy=f"{TARGET_SUB}/group",
            body={"group": "staff_user", "locationId": "new-location"},
        ),
        None,
    )

    assert_response(response, 200)
    assert get_user(user_table)["locationId"] == "new-location"
    cognito.admin_add_user_to_group.assert_not_called()
    cognito.admin_remove_user_from_group.assert_not_called()


def test_owner_cannot_promote_staff(app_state):
    app, user_table, cognito = app_state
    put_user(user_table)

    response = app.handler(
        make_event(
            method="PUT",
            proxy=f"{TARGET_SUB}/group",
            body={"group": "owner_user"},
        ),
        None,
    )

    assert_response(response, 403, err("forbidden"))
    assert get_user(user_table) == user_item()
    assert cognito.mock_calls == []


def test_self_group_change_is_forbidden(app_state):
    app, user_table, cognito = app_state
    put_user(
        user_table,
        user_item(
            sub=CALLER_SUB,
            role="owner_user",
            location_id="",
        ),
    )

    response = app.handler(
        make_event(
            method="PUT",
            proxy=f"{CALLER_SUB}/group",
            body={"group": "owner_user"},
            groups='["owner_user"]',
        ),
        None,
    )

    assert_response(response, 403, err("forbidden"))
    assert cognito.mock_calls == []


def test_delete_removes_cognito_and_dynamodb_user(app_state):
    app, user_table, cognito = app_state
    put_user(user_table)

    response = app.handler(
        make_event(method="DELETE", proxy=TARGET_SUB),
        None,
    )

    assert_response(response, 204, None)
    assert get_user(user_table) is None
    cognito.admin_delete_user.assert_called_once_with(
        UserPoolId=USER_POOL_ID,
        Username=TARGET_SUB,
    )


def test_delete_treats_missing_cognito_mirror_as_idempotent(app_state):
    app, user_table, cognito = app_state
    put_user(user_table)
    cognito.admin_delete_user.side_effect = client_error(
        "UserNotFoundException",
        "AdminDeleteUser",
    )

    response = app.handler(
        make_event(method="DELETE", proxy=TARGET_SUB),
        None,
    )

    assert_response(response, 204, None)
    assert get_user(user_table) is None


def test_delete_missing_dynamodb_target_returns_404_without_cognito(
    app_state,
):
    app, _, cognito = app_state

    response = app.handler(
        make_event(method="DELETE", proxy=TARGET_SUB),
        None,
    )

    assert_response(response, 404, err("user not found"))
    cognito.admin_delete_user.assert_not_called()


def test_owner_cannot_delete_privileged_user(app_state):
    app, user_table, cognito = app_state
    put_user(
        user_table,
        user_item(role="owner_user", location_id=""),
    )

    response = app.handler(
        make_event(method="DELETE", proxy=TARGET_SUB),
        None,
    )

    assert_response(response, 403, err("forbidden"))
    assert get_user(user_table) is not None
    assert cognito.mock_calls == []


def test_self_delete_is_forbidden(app_state):
    app, user_table, cognito = app_state
    put_user(
        user_table,
        user_item(
            sub=CALLER_SUB,
            role="owner_user",
            location_id="",
        ),
    )

    response = app.handler(
        make_event(
            method="DELETE",
            proxy=CALLER_SUB,
            groups='["owner_user"]',
        ),
        None,
    )

    assert_response(response, 403, err("forbidden"))
    assert get_user(user_table, CALLER_SUB) is not None
    assert cognito.mock_calls == []


@pytest.mark.parametrize(
    "error",
    [
        client_error("InternalErrorException", "AdminDeleteUser"),
        EndpointConnectionError(
            endpoint_url="https://cognito-idp.eu-north-1.amazonaws.com"
        ),
    ],
)
def test_delete_dependency_failures_are_sanitized_and_keep_record(
    app_state,
    error,
):
    app, user_table, cognito = app_state
    original = user_item()
    put_user(user_table, original)
    cognito.admin_delete_user.side_effect = error

    response = app.handler(
        make_event(method="DELETE", proxy=TARGET_SUB),
        None,
    )

    assert_response(response, 503, err("user service unavailable"))
    assert get_user(user_table) == original
    assert "sensitive AWS detail" not in response["body"]


def test_profile_rollback_uses_live_cognito_values_and_verification_flags(
    app_state,
    monkeypatch,
):
    app, user_table, cognito = app_state
    original = user_item(
        name="Stale Dynamo Name",
        email="stale.dynamo@example.com",
        phone="+46702222222",
    )
    put_user(user_table, original)
    cognito.admin_get_user.return_value = {
        "Enabled": True,
        "UserAttributes": [
            {"Name": "name", "Value": "Live Cognito Name"},
            {"Name": "email", "Value": "live.cognito@example.com"},
            {"Name": "email_verified", "Value": "false"},
            {"Name": "phone_number", "Value": "+46701111111"},
            {"Name": "phone_number_verified", "Value": "true"},
        ],
    }
    failing_table = Mock(wraps=user_table)
    failing_table.put_item.side_effect = client_error(
        "ValidationException",
        "PutItem",
    )
    monkeypatch.setattr(app, "table", lambda _: failing_table)

    response = app.handler(
        make_event(
            method="PUT",
            proxy=TARGET_SUB,
            body={
                "name": "New Name",
                "email": "new.user@example.com",
                "phone": "+46709999999",
            },
        ),
        None,
    )

    assert_response(response, 503, err("user service unavailable"))
    assert get_user(user_table) == original
    cognito.admin_get_user.assert_called_once_with(
        UserPoolId=USER_POOL_ID,
        Username=TARGET_SUB,
    )
    assert cognito.admin_update_user_attributes.call_args_list == [
        call(
            UserPoolId=USER_POOL_ID,
            Username=TARGET_SUB,
            UserAttributes=[
                {"Name": "name", "Value": "New Name"},
                {"Name": "email", "Value": "new.user@example.com"},
                {"Name": "email_verified", "Value": "true"},
                {"Name": "phone_number", "Value": "+46709999999"},
            ],
        ),
        call(
            UserPoolId=USER_POOL_ID,
            Username=TARGET_SUB,
            UserAttributes=[
                {"Name": "name", "Value": "Live Cognito Name"},
                {"Name": "email", "Value": "live.cognito@example.com"},
                {"Name": "email_verified", "Value": "false"},
                {"Name": "phone_number", "Value": "+46701111111"},
                {"Name": "phone_number_verified", "Value": "true"},
            ],
        ),
    ]


@pytest.mark.parametrize(
    ("snapshot", "expected_status"),
    [
        (None, 503),
        ({"Enabled": "true", "UserAttributes": []}, 503),
        ({"Enabled": True}, 503),
        ({"Enabled": True, "UserAttributes": "invalid"}, 503),
        (
            {
                "Enabled": True,
                "UserAttributes": [
                    {
                        "Name": "email",
                        "Value": "live@example.com",
                    }
                ],
            },
            409,
        ),
    ],
)
def test_invalid_profile_snapshot_prevents_cognito_mutation(
    app_state,
    snapshot,
    expected_status,
):
    app, user_table, cognito = app_state
    original = user_item()
    put_user(user_table, original)
    cognito.admin_get_user.return_value = snapshot

    response = app.handler(
        make_event(
            method="PUT",
            proxy=TARGET_SUB,
            body={"name": "Must Not Be Applied"},
        ),
        None,
    )

    assert response["statusCode"] == expected_status
    assert get_user(user_table) == original
    cognito.admin_get_user.assert_called_once()
    cognito.admin_update_user_attributes.assert_not_called()


@pytest.mark.parametrize(
    (
        "action",
        "initial_status",
        "cognito_enabled",
        "expected_status",
        "expects_cognito_change",
    ),
    [
        ("deactivate", "active", True, "disabled", True),
        ("deactivate", "active", False, "disabled", False),
        ("deactivate", "disabled", True, "disabled", True),
        ("deactivate", "disabled", False, "disabled", False),
        ("reactivate", "disabled", False, "active", True),
        ("reactivate", "disabled", True, "active", False),
        ("reactivate", "active", False, "active", True),
        ("reactivate", "active", True, "active", False),
    ],
)
def test_status_actions_reconcile_cognito_and_dynamodb_drift(
    app_state,
    action,
    initial_status,
    cognito_enabled,
    expected_status,
    expects_cognito_change,
):
    app, user_table, cognito = app_state
    put_user(user_table, user_item(status=initial_status))
    cognito.admin_get_user.return_value["Enabled"] = cognito_enabled

    response = app.handler(
        make_event(proxy=f"{TARGET_SUB}/{action}"),
        None,
    )

    assert_response(response, 200)
    assert response_body(response)["status"] == expected_status
    assert get_user(user_table)["status"] == expected_status
    cognito.admin_get_user.assert_called_once_with(
        UserPoolId=USER_POOL_ID,
        Username=TARGET_SUB,
    )
    mutation = (
        cognito.admin_disable_user
        if action == "deactivate"
        else cognito.admin_enable_user
    )
    assert mutation.call_count == int(expects_cognito_change)
    inverse = (
        cognito.admin_enable_user
        if action == "deactivate"
        else cognito.admin_disable_user
    )
    inverse.assert_not_called()


def test_status_write_failure_does_not_inverse_unchanged_cognito(
    app_state,
    monkeypatch,
):
    app, user_table, cognito = app_state
    original = user_item(status="active")
    put_user(user_table, original)
    cognito.admin_get_user.return_value["Enabled"] = False
    failing_table = Mock(wraps=user_table)
    failing_table.put_item.side_effect = client_error(
        "ValidationException",
        "PutItem",
    )
    monkeypatch.setattr(app, "table", lambda _: failing_table)

    response = app.handler(
        make_event(proxy=f"{TARGET_SUB}/deactivate"),
        None,
    )

    assert_response(response, 503, err("user service unavailable"))
    assert get_user(user_table) == original
    cognito.admin_disable_user.assert_not_called()
    cognito.admin_enable_user.assert_not_called()


def test_existing_write_condition_includes_expected_role_and_status(
    app_state,
    monkeypatch,
):
    app, user_table, _ = app_state
    original = user_item()
    put_user(user_table, original)
    table_spy = Mock(wraps=user_table)
    monkeypatch.setattr(app, "table", lambda _: table_spy)

    response = app.handler(
        make_event(
            method="PUT",
            proxy=TARGET_SUB,
            body={"name": "Condition Checked"},
        ),
        None,
    )

    assert_response(response, 200)
    write = table_spy.put_item.call_args.kwargs
    names = write["ExpressionAttributeNames"]
    values = write["ExpressionAttributeValues"]
    condition = write["ConditionExpression"]
    for field in ("role", "status"):
        name_key = next(key for key, value in names.items() if value == field)
        value_key = name_key.replace("#expected", ":expected")
        assert f"{name_key} = {value_key}" in condition
        assert values[value_key] == original[field]


def test_conditional_profile_conflict_returns_409_and_rolls_back_cognito(
    app_state,
    monkeypatch,
):
    app, user_table, cognito = app_state
    original = user_item()
    put_user(user_table, original)
    failing_table = Mock(wraps=user_table)
    failing_table.put_item.side_effect = client_error(
        "ConditionalCheckFailedException",
        "PutItem",
    )
    monkeypatch.setattr(app, "table", lambda _: failing_table)

    response = app.handler(
        make_event(
            method="PUT",
            proxy=TARGET_SUB,
            body={"name": "Conflicting Change"},
        ),
        None,
    )

    assert response["statusCode"] == 409
    assert get_user(user_table) == original
    assert cognito.admin_update_user_attributes.call_args_list == [
        call(
            UserPoolId=USER_POOL_ID,
            Username=TARGET_SUB,
            UserAttributes=[
                {"Name": "name", "Value": "Conflicting Change"},
            ],
        ),
        call(
            UserPoolId=USER_POOL_ID,
            Username=TARGET_SUB,
            UserAttributes=[
                {"Name": "name", "Value": "Test User"},
            ],
        ),
    ]


def test_ambiguous_invite_write_retries_without_cognito_compensation(
    app_state,
    monkeypatch,
):
    app, user_table, cognito = app_state
    failing_table = Mock(wraps=user_table)
    failing_table.put_item.side_effect = [
        client_error("InternalServerError", "PutItem"),
        client_error("InternalServerError", "PutItem"),
    ]
    monkeypatch.setattr(app, "table", lambda _: failing_table)

    response = app.handler(make_event(body=invite_body()), None)

    assert_response(response, 503, err("user service unavailable"))
    assert get_user(user_table) is None
    assert failing_table.put_item.call_count == 2
    cognito.admin_delete_user.assert_not_called()


def test_ambiguous_profile_write_retries_without_cognito_compensation(
    app_state,
    monkeypatch,
):
    app, user_table, cognito = app_state
    original = user_item()
    put_user(user_table, original)
    failing_table = Mock(wraps=user_table)
    failing_table.put_item.side_effect = [
        client_error("InternalServerError", "PutItem"),
        client_error("InternalServerError", "PutItem"),
    ]
    monkeypatch.setattr(app, "table", lambda _: failing_table)

    response = app.handler(
        make_event(
            method="PUT",
            proxy=TARGET_SUB,
            body={"name": "Ambiguous Name"},
        ),
        None,
    )

    assert_response(response, 503, err("user service unavailable"))
    assert get_user(user_table) == original
    assert failing_table.put_item.call_count == 2
    assert cognito.admin_update_user_attributes.call_args_list == [
        call(
            UserPoolId=USER_POOL_ID,
            Username=TARGET_SUB,
            UserAttributes=[
                {"Name": "name", "Value": "Ambiguous Name"},
            ],
        ),
    ]


def test_ambiguous_status_write_retries_without_cognito_inverse(
    app_state,
    monkeypatch,
):
    app, user_table, cognito = app_state
    original = user_item(status="active")
    put_user(user_table, original)
    cognito.admin_get_user.return_value["Enabled"] = True
    failing_table = Mock(wraps=user_table)
    failing_table.put_item.side_effect = [
        client_error("InternalServerError", "PutItem"),
        client_error("InternalServerError", "PutItem"),
    ]
    monkeypatch.setattr(app, "table", lambda _: failing_table)

    response = app.handler(
        make_event(proxy=f"{TARGET_SUB}/deactivate"),
        None,
    )

    assert_response(response, 503, err("user service unavailable"))
    assert get_user(user_table) == original
    assert failing_table.put_item.call_count == 2
    cognito.admin_disable_user.assert_called_once()
    cognito.admin_enable_user.assert_not_called()


def test_ambiguous_delete_retries_and_preserves_prior_dynamodb_state(
    app_state,
    monkeypatch,
):
    app, user_table, cognito = app_state
    original = user_item()
    put_user(user_table, original)
    failing_table = Mock(wraps=user_table)
    failing_table.delete_item.side_effect = [
        client_error("InternalServerError", "DeleteItem"),
        client_error("InternalServerError", "DeleteItem"),
    ]
    monkeypatch.setattr(app, "table", lambda _: failing_table)

    response = app.handler(
        make_event(method="DELETE", proxy=TARGET_SUB),
        None,
    )

    assert_response(response, 503, err("user service unavailable"))
    assert get_user(user_table) == original
    assert failing_table.delete_item.call_count == 2
    cognito.admin_delete_user.assert_called_once()


def test_invite_put_that_commits_then_errors_is_reconciled_without_delete(
    app_state,
    monkeypatch,
):
    app, user_table, cognito = app_state
    table_spy = Mock(wraps=user_table)

    def commit_then_error(**kwargs):
        user_table.put_item(**kwargs)
        raise client_error("InternalServerError", "PutItem")

    table_spy.put_item.side_effect = commit_then_error
    monkeypatch.setattr(app, "table", lambda _: table_spy)

    response = app.handler(make_event(body=invite_body()), None)

    assert_response(response, 201)
    assert get_user(user_table) is not None
    cognito.admin_delete_user.assert_not_called()


def test_profile_put_that_commits_then_errors_does_not_roll_back_cognito(
    app_state,
    monkeypatch,
):
    app, user_table, cognito = app_state
    put_user(user_table)
    table_spy = Mock(wraps=user_table)

    def commit_then_error(**kwargs):
        user_table.put_item(**kwargs)
        raise client_error("InternalServerError", "PutItem")

    table_spy.put_item.side_effect = commit_then_error
    monkeypatch.setattr(app, "table", lambda _: table_spy)

    response = app.handler(
        make_event(
            method="PUT",
            proxy=TARGET_SUB,
            body={"name": "Committed Name"},
        ),
        None,
    )

    assert_response(response, 200)
    assert get_user(user_table)["name"] == "Committed Name"
    assert cognito.admin_update_user_attributes.call_count == 1
    assert cognito.admin_update_user_attributes.call_args.kwargs[
        "UserAttributes"
    ] == [{"Name": "name", "Value": "Committed Name"}]


def test_delete_that_commits_then_errors_is_reconciled_as_success(
    app_state,
    monkeypatch,
):
    app, user_table, cognito = app_state
    put_user(user_table)
    table_spy = Mock(wraps=user_table)

    def commit_then_error(**kwargs):
        user_table.delete_item(**kwargs)
        raise client_error("InternalServerError", "DeleteItem")

    table_spy.delete_item.side_effect = commit_then_error
    monkeypatch.setattr(app, "table", lambda _: table_spy)

    response = app.handler(
        make_event(method="DELETE", proxy=TARGET_SUB),
        None,
    )

    assert_response(response, 204, None)
    assert get_user(user_table) is None
    cognito.admin_delete_user.assert_called_once()


def test_internal_dynamodb_fields_never_appear_in_user_response(app_state):
    app, user_table, _ = app_state
    stored = {**user_item(), "internalSecret": "must-not-leak"}
    put_user(user_table, stored)

    response = app.handler(
        make_event(
            method="PUT",
            proxy=TARGET_SUB,
            body={"name": "Test User"},
        ),
        None,
    )
    result = response_body(response)

    assert_response(response, 200)
    assert "internalSecret" not in result
    assert "PK" not in result and "SK" not in result
    assert set(result) == {
        "cognitoSub",
        "role",
        "locationId",
        "name",
        "email",
        "phone",
        "status",
        "createdBy",
        "createdAt",
    }


def test_missing_public_user_field_returns_409_without_mutation(app_state):
    app, user_table, cognito = app_state
    incomplete = user_item()
    del incomplete["createdBy"]
    put_user(user_table, incomplete)

    response = app.handler(
        make_event(
            method="PUT",
            proxy=TARGET_SUB,
            body={"name": "Test User"},
        ),
        None,
    )

    assert response["statusCode"] == 409
    assert get_user(user_table) == incomplete
    cognito.admin_get_user.assert_not_called()
    cognito.admin_update_user_attributes.assert_not_called()



# --- multi-tenancy -------------------------------------------------------------

def test_list_shows_only_the_callers_tenant(app_state):
    app, user_table, _ = app_state
    mine = user_item(sub="staff-a")
    theirs = user_item(sub="staff-b", tenant_id=TENANT_B, location_id="b-location")
    put_user(user_table, mine)
    put_user(user_table, theirs)

    event = make_event(method="GET", proxy="list-users")
    event["pathParameters"] = None
    a = app.handler(event, None)
    event_b = make_event(method="GET", proxy="list-users", tenant_id=TENANT_B, sub="owner-b")
    event_b["pathParameters"] = None
    b = app.handler(event_b, None)

    assert [u["cognitoSub"] for u in response_body(a)["items"]] == ["staff-a"]
    assert [u["cognitoSub"] for u in response_body(b)["items"]] == ["staff-b"]


@pytest.mark.parametrize(("method", "proxy", "body"), [
    ("GET", TARGET_SUB, NO_BODY),
    ("PUT", TARGET_SUB, {"name": "Hijack"}),
    ("POST", f"{TARGET_SUB}/deactivate", NO_BODY),
    ("DELETE", TARGET_SUB, NO_BODY),
])
def test_other_tenants_user_is_404_and_untouched(app_state, method, proxy, body):
    app, user_table, cognito = app_state
    victim = user_item(tenant_id=TENANT_B, location_id="b-location")
    put_user(user_table, victim)

    response = app.handler(make_event(method=method, proxy=proxy, body=body), None)

    assert_response(response, 404, err("user not found"))
    assert get_user(user_table) == victim
    assert cognito.mock_calls == []


def test_invite_ties_the_user_to_the_callers_tenant(app_state):
    app, user_table, cognito = app_state

    response = app.handler(make_event(body=invite_body()), None)

    assert response["statusCode"] == 201
    attrs = cognito.admin_create_user.call_args.kwargs["UserAttributes"]
    assert {"Name": "custom:tenant_id", "Value": TENANT_A} in attrs
    assert get_user(user_table)["tenantId"] == TENANT_A


def test_invited_staff_can_use_forgot_password(app_state):
    app, user_table, cognito = app_state

    response = app.handler(make_event(body=invite_body()), None)

    assert response["statusCode"] == 201
    attrs = cognito.admin_create_user.call_args.kwargs["UserAttributes"]
    assert {"Name": "email_verified", "Value": "true"} in attrs


def test_a_changed_email_stays_verified(app_state):
    app, user_table, cognito = app_state
    put_user(user_table, user_item())
    cognito.admin_get_user.return_value = {
        "Enabled": True,
        "UserAttributes": [
            {"Name": "email", "Value": "old@example.com"},
            {"Name": "email_verified", "Value": "true"},
        ],
    }

    response = app.handler(
        make_event(method="PUT", proxy=TARGET_SUB, body={"email": "new@example.com"}),
        None,
    )

    assert response["statusCode"] == 200
    cognito.admin_update_user_attributes.assert_called_once_with(
        UserPoolId=USER_POOL_ID,
        Username=TARGET_SUB,
        UserAttributes=[
            {"Name": "email", "Value": "new@example.com"},
            {"Name": "email_verified", "Value": "true"},
        ],
    )


def test_invite_to_another_tenants_location_is_rejected(app_state):
    app, user_table, cognito = app_state

    response = app.handler(make_event(body=invite_body(location_id="b-location")), None)

    assert_response(response, 400, err("locationId is not a location of this restaurant"))
    assert cognito.mock_calls == []


def test_owner_profile_from_onboarding_is_readable(app_state):
    """The first owner's profile is written by the onboarding workflow
    without phone or locationId."""
    app, user_table, cognito = app_state
    user_table.put_item(Item={
        "PK": f"USER#{CALLER_SUB}", "SK": "PROFILE", "cognitoSub": CALLER_SUB,
        "tenantId": TENANT_A, "role": "owner_user", "email": "owner@a.example",
        "name": "Owner", "status": "active", "createdBy": "platform-onboarding",
        "createdAt": CREATED_AT,
    })

    response = app.handler(make_event(method="GET", proxy=CALLER_SUB), None)

    assert response["statusCode"] == 200
    assert response_body(response)["phone"] == "" and response_body(response)["locationId"] == ""


def test_real_shaped_tenant_lists_and_reads(monkeypatch):
    """Owner rows exactly as onboarding/Booqy Console write them + a staff row:
    the owner lists both and reads themself (no 409)."""
    import importlib.util as _ilu
    from tenant_support import OWNER_A_SUB, STAFF_A_SUB, seed_tenancy
    for k, v in {"ENVIRONMENT": "dev", "USER_TABLE_NAME": "test-user", "COGNITO_USER_POOL_ID": USER_POOL_ID,
                 "AWS_ACCESS_KEY_ID": "t", "AWS_SECRET_ACCESS_KEY": "t", "AWS_SESSION_TOKEN": "t",
                 "AWS_DEFAULT_REGION": "eu-north-1"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        shared_dynamo._resource = None
        shared_dynamo._client = None
        seed_tenancy(monkeypatch)
        spec = _ilu.spec_from_file_location("manage_user_real_shape", APP_PATH)
        app = _ilu.module_from_spec(spec)
        spec.loader.exec_module(app)
        app._cognito_client = Mock(spec_set=COGNITO_METHODS)

        listing = make_event(method="GET", proxy="", sub=OWNER_A_SUB)
        listing["pathParameters"] = None
        listed = app.handler(listing, None)
        me = app.handler(make_event(method="GET", proxy=OWNER_A_SUB, sub=OWNER_A_SUB), None)

        assert listed["statusCode"] == 200
        assert sorted(u["cognitoSub"] for u in response_body(listed)["items"]) == sorted([OWNER_A_SUB, STAFF_A_SUB])
        assert me["statusCode"] == 200
        shared_dynamo._resource = None
        shared_dynamo._client = None


# --- /users/me/guide: the intro guide is shown once per user ------------------


@pytest.mark.parametrize("groups", ['["owner_user"]', '["staff_user"]'])
def test_guide_starts_not_done_and_is_marked_done_once_for_any_role(app_state, groups):
    app, user_table, _ = app_state
    put_user(user_table, user_item(sub=CALLER_SUB, role="staff" if "staff" in groups else "owner_user"))

    response = app.handler(make_event(method="GET", proxy="me/guide", groups=groups), None)
    assert_response(response, 200, {"completed": False, "completedAt": None})

    response = app.handler(make_event(method="PUT", proxy="me/guide", groups=groups), None)
    assert_response(response, 200, {"completed": True, "completedAt": CREATED_AT})

    app_state_now = "2027-01-01T00:00:00Z"
    app._utc_now = lambda: app_state_now
    response = app.handler(make_event(method="PUT", proxy="me/guide", groups=groups), None)
    assert_response(response, 200, {"completed": True, "completedAt": CREATED_AT})

    response = app.handler(make_event(method="GET", proxy="me/guide", groups=groups), None)
    assert_response(response, 200, {"completed": True, "completedAt": CREATED_AT})
    assert get_user(user_table, CALLER_SUB)["guideCompletedAt"] == CREATED_AT


def test_guide_never_creates_a_profile_row(app_state):
    app, user_table, _ = app_state
    response = app.handler(make_event(method="PUT", proxy="me/guide", groups='["staff_user"]'), None)
    assert_response(response, 404, err("not found"))
    assert get_user(user_table, CALLER_SUB) is None


def test_guide_ignores_a_profile_of_another_tenant(app_state):
    app, user_table, _ = app_state
    put_user(user_table, user_item(sub=CALLER_SUB, tenant_id=TENANT_B))
    response = app.handler(make_event(method="PUT", proxy="me/guide"), None)
    assert_response(response, 404, err("not found"))
    response = app.handler(make_event(method="GET", proxy="me/guide"), None)
    assert_response(response, 200, {"completed": False, "completedAt": None})
    assert "guideCompletedAt" not in get_user(user_table, CALLER_SUB)


def test_guide_rejects_other_methods_and_needs_a_tenant(app_state):
    app, _, _ = app_state
    response = app.handler(make_event(method="DELETE", proxy="me/guide"), None)
    assert response["statusCode"] == 405
    assert response["headers"]["Allow"] == "GET, PUT"
    response = app.handler(make_event(method="GET", proxy="me/guide", tenant_id=None), None)
    assert response["statusCode"] == 403


def test_staff_still_cannot_use_the_owner_routes(app_state):
    app, _, _ = app_state
    response = app.handler(make_event(method="GET", proxy=TARGET_SUB, groups='["staff_user"]'), None)
    assert response["statusCode"] == 403


def guide_event(method="PUT", body=NO_BODY, groups='["staff_user"]'):
    return make_event(method=method, proxy="me/guide", body=body, groups=groups)


@pytest.mark.parametrize("groups", ['["owner_user"]', '["staff_user"]'])
def test_guide_notes_each_phone_app_once_and_touches_nothing_else(app_state, groups):
    app, user_table, _ = app_state
    original = user_item(sub=CALLER_SUB)
    put_user(user_table, original)
    app._utc_now = lambda: CREATED_AT

    response = app.handler(guide_event(body={"phoneApp": "android"}, groups=groups), None)
    assert_response(response, 200, {"completed": False, "completedAt": None, "phoneApps": ["android"]})

    app._utc_now = lambda: "2027-01-01T00:00:00Z"
    response = app.handler(guide_event(body={"phoneApp": "android"}, groups=groups), None)
    assert_response(response, 200, {"completed": False, "completedAt": None, "phoneApps": ["android"]})
    assert get_user(user_table, CALLER_SUB) == {**original, "androidAppAt": CREATED_AT}

    response = app.handler(guide_event(body={"phoneApp": "ios"}, groups=groups), None)
    assert_response(response, 200, {"completed": False, "completedAt": None, "phoneApps": ["ios", "android"]})

    response = app.handler(guide_event(groups=groups), None)
    done = {"completed": True, "completedAt": "2027-01-01T00:00:00Z", "phoneApps": ["ios", "android"]}
    assert_response(response, 200, done)
    assert_response(app.handler(guide_event("GET", groups=groups), None), 200, done)


@pytest.mark.parametrize("body", ["", "  ", {}])
def test_guide_put_with_an_empty_body_still_finishes_the_guide(app_state, body):
    app, user_table, _ = app_state
    put_user(user_table, user_item(sub=CALLER_SUB))
    app._utc_now = lambda: CREATED_AT
    response = app.handler(guide_event(body=body), None)
    assert_response(response, 200, {"completed": True, "completedAt": CREATED_AT})


@pytest.mark.parametrize("body,message", [
    ({"phoneApp": "windows"}, "phoneApp must be ios or android"),
    ({"phoneApp": "IOS"}, "phoneApp must be ios or android"),
    ({"phoneApp": None}, "phoneApp must be ios or android"),
    ({"phoneApp": ["ios"]}, "phoneApp must be ios or android"),
    ({"phoneapp": "ios"}, "unsupported fields: phoneapp"),
    ({"phoneApp": "ios", "role": "owner_user"}, "unsupported fields: role"),
    ("ios", "request body must be valid JSON"),
    ('["ios"]', "request body must be a JSON object"),
])
def test_guide_put_refuses_other_bodies_and_writes_nothing(app_state, body, message):
    app, user_table, _ = app_state
    original = user_item(sub=CALLER_SUB)
    put_user(user_table, original)
    assert_response(app.handler(guide_event(body=body), None), 400, err(message))
    assert get_user(user_table, CALLER_SUB) == original


def test_guide_phone_app_only_on_the_callers_own_row(app_state):
    app, user_table, _ = app_state
    response = app.handler(guide_event(body={"phoneApp": "ios"}), None)
    assert_response(response, 404, err("not found"))
    assert get_user(user_table, CALLER_SUB) is None

    other = {**user_item(sub=CALLER_SUB, tenant_id=TENANT_B), "iosAppAt": CREATED_AT}
    put_user(user_table, other)
    put_user(user_table)
    response = app.handler(guide_event(body={"phoneApp": "android"}), None)
    assert_response(response, 404, err("not found"))
    response = app.handler(guide_event("GET"), None)
    assert_response(response, 200, {"completed": False, "completedAt": None})
    assert get_user(user_table, CALLER_SUB) == other
    assert get_user(user_table) == user_item()


BACKDROPS_BUCKET = "test-user-backdrops"
BACKDROPS_TABLE = "test-user-backdrops-table"


def _backdrops(monkeypatch):
    monkeypatch.setenv("USER_BACKDROPS_BUCKET_NAME", BACKDROPS_BUCKET)
    monkeypatch.setenv("USER_BACKDROPS_TABLE_NAME", BACKDROPS_TABLE)
    s3 = boto3.client("s3", region_name="eu-north-1")
    s3.create_bucket(
        Bucket=BACKDROPS_BUCKET,
        CreateBucketConfiguration={"LocationConstraint": "eu-north-1"},
    )
    library = boto3.resource("dynamodb", region_name="eu-north-1").create_table(
        TableName=BACKDROPS_TABLE,
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[
            {"AttributeName": "PK", "KeyType": "HASH"},
            {"AttributeName": "SK", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "PK", "AttributeType": "S"},
            {"AttributeName": "SK", "AttributeType": "S"},
        ],
    )
    return s3, library


def test_delete_also_deletes_the_users_backdrop_library(app_state, monkeypatch):
    app, user_table, cognito = app_state
    s3, library = _backdrops(monkeypatch)
    put_user(user_table)
    target = f"admin/{TENANT_A}/{TARGET_SUB}/"
    other = f"admin/{TENANT_A}/{CALLER_SUB}/backdrops/1"
    for key in (target + "backdrop", target + "backdrops/1", target + "backdrops/1.thumb.webp", other):
        s3.put_object(Bucket=BACKDROPS_BUCKET, Key=key, Body=b"img")
    for pk, sk in ((f"USER#{TENANT_A}#{TARGET_SUB}", "IMG#1"), (f"USER#{TENANT_A}#{TARGET_SUB}", "SELECTED"),
                   (f"USER#{TENANT_A}#{CALLER_SUB}", "IMG#1")):
        library.put_item(Item={"PK": pk, "SK": sk})

    response = app.handler(
        make_event(method="DELETE", proxy=TARGET_SUB),
        None,
    )

    assert_response(response, 204, None)
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=BACKDROPS_BUCKET).get("Contents", [])]
    assert keys == [other]
    assert [i["PK"] for i in library.scan()["Items"]] == [f"USER#{TENANT_A}#{CALLER_SUB}"]
    cognito.admin_delete_user.assert_called_once()


def test_delete_without_a_backdrop_library_still_succeeds(app_state, monkeypatch):
    app, user_table, cognito = app_state
    _backdrops(monkeypatch)
    put_user(user_table)

    response = app.handler(
        make_event(method="DELETE", proxy=TARGET_SUB),
        None,
    )

    assert_response(response, 204, None)
    assert get_user(user_table) is None


def test_backdrop_delete_failure_keeps_the_user_for_a_retry(app_state, monkeypatch):
    app, user_table, cognito = app_state
    monkeypatch.setenv("USER_BACKDROPS_BUCKET_NAME", BACKDROPS_BUCKET)
    s3 = Mock()
    s3.get_paginator.return_value.paginate.side_effect = client_error("AccessDenied", "ListObjectsV2")
    monkeypatch.setattr(app, "_s3_client", s3)
    original = user_item()
    put_user(user_table, original)

    response = app.handler(
        make_event(method="DELETE", proxy=TARGET_SUB),
        None,
    )

    assert_response(response, 503, err("user service unavailable"))
    assert get_user(user_table) == original
    cognito.admin_delete_user.assert_not_called()


def _avatar(s3, sub=TARGET_SUB, tenant_id=TENANT_A):
    s3.put_object(Bucket=BACKDROPS_BUCKET, Key=f"admin/{tenant_id}/{sub}/avatar.webp", Body=b"img")


def test_list_and_get_carry_avatar_urls(app_state, monkeypatch):
    app, user_table, cognito = app_state
    s3, _ = _backdrops(monkeypatch)
    caller = user_item(sub=CALLER_SUB, role="owner_user", location_id="")
    put_user(user_table, caller)
    put_user(user_table)
    _avatar(s3)
    s3.put_object(Bucket=BACKDROPS_BUCKET, Key=f"admin/{TENANT_A}/{CALLER_SUB}/backdrops/1", Body=b"img")
    _avatar(s3, CALLER_SUB, TENANT_B)   # same sub in another tenant: not theirs

    response = app.handler(make_event(method="GET", proxy=""), None)
    items = {u["cognitoSub"]: u["avatarUrl"] for u in response_body(response)["items"]}
    assert items[CALLER_SUB] is None
    assert f"/admin/{TENANT_A}/{TARGET_SUB}/avatar.webp" in items[TARGET_SUB]
    assert "X-Amz-Expires=3600" in items[TARGET_SUB]

    one = response_body(app.handler(make_event(method="GET", proxy=TARGET_SUB), None))
    assert f"/admin/{TENANT_A}/{TARGET_SUB}/avatar.webp" in one["avatarUrl"]


def test_avatar_lookup_failure_shows_no_pictures(app_state, monkeypatch):
    app, user_table, cognito = app_state
    monkeypatch.setenv("USER_BACKDROPS_BUCKET_NAME", BACKDROPS_BUCKET)
    s3 = Mock()
    s3.get_paginator.return_value.paginate.side_effect = client_error("AccessDenied", "ListObjectsV2")
    monkeypatch.setattr(app, "_s3_client", s3)
    put_user(user_table, user_item(sub=CALLER_SUB, role="owner_user", location_id=""))

    response = app.handler(make_event(method="GET", proxy=""), None)

    assert response["statusCode"] == 200
    assert [u["avatarUrl"] for u in response_body(response)["items"]] == [None]


def test_owner_removes_a_staff_members_picture(app_state, monkeypatch):
    app, user_table, cognito = app_state
    s3, _ = _backdrops(monkeypatch)
    put_user(user_table)
    _avatar(s3)
    s3.put_object(Bucket=BACKDROPS_BUCKET, Key=f"admin/{TENANT_A}/{TARGET_SUB}/avatar.upload", Body=b"x")
    s3.put_object(Bucket=BACKDROPS_BUCKET, Key=f"admin/{TENANT_A}/{TARGET_SUB}/backdrops/1", Body=b"x")

    response = app.handler(make_event(method="DELETE", proxy=f"{TARGET_SUB}/avatar"), None)

    assert_response(response, 204, None)
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=BACKDROPS_BUCKET).get("Contents", [])]
    assert keys == [f"admin/{TENANT_A}/{TARGET_SUB}/backdrops/1"]
    assert get_user(user_table) is not None
    assert cognito.mock_calls == []


def test_picture_of_another_tenants_user_is_404(app_state, monkeypatch):
    app, user_table, cognito = app_state
    s3, _ = _backdrops(monkeypatch)
    put_user(user_table, user_item(tenant_id=TENANT_B))
    _avatar(s3, tenant_id=TENANT_B)

    response = app.handler(make_event(method="DELETE", proxy=f"{TARGET_SUB}/avatar"), None)

    assert_response(response, 404, err("user not found"))
    assert len(s3.list_objects_v2(Bucket=BACKDROPS_BUCKET).get("Contents", [])) == 1


def test_staff_cannot_remove_pictures(app_state, monkeypatch):
    app, user_table, cognito = app_state
    _backdrops(monkeypatch)
    put_user(user_table)

    response = app.handler(
        make_event(method="DELETE", proxy=f"{TARGET_SUB}/avatar", groups='["staff_user"]'),
        None,
    )

    assert response["statusCode"] == 403


def test_avatar_route_only_takes_delete(app_state):
    app, _, _ = app_state
    response = app.handler(make_event(method="PUT", proxy=f"{TARGET_SUB}/avatar"), None)
    assert response["statusCode"] == 405


# ------------------------------------------------- Booqy Console (direct invoke)
def console_event(method, path, body=None, tenant_id=TENANT_A):
    call = {"operator": "lamo", "tenantId": tenant_id, "method": method, "path": path}
    if body is not None:
        call["body"] = body
    return {"booqyConsole": call}


def test_console_invites_an_owner_which_an_owner_token_cannot(app_state):
    app, user_table, cognito = app_state
    denied = app.handler(make_event(body=invite_body("owner_user", None)), None)
    assert denied["statusCode"] == 403
    response = app.handler(console_event("POST", "/users/invite", invite_body("owner_user", None)), None)
    assert response["statusCode"] == 201, response
    item = get_user(user_table)
    assert item["role"] == "owner_user" and item["createdBy"] == "operator:lamo"


def test_console_deletes_and_regroups_an_owner(app_state):
    app, user_table, cognito = app_state
    put_user(user_table, user_item(role="owner_user", location_id=""))
    cognito.admin_list_groups_for_user.return_value = {"Groups": [{"GroupName": "owner_user"}]}
    response = app.handler(console_event("PUT", f"/users/{TARGET_SUB}/group",
                                         {"group": "staff_user", "locationId": "location-id"}), None)
    assert response["statusCode"] == 200, response
    assert get_user(user_table)["role"] == "staff"
    cognito.admin_list_groups_for_user.return_value = {"Groups": [{"GroupName": "staff_user"}]}
    assert app.handler(console_event("DELETE", f"/users/{TARGET_SUB}"), None)["statusCode"] == 204
    assert get_user(user_table) is None


def test_console_stays_inside_the_named_restaurant(app_state):
    app, user_table, cognito = app_state
    put_user(user_table, user_item())
    response = app.handler(console_event("PUT", f"/users/{TARGET_SUB}", {"name": "X"}, tenant_id=TENANT_B), None)
    assert response["statusCode"] == 404


def test_console_call_mixed_with_api_gateway_fields_is_refused(app_state):
    app, user_table, cognito = app_state
    event = {**make_event(body=invite_body("owner_user", None)), "booqyConsole": console_event("POST", "/users/invite")["booqyConsole"]}
    assert app.handler(event, None)["statusCode"] == 400
    # and an ordinary owner token afterwards is an owner again, not an operator
    assert app.handler(make_event(body=invite_body("owner_user", None)), None)["statusCode"] == 403


# --- invitation state and "send again" --------------------------------------------------

def refused(response, status_code, error):
    assert response["statusCode"] == status_code
    assert response_body(response)["error"] == error


def pending(cognito, status="FORCE_CHANGE_PASSWORD"):
    cognito.admin_get_user.return_value = {
        "Enabled": True, "UserStatus": status,
        "UserAttributes": [{"Name": "email", "Value": "test.user@example.com"}],
    }


def listed(app):
    response = app.handler(make_event(method="GET", proxy=""), None)
    assert response["statusCode"] == 200
    return {u["cognitoSub"]: u for u in response_body(response)["items"]}


def resend(app, **event):
    return app.handler(make_event(proxy=f"{TARGET_SUB}/resend-invite", **event), None)


def test_list_marks_invited_until_the_first_login_and_then_stops_asking(app_state):
    app, user_table, cognito = app_state
    put_user(user_table)
    pending(cognito)
    assert listed(app)[TARGET_SUB]["invited"] is True
    pending(cognito, "CONFIRMED")
    assert "invited" not in listed(app)[TARGET_SUB]
    cognito.admin_get_user.reset_mock()
    assert "invited" not in listed(app)[TARGET_SUB]
    cognito.admin_get_user.assert_not_called()


def test_a_failed_status_lookup_leaves_the_field_out_and_asks_again(app_state):
    app, user_table, cognito = app_state
    put_user(user_table)
    cognito.admin_get_user.side_effect = client_error("TooManyRequestsException", "AdminGetUser")
    assert "invited" not in listed(app)[TARGET_SUB]
    assert "inviteConfirmed" not in get_user(user_table)


def test_the_list_stops_asking_a_failing_cognito_but_not_for_a_missing_account(app_state):
    app, user_table, cognito = app_state
    for sub in ("a-user", "b-user", "c-user"):
        put_user(user_table, user_item(sub=sub))
    cognito.admin_get_user.side_effect = client_error("InternalErrorException", "AdminGetUser")
    assert len(listed(app)) == 3
    assert cognito.admin_get_user.call_count == 1
    invited = {"UserStatus": "FORCE_CHANGE_PASSWORD", "UserAttributes": []}
    cognito.admin_get_user.side_effect = [client_error("UserNotFoundException", "AdminGetUser"), invited, invited]
    assert sum(u.get("invited") is True for u in listed(app).values()) == 2


def test_the_list_does_not_wait_long_for_cognito(app_state, monkeypatch):
    app, user_table, cognito = app_state
    put_user(user_table)
    pending(cognito)
    monkeypatch.setattr(app, "_INVITED_LOOKUP_SECONDS", -1)
    assert "invited" not in listed(app)[TARGET_SUB]
    cognito.admin_get_user.assert_not_called()


def test_resend_invite_sends_once_and_is_rate_limited(app_state, monkeypatch):
    app, user_table, cognito = app_state
    put_user(user_table)
    pending(cognito)
    assert_response(resend(app), 204)
    cognito.admin_create_user.assert_called_once_with(
        UserPoolId=USER_POOL_ID, Username="test.user@example.com", MessageAction="RESEND",
        DesiredDeliveryMediums=["EMAIL"])
    limited = resend(app)
    refused(limited, 429, "invitation was just sent")
    assert limited["headers"]["Retry-After"] == "300"
    assert cognito.admin_create_user.call_count == 1
    monkeypatch.setattr(app, "_utc_now", lambda: "2026-12-31T00:00:00Z")
    assert_response(resend(app), 204)


def test_a_resend_that_fails_can_be_tried_again(app_state):
    app, user_table, cognito = app_state
    put_user(user_table)
    pending(cognito)
    cognito.admin_create_user.side_effect = client_error("CodeDeliveryFailureException", "AdminCreateUser")
    assert resend(app)["statusCode"] == 503
    cognito.admin_create_user.side_effect = None
    assert_response(resend(app), 204)


def test_resend_after_the_first_login_is_409(app_state):
    app, user_table, cognito = app_state
    put_user(user_table)
    pending(cognito, "CONFIRMED")
    refused(resend(app), 409, "user has already logged in")
    cognito.admin_create_user.assert_not_called()


def test_a_first_login_during_the_resend_is_409(app_state):
    app, user_table, cognito = app_state
    put_user(user_table)
    pending(cognito)
    cognito.admin_create_user.side_effect = client_error("UnsupportedUserStateException", "AdminCreateUser")
    refused(resend(app), 409, "user has already logged in")


def test_resend_has_the_tenant_and_role_checks_of_the_other_routes(app_state):
    app, user_table, cognito = app_state
    pending(cognito)
    put_user(user_table, user_item(tenant_id=TENANT_B))
    refused(resend(app), 404, "user not found")
    put_user(user_table, user_item(role="owner_user", location_id=""))
    assert_response(resend(app), 403)
    put_user(user_table)
    assert_response(resend(app, groups='["staff_user"]'), 403)
    cognito.admin_create_user.assert_not_called()
