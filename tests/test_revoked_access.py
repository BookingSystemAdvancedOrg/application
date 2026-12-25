"""A user who is disabled, deleted or given another role or location loses the
access tokens they already hold (PROFILE.revokedSubs, shared/tenant.py)."""

import time

import boto3
import pytest

from shared import tenant
from tenant_support import REGION, TENANT_A, TENANT_B, TENANT_TABLE, tenant_row, with_tenant_claims
from test_manage_user import (TARGET_SUB, app_state, client_error, console_event, get_user, make_event,  # noqa: F401
                              put_user, user_item)

HOUR = 3600


def profile(tenant_id=TENANT_A):
    table = boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE)
    return table.get_item(Key={"PK": f"TENANT#{tenant_id}", "SK": "PROFILE"})["Item"]


def put_profile(tenant_id=TENANT_A, **extra):
    boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE).put_item(Item=tenant_row(tenant_id, **extra))
    tenant.reset_caches()


def token(iat, *, sub=TARGET_SUB, tenant_id=TENANT_A, role="staff_user"):
    event = with_tenant_claims({}, tenant_id, role, sub)
    if iat is not None:
        event["requestContext"]["authorizer"]["jwt"]["claims"]["iat"] = iat
    return event


def status(event, **kwargs):
    try:
        tenant.for_jwt(event, **kwargs)
        return 200
    except tenant.TenantError as exc:
        return exc.status, exc.error


REFUSED = (401, "account_disabled")
CHANGES = {
    "disabled": make_event(proxy=f"{TARGET_SUB}/deactivate"),
    "deleted": make_event(method="DELETE", proxy=TARGET_SUB),
    "new location": make_event(method="PUT", proxy=TARGET_SUB, body={"locationId": "new-location"}),
    "new location with the role": make_event(method="PUT", proxy=f"{TARGET_SUB}/group",
                                             body={"group": "staff_user", "locationId": "new-location"}),
}


@pytest.mark.parametrize("change", CHANGES)
def test_the_old_token_stops_working(app_state, change):  # noqa: F811
    app, user_table, _ = app_state
    put_user(user_table)
    old = token(str(int(time.time())))  # API Gateway passes numbers as strings
    assert status(old) == 200

    assert app.handler(CHANGES[change], None)["statusCode"] in (200, 204)

    assert status(old) == REFUSED
    assert status(token(int(time.time()) + 5)) == 200  # signed in again


def test_a_demoted_owner_loses_the_owner_token(app_state):  # noqa: F811
    app, user_table, cognito = app_state
    put_user(user_table, user_item(role="owner_user", location_id=""))
    cognito.admin_list_groups_for_user.return_value = {"Groups": [{"GroupName": "owner_user"}]}
    old = token(int(time.time()) - 60, role="owner_user")
    assert status(old, owner_only=True) == 200

    body = {"group": "staff_user", "locationId": "location-id"}
    assert app.handler(console_event("PUT", f"/users/{TARGET_SUB}/group", body), None)["statusCode"] == 200

    assert status(old, owner_only=True) == REFUSED


def test_a_reactivated_user_signs_in_again(app_state):  # noqa: F811
    app, user_table, cognito = app_state
    put_user(user_table)
    app.handler(CHANGES["disabled"], None)
    cognito.admin_get_user.return_value["Enabled"] = False
    assert app.handler(make_event(proxy=f"{TARGET_SUB}/reactivate"), None)["statusCode"] == 200

    assert status(token(int(time.time()) - 60)) == REFUSED
    assert status(token(int(time.time()) + 5)) == 200


@pytest.mark.parametrize(("change", "method"), [("disabled", "admin_disable_user"), ("deleted", "admin_delete_user")])
def test_access_is_closed_even_when_cognito_fails(app_state, change, method):  # noqa: F811
    app, user_table, cognito = app_state
    put_user(user_table)
    getattr(cognito, method).side_effect = client_error("InternalErrorException", method)
    old = token(int(time.time()))  # held before the change: one made after it may be from the next second

    assert app.handler(CHANGES[change], None)["statusCode"] == 503

    assert status(old) == REFUSED


def test_nothing_changes_in_cognito_when_access_cannot_be_closed(app_state, monkeypatch):  # noqa: F811
    app, user_table, cognito = app_state
    put_user(user_table)

    def fail(*args):
        raise client_error("AccessDeniedException", "UpdateItem")
    monkeypatch.setattr(tenant, "revoke_tokens", fail)

    assert app.handler(CHANGES["disabled"], None)["statusCode"] == 503
    cognito.admin_disable_user.assert_not_called()
    assert get_user(user_table)["status"] == "active"


@pytest.mark.parametrize("event", [
    make_event(method="PUT", proxy=TARGET_SUB, body={"name": "New Name"}),
    make_event(method="PUT", proxy=f"{TARGET_SUB}/group", body={"group": "staff_user", "locationId": "location-id"}),
    make_event(proxy=f"{TARGET_SUB}/reactivate"),
])
def test_other_edits_sign_nobody_out(app_state, event):  # noqa: F811
    app, user_table, _ = app_state
    put_user(user_table)
    assert app.handler(event, None)["statusCode"] == 200
    assert "revokedSubs" not in profile()


def test_another_restaurants_entry_has_no_effect(app_state):  # noqa: F811
    tenant.revoke_tokens(TENANT_B, TARGET_SUB)
    assert status(token(1)) == 200
    assert status(token(1, tenant_id=TENANT_B)) == REFUSED


@pytest.mark.parametrize("iat", ["1.7E9", "1700000000.0", 1700000000])
def test_the_issue_time_is_read_in_every_number_format(app_state, iat):  # noqa: F811
    tenant.revoke_tokens(TENANT_A, TARGET_SUB)
    assert status(token(iat)) == REFUSED


@pytest.mark.parametrize("iat", [None, "soon", {}, "inf", "nan"])
def test_an_unreadable_issue_time_is_logged_and_let_through(app_state, caplog, iat):  # noqa: F811
    assert status(token(iat)) == 200 and "iat" not in caplog.text  # nobody revoked: nothing to compare
    tenant.revoke_tokens(TENANT_A, TARGET_SUB)
    assert status(token(iat)) == 200
    assert '{"revoked": "iat unreadable"' in caplog.text


def test_old_entries_are_dropped_and_recent_ones_kept(app_state):  # noqa: F811
    now = int(time.time())
    put_profile(revokedSubs={"old": now - 3 * HOUR, "recent": now - HOUR})
    tenant.revoke_tokens(TENANT_A, TARGET_SUB)
    row = profile()
    assert set(row["revokedSubs"]) == {"recent", TARGET_SUB}
    assert row["name"] == tenant_row(TENANT_A)["name"]


def test_an_unknown_restaurant_gets_no_row(app_state):  # noqa: F811
    with pytest.raises(tenant.dynamo.client().exceptions.ConditionalCheckFailedException):
        tenant.revoke_tokens("01zzzzzzzzzzzzzzzzzzzzzzzz", TARGET_SUB)
