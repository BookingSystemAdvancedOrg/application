"""get-menu

TRIGGER:
    API Gateway -- GET /locations/{locationId}/menu -- Auth: NONE
    API Gateway -- GET /locations/{locationId}/menu/{proxy+} -- Auth: JWT

PURPOSE:
    Read-only menu endpoints. The public route returns the dishes a guest
    can order now (toggle on, inside the optional availableFrom /
    availableUntil window and inside the effective serving periods, the
    dish's own else its category's, in the location's time zone,
    shared/menu.py) without requiring a JWT. With
    ``?includeUnavailable=true`` it also returns the dishes that are only
    outside those periods right now. Every dish carries ``availability``
    (businessHours shape, null = always) and ``availableNow``; every category
    its ``description`` and ``availability``. Protected ``items`` and
    ``items/{menuItemId}`` routes return the complete staff-facing menu-item
    representation after validating the caller's Cognito group. The
    location's categories (shared/menu.py, the four defaults until the owner
    changes them) come with the public menu and on the protected
    ``categories`` route. A dish may have no photo (imageKey null).

ENV_VARS:
    ENVIRONMENT -- "dev" or "prod"
    MENU_TABLE_NAME -- DynamoDB table to read from

AWS RESOURCE ACCESS:
    Read-only GetItem and Query access on the Menu table.

NOTES:
    Multi-tenant (shared/tenant.py). Public route: the location decides the
    tenant; an unknown location or an inactive (suspended/offboarded) tenant
    answers 404 - a suspended restaurant's site shows no menu. Protected
    routes: the location must belong to the token's tenant (else 404).
    Current IAM does not include the User table, so this function cannot
    restrict a staff user to their assigned location.

Full details: docs/LAMBDA_REFERENCE.md
"""

import os
from datetime import datetime, timezone
from decimal import Decimal
from functools import partial
from http import HTTPStatus

from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError

from shared import console_invoke, image_focus, menu, tenant
from shared.auth import Unauthorized, get_claims, get_sub
from shared.dynamo import table
from shared.responses import json_response
from shared import super_access

ENVIRONMENT = os.environ["ENVIRONMENT"]
MENU_TABLE_NAME = os.environ["MENU_TABLE_NAME"]

_CUSTOMER_FIELDS = (
    "menuItemId",
    "name",
    "description",
    "price",
    "category",
)
_MANAGEMENT_FIELDS = (
    *_CUSTOMER_FIELDS,
    "active",
    "createdBy",
    "createdAt",
    "updatedBy",
    "updatedAt",
)


class _MenuConflict(Exception):
    """A stored menu record is logically inconsistent."""


class _MenuServiceFailure(Exception):
    """The Menu table returned an unusable result."""


def _menu_response(status_code, body, *, headers=None):
    return json_response(
        status_code,
        body,
        headers={
            "Cache-Control": "no-store",
            **(headers or {}),
        },
    )


def _menu_error(status_code, message):
    return _menu_response(status_code, {"error": message})


def _request_method(event):
    if not isinstance(event, dict):
        return ""

    request_context = event.get("requestContext")
    if not isinstance(request_context, dict):
        return ""

    http = request_context.get("http")
    if not isinstance(http, dict):
        return ""

    method = http.get("method")
    return method.upper() if isinstance(method, str) else ""


def _path_value(event, field):
    if not isinstance(event, dict):
        raise ValueError(f"{field} is required")

    path_parameters = event.get("pathParameters")
    if not isinstance(path_parameters, dict):
        raise ValueError(f"{field} is required")

    value = path_parameters.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} is required")

    value = value.strip()
    if len(value) > 128:
        raise ValueError(f"{field} is invalid")
    return value


def _has_proxy_path(event):
    if not isinstance(event, dict):
        return False

    path_parameters = event.get("pathParameters")
    return isinstance(path_parameters, dict) and "proxy" in path_parameters


def _match_protected_route(proxy_path):
    if not isinstance(proxy_path, str):
        return None

    segments = proxy_path.strip("/").split("/")
    if segments == ["items"]:
        return "collection", None
    if segments == ["categories"]:
        return "categories", None
    if len(segments) == 2 and segments[0] == "items" and segments[1]:
        return "item", segments[1]
    return None


def _valid_public_price(value):
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        return False

    digits = list(value.as_tuple().digits)
    exponent = value.as_tuple().exponent
    if not any(digits):
        return True
    while len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        exponent += 1
    return exponent >= -2


def _public_item(item, location_id, categories_row, now, timezone_name, include_unavailable):
    """The guest shape, or None for a dish this request must not list: paused
    or outside its dates always, outside its serving periods unless
    ``include_unavailable``."""
    if not isinstance(item, dict):
        raise _MenuServiceFailure

    menu_item_id = item.get("menuItemId")
    if (
        not isinstance(menu_item_id, str)
        or not menu_item_id.strip()
        or len(menu_item_id) > 128
        or item.get("PK") != f"LOCATION#{location_id}"
        or item.get("SK") != f"MENU#{menu_item_id}"
        or not isinstance(item.get("active"), bool)
    ):
        raise _MenuServiceFailure

    try:
        if not menu.is_available(item, now):
            return None
        served = menu.is_served(item, categories_row, now, timezone_name)
        availability = menu.availability(menu.effective_serving(item, categories_row))
    except ValueError:
        raise _MenuServiceFailure from None

    if (
        not isinstance(item.get("name"), str)
        or not item["name"].strip()
        or not isinstance(item.get("description"), str)
        or not _valid_public_price(item.get("price"))
        or not menu.valid_category_id(item.get("category"))
        or not _optional_image_key(item.get("imageKey"))
    ):
        raise _MenuServiceFailure

    try:
        options = menu.options_view(item)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise _MenuServiceFailure from None
    if not served and not include_unavailable:
        return None
    return {
        **{field: item[field] for field in _CUSTOMER_FIELDS},
        "imageKey": item.get("imageKey"),
        "alcohol": item.get("alcohol") is True,
        "availability": availability,
        "availableNow": served,
        **image_focus.view(item),
        **options,
    }


def _optional_image_key(value):
    return value is None or isinstance(value, str) and bool(value.strip())


def _valid_management_price(value):
    if (
        isinstance(value, bool)
        or not isinstance(value, Decimal)
        or not value.is_finite()
        or value < 0
    ):
        return False

    digits = list(value.as_tuple().digits)
    exponent = value.as_tuple().exponent
    while len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        exponent += 1

    if not any(digits):
        return True
    return (
        exponent >= -2
        and len(digits) <= 38
        and len(digits) + exponent - 1 <= 126
    )


def _nonempty_string(value):
    return isinstance(value, str) and bool(value.strip())


def _valid_utc_timestamp(value):
    if not _nonempty_string(value):
        return False

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.utcoffset() == timezone.utc.utcoffset(parsed)
    except (OverflowError, TypeError, ValueError):
        return False


def _management_item(item, location_id, expected_item_id=None):
    if not isinstance(item, dict):
        raise _MenuServiceFailure

    menu_item_id = item.get("menuItemId")
    if (
        not isinstance(menu_item_id, str)
        or not menu_item_id
        or expected_item_id is not None
        and menu_item_id != expected_item_id
        or item.get("PK") != f"LOCATION#{location_id}"
        or item.get("SK") != f"MENU#{menu_item_id}"
        or any(field not in item for field in _MANAGEMENT_FIELDS)
        or not _nonempty_string(item.get("name"))
        or not isinstance(item.get("description"), str)
        or not _valid_management_price(item.get("price"))
        or not menu.valid_category_id(item.get("category"))
        or not _optional_image_key(item.get("imageKey"))
        or not isinstance(item.get("active"), bool)
        or not _nonempty_string(item.get("createdBy"))
        or not _valid_utc_timestamp(item.get("createdAt"))
        or not _nonempty_string(item.get("updatedBy"))
        or not _valid_utc_timestamp(item.get("updatedAt"))
    ):
        raise _MenuConflict("menu item record is inconsistent")
    try:
        menu.validate_schedule(item)
        if item.get("inactiveUntil") is not None:
            menu.parse_utc(item["inactiveUntil"])
        options = menu.options_view(item)
        serving = menu.serving_view(item)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise _MenuConflict("menu item record is inconsistent") from None

    return {
        **{field: item[field] for field in _MANAGEMENT_FIELDS},
        "imageKey": item.get("imageKey"),
        "alcohol": item.get("alcohol") is True,
        **{field: item.get(field) for field in menu.SCHEDULE_FIELDS},
        "inactiveUntil": item.get("inactiveUntil"),
        "serving": serving,
        **image_focus.view(item),
        **menu.routing_view(item),
        **options,
    }


def _query_items(location_id, item_converter):
    menu_table = table(MENU_TABLE_NAME)
    request = {
        "KeyConditionExpression": (
            Key("PK").eq(f"LOCATION#{location_id}")
            & Key("SK").begins_with("MENU#")
        ),
        "ConsistentRead": True,
    }
    items = []
    seen_last_keys = []

    while True:
        response = menu_table.query(**request)
        if not isinstance(response, dict):
            raise _MenuServiceFailure

        page = response.get("Items")
        if not isinstance(page, list):
            raise _MenuServiceFailure

        for stored_item in page:
            converted_item = item_converter(stored_item, location_id)
            if converted_item is not None:
                items.append(converted_item)

        last_key = response.get("LastEvaluatedKey")
        if last_key is None:
            return items
        if (
            not isinstance(last_key, dict)
            or not last_key
            or any(last_key == seen_key for seen_key in seen_last_keys)
        ):
            raise _MenuServiceFailure

        seen_last_keys.append(last_key)
        request["ExclusiveStartKey"] = last_key


def _categories_row(location_id):
    response = table(MENU_TABLE_NAME).get_item(
        Key=menu.categories_key(location_id), ConsistentRead=True
    )
    if not isinstance(response, dict):
        raise _MenuServiceFailure
    return response.get("Item")


def _categories_view(row):
    try:
        return menu.categories_view(row)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise _MenuServiceFailure from None


def _public_category(category):
    """The guest shape: description and availability always, never ``serving``."""
    return {
        **{field: value for field, value in category.items() if field != "serving"},
        "description": category.get("description"),
        "availability": menu.availability(category.get("serving")),
    }


def _public_menu(location_id, timezone_name, include_unavailable):
    row = _categories_row(location_id)
    categories = [_public_category(c) for c in _categories_view(row)["categories"]]
    convert = partial(
        _public_item,
        categories_row=row,
        now=datetime.now(timezone.utc),
        timezone_name=timezone_name,
        include_unavailable=include_unavailable,
    )
    return {"items": _query_items(location_id, convert), "categories": categories}


def _list_management_items(location_id):
    return _query_items(location_id, _management_item)


def _get_management_item(location_id, menu_item_id):
    response = table(MENU_TABLE_NAME).get_item(
        Key={
            "PK": f"LOCATION#{location_id}",
            "SK": f"MENU#{menu_item_id}",
        },
        ConsistentRead=True,
    )
    if not isinstance(response, dict):
        raise _MenuServiceFailure

    item = response.get("Item")
    if item is None:
        return None
    if not isinstance(item, dict):
        raise _MenuServiceFailure
    return _management_item(item, location_id, menu_item_id)


def _handle_public(event):
    if _request_method(event) != "GET":
        return _menu_response(
            HTTPStatus.METHOD_NOT_ALLOWED.value,
            {"error": "method not allowed"},
            headers={"Allow": "GET"},
        )

    try:
        location_id = _path_value(event, "locationId")
    except ValueError as exc:
        return _menu_error(HTTPStatus.BAD_REQUEST.value, str(exc))

    query = event.get("queryStringParameters") or {}
    include_unavailable = query.get("includeUnavailable") == "true"

    try:
        ctx = tenant.for_public(location_id)
        body = _public_menu(location_id, ctx.location.get("timezone"), include_unavailable)
    except tenant.TenantError as exc:
        return exc.response()
    except (BotoCoreError, ClientError, _MenuServiceFailure):
        return _menu_error(
            HTTPStatus.SERVICE_UNAVAILABLE.value,
            "menu service unavailable",
        )

    return _menu_response(HTTPStatus.OK.value, body)


def _handle_protected(event):
    try:
        get_claims(event)
        get_sub(event).strip()
    except Unauthorized as exc:
        return _menu_error(HTTPStatus.UNAUTHORIZED.value, str(exc))

    try:
        tenant.for_jwt(event)
        location_id = _path_value(event, "locationId")
        tenant.for_jwt(event, location_id=location_id)
    except tenant.TenantError as exc:
        return exc.response()
    except ValueError as exc:
        return _menu_error(HTTPStatus.BAD_REQUEST.value, str(exc))
    except (BotoCoreError, ClientError):
        return _menu_error(
            HTTPStatus.SERVICE_UNAVAILABLE.value,
            "menu service unavailable",
        )

    proxy_path = event["pathParameters"].get("proxy")
    route = _match_protected_route(proxy_path)
    if route is None:
        return _menu_error(HTTPStatus.NOT_FOUND.value, "not found")

    if _request_method(event) != "GET":
        return _menu_response(
            HTTPStatus.METHOD_NOT_ALLOWED.value,
            {"error": "method not allowed"},
            headers={"Allow": "GET"},
        )

    route_name, raw_menu_item_id = route
    try:
        if route_name == "collection":
            return _menu_response(
                HTTPStatus.OK.value,
                {"items": _list_management_items(location_id)},
            )
        if route_name == "categories":
            return _menu_response(HTTPStatus.OK.value, _categories_view(_categories_row(location_id)))

        menu_item_id = _path_value(
            {
                "pathParameters": {
                    "menuItemId": raw_menu_item_id,
                }
            },
            "menuItemId",
        )
        item = _get_management_item(location_id, menu_item_id)
        if item is None:
            return _menu_error(
                HTTPStatus.NOT_FOUND.value,
                "menu item not found",
            )
        return _menu_response(HTTPStatus.OK.value, item)
    except ValueError as exc:
        return _menu_error(HTTPStatus.BAD_REQUEST.value, str(exc))
    except _MenuConflict as exc:
        return _menu_error(HTTPStatus.CONFLICT.value, str(exc))
    except (BotoCoreError, ClientError, _MenuServiceFailure):
        return _menu_error(
            HTTPStatus.SERVICE_UNAVAILABLE.value,
            "menu service unavailable",
        )


# Booqy Console's dev twin seeder may call this as the twin's owner (dev only,
# shared/console_invoke.py); everything else is API Gateway as before.
@super_access.guard
@console_invoke.dev_twin_entry
def handler(event, context):
    if _has_proxy_path(event):
        return _handle_protected(event)
    return _handle_public(event)
