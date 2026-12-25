"""Tenant context - the one place that decides whose data a request may touch.

Every handler calls this before reading or writing anything:

    from shared import tenant

    try:
        ctx = tenant.for_jwt(event, location_id=location_id, feature="reservations")
    except tenant.TenantError as exc:
        return exc.response()

Rules (docs/handoff/BACKEND.md in the infrastructure repo):

1. The tenant comes from a trusted source only: the `tenant_id` claim that the
   pre-token-generation trigger puts in every tenant-pool token, or - on
   public routes - the location row the `{locationId}` belongs to. Never from
   a path, body, query string or header.
2. Every location is checked against that tenant. A location of another
   tenant answers 404 exactly like a location that doesn't exist, so a caller
   can't even learn that an id is in use.
3. Only `active` tenants are served, and only plan features they have.

The tenant row is cached per container for TENANT_CACHE_SECONDS (default 60)
so a suspension, or a user's revoked access (revoke_tokens), takes effect
within a minute; the location -> tenant mapping
never changes, so it is cached for the container's lifetime.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Callable, Optional, Union

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from shared import contracts, dpa, dynamo, staff_access, super_access, super_context
from shared.responses import json_response

# One line per request that resolved to a tenant. finance-rollup counts
# these lines per restaurant with a CloudWatch Logs Insights query, which
# is how shared AWS cost (Lambda, API Gateway, DynamoDB, CloudFront) is
# split between customers - nothing is written on the request path. The
# logger's own level is set so the line appears whatever the function's
# root logger level is.
_request_log = logging.getLogger("shared.tenant.requests")
_request_log.setLevel(logging.INFO)
REQUEST_LOG_PREFIX = "TENANT_REQUEST tenant="


def _log_request(tenant_id: str, kind: str, location_id: Optional[str] = None) -> None:
    _request_log.info("%s%s loc=%s kind=%s", REQUEST_LOG_PREFIX, tenant_id, location_id or "-", kind)


ROLES = ("owner_user", "staff_user")
FEATURES = contracts.FEATURE_KEYS

_tenant_cache: dict = {}
_location_tenant_cache: dict = {}


class TenantError(Exception):
    """A request the tenant rules refuse. `response()` is the API answer."""

    def __init__(self, status: int, error: str):
        super().__init__(error)
        self.status = status
        self.error = error

    def response(self, headers: Optional[dict] = None) -> dict:
        return json_response(
            self.status,
            {"error": self.error},
            headers={"Cache-Control": "no-store", **(headers or {})},
        )


def _not_found() -> TenantError:
    # Same answer for "doesn't exist" and "belongs to someone else".
    return TenantError(404, "not found")


@dataclass(frozen=True)
class TenantContext:
    tenant_id: str
    tenant: dict
    role: Optional[str] = None          # None on public routes
    sub: Optional[str] = None           # caller's Cognito sub (JWT routes)
    location: Optional[dict] = None     # the checked location row, if any
    claims: dict = field(default_factory=dict, repr=False)
    # A Booqy super user (shared/super_access.py): an owner's reach, no money.
    super: bool = False

    @property
    def is_owner(self) -> bool:
        return self.role == "owner_user"

    @property
    def sees_money(self) -> bool:
        """Owner views that carry amounts: never for a super user."""
        return self.is_owner and not self.super

    def allows(self, area) -> bool:
        """May the caller open this admin area (shared/staff_access.py)?
        The owner always may; a tuple means any of them."""
        return staff_access.allows(self.tenant, self.role, self.sub, area)

    @property
    def location_id(self) -> Optional[str]:
        return self.location.get("locationId") if self.location else None

    @property
    def location_key(self) -> dict:
        """Primary key of this tenant's location row (GetItem/UpdateItem)."""
        return location_key(self.tenant_id, self.location_id)

    def stripe_account(self) -> Optional[str]:
        """Connected account payments for this location go to: the
        location's own account (a separate company in the group) or the
        tenant's."""
        own = (self.location or {}).get("stripeAccountId")
        return own or (self.tenant.get("stripe") or {}).get("accountId")


# --- keys --------------------------------------------------------------------

def tenant_pk(tenant_id: str) -> str:
    return f"TENANT#{tenant_id}"


def location_key(tenant_id: str, location_id: str) -> dict:
    return {"PK": tenant_pk(tenant_id), "SK": f"LOCATION#{location_id}"}


# --- lookups -------------------------------------------------------------------

def _cache_seconds() -> float:
    try:
        return float(os.environ.get("TENANT_CACHE_SECONDS", "60"))
    except ValueError:
        return 60.0


def get_tenant(tenant_id: str, *, fresh: bool = False) -> Optional[dict]:
    """The tenant's PROFILE row, or None. Cached briefly per container;
    `fresh=True` reads it strongly consistent (and refreshes the cache) -
    for responses that must reflect a change made a moment ago. An unknown
    tenant is never cached, so a tenant that was just onboarded is served
    immediately."""
    now = time.monotonic()
    hit = _tenant_cache.get(tenant_id)
    if hit and hit[0] > now and not fresh:
        return hit[1]
    item = dynamo.table(os.environ["TENANT_TABLE_NAME"]).get_item(
        Key={"PK": tenant_pk(tenant_id), "SK": "PROFILE"}, ConsistentRead=fresh
    ).get("Item")
    if item is None:
        _tenant_cache.pop(tenant_id, None)
    else:
        _tenant_cache[tenant_id] = (now + _cache_seconds(), item)
    return item


def invalidate(tenant_id: str) -> None:
    """Forget the cached tenant row - call after writing it."""
    _tenant_cache.pop(tenant_id, None)


# Access tokens live one hour, so an older entry stops nothing.
REVOKED_KEEP_SECONDS = 2 * 60 * 60


def revoke_tokens(tenant_id: str, sub: str) -> None:
    """Refuse the access tokens this user already holds: `revokedSubs.<sub>`
    = now on the PROFILE row, which for_jwt compares with the token's issue
    time. Works within TENANT_CACHE_SECONDS; a new sign-in is not affected."""
    tbl = dynamo.table(os.environ["TENANT_TABLE_NAME"])
    key = {"PK": tenant_pk(tenant_id), "SK": "PROFILE"}
    now = int(time.time())
    revoked = (get_tenant(tenant_id, fresh=True) or {}).get("revokedSubs")
    if revoked is None:
        tbl.update_item(Key=key, UpdateExpression="SET revokedSubs = if_not_exists(revokedSubs, :empty)",
                        ConditionExpression="attribute_exists(PK)", ExpressionAttributeValues={":empty": {}})
    tbl.update_item(Key=key, UpdateExpression="SET revokedSubs.#sub = :now",
                    ConditionExpression="attribute_exists(PK)",
                    ExpressionAttributeNames={"#sub": sub}, ExpressionAttributeValues={":now": now})
    invalidate(tenant_id)
    old = [(s, at) for s, at in (revoked or {}).items() if s != sub and at < now - REVOKED_KEEP_SECONDS][:25]
    if not old:
        return
    try:
        tbl.update_item(
            Key=key,
            UpdateExpression="REMOVE " + ", ".join(f"revokedSubs.#s{i}" for i in range(len(old))),
            # Unchanged since the read: a user revoked again meanwhile stays revoked.
            ConditionExpression=" AND ".join(f"revokedSubs.#s{i} = :at{i}" for i in range(len(old))),
            ExpressionAttributeNames={f"#s{i}": s for i, (s, _) in enumerate(old)},
            ExpressionAttributeValues={f":at{i}": at for i, (_, at) in enumerate(old)})
    except ClientError as exc:
        if not dynamo.conditional_failed(exc):
            raise


def _is_revoked(tenant_row: dict, sub: str, claims: dict) -> bool:
    at = (tenant_row.get("revokedSubs") or {}).get(sub)
    if at is None:
        return False
    try:
        # float first: a number passed on as text can read "1.7e9".
        return int(float(claims.get("iat"))) <= at
    except (TypeError, ValueError, OverflowError):
        logging.getLogger(__name__).error(json.dumps({"revoked": "iat unreadable", "sub": sub}))
        return False


def get_location(tenant_id: str, location_id: str, *, consistent: bool = True) -> Optional[dict]:
    """A location row by its full key - use when the tenant is known."""
    return dynamo.table(os.environ["LOCATION_TABLE_NAME"]).get_item(
        Key=location_key(tenant_id, location_id), ConsistentRead=consistent
    ).get("Item")


def tenant_of_location(location_id: str) -> Optional[str]:
    """Which tenant owns a locationId (byLocationId index; cached - a
    location never moves to another tenant)."""
    if location_id in _location_tenant_cache:
        return _location_tenant_cache[location_id]
    items = dynamo.table(os.environ["LOCATION_TABLE_NAME"]).query(
        IndexName=os.environ["LOCATION_ID_INDEX_NAME"],
        KeyConditionExpression=Key("locationId").eq(location_id),
    ).get("Items") or []
    # Only tenant rows count (pre-tenancy rows have no tenantId), and an id
    # that resolves to more than one tenant is refused rather than guessed.
    tenants = {
        i.get("tenantId") for i in items
        if isinstance(i.get("tenantId"), str) and i.get("PK") == tenant_pk(i.get("tenantId"))
    }
    if len(tenants) != 1:
        return None
    tenant_id = tenants.pop()
    _location_tenant_cache[location_id] = tenant_id
    return tenant_id


def list_locations(tenant_id: str) -> list:
    """All of a tenant's locations - a Query on its own partition, never a
    Scan + filter."""
    tbl = dynamo.table(os.environ["LOCATION_TABLE_NAME"])
    items, kwargs = [], {
        "KeyConditionExpression": Key("PK").eq(tenant_pk(tenant_id)) & Key("SK").begins_with("LOCATION#"),
        "ConsistentRead": True,
    }
    while True:
        page = tbl.query(**kwargs)
        items.extend(page.get("Items") or [])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


# --- checks --------------------------------------------------------------------

def require_feature(tenant_row: dict, feature: Union[str, tuple, None]) -> None:
    """A key must be on; a tuple of keys means any of them (an empty tuple
    refuses)."""
    features = ((tenant_row.get("entitlements") or {}).get("features") or {})
    if isinstance(feature, tuple):
        if not any(features.get(f) for f in feature):
            raise TenantError(403, "feature_not_in_plan")
        return
    if not feature:
        return
    if not features.get(feature):
        raise TenantError(403, "feature_not_in_plan")


def _with_feature(tenant_id: str, tenant_row: dict, feature: Union[str, tuple, None]) -> dict:
    """require_feature on the cached row; when it refuses, ask once more,
    strongly consistent (which also refreshes the cache), before refusing:
    an operator may have turned the feature on a moment ago, and GET /tenant
    already shows it on. Returns the row the check passed on."""
    try:
        require_feature(tenant_row, feature)
        return tenant_row
    except TenantError:
        fresh = get_tenant(tenant_id, fresh=True)
        if not fresh:
            raise
    require_feature(fresh, feature)
    return fresh


def ever_on(tenant_row: dict, key: str) -> bool:
    """A feature that is on now or has ever been on (`entitlements.featuresEver`,
    stamped by the console): its data may still exist, so erase, export,
    bookkeeping and payment events must still reach it."""
    entitlements = (tenant_row or {}).get("entitlements") or {}
    return bool((entitlements.get("features") or {}).get(key)) or key in (entitlements.get("featuresEver") or ())


_plan_limits_cache: dict = {}


def _plan_limits(plan_id) -> dict:
    """`limits` of the PLAN#<planId> catalogue row (cached per container for
    TENANT_CACHE_SECONDS); {} for Free, an unknown plan, no table or a read
    that fails."""
    table = os.environ.get("TENANT_TABLE_NAME")
    if not table or not isinstance(plan_id, str) or not plan_id:
        return {}
    now = time.monotonic()
    hit = _plan_limits_cache.get(plan_id)
    if hit and hit[0] > now:
        return hit[1]
    try:
        item = dynamo.table(table).get_item(Key={"PK": f"PLAN#{plan_id}", "SK": "PLAN"}).get("Item") or {}
    except Exception:  # noqa: BLE001 - a missing catalogue row must not take a request down
        logging.getLogger(__name__).warning("plan row %s not read", plan_id, exc_info=True)
        return {}
    limits = item.get("limits") if isinstance(item.get("limits"), dict) else {}
    _plan_limits_cache[plan_id] = (now + _cache_seconds(), limits)
    return limits


def limit(tenant_row: dict, name: str) -> int:
    """A plan limit (`entitlements.limits`). Missing on the tenant (a limit
    added to the catalogue after the plan was assigned, until the console's
    daily catalogue step has copied it) reads the plan row's value, then the
    contract default. An unknown name raises KeyError (a typo must not read as 0)."""
    default = contracts.LIMITS[name]["default"]
    value = ((tenant_row.get("entitlements") or {}).get("limits") or {}).get(name)
    if value is None:
        value = _plan_limits(tenant_row.get("planId")).get(name)
    return default if value is None else int(value)


def _claims(event: dict) -> dict:
    try:
        claims = event["requestContext"]["authorizer"]["jwt"]["claims"]
    except (KeyError, TypeError):
        raise TenantError(401, "unauthorized")
    if not isinstance(claims, dict):
        raise TenantError(401, "unauthorized")
    return claims


def _groups(claims: dict) -> list:
    raw = claims.get("cognito:groups") or []
    if isinstance(raw, str):  # API Gateway may flatten the list to "[a b]"
        raw = raw.strip("[]").replace(",", " ").replace('"', " ").split()
    if not isinstance(raw, (list, tuple)):
        return []
    return [g for g in raw if isinstance(g, str)]


# The phone agent's system principal (CONTRACTS.md 4, ADR-L "agent principal"):
# `USER#agent:<l>/PROFILE` with `status: "system"`, a staff user of exactly
# one location that never logs in. Only a sub with this prefix may carry that
# status; a human profile with status "system" is as unusable as a disabled one.
SYSTEM_SUB_PREFIX = "agent:"
_SYSTEM_STATUS = "system"


def is_system_sub(sub) -> bool:
    """The caller is the phone agent's system principal (`agent:<l>`), not a
    person: e.g. it may book by phone without a number (hidden caller ID)."""
    return isinstance(sub, str) and sub.startswith(SYSTEM_SUB_PREFIX)


def _usable_status(sub: str, status) -> bool:
    if status == "active":
        return True
    return status == _SYSTEM_STATUS and isinstance(sub, str) and sub.startswith(SYSTEM_SUB_PREFIX)


def staff_location(sub: str, tenant_id: str) -> Optional[str]:
    """The location an active staff user of this tenant is assigned to
    (their USER# profile) when the function has the user table; None = not
    checked here; "" = no usable assignment (missing, disabled, other
    tenant), which matches no location. The agent system user
    (`agent:<l>`, status "system") counts as active for its own location."""
    table_name = os.environ.get("USER_TABLE_NAME")
    if not table_name:
        return None
    item = dynamo.table(table_name).get_item(
        Key={"PK": f"USER#{sub}", "SK": "PROFILE"}
    ).get("Item") or {}
    if item.get("tenantId") != tenant_id or not _usable_status(sub, item.get("status")):
        return ""
    return item.get("locationId") or ""


_staff_location = staff_location


def for_jwt(
    event: dict,
    *,
    location_id: Optional[str] = None,
    feature: Union[str, tuple, None] = None,
    owner_only: bool = False,
    area: Union[str, tuple, None] = None,
) -> TenantContext:
    """Tenant-pool JWT routes. Raises TenantError (401/403/404).

    `area` (shared/staff_access.py): staff must have been granted that admin
    area by the owner (a tuple = any of them), else 403 no_access. The owner
    always passes."""
    claims = _claims(event)
    tenant_id = claims.get("tenant_id")
    sub = claims.get("sub")
    as_super = super_access.is_super(claims)
    if as_super:
        # Only inside super_access.guard, which has checked the session and the
        # route; a function without the gate refuses. Never falls back to a group.
        running = super_context.active()
        if not running or running.get("sub") != sub or running.get("tenantId") != tenant_id:
            raise TenantError(403, "super_forbidden")
        role = "owner_user"
    else:
        role = claims.get("role")
        if role not in ROLES:  # older tokens: fall back to the Cognito group
            role = next((g for g in _groups(claims) if g in ROLES), None)
    if not isinstance(tenant_id, str) or not tenant_id or role not in ROLES or not sub:
        raise TenantError(403, "no_tenant")
    if owner_only and role != "owner_user":
        raise TenantError(403, "owner_only")

    tenant_row = get_tenant(tenant_id)
    if not tenant_row or tenant_row.get("status") != "active":
        raise TenantError(403, "tenant_inactive")
    if not as_super and _is_revoked(tenant_row, sub, claims):
        raise TenantError(401, "account_disabled")
    tenant_row = _with_feature(tenant_id, tenant_row, feature)
    if tenant_row.get("status") != "active":
        raise TenantError(403, "tenant_inactive")
    if area is not None and not staff_access.allows(tenant_row, role, sub, area):
        # The cached row may predate a grant the owner just made: ask once
        # more, strongly consistent, before refusing.
        tenant_row = get_tenant(tenant_id, fresh=True) or tenant_row
        if tenant_row.get("status") != "active":
            raise TenantError(403, "tenant_inactive")
        if not staff_access.allows(tenant_row, role, sub, area):
            raise TenantError(403, staff_access.ERROR)

    location = None
    if location_id is not None:
        location = get_location(tenant_id, location_id)
        if not location:
            raise _not_found()
        if role == "staff_user":
            assigned = _staff_location(sub, tenant_id)
            if assigned is not None and assigned != location_id:
                raise _not_found()
    _log_request(tenant_id, "jwt", location_id)
    return TenantContext(tenant_id, tenant_row, role, sub, location, claims, as_super)


def for_public(
    location_id: str,
    *,
    feature: Union[str, tuple, None] = None,
    staff_tenant: Optional[Callable[[], Optional[str]]] = None,
) -> TenantContext:
    """Public (no-login) routes: the location decides the tenant. Unknown
    locations, inactive tenants and features outside the plan all look like
    nothing is there (404) - a suspended restaurant's site simply has no
    menu or availability.

    `staff_tenant` (optional) returns the verified tenant of a signed-in
    caller (shared/staff_token.py). It is asked only when the DPA gate would
    block, so the restaurant's own staff can work in admin before the owner
    has accepted; guests still see nothing."""
    if not isinstance(location_id, str) or not location_id.strip():
        raise _not_found()
    tenant_id = tenant_of_location(location_id)
    if not tenant_id:
        raise _not_found()
    tenant_row = get_tenant(tenant_id)
    if not tenant_row or tenant_row.get("status") != "active":
        raise _not_found()
    # A new restaurant goes live only once the owner has accepted the DPA
    # (shared/dpa.py); restaurants without the flag are never affected.
    if dpa.blocks_public(tenant_row) and (staff_tenant is None or staff_tenant() != tenant_id):
        raise _not_found()
    try:
        tenant_row = _with_feature(tenant_id, tenant_row, feature)
    except TenantError:
        raise _not_found()
    if tenant_row.get("status") != "active":
        raise _not_found()
    location = get_location(tenant_id, location_id, consistent=False)
    if not location:
        raise _not_found()
    _log_request(tenant_id, "public", location_id)
    return TenantContext(tenant_id, tenant_row, None, None, location)


def reset_caches() -> None:
    """Tests only."""
    _tenant_cache.clear()
    _location_tenant_cache.clear()
    _plan_limits_cache.clear()
