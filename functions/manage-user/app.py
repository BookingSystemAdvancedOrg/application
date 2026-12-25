"""manage-user

TRIGGER:
    API Gateway -- GET /list-users and ANY /users/{proxy+} -- Auth: JWT

PURPOSE:
    Lists and reads the caller's tenant's users and manages their lifecycle:
    invite, profile update, deactivate/reactivate, delete, and Cognito group
    change. Callers must be owner_user of an active tenant. Owners read and
    manage staff accounts and themselves; other owners are managed from the
    operator console (Booqy Console). super_user no longer exists.

    Booqy Console invokes this function directly for its Users tab
    (shared/console_invoke.py): the same routes and rules, as an owner of
    the restaurant named in the call, who may also manage owners (invite,
    edit, role, deactivate, delete). Last-owner and contact-owner rules for
    that are the console's (booqy-console api/src/app/users.py).

    Multi-tenant: the tenant is the token's tenant_id claim. Users are listed
    with the byTenant index (never a Scan), every target user must carry the
    caller's tenantId (else 404), invited users get custom:tenant_id set to
    the caller's tenant (immutable), and a staff locationId must be one of
    the tenant's locations.

ROUTES:
    GET    /list-users
    POST   /users/invite
    GET    /users/{cognitoSub}
    PUT    /users/{cognitoSub}
    POST   /users/{cognitoSub}/deactivate
    POST   /users/{cognitoSub}/reactivate
    POST   /users/{cognitoSub}/resend-invite  -- the invitation again, until
                                           the first login (409 after it)
    PUT    /users/{cognitoSub}/group
    DELETE /users/{cognitoSub}
    DELETE /users/{cognitoSub}/avatar   -- remove a user's optional profile
                                           picture (owner, own tenant only)
    GET    /users/me/guide   -- any role: has the caller finished the intro guide,
                                and on which kinds of phone is the app installed?
    PUT    /users/me/guide   -- any role: mark the caller's intro guide as done,
                                or ({"phoneApp": "ios" | "android"}) note that
                                the caller has the app on that kind of phone

    The /users/me/guide routes are the only ones open to staff_user: they
    read/write three fields (guideCompletedAt, iosAppAt, androidAppAt) on the
    caller's OWN profile row and nothing else, so the admin app shows the guide
    once per user - not once per browser - and stops asking a phone's browser
    to install the app once the user has it on that kind of phone.

ENV_VARS:
    ENVIRONMENT -- "dev" or "prod"
    USER_TABLE_NAME -- App-side user record (role, assigned location, etc.)
    USER_TENANT_INDEX_NAME -- byTenant GSI on the user table
    TENANT_TABLE_NAME / LOCATION_TABLE_NAME / LOCATION_ID_INDEX_NAME --
        tenant context (shared/tenant.py)
    COGNITO_USER_POOL_ID -- Target user pool for the Cognito admin calls
    USER_BACKDROPS_BUCKET_NAME / USER_BACKDROPS_TABLE_NAME -- the
        background image library (user-backdrop): deleting a user also
        deletes every object under admin/<tenantId>/<sub>/ and their items
        (PK USER#<tenantId>#<sub>); empty = skipped

AWS RESOURCE ACCESS:
    Full dynamodb:* on the User table. UpdateItem on the tenant table
    (revokedSubs on the PROFILE row). Cognito AdminCreateUser,
    AdminDeleteUser, AdminDisableUser, AdminEnableUser,
    AdminUpdateUserAttributes, AdminAddUserToGroup,
    AdminRemoveUserFromGroup, AdminGetUser, and AdminListGroupsForUser on the
    configured user pool. s3:ListBucket (prefix admin/) and s3:DeleteObject
    under admin/ in the user-backdrops bucket, s3:GetObject on
    admin/*/avatar.webp (avatarUrl on GET /list-users and GET /users/{sub}); Query, DeleteItem and
    BatchWriteItem on the user-backdrops table.

NOTES:
    User listing uses the DynamoDB directory mirror so it does not make one
    Cognito request per row. Owner results are limited to mirrored staff rows
    plus the caller's own row. A single non-self owner read verifies the
    target's live Cognito group before returning it.

    Cognito and DynamoDB cannot be updated atomically. The handler compensates
    completed Cognito steps when a later step fails where the available API
    actions permit a safe rollback.

    Deactivate, delete and a role or location change first refuse the access
    tokens the user already holds (tenant.revoke_tokens), so a failure in
    Cognito leaves access closed, not open.

Full details: docs/LAMBDA_REFERENCE.md
"""

import base64
import binascii
import contextvars
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from http import HTTPStatus

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from shared import dynamo
from shared.auth import (
    Unauthorized,
    get_claims,
    get_sub,
)
from boto3.dynamodb.conditions import Key

from shared import console_invoke, tenant
from shared.dynamo import table
from shared.responses import json_response
from shared import super_access

ENVIRONMENT = os.environ["ENVIRONMENT"]
USER_TABLE_NAME = os.environ["USER_TABLE_NAME"]
USER_TENANT_INDEX_NAME = os.environ.get("USER_TENANT_INDEX_NAME", "byTenant")
COGNITO_USER_POOL_ID = os.environ["COGNITO_USER_POOL_ID"]

# The tenant of the request being handled (set by handler() from the token;
# a Lambda container handles one request at a time).
_TENANT_ID = contextvars.ContextVar("tenant_id")
# Staff the owner granted Personal (shared/staff_access.py) work only with
# the staff of their own location: that location's id; None for the owner.
_CALLER_LOCATION = contextvars.ContextVar("caller_location", default=None)

_GROUP_TO_ROLE = {
    "staff_user": "staff",
    "owner_user": "owner_user",
}
_ROLE_TO_GROUP = {role: group for group, role in _GROUP_TO_ROLE.items()}
# Profiles written by Booqy Console / the spec use the group name as the role.
_ROLE_TO_GROUP["staff_user"] = "staff_user"
_MANAGED_GROUPS = frozenset(_GROUP_TO_ROLE)
# Cognito's status until the invited person has chosen their own password.
_INVITE_PENDING = "FORCE_CHANGE_PASSWORD"
_RESEND_WAIT = timedelta(minutes=5)
_INVITED_LOOKUP_SECONDS = 5  # the user list never waits longer for Cognito

_INVITE_FIELDS = {"name", "email", "phone", "group", "locationId"}
_PROFILE_FIELDS = {"name", "email", "phone", "locationId"}
_GROUP_FIELDS = {"group", "locationId"}

_PUBLIC_USER_FIELDS = (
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
_PROFILE_TO_COGNITO_ATTRIBUTE = {
    "name": "name",
    "email": "email",
    "phone": "phone_number",
}
_VERIFICATION_ATTRIBUTES = {
    "email": "email_verified",
    "phone": "phone_number_verified",
}

_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_PATTERN = re.compile(r"^\+[1-9]\d{7,14}$")

_COGNITO_ERROR_MAPPING = {
    "UsernameExistsException": (
        HTTPStatus.CONFLICT.value,
        "user already exists",
    ),
    "AliasExistsException": (
        HTTPStatus.CONFLICT.value,
        "user already exists",
    ),
    "UserNotFoundException": (
        HTTPStatus.NOT_FOUND.value,
        "user not found",
    ),
    "InvalidParameterException": (
        HTTPStatus.BAD_REQUEST.value,
        "invalid user request",
    ),
    "InvalidPasswordException": (
        HTTPStatus.BAD_REQUEST.value,
        "invalid user request",
    ),
    "TooManyRequestsException": (
        HTTPStatus.TOO_MANY_REQUESTS.value,
        "too many user-management requests",
    ),
    # RESEND for someone who logged in a moment ago.
    "UnsupportedUserStateException": (
        HTTPStatus.CONFLICT.value,
        "user has already logged in",
    ),
    "LimitExceededException": (
        HTTPStatus.TOO_MANY_REQUESTS.value,
        "too many user-management requests",
    ),
}

_cognito_client = None
_s3_client = None
_logger = logging.getLogger(__name__)


class _ForbiddenAction(Exception):
    """The authenticated caller may not perform the target action."""


class _UserConflict(Exception):
    """The mirrored user state is inconsistent or changed concurrently."""


class _ExpectedStateConflict(_UserConflict):
    """A conditional write proved that this request did not persist."""


class _UserServiceFailure(Exception):
    """An AWS response was structurally invalid for this workflow."""


def _get_cognito_client():
    global _cognito_client

    if _cognito_client is None:
        _cognito_client = boto3.client("cognito-idp")

    return _cognito_client


def _get_s3_client():
    global _s3_client

    if _s3_client is None:
        _s3_client = boto3.client("s3")

    return _s3_client


def _delete_backdrop(target_sub):
    """The user's background image library (user-backdrop): every object
    under admin/<tenantId>/<sub>/ and their items. Before Cognito and the
    profile: a failure here leaves the user intact for a retry, and every
    step is idempotent."""
    tenant_id = _TENANT_ID.get()
    if "/" in tenant_id or "/" in target_sub or "#" in target_sub:
        raise _UserServiceFailure
    bucket = os.environ.get("USER_BACKDROPS_BUCKET_NAME")
    if bucket:
        s3 = _get_s3_client()
        pages = s3.get_paginator("list_objects_v2").paginate(
            Bucket=bucket,
            Prefix=f"admin/{tenant_id}/{target_sub}/",
        )
        for page in pages:
            objects = [{"Key": o["Key"]} for o in page.get("Contents", [])]
            if objects:
                s3.delete_objects(
                    Bucket=bucket,
                    Delete={"Objects": objects, "Quiet": True},
                )
    table_name = os.environ.get("USER_BACKDROPS_TABLE_NAME")
    if table_name:
        library = table(table_name)
        pk = f"USER#{tenant_id}#{target_sub}"
        kwargs = {
            "KeyConditionExpression": Key("PK").eq(pk),
            "ProjectionExpression": "PK, SK",
        }
        with library.batch_writer() as batch:
            while True:
                page = library.query(**kwargs)
                for item in page.get("Items", []):
                    batch.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
                if "LastEvaluatedKey" not in page:
                    break
                kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


_AVATAR_EXPIRES_SECONDS = 3600


def _avatar_key(tenant_id, sub):
    return f"admin/{tenant_id}/{sub}/avatar.webp"


def _avatar_link(bucket, key):
    return _get_s3_client().generate_presigned_url(
        "get_object",
        Params={"Bucket": bucket, "Key": key},
        ExpiresIn=_AVATAR_EXPIRES_SECONDS,
    )


def _avatar_urls(subs):
    """{sub: one-hour link} for the given users' optional profile pictures
    (admin/<tenantId>/<sub>/avatar.webp, user-backdrop). One listing of the
    tenant's prefix, not a call per user. Best effort: a failure here shows
    initials instead of failing the request."""
    bucket = os.environ.get("USER_BACKDROPS_BUCKET_NAME")
    tenant_id = _TENANT_ID.get()
    if not bucket or "/" in tenant_id:
        return {}
    wanted = {_avatar_key(tenant_id, sub): sub for sub in subs if "/" not in sub}
    found = {}
    try:
        pages = _get_s3_client().get_paginator("list_objects_v2").paginate(
            Bucket=bucket,
            Prefix=f"admin/{tenant_id}/",
        )
        for page in pages:
            for obj in page.get("Contents", []):
                sub = wanted.get(obj.get("Key"))
                if sub is not None:
                    found[sub] = _avatar_link(bucket, obj["Key"])
    except (BotoCoreError, ClientError) as exc:
        _logger.warning(json.dumps({"avatars": "unavailable", "error": type(exc).__name__}))
        return {}
    return found


def _with_avatar(public_user, avatars):
    return {**public_user, "avatarUrl": avatars.get(public_user["cognitoSub"])}


def _delete_avatar(caller_sub, caller_groups, target_sub):
    """DELETE /users/{sub}/avatar: an owner removes the picture of a user of
    their own tenant (404 for anyone else). Nobody uploads for others."""
    target = _load_user(target_sub)
    if target is None:
        return _user_error(HTTPStatus.NOT_FOUND.value, "user not found")
    if _CALLER_LOCATION.get() is not None:
        _authorize_target(caller_sub, caller_groups, target, action="profile")
    tenant_id = _TENANT_ID.get()
    bucket = os.environ.get("USER_BACKDROPS_BUCKET_NAME")
    if bucket and "/" not in tenant_id and "/" not in target_sub:
        for key in (_avatar_key(tenant_id, target_sub), f"admin/{tenant_id}/{target_sub}/avatar.upload"):
            _get_s3_client().delete_object(Bucket=bucket, Key=key)
    return _empty_response(HTTPStatus.NO_CONTENT.value)


def _user_response(status_code, body, *, headers=None):
    return json_response(
        status_code,
        body,
        headers={
            "Cache-Control": "no-store",
            **(headers or {}),
        },
    )


def _user_error(status_code, message):
    return _user_response(status_code, {"error": message})


def _empty_response(status_code):
    return {
        "statusCode": status_code,
        "headers": {"Cache-Control": "no-store"},
        "body": "",
    }


def _parse_json_body(event):
    raw_body = event.get("body")

    if not isinstance(raw_body, str) or not raw_body.strip():
        raise ValueError("request body is required")

    if event.get("isBase64Encoded") is True:
        try:
            raw_body = base64.b64decode(
                raw_body,
                validate=True,
            ).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            raise ValueError("request body must be valid base64") from None

    try:
        body = json.loads(raw_body)
    except json.JSONDecodeError:
        raise ValueError("request body must be valid JSON") from None

    if not isinstance(body, dict):
        raise ValueError("request body must be a JSON object")

    return body


def _validate_fields(body, allowed_fields, *, require_one=False):
    unsupported_fields = sorted(set(body) - allowed_fields)
    if unsupported_fields:
        raise ValueError(
            f"unsupported fields: {', '.join(unsupported_fields)}"
        )

    if require_one and not body:
        raise ValueError("at least one editable field is required")


def _required_string(body, field):
    value = body.get(field)

    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} is required")

    return value.strip()


def _email(body, *, required):
    if not required and "email" not in body:
        return None

    value = _required_string(body, "email")
    if len(value) > 320 or not _EMAIL_PATTERN.fullmatch(value):
        raise ValueError("email must be valid")

    return value


def _phone(body, *, required):
    if not required and "phone" not in body:
        return None

    value = _required_string(body, "phone")
    if not _PHONE_PATTERN.fullmatch(value):
        raise ValueError("phone must use E.164 format")

    return value


def _group_and_location(body):
    group = _required_string(body, "group")
    if group not in _GROUP_TO_ROLE:
        raise ValueError("group must be staff_user or owner_user")

    raw_location_id = body.get("locationId", "")
    if not isinstance(raw_location_id, str):
        raise ValueError("locationId must be a string")

    location_id = raw_location_id.strip()
    if group == "staff_user" and not location_id:
        raise ValueError("locationId is required for staff_user")
    if group != "staff_user" and location_id:
        raise ValueError("locationId must be empty for privileged users")

    return group, location_id


def _invite_body(event):
    body = _parse_json_body(event)
    _validate_fields(body, _INVITE_FIELDS)

    name = _required_string(body, "name")
    email = _email(body, required=True)
    phone = _phone(body, required=True)
    group, location_id = _group_and_location(body)

    return {
        "name": name,
        "email": email,
        "phone": phone,
        "group": group,
        "locationId": location_id,
    }


def _profile_body(event):
    body = _parse_json_body(event)
    _validate_fields(body, _PROFILE_FIELDS, require_one=True)

    updates = {}
    if "name" in body:
        updates["name"] = _required_string(body, "name")
    if "email" in body:
        updates["email"] = _email(body, required=False)
    if "phone" in body:
        updates["phone"] = _phone(body, required=False)
    if "locationId" in body:
        location_id = body["locationId"]
        if not isinstance(location_id, str):
            raise ValueError("locationId must be a string")
        updates["locationId"] = location_id.strip()

    return updates


def _group_body(event):
    body = _parse_json_body(event)
    _validate_fields(body, _GROUP_FIELDS)
    return _group_and_location(body)


def _match_route(proxy_path):
    if not isinstance(proxy_path, str):
        return None

    normalized = proxy_path.strip("/")
    if not normalized:
        return "list", None, ("GET",)

    segments = normalized.split("/")
    if segments == ["invite"]:
        return "invite", None, ("POST",)

    if len(segments) == 1 and segments[0]:
        return "user", segments[0], ("GET", "PUT", "DELETE")

    if len(segments) == 2 and all(segments):
        target_sub, suffix = segments
        if suffix == "deactivate":
            return "deactivate", target_sub, ("POST",)
        if suffix == "reactivate":
            return "reactivate", target_sub, ("POST",)
        if suffix == "group":
            return "group", target_sub, ("PUT",)
        if suffix == "avatar":
            return "avatar", target_sub, ("DELETE",)
        if suffix == "resend-invite":
            return "resend", target_sub, ("POST",)

    return None


def _target_sub(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("cognitoSub is required")

    value = value.strip()
    if len(value) > 128:
        raise ValueError("cognitoSub is invalid")

    return value


def _utc_now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


_OPTIONAL_USER_FIELDS = ("phone", "locationId")


def _public_user(item):
    """Owners created by onboarding / Booqy Console have no phone and no
    location - those two default to ""."""
    if not isinstance(item, dict):
        raise _UserConflict
    if any(
        field not in item
        for field in _PUBLIC_USER_FIELDS
        if field not in _OPTIONAL_USER_FIELDS
    ):
        raise _UserConflict

    return {field: item.get(field, "") for field in _PUBLIC_USER_FIELDS}


def _validated_stored_user(item, expected_sub=None):
    public_user = _public_user(item)
    cognito_sub = public_user["cognitoSub"]

    if (
        not isinstance(cognito_sub, str)
        or not cognito_sub
        or cognito_sub != cognito_sub.strip()
        or len(cognito_sub) > 128
        or (expected_sub is not None and cognito_sub != expected_sub)
        or item.get("PK") != f"USER#{cognito_sub}"
        or item.get("SK") != "PROFILE"
    ):
        raise _UserConflict

    if any(not isinstance(value, str) for value in public_user.values()):
        raise _UserConflict
    if any(
        not public_user[field].strip()
        for field in ("name", "email", "createdBy", "createdAt")
    ):
        raise _UserConflict
    if public_user["role"] not in _ROLE_TO_GROUP:
        raise _UserConflict
    if public_user["status"] not in {"active", "disabled"}:
        raise _UserConflict

    location_id = public_user["locationId"]
    if _ROLE_TO_GROUP[public_user["role"]] == "staff_user":
        if not location_id:
            raise _UserConflict
    elif location_id:
        raise _UserConflict

    return public_user


def _read_user(target_sub):
    response = table(USER_TABLE_NAME).get_item(
        Key={
            "PK": f"USER#{target_sub}",
            "SK": "PROFILE",
        },
        ConsistentRead=True,
    )
    if not isinstance(response, dict):
        raise _UserServiceFailure

    item = response.get("Item")
    if item is not None and not isinstance(item, dict):
        raise _UserServiceFailure
    return item


def _load_user(target_sub):
    """The target user - only if it belongs to the caller's tenant. A user
    of another tenant is indistinguishable from one that doesn't exist."""
    item = _read_user(target_sub)
    if item is None or item.get("tenantId") != _TENANT_ID.get():
        return None
    _validated_stored_user(item, target_sub)
    return item


def _require_tenant_location(location_id):
    """A staff user's location must be one of the caller's tenant's."""
    if location_id and not tenant.get_location(_TENANT_ID.get(), location_id):
        raise ValueError("locationId is not a location of this restaurant")


def _is_system_user(item):
    """A feature's system principal (the phone agent's `USER#agent:<l>` row,
    status "system", CONTRACTS.md 4): no Cognito user, never listed."""
    pk = item.get("PK")
    return (isinstance(pk, str) and pk.startswith(f"USER#{tenant.SYSTEM_SUB_PREFIX}")) or item.get(
        "status"
    ) == "system"


def _list_users(caller_sub, caller_groups):
    """The tenant's users via the byTenant index - never a Scan; system
    principals are skipped."""
    user_table = table(USER_TABLE_NAME)
    request = {
        "IndexName": USER_TENANT_INDEX_NAME,
        "KeyConditionExpression": Key("tenantId").eq(_TENANT_ID.get()),
    }
    users = []
    confirmed = set()
    seen_last_keys = []
    is_super_user = _is_super_user(caller_groups)

    while True:
        response = user_table.query(**request)
        if not isinstance(response, dict):
            raise _UserServiceFailure

        page = response.get("Items")
        if not isinstance(page, list):
            raise _UserServiceFailure

        for item in page:
            if not isinstance(item, dict):
                raise _UserServiceFailure

            if item.get("tenantId") != _TENANT_ID.get():
                raise _UserServiceFailure
            if _is_system_user(item):
                continue
            public_user = _validated_stored_user(item)
            own_location = _CALLER_LOCATION.get()
            if public_user["cognitoSub"] == caller_sub or is_super_user or (
                _ROLE_TO_GROUP[public_user["role"]] == "staff_user"
                and (own_location is None or public_user.get("locationId") == own_location)
            ):
                users.append(public_user)
                if item.get("inviteConfirmed") is True:
                    confirmed.add(public_user["cognitoSub"])

        last_key = response.get("LastEvaluatedKey")
        if last_key is None:
            users.sort(
                key=lambda user: (
                    user["name"].casefold(),
                    user["cognitoSub"],
                )
            )
            avatars = _avatar_urls([user["cognitoSub"] for user in users])
            return _user_response(
                HTTPStatus.OK.value,
                {"items": _with_invited([_with_avatar(user, avatars) for user in users], confirmed)},
            )

        if (
            not isinstance(last_key, dict)
            or set(last_key) not in ({"PK", "SK"}, {"PK", "SK", "tenantId"})
            or not all(
                isinstance(last_key[key], str) and last_key[key]
                for key in last_key
            )
            or any(last_key == seen_key for seen_key in seen_last_keys)
        ):
            raise _UserServiceFailure

        seen_last_keys.append(last_key)
        request["ExclusiveStartKey"] = last_key


def _mark_confirmed(target_sub):
    """Best effort: later lists skip the Cognito lookup for this user."""
    try:
        table(USER_TABLE_NAME).update_item(
            Key={"PK": f"USER#{target_sub}", "SK": "PROFILE"},
            UpdateExpression="SET inviteConfirmed = :yes",
            ConditionExpression="attribute_exists(PK)",
            ExpressionAttributeValues={":yes": True},
        )
    except (BotoCoreError, ClientError):
        _logger.warning("invite state not stored")


def _cognito_status(target_sub):
    """(UserStatus, email) of the account; raises when Cognito can't say."""
    response = _get_cognito_client().admin_get_user(
        UserPoolId=COGNITO_USER_POOL_ID,
        Username=target_sub,
    )
    status = response.get("UserStatus") if isinstance(response, dict) else None
    if not isinstance(status, str):
        raise _UserServiceFailure
    email = next((a.get("Value") for a in response.get("UserAttributes") or []
                  if a.get("Name") == "email"), None)
    return status, email


def _with_invited(users, confirmed):
    """``invited``: true until the first login; absent when confirmed or when
    Cognito could not be asked. The list matters more than the flag: after a
    failing call or _INVITED_LOOKUP_SECONDS the rest is left out (the next
    list goes on, as confirmed users are stored)."""
    out = []
    give_up_at = time.monotonic() + _INVITED_LOOKUP_SECONDS
    asking = True
    for user in users:
        out.append(user)
        if user["cognitoSub"] in confirmed or not asking or time.monotonic() > give_up_at:
            continue
        try:
            status, _ = _cognito_status(user["cognitoSub"])
        except (BotoCoreError, ClientError, _UserServiceFailure) as exc:
            _logger.warning("invite state unavailable")
            # An account missing in Cognito says nothing about the others.
            asking = (isinstance(exc, ClientError)
                      and exc.response.get("Error", {}).get("Code") == "UserNotFoundException")
            continue
        if status == _INVITE_PENDING:
            out[-1] = {**user, "invited": True}
        else:
            _mark_confirmed(user["cognitoSub"])
    return out


def _resend_invite(caller_sub, caller_groups, target_sub):
    target = _load_user(target_sub)
    if target is None:
        return _user_error(HTTPStatus.NOT_FOUND.value, "user not found")
    _authorize_target(caller_sub, caller_groups, target, action="resend")
    if target["status"] != "active":
        return _user_error(HTTPStatus.CONFLICT.value, "user is disabled")
    status, email = _cognito_status(target_sub)
    if status != _INVITE_PENDING:
        _mark_confirmed(target_sub)
        return _user_error(HTTPStatus.CONFLICT.value, "user has already logged in")
    if not email:
        raise _UserServiceFailure

    # One resend per person per _RESEND_WAIT, claimed before the mail goes.
    now = datetime.fromisoformat(_utc_now().replace("Z", "+00:00"))
    key = {"PK": f"USER#{target_sub}", "SK": "PROFILE"}
    try:
        table(USER_TABLE_NAME).update_item(
            Key=key,
            UpdateExpression="SET inviteResentAt = :now",
            ConditionExpression="attribute_exists(PK) AND "
                                "(attribute_not_exists(inviteResentAt) OR inviteResentAt <= :before)",
            ExpressionAttributeValues={":now": int(now.timestamp()),
                                       ":before": int((now - _RESEND_WAIT).timestamp())},
        )
    except ClientError as exc:
        if not dynamo.conditional_failed(exc):
            raise
        return _user_response(
            HTTPStatus.TOO_MANY_REQUESTS.value,
            {"error": "invitation was just sent"},
            headers={"Retry-After": str(int(_RESEND_WAIT.total_seconds()))},
        )
    try:
        _get_cognito_client().admin_create_user(
            UserPoolId=COGNITO_USER_POOL_ID,
            Username=email,
            MessageAction="RESEND",
            DesiredDeliveryMediums=["EMAIL"],
        )
    except (BotoCoreError, ClientError):
        try:  # nothing was sent: allow another try
            table(USER_TABLE_NAME).update_item(Key=key, UpdateExpression="REMOVE inviteResentAt",
                                               ConditionExpression="attribute_exists(PK)")
        except (BotoCoreError, ClientError):
            _logger.warning("resend limit not released")
        raise
    return _empty_response(HTTPStatus.NO_CONTENT.value)


def _expected_item_condition(expected):
    clauses = ["attribute_exists(PK)", "attribute_exists(SK)"]
    names = {}
    values = {}

    for index, field in enumerate(sorted(set(expected) - {"PK", "SK"})):
        name_key = f"#expected{index}"
        value_key = f":expected{index}"
        clauses.append(f"{name_key} = {value_key}")
        names[name_key] = field
        values[value_key] = expected[field]

    return {
        "ConditionExpression": " AND ".join(clauses),
        "ExpressionAttributeNames": names,
        "ExpressionAttributeValues": values,
    }


def _reconcile_user_state(target_sub, desired, previous):
    try:
        current = _read_user(target_sub)
    except (BotoCoreError, ClientError, _UserServiceFailure):
        raise _UserServiceFailure from None

    if current == desired:
        return "applied"
    if current == previous:
        return "not_applied"
    return "conflict"


def _is_ambiguous_dynamo_error(exc):
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {})
        error_code = error.get("Code")
        response_metadata = exc.response.get("ResponseMetadata", {})
        status_code = response_metadata.get("HTTPStatusCode")
        return (
            error_code
            in {
                "InternalFailure",
                "InternalServerError",
                "RequestTimeout",
                "RequestTimeoutException",
                "ServiceUnavailable",
            }
            or isinstance(status_code, int)
            and status_code >= 500
        )

    return isinstance(exc, BotoCoreError)


def _recover_ambiguous_write(write, target_sub, desired, previous):
    outcome = _reconcile_user_state(target_sub, desired, previous)
    if outcome == "applied":
        return
    if outcome == "conflict":
        raise _UserConflict

    try:
        write()
        return
    except (BotoCoreError, ClientError):
        outcome = _reconcile_user_state(target_sub, desired, previous)
        if outcome == "applied":
            return
        if outcome == "conflict":
            raise _UserConflict from None
        raise _UserServiceFailure from None


def _put_new_user(item):
    target_sub = item["cognitoSub"]

    def write():
        table(USER_TABLE_NAME).put_item(
            Item=item,
            ConditionExpression=(
                "attribute_not_exists(PK) AND attribute_not_exists(SK)"
            ),
        )

    try:
        write()
    except (BotoCoreError, ClientError) as exc:
        if not _is_ambiguous_dynamo_error(exc):
            raise
        _recover_ambiguous_write(write, target_sub, item, None)


def _put_existing_user(item, expected):
    target_sub = item["cognitoSub"]

    def write():
        table(USER_TABLE_NAME).put_item(
            Item=item,
            **_expected_item_condition(expected),
        )

    try:
        write()
    except ClientError as exc:
        error_code = exc.response.get("Error", {}).get("Code")
        if error_code == "ConditionalCheckFailedException":
            raise _ExpectedStateConflict from None
        if not _is_ambiguous_dynamo_error(exc):
            raise
        _recover_ambiguous_write(write, target_sub, item, expected)
    except BotoCoreError as exc:
        _recover_ambiguous_write(write, target_sub, item, expected)


def _delete_existing_user(target_sub, expected):
    def write():
        table(USER_TABLE_NAME).delete_item(
            Key={
                "PK": f"USER#{target_sub}",
                "SK": "PROFILE",
            },
            **_expected_item_condition(expected),
        )

    try:
        write()
    except ClientError as exc:
        error_code = exc.response.get("Error", {}).get("Code")
        if error_code == "ConditionalCheckFailedException":
            raise _ExpectedStateConflict from None
        if not _is_ambiguous_dynamo_error(exc):
            raise
        _recover_ambiguous_write(write, target_sub, None, expected)
    except BotoCoreError as exc:
        _recover_ambiguous_write(write, target_sub, None, expected)


def _try_cognito(method_name, **kwargs):
    try:
        getattr(_get_cognito_client(), method_name)(**kwargs)
    except (BotoCoreError, ClientError):
        _logger.error("Cognito compensation failed for %s", method_name)
        return False
    return True


def _rollback_created_user(username):
    if not username:
        return False

    return _try_cognito(
        "admin_delete_user",
        UserPoolId=COGNITO_USER_POOL_ID,
        Username=username,
    )


def _cognito_sub(user):
    attributes = user.get("Attributes", [])
    if not isinstance(attributes, list):
        return None

    for attribute in attributes:
        if not isinstance(attribute, dict):
            continue
        if attribute.get("Name") == "sub":
            value = attribute.get("Value")
            if isinstance(value, str) and value:
                return value
    return None


def _admin_user_snapshot(target_sub):
    response = _get_cognito_client().admin_get_user(
        UserPoolId=COGNITO_USER_POOL_ID,
        Username=target_sub,
    )
    if not isinstance(response, dict):
        raise _UserServiceFailure

    enabled = response.get("Enabled")
    if not isinstance(enabled, bool):
        raise _UserServiceFailure

    raw_attributes = response.get("UserAttributes")
    if not isinstance(raw_attributes, list):
        raise _UserServiceFailure

    attributes = {}
    for attribute in raw_attributes:
        if not isinstance(attribute, dict):
            raise _UserServiceFailure
        name = attribute.get("Name")
        value = attribute.get("Value")
        if not isinstance(name, str) or not isinstance(value, str):
            raise _UserServiceFailure
        if name in attributes:
            raise _UserServiceFailure
        attributes[name] = value

    return enabled, attributes


def _profile_rollback_attributes(attributes, fields):
    names = []
    for field in ("name", "email", "phone"):
        if field not in fields:
            continue

        attribute_name = _PROFILE_TO_COGNITO_ATTRIBUTE[field]
        if attribute_name not in attributes:
            raise _UserConflict
        names.append(attribute_name)

        verification_name = _VERIFICATION_ATTRIBUTES.get(field)
        if verification_name in attributes:
            names.append(verification_name)

    return [
        {"Name": name, "Value": attributes[name]}
        for name in names
    ]


def _is_super_user(caller_groups):
    # super_user is gone. Only a Booqy Console operator (a direct invoke,
    # shared/console_invoke.py, never a token) manages owners too.
    return console_invoke.is_operator()


def _authorize_invite(caller_groups, group, location_id=None):
    if group != "staff_user" and not _is_super_user(caller_groups):
        raise _ForbiddenAction
    own_location = _CALLER_LOCATION.get()
    if own_location is not None and location_id != own_location:
        raise _ForbiddenAction


def _authorize_target(
    caller_sub,
    caller_groups,
    target,
    *,
    action,
):
    target_sub = target.get("cognitoSub")
    if action in {"deactivate", "reactivate", "delete", "group"}:
        if target_sub == caller_sub:
            raise _ForbiddenAction

    if _is_super_user(caller_groups):
        return

    if action in {"profile", "read"} and target_sub == caller_sub:
        return

    if _ROLE_TO_GROUP.get(target.get("role")) != "staff_user":
        raise _ForbiddenAction

    own_location = _CALLER_LOCATION.get()
    if own_location is not None and target_sub != caller_sub and target.get("locationId") != own_location:
        raise _ForbiddenAction

    # Cognito is the privilege source of truth. The User-table role is only a
    # mirror and can be stale after an interrupted group change or a manual
    # administrative edit. Group changes perform this check themselves so
    # that they can reuse the result for their convergence workflow.
    if action != "group":
        try:
            managed_groups = _list_managed_groups(target_sub)
        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code")
            if action == "delete" and error_code == "UserNotFoundException":
                return
            raise

        if managed_groups != {"staff_user"}:
            raise _ForbiddenAction


def _validate_profile_location(target, updates):
    role = target.get("role")
    group = _ROLE_TO_GROUP.get(role)
    if group is None:
        raise _UserConflict

    location_id = updates.get("locationId", target.get("locationId", ""))
    if not isinstance(location_id, str):
        raise _UserConflict

    location_id = location_id.strip()
    if group == "staff_user" and not location_id:
        raise ValueError("locationId is required for staff_user")
    if group != "staff_user" and location_id:
        raise ValueError("locationId must be empty for privileged users")

    updates["locationId"] = location_id
    if _CALLER_LOCATION.get() is not None and location_id != target.get("locationId"):
        # Staff never move anyone (themselves included) to another location.
        raise _ForbiddenAction
    _require_tenant_location(location_id)


def _cognito_attributes(profile, fields):
    attributes = []
    for field in ("name", "email", "phone"):
        if field not in fields:
            continue
        attributes.append({
            "Name": _PROFILE_TO_COGNITO_ATTRIBUTE[field],
            "Value": profile[field],
        })
        if field == "email":
            # The owner vouches for the address, as with the invitation:
            # "forgot password" only sends to a verified email. Set in the
            # same call, so Cognito doesn't email a verification code that
            # nobody can enter anywhere.
            attributes.append({"Name": "email_verified", "Value": "true"})
    return attributes


def _invite_user(event, caller_sub, caller_groups):
    requested = _invite_body(event)
    _authorize_invite(caller_groups, requested["group"], requested.get("locationId"))
    _require_tenant_location(requested["locationId"])
    tenant_id = _TENANT_ID.get()

    cognito = _get_cognito_client()
    try:
        response = cognito.admin_create_user(
            UserPoolId=COGNITO_USER_POOL_ID,
            Username=requested["email"],
            UserAttributes=[
                {"Name": "email", "Value": requested["email"]},
                # The invitation goes to this address; "forgot password"
                # only sends to a verified email.
                {"Name": "email_verified", "Value": "true"},
                {"Name": "name", "Value": requested["name"]},
                {"Name": "phone_number", "Value": requested["phone"]},
                # Immutable: ties the login to this tenant for good.
                {"Name": "custom:tenant_id", "Value": tenant_id},
            ],
            DesiredDeliveryMediums=["EMAIL"],
        )
    except ClientError as exc:
        error_code = exc.response.get("Error", {}).get("Code")
        if error_code == "CodeDeliveryFailureException":
            _rollback_created_user(requested["email"])
        raise
    except BotoCoreError:
        # A transport failure is ambiguous: Cognito might not have received
        # the create call at all. Deleting by email here could destroy a
        # pre-existing account, so only compensate after creation is known to
        # have succeeded and Cognito returned the created user.
        raise

    cognito_user = response.get("User")
    if not isinstance(cognito_user, dict):
        _rollback_created_user(requested["email"])
        raise _UserServiceFailure

    username = cognito_user.get("Username") or requested["email"]
    if not isinstance(username, str) or not username:
        _rollback_created_user(requested["email"])
        raise _UserServiceFailure

    cognito_sub = _cognito_sub(cognito_user)
    if not cognito_sub:
        _rollback_created_user(username)
        raise _UserServiceFailure

    try:
        cognito.admin_add_user_to_group(
            UserPoolId=COGNITO_USER_POOL_ID,
            Username=username,
            GroupName=requested["group"],
        )
    except (BotoCoreError, ClientError):
        _rollback_created_user(username)
        raise

    item = {
        "PK": f"USER#{cognito_sub}",
        "SK": "PROFILE",
        "cognitoSub": cognito_sub,
        "tenantId": tenant_id,
        "role": _GROUP_TO_ROLE[requested["group"]],
        "locationId": requested["locationId"],
        "name": requested["name"],
        "email": requested["email"],
        "phone": requested["phone"],
        "status": "active",
        "createdBy": caller_sub,
        "createdAt": _utc_now(),
    }

    try:
        _put_new_user(item)
    except (BotoCoreError, ClientError):
        _rollback_created_user(username)
        raise

    return _user_response(
        HTTPStatus.CREATED.value,
        _public_user(item),
        headers={"Location": f"/users/{cognito_sub}"},
    )


def _get_user(caller_sub, caller_groups, target_sub):
    target = _load_user(target_sub)
    if target is None:
        return _user_error(HTTPStatus.NOT_FOUND.value, "user not found")

    _authorize_target(
        caller_sub,
        caller_groups,
        target,
        action="read",
    )
    return _user_response(
        HTTPStatus.OK.value,
        _with_avatar(_public_user(target), _avatar_urls([target_sub])),
    )


def _update_profile(event, caller_sub, caller_groups, target_sub):
    updates = _profile_body(event)
    target = _load_user(target_sub)
    if target is None:
        return _user_error(HTTPStatus.NOT_FOUND.value, "user not found")

    _authorize_target(
        caller_sub,
        caller_groups,
        target,
        action="profile",
    )
    _validate_profile_location(target, updates)

    changed_fields = {
        field
        for field, value in updates.items()
        if target.get(field) != value
    }
    if not changed_fields:
        return _user_response(HTTPStatus.OK.value, _public_user(target))
    # _CALLER_LOCATION is set only for staff granted Personal.
    if "email" in changed_fields and (target_sub == caller_sub or _CALLER_LOCATION.get() is not None):
        # The login address is set verified here, so a stolen access token
        # could move the account to a new address and reset the password
        # there. An owner changes a staff user's email; an owner's own email
        # is changed by Booqy (_authorize_target lets no owner edit another).
        # Staff granted Personal could otherwise take a colleague's account.
        # `reason` lets the admin say who acts; `error` stays "forbidden".
        reason = "own_email_locked" if target_sub == caller_sub else "email_owner_only"
        return _user_response(HTTPStatus.FORBIDDEN.value,
                              {"error": "forbidden", "field": "email", "reason": reason})
    if "locationId" in changed_fields:
        tenant.revoke_tokens(_TENANT_ID.get(), target_sub)

    cognito_fields = changed_fields & {"name", "email", "phone"}
    rollback_attributes = None
    if cognito_fields:
        _, current_attributes = _admin_user_snapshot(target_sub)
        rollback_attributes = _profile_rollback_attributes(
            current_attributes,
            cognito_fields,
        )
        _get_cognito_client().admin_update_user_attributes(
            UserPoolId=COGNITO_USER_POOL_ID,
            Username=target_sub,
            UserAttributes=_cognito_attributes(updates, cognito_fields),
        )

    updated = {**target, **updates}
    try:
        _put_existing_user(updated, target)
    except (BotoCoreError, ClientError, _ExpectedStateConflict):
        if rollback_attributes is not None:
            _try_cognito(
                "admin_update_user_attributes",
                UserPoolId=COGNITO_USER_POOL_ID,
                Username=target_sub,
                UserAttributes=rollback_attributes,
            )
        raise

    return _user_response(HTTPStatus.OK.value, _public_user(updated))


def _set_user_status(
    caller_sub,
    caller_groups,
    target_sub,
    *,
    enabled,
):
    target = _load_user(target_sub)
    if target is None:
        return _user_error(HTTPStatus.NOT_FOUND.value, "user not found")

    action = "reactivate" if enabled else "deactivate"
    _authorize_target(
        caller_sub,
        caller_groups,
        target,
        action=action,
    )
    if not enabled:
        tenant.revoke_tokens(_TENANT_ID.get(), target_sub)

    was_enabled, _ = _admin_user_snapshot(target_sub)
    cognito_changed = was_enabled != enabled
    if cognito_changed:
        cognito = _get_cognito_client()
        method_name = (
            "admin_enable_user" if enabled else "admin_disable_user"
        )
        getattr(cognito, method_name)(
            UserPoolId=COGNITO_USER_POOL_ID,
            Username=target_sub,
        )

    desired_status = "active" if enabled else "disabled"
    if target.get("status") == desired_status:
        return _user_response(HTTPStatus.OK.value, _public_user(target))

    updated = {**target, "status": desired_status}
    try:
        _put_existing_user(updated, target)
    except (BotoCoreError, ClientError, _ExpectedStateConflict):
        if cognito_changed:
            rollback_method = (
                "admin_enable_user" if was_enabled else "admin_disable_user"
            )
            _try_cognito(
                rollback_method,
                UserPoolId=COGNITO_USER_POOL_ID,
                Username=target_sub,
            )
        raise

    return _user_response(HTTPStatus.OK.value, _public_user(updated))


def _delete_user(caller_sub, caller_groups, target_sub):
    target = _load_user(target_sub)
    if target is None:
        return _user_error(HTTPStatus.NOT_FOUND.value, "user not found")

    _authorize_target(
        caller_sub,
        caller_groups,
        target,
        action="delete",
    )

    tenant.revoke_tokens(_TENANT_ID.get(), target_sub)
    _delete_backdrop(target_sub)

    try:
        _get_cognito_client().admin_delete_user(
            UserPoolId=COGNITO_USER_POOL_ID,
            Username=target_sub,
        )
    except ClientError as exc:
        error_code = exc.response.get("Error", {}).get("Code")
        if error_code != "UserNotFoundException":
            raise

    _delete_existing_user(target_sub, target)

    return _empty_response(HTTPStatus.NO_CONTENT.value)


def _list_managed_groups(target_sub):
    groups = set()
    request = {
        "UserPoolId": COGNITO_USER_POOL_ID,
        "Username": target_sub,
    }

    while True:
        response = _get_cognito_client().admin_list_groups_for_user(**request)
        if not isinstance(response, dict):
            raise _UserServiceFailure

        raw_groups = response.get("Groups", [])
        if not isinstance(raw_groups, list):
            raise _UserServiceFailure

        for group in raw_groups:
            if not isinstance(group, dict):
                raise _UserServiceFailure
            group_name = group.get("GroupName")
            if group_name in _MANAGED_GROUPS:
                groups.add(group_name)

        next_token = response.get("NextToken")
        if next_token is None:
            return groups
        if not isinstance(next_token, str) or not next_token:
            raise _UserServiceFailure
        request["NextToken"] = next_token


def _restore_groups(target_sub, old_groups, added_group, removed_groups):
    for group in removed_groups:
        _try_cognito(
            "admin_add_user_to_group",
            UserPoolId=COGNITO_USER_POOL_ID,
            Username=target_sub,
            GroupName=group,
        )

    if added_group and added_group not in old_groups:
        _try_cognito(
            "admin_remove_user_from_group",
            UserPoolId=COGNITO_USER_POOL_ID,
            Username=target_sub,
            GroupName=added_group,
        )


def _change_group(event, caller_sub, caller_groups, target_sub):
    group, location_id = _group_body(event)
    _require_tenant_location(location_id)
    target = _load_user(target_sub)
    if target is None:
        return _user_error(HTTPStatus.NOT_FOUND.value, "user not found")

    _authorize_target(
        caller_sub,
        caller_groups,
        target,
        action="group",
    )
    if group != "staff_user" and not _is_super_user(caller_groups):
        raise _ForbiddenAction

    old_groups = _list_managed_groups(target_sub)
    if not _is_super_user(caller_groups) and old_groups != {"staff_user"}:
        raise _ForbiddenAction

    updated = {
        **target,
        "role": _GROUP_TO_ROLE[group],
        "locationId": location_id,
    }
    if updated != target or old_groups != {group}:
        tenant.revoke_tokens(_TENANT_ID.get(), target_sub)

    cognito = _get_cognito_client()
    added_group = None
    removed_groups = []
    try:
        if group not in old_groups:
            cognito.admin_add_user_to_group(
                UserPoolId=COGNITO_USER_POOL_ID,
                Username=target_sub,
                GroupName=group,
            )
            added_group = group

        for old_group in sorted(old_groups - {group}):
            cognito.admin_remove_user_from_group(
                UserPoolId=COGNITO_USER_POOL_ID,
                Username=target_sub,
                GroupName=old_group,
            )
            removed_groups.append(old_group)
    except (BotoCoreError, ClientError):
        _restore_groups(
            target_sub,
            old_groups,
            added_group,
            removed_groups,
        )
        raise

    if updated == target:
        return _user_response(HTTPStatus.OK.value, _public_user(target))

    try:
        _put_existing_user(updated, target)
    except (BotoCoreError, ClientError, _ExpectedStateConflict):
        _restore_groups(
            target_sub,
            old_groups,
            added_group,
            removed_groups,
        )
        raise

    return _user_response(HTTPStatus.OK.value, _public_user(updated))


def _client_error_response(exc):
    error_code = exc.response.get("Error", {}).get("Code")

    if error_code == "ConditionalCheckFailedException":
        return _user_error(
            HTTPStatus.CONFLICT.value,
            "user changed; retry request",
        )

    status_code, message = _COGNITO_ERROR_MAPPING.get(
        error_code,
        (
            HTTPStatus.SERVICE_UNAVAILABLE.value,
            "user service unavailable",
        ),
    )
    return _user_error(status_code, message)


_GUIDE_PATH = "me/guide"
# phoneApp value -> the profile field holding when the app was first opened as
# an installed app on that kind of phone.
_PHONE_APP_FIELDS = {"ios": "iosAppAt", "android": "androidAppAt"}


def _guide_field(event):
    """The profile field a PUT sets. No body (or {}) finishes the intro guide;
    {"phoneApp": ...} notes the installed app and leaves the guide alone."""
    raw = event.get("body")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return "guideCompletedAt"
    body = _parse_json_body(event)
    _validate_fields(body, {"phoneApp"})
    if not body:
        return "guideCompletedAt"
    value = body["phoneApp"]
    if not isinstance(value, str) or value not in _PHONE_APP_FIELDS:
        raise ValueError("phoneApp must be ios or android")
    return _PHONE_APP_FIELDS[value]


def _guide_state(item):
    completed_at = item.get("guideCompletedAt")
    done = isinstance(completed_at, str)
    state = {"completed": done, "completedAt": completed_at if done else None}
    phone_apps = [kind for kind, field in _PHONE_APP_FIELDS.items() if item.get(field)]
    if phone_apps:  # missing means none
        state["phoneApps"] = phone_apps
    return state


def _guide(event, caller_sub, method):
    """GET/PUT /users/me/guide for any role of an active tenant.

    Only the caller's own profile row is touched, and only if it belongs to
    the token's tenant. PUT sets one field and keeps its first time
    (idempotent).
    """
    try:
        ctx = tenant.for_jwt(event)
    except tenant.TenantError as exc:
        return exc.response({"Cache-Control": "no-store"})
    except (BotoCoreError, ClientError):
        return _user_error(HTTPStatus.SERVICE_UNAVAILABLE.value, "user service unavailable")

    key = {"PK": f"USER#{caller_sub}", "SK": "PROFILE"}
    try:
        if method == "GET":
            item = table(USER_TABLE_NAME).get_item(Key=key, ConsistentRead=True).get("Item") or {}
            own = item if item.get("tenantId") == ctx.tenant_id else {}
            return _user_response(HTTPStatus.OK.value, _guide_state(own))
        try:
            field = _guide_field(event)
        except ValueError as exc:
            return _user_error(HTTPStatus.BAD_REQUEST.value, str(exc))
        result = table(USER_TABLE_NAME).update_item(
            Key=key,
            UpdateExpression="SET #field = if_not_exists(#field, :now)",
            ConditionExpression="attribute_exists(PK) AND tenantId = :tenant",
            ExpressionAttributeNames={"#field": field},
            ExpressionAttributeValues={":now": _utc_now(), ":tenant": ctx.tenant_id},
            ReturnValues="ALL_NEW",
        )
    except ClientError as exc:
        if dynamo.conditional_failed(exc):
            return _user_error(HTTPStatus.NOT_FOUND.value, "not found")
        _logger.exception("guide state failed")
        return _user_error(HTTPStatus.SERVICE_UNAVAILABLE.value, "user service unavailable")
    except BotoCoreError:
        _logger.exception("guide state failed")
        return _user_error(HTTPStatus.SERVICE_UNAVAILABLE.value, "user service unavailable")
    return _user_response(HTTPStatus.OK.value, _guide_state(result["Attributes"]))


@super_access.guard
def handler(event, context):
    try:
        event = console_invoke.unwrap(event, prefix="/users")
    except console_invoke.Refused as exc:
        return _user_error(HTTPStatus.BAD_REQUEST.value, str(exc))
    try:
        get_claims(event)
        caller_sub = get_sub(event)
    except Unauthorized as exc:
        return _user_error(HTTPStatus.UNAUTHORIZED.value, str(exc))

    # The intro-guide flag is self-service for every role - checked before
    # the owner-only gate below.
    early_params = event.get("pathParameters") or {}
    early_proxy = early_params.get("proxy", "") if isinstance(early_params, dict) else ""
    if isinstance(early_proxy, str) and early_proxy.strip("/") == _GUIDE_PATH:
        early_http = (event.get("requestContext") or {}).get("http") or {}
        early_method = str(early_http.get("method") or "").upper() if isinstance(early_http, dict) else ""
        if early_method not in ("GET", "PUT"):
            return _user_response(
                HTTPStatus.METHOD_NOT_ALLOWED.value,
                {"error": "method not allowed"},
                headers={"Allow": "GET, PUT"},
            )
        return _guide(event, caller_sub, early_method)

    try:
        # The owner, or staff the owner granted Personal (narrower: below).
        ctx = tenant.for_jwt(event, area="personal")
        own_location = None
        if ctx.role != "owner_user":
            own_location = tenant.staff_location(ctx.sub, ctx.tenant_id) or ""
    except tenant.TenantError as exc:
        return exc.response({"Cache-Control": "no-store"})
    except (BotoCoreError, ClientError):
        return _user_error(
            HTTPStatus.SERVICE_UNAVAILABLE.value,
            "user service unavailable",
        )
    _TENANT_ID.set(ctx.tenant_id)
    _CALLER_LOCATION.set(own_location)
    caller_groups = {ctx.role}
    request_context = event.get("requestContext") or {}
    if not isinstance(request_context, dict):
        request_context = {}
    http = request_context.get("http") or {}
    if not isinstance(http, dict):
        http = {}
    raw_method = http.get("method")
    method = raw_method.upper() if isinstance(raw_method, str) else ""
    path_parameters = event.get("pathParameters") or {}
    if not isinstance(path_parameters, dict):
        path_parameters = {}
    proxy_path = path_parameters.get("proxy", "")

    route = _match_route(proxy_path)
    if route is None:
        return _user_error(HTTPStatus.NOT_FOUND.value, "not found")

    route_name, raw_target_sub, allowed_methods = route
    if method not in allowed_methods:
        return _user_response(
            HTTPStatus.METHOD_NOT_ALLOWED.value,
            {"error": "method not allowed"},
            headers={"Allow": ", ".join(allowed_methods)},
        )

    # Roles and deleting accounts stay the owner's, whatever is granted.
    if own_location is not None and (route_name == "group" or (route_name == "user" and method == "DELETE")):
        return _user_error(HTTPStatus.FORBIDDEN.value, "owner_only")

    try:
        target_sub = (
            _target_sub(raw_target_sub)
            if raw_target_sub is not None
            else None
        )

        if route_name == "invite":
            return _invite_user(event, caller_sub, caller_groups)
        if route_name == "list":
            return _list_users(caller_sub, caller_groups)
        if route_name == "user" and method == "GET":
            return _get_user(
                caller_sub,
                caller_groups,
                target_sub,
            )
        if route_name == "user" and method == "PUT":
            return _update_profile(
                event,
                caller_sub,
                caller_groups,
                target_sub,
            )
        if route_name == "user" and method == "DELETE":
            return _delete_user(caller_sub, caller_groups, target_sub)
        if route_name == "resend":
            return _resend_invite(caller_sub, caller_groups, target_sub)
        if route_name == "avatar":
            return _delete_avatar(caller_sub, caller_groups, target_sub)
        if route_name == "deactivate":
            return _set_user_status(
                caller_sub,
                caller_groups,
                target_sub,
                enabled=False,
            )
        if route_name == "reactivate":
            return _set_user_status(
                caller_sub,
                caller_groups,
                target_sub,
                enabled=True,
            )
        return _change_group(
            event,
            caller_sub,
            caller_groups,
            target_sub,
        )
    except ValueError as exc:
        return _user_error(HTTPStatus.BAD_REQUEST.value, str(exc))
    except _ForbiddenAction:
        return _user_error(HTTPStatus.FORBIDDEN.value, "forbidden")
    except _UserConflict:
        return _user_error(
            HTTPStatus.CONFLICT.value,
            "user record is inconsistent",
        )
    except ClientError as exc:
        return _client_error_response(exc)
    except (BotoCoreError, _UserServiceFailure):
        return _user_error(
            HTTPStatus.SERVICE_UNAVAILABLE.value,
            "user service unavailable",
        )
