"""The tenant rules every handler relies on (shared/tenant.py)."""

from error_body import err as error_body
import json

import boto3
import pytest
from moto import mock_aws

from shared import dynamo as shared_dynamo
from shared import tenant
from tenant_support import (LOC_A, LOC_A2, LOC_B, STAFF_A_SUB, TENANT_A, TENANT_B, TENANT_TABLE,
                            REGION, location_row, seed_tenancy, tenant_row, with_tenant_claims)


@pytest.fixture
def aws(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                 "AWS_SESSION_TOKEN": "testing", "AWS_DEFAULT_REGION": REGION}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        shared_dynamo._resource = None
        shared_dynamo._client = None
        seed_tenancy(monkeypatch)
        yield
        shared_dynamo._resource = None
        shared_dynamo._client = None
        tenant.reset_caches()


def ev(tenant_id=TENANT_A, role="owner_user", sub=None):
    return with_tenant_claims({}, tenant_id, role, sub)


def err(fn, *a, **kw):
    with pytest.raises(tenant.TenantError) as exc:
        fn(*a, **kw)
    return exc.value.status, exc.value.error


def test_owner_gets_own_location(aws):
    ctx = tenant.for_jwt(ev(), location_id=LOC_A)
    assert ctx.tenant_id == TENANT_A and ctx.location_id == LOC_A and ctx.is_owner
    assert ctx.location_key == {"PK": f"TENANT#{TENANT_A}", "SK": f"LOCATION#{LOC_A}"}


def test_other_tenants_location_is_404_not_403(aws):
    # B's location must look exactly like a location that doesn't exist.
    assert err(tenant.for_jwt, ev(TENANT_A), location_id=LOC_B) == (404, "not found")
    assert err(tenant.for_jwt, ev(TENANT_A), location_id="nope") == (404, "not found")
    assert err(tenant.for_jwt, ev(TENANT_B), location_id=LOC_A) == (404, "not found")


def test_tenant_only_from_claims(aws):
    event = ev(TENANT_A)
    event["pathParameters"] = {"tenantId": TENANT_B}
    event["body"] = json.dumps({"tenantId": TENANT_B})
    event["headers"] = {"x-tenant-id": TENANT_B}
    assert tenant.for_jwt(event).tenant_id == TENANT_A


@pytest.mark.parametrize("claims", [
    {},                                                    # no tenant at all (old super_user tokens)
    {"sub": "x", "role": "owner_user"},                    # role but no tenant
    {"sub": "x", "tenant_id": TENANT_A, "role": "admin"},  # unknown role
])
def test_tokens_without_tenant_or_role_are_refused(aws, claims):
    event = {"requestContext": {"authorizer": {"jwt": {"claims": claims}}}}
    assert err(tenant.for_jwt, event) == (403, "no_tenant")


def test_a_super_token_is_refused_without_the_gate(aws):
    claims = {"sub": "x", "tenant_id": TENANT_A, "cognito:groups": ["super_user"]}
    event = {"requestContext": {"authorizer": {"jwt": {"claims": claims}}}}
    assert err(tenant.for_jwt, event) == (403, "super_forbidden")


def test_missing_authorizer_is_401(aws):
    assert err(tenant.for_jwt, {}) == (401, "unauthorized")


def test_role_from_group_when_claim_missing(aws):
    event = {"requestContext": {"authorizer": {"jwt": {"claims": {
        "sub": "s", "tenant_id": TENANT_A, "cognito:groups": "[owner_user]"}}}}}
    assert tenant.for_jwt(event).role == "owner_user"


@pytest.mark.parametrize("status", ["provisioning", "suspended", "offboarding", "offboarded",
                                    "provisioning_failed"])
def test_inactive_tenant_is_refused(aws, status):
    boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE).put_item(
        Item=tenant_row(TENANT_A, status=status))
    tenant.reset_caches()
    assert err(tenant.for_jwt, ev(), location_id=LOC_A) == (403, "tenant_inactive")
    assert err(tenant.for_public, LOC_A) == (404, "not found")


def test_unknown_tenant_is_refused(aws):
    assert err(tenant.for_jwt, ev("01zzzzzzzzzzzzzzzzzzzzzzzz")) == (403, "tenant_inactive")


def test_feature_gate(aws):
    boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE).put_item(
        Item=tenant_row(TENANT_A, features={"reservations": False, "ordering": True}))
    tenant.reset_caches()
    assert err(tenant.for_jwt, ev(), location_id=LOC_A, feature="reservations") == (403, "feature_not_in_plan")
    assert tenant.for_jwt(ev(), location_id=LOC_A, feature="ordering").tenant_id == TENANT_A
    assert err(tenant.for_public, LOC_A, feature="reservations") == (404, "not found")


def test_owner_only(aws):
    assert err(tenant.for_jwt, ev(role="staff_user"), owner_only=True) == (403, "owner_only")
    assert tenant.for_jwt(ev(), owner_only=True).is_owner


def test_staff_limited_to_assigned_location(aws, monkeypatch):
    monkeypatch.setenv("USER_TABLE_NAME", "test-user")
    assert tenant.for_jwt(ev(role="staff_user"), location_id=LOC_A).sub == STAFF_A_SUB
    assert err(tenant.for_jwt, ev(role="staff_user"), location_id=LOC_A2) == (404, "not found")


def test_public_route_resolves_tenant_from_location(aws):
    ctx = tenant.for_public(LOC_B)
    assert ctx.tenant_id == TENANT_B and ctx.role is None and ctx.location_id == LOC_B
    assert err(tenant.for_public, "nope") == (404, "not found")
    assert err(tenant.for_public, "") == (404, "not found")


def test_list_locations_only_own_partition(aws):
    ids = sorted(i["locationId"] for i in tenant.list_locations(TENANT_A))
    assert ids == [LOC_A, LOC_A2]
    assert [i["locationId"] for i in tenant.list_locations(TENANT_B)] == [LOC_B]


def test_suspension_takes_effect_after_cache_ttl(aws, monkeypatch):
    monkeypatch.setenv("TENANT_CACHE_SECONDS", "0")
    assert tenant.for_jwt(ev()).tenant_id == TENANT_A
    boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE).put_item(
        Item=tenant_row(TENANT_A, status="suspended"))
    assert err(tenant.for_jwt, ev()) == (403, "tenant_inactive")


def test_stripe_account_prefers_location_override(aws):
    res = boto3.resource("dynamodb", region_name=REGION)
    res.Table(TENANT_TABLE).put_item(Item=tenant_row(TENANT_A, stripe={"accountId": "acct_tenant"}))
    res.Table("test-location").put_item(Item=location_row(TENANT_A, LOC_A2, stripeAccountId="acct_loc"))
    tenant.reset_caches()
    assert tenant.for_jwt(ev(), location_id=LOC_A).stripe_account() == "acct_tenant"
    assert tenant.for_jwt(ev(), location_id=LOC_A2).stripe_account() == "acct_loc"


def test_error_response_shape(aws):
    try:
        tenant.for_jwt(ev(TENANT_A), location_id=LOC_B)
    except tenant.TenantError as exc:
        r = exc.response()
    assert r["statusCode"] == 404 and json.loads(r["body"]) == error_body("not found")


def test_old_platform_row_with_same_id_does_not_confuse_resolution(aws):
    boto3.resource("dynamodb", region_name=REGION).Table("test-location").put_item(
        Item={"PK": "PLATFORM", "SK": f"LOCATION#{LOC_B}", "locationId": LOC_B, "name": "old"})
    assert tenant.for_public(LOC_B).tenant_id == TENANT_B


def test_location_id_claimed_by_two_tenants_is_refused(aws):
    boto3.resource("dynamodb", region_name=REGION).Table("test-location").put_item(
        Item=location_row(TENANT_A, LOC_B))
    tenant.reset_caches()
    assert err(tenant.for_public, LOC_B) == (404, "not found")


def test_row_whose_tenant_attribute_disagrees_with_its_key_is_ignored(aws):
    boto3.resource("dynamodb", region_name=REGION).Table("test-location").put_item(
        Item={**location_row(TENANT_A, "forged"), "tenantId": TENANT_B})
    assert err(tenant.for_public, "forged") == (404, "not found")


def test_disabled_or_foreign_staff_profile_gets_no_location(aws, monkeypatch):
    monkeypatch.setenv("USER_TABLE_NAME", "test-user")
    users = boto3.resource("dynamodb", region_name=REGION).Table("test-user")
    row = users.get_item(Key={"PK": f"USER#{STAFF_A_SUB}", "SK": "PROFILE"})["Item"]
    users.put_item(Item={**row, "status": "disabled"})
    assert err(tenant.for_jwt, ev(role="staff_user"), location_id=LOC_A) == (404, "not found")
    users.put_item(Item={**row, "tenantId": TENANT_B})
    assert err(tenant.for_jwt, ev(role="staff_user"), location_id=LOC_A) == (404, "not found")


def test_agent_system_user_is_staff_of_its_own_location_only(aws, monkeypatch):
    """CONTRACTS.md 4: `USER#agent:<l>` with status "system" (the phone
    agent's principal) acts as staff of exactly that location; the status is
    accepted for the `agent:` prefix only, and never across tenants."""
    monkeypatch.setenv("USER_TABLE_NAME", "test-user")
    users = boto3.resource("dynamodb", region_name=REGION).Table("test-user")
    agent = f"{tenant.SYSTEM_SUB_PREFIX}{LOC_A}"
    users.put_item(Item={"PK": f"USER#{agent}", "SK": "PROFILE", "tenantId": TENANT_A, "role": "staff",
                         "locationId": LOC_A, "name": "Telefonassistent", "status": "system"})
    assert tenant.staff_location(agent, TENANT_A) == LOC_A
    assert tenant.for_jwt(ev(role="staff_user", sub=agent), location_id=LOC_A).sub == agent
    assert err(tenant.for_jwt, ev(role="staff_user", sub=agent), location_id=LOC_A2) == (404, "not found")
    # B's token naming A's agent row: B's location is not the agent's
    assert err(tenant.for_jwt, ev(TENANT_B, role="staff_user", sub=agent), location_id=LOC_B) == (404, "not found")
    assert tenant.staff_location(agent, TENANT_B) == ""
    # a human profile with status "system" is as unusable as a disabled one
    row = users.get_item(Key={"PK": f"USER#{STAFF_A_SUB}", "SK": "PROFILE"})["Item"]
    users.put_item(Item={**row, "status": "system"})
    assert tenant.staff_location(STAFF_A_SUB, TENANT_A) == ""
    assert err(tenant.for_jwt, ev(role="staff_user"), location_id=LOC_A) == (404, "not found")
    # and an agent-prefixed sub still needs a usable status
    users.put_item(Item={"PK": f"USER#{agent}", "SK": "PROFILE", "tenantId": TENANT_A, "role": "staff",
                         "locationId": LOC_A, "name": "Telefonassistent", "status": "disabled"})
    assert err(tenant.for_jwt, ev(role="staff_user", sub=agent), location_id=LOC_A) == (404, "not found")


def test_unknown_tenant_is_not_cached(aws):
    new = "01cccccccccccccccccccccccc"
    assert err(tenant.for_jwt, ev(new)) == (403, "tenant_inactive")
    boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE).put_item(Item=tenant_row(new))
    assert tenant.for_jwt(ev(new)).tenant_id == new  # onboarded a moment ago


def test_fresh_read_and_invalidate(aws):
    tenant.get_tenant(TENANT_A)
    boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE).put_item(
        Item=tenant_row(TENANT_A, name="Renamed"))
    assert tenant.get_tenant(TENANT_A)["name"] != "Renamed"          # cached
    assert tenant.get_tenant(TENANT_A, fresh=True)["name"] == "Renamed"
    tenant.invalidate(TENANT_A)
    assert tenant.get_tenant(TENANT_A)["name"] == "Renamed"


def test_new_tenant_goes_live_only_after_accepting_the_dpa(aws):
    res = boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE)
    res.put_item(Item=tenant_row(TENANT_B, dpaRequired=True))
    tenant.reset_caches()
    assert err(tenant.for_public, LOC_B) == (404, "not found")
    assert tenant.for_jwt(ev(TENANT_B)).tenant_id == TENANT_B  # the owner can still log in
    res.put_item(Item=tenant_row(TENANT_B, dpaRequired=True,
                                 dpa={"version": "2026-10-v1", "acceptedAt": "2026-10-22T10:00:00.000Z"}))
    tenant.reset_caches()
    assert tenant.for_public(LOC_B).tenant_id == TENANT_B


def test_own_staff_pass_the_dpa_gate_but_guests_and_other_tenants_do_not(aws):
    res = boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE)
    res.put_item(Item=tenant_row(TENANT_B, dpaRequired=True))
    tenant.reset_caches()
    asked = []

    def staff(value):
        return lambda: asked.append(value) or value

    assert tenant.for_public(LOC_B, staff_tenant=staff(TENANT_B)).tenant_id == TENANT_B
    assert err(tenant.for_public, LOC_B, staff_tenant=staff(TENANT_A)) == (404, "not found")
    assert err(tenant.for_public, LOC_B, staff_tenant=staff(None)) == (404, "not found")
    # A live restaurant never asks Cognito.
    asked.clear()
    assert tenant.for_public(LOC_A, staff_tenant=staff(TENANT_B)).tenant_id == TENANT_A
    assert asked == []


def test_existing_tenant_without_the_flag_is_never_gated(aws):
    assert "dpaRequired" not in tenant.get_tenant(TENANT_B, fresh=True)
    assert tenant.for_public(LOC_B).tenant_id == TENANT_B


def _count_fresh_reads(monkeypatch):
    calls = []
    real = tenant.get_tenant

    def counting(tenant_id, *, fresh=False):
        calls.append(fresh)
        return real(tenant_id, fresh=fresh)
    monkeypatch.setattr(tenant, "get_tenant", counting)
    return calls


def _put_features(**features):
    boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE).put_item(
        Item=tenant_row(TENANT_A, features=features))


def test_feature_turned_on_a_moment_ago_is_allowed_despite_the_cache(aws, monkeypatch):
    _put_features(reservations=False, ordering=True)
    tenant.reset_caches()
    assert err(tenant.for_jwt, ev(), location_id=LOC_A, feature="reservations") == (403, "feature_not_in_plan")
    assert err(tenant.for_public, LOC_A, feature="reservations") == (404, "not found")
    _put_features(reservations=True, ordering=True)           # operator turns it on; cache still says off
    calls = _count_fresh_reads(monkeypatch)
    ctx = tenant.for_jwt(ev(), location_id=LOC_A, feature="reservations")
    assert ctx.tenant["entitlements"]["features"]["reservations"] is True
    assert calls == [False, True]
    calls.clear()
    assert tenant.for_public(LOC_A, feature="reservations").tenant_id == TENANT_A
    assert calls == [False]                                    # the fresh read refreshed the cache


def test_feature_turned_on_a_moment_ago_reaches_public_routes(aws):
    _put_features(reservations=False)
    tenant.reset_caches()
    assert err(tenant.for_public, LOC_A, feature="reservations") == (404, "not found")
    _put_features(reservations=True)
    assert tenant.for_public(LOC_A, feature="reservations").tenant_id == TENANT_A


def test_feature_off_in_the_fresh_row_is_refused(aws, monkeypatch):
    _put_features(reservations=False)
    tenant.reset_caches()
    calls = _count_fresh_reads(monkeypatch)
    assert err(tenant.for_jwt, ev(), location_id=LOC_A, feature="reservations") == (403, "feature_not_in_plan")
    assert calls == [False, True]
    calls.clear()
    assert err(tenant.for_public, LOC_A, feature="reservations") == (404, "not found")
    assert calls == [False, True]
    calls.clear()
    assert err(tenant.for_jwt, ev(), feature=("reservations", "catering")) == (403, "feature_not_in_plan")
    assert calls == [False, True]


def test_feature_turned_off_is_refused_once_the_fresh_row_says_so(aws):
    _put_features(reservations=True)
    tenant.reset_caches()
    assert tenant.for_jwt(ev(), feature="reservations")
    _put_features(reservations=False)
    tenant.invalidate(TENANT_A)
    assert err(tenant.for_jwt, ev(), feature="reservations") == (403, "feature_not_in_plan")


def test_no_extra_read_when_the_cached_row_allows(aws, monkeypatch):
    _put_features(reservations=True, ordering=True)
    tenant.reset_caches()
    tenant.get_tenant(TENANT_A)                                # warm the cache
    calls = _count_fresh_reads(monkeypatch)
    assert tenant.for_jwt(ev(), location_id=LOC_A, feature="reservations").tenant_id == TENANT_A
    assert tenant.for_jwt(ev(), feature=("catering", "ordering")).tenant_id == TENANT_A
    assert tenant.for_jwt(ev()).tenant_id == TENANT_A
    assert tenant.for_public(LOC_A, feature="ordering").tenant_id == TENANT_A
    assert calls == [False, False, False, False]


def test_a_suspension_seen_by_the_fresh_read_is_refused(aws):
    _put_features(reservations=False)
    tenant.reset_caches()
    tenant.get_tenant(TENANT_A)
    boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE).put_item(
        Item=tenant_row(TENANT_A, status="suspended", features={"reservations": True}))
    assert err(tenant.for_jwt, ev(), feature="reservations") == (403, "tenant_inactive")
    tenant.invalidate(TENANT_A)
    _put_features(reservations=False)
    tenant.get_tenant(TENANT_A)
    boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE).put_item(
        Item=tenant_row(TENANT_A, status="suspended", features={"reservations": True}))
    assert err(tenant.for_public, LOC_A, feature="reservations") == (404, "not found")
