"""get-availability.

TRIGGER:
    API Gateway -- GET /locations/{locationId}/availability -- Auth: NONE

PURPOSE:
    Publicly returns bookable local-time slots and their currently available
    tables for one location and ``?date=YYYY-MM-DD``. ``?partySize=N`` is
    the online guest view: each slot's ``options`` are the tables and
    restaurant-defined table combinations that party may book online, and
    a day without online booking has no slots. ``day`` describes a special
    day (closed, special hours, no online booking) when the date has one, and
    ``closedTimes`` lists the start times that are fully booked online
    (special day kind `closed_hours`); ``?staff=true`` (the admin's booking
    flows) and the walk-in views ignore those periods. Each slot includes the
    layout version effective at that instant, including across a scheduled
    current-to-pending layout cutover. The implementation cross-references
    business hours, published layouts, and both reservation and manual Slot
    Occupancy holds. Slot starts are limited to local dates from today through today + 21
    (whole days). This route
    intentionally has no JWT check because customers do not have Cognito
    accounts.

    Multi-tenant (shared/tenant.py): the location decides the tenant. An
    unknown location, an inactive (suspended/offboarded) tenant, or a tenant
    without the "reservations" feature answers 404 - nothing is bookable.
    A new restaurant that has not accepted the DPA is 404 for guests, but
    its own staff (Cognito access token in Authorization, checked with
    GetUser in shared/staff_token.py) still get availability in admin.

ENV_VARS:
    ENVIRONMENT -- "dev" or "prod"
    LOCATION_TABLE_NAME -- Business hours / booking rules
    SLOT_OCCUPANCY_TABLE_NAME -- Reservation/manual holds to exclude
    PUBLISHED_LAYOUT_SNAPSHOT_TABLE_NAME -- Active tables and seat counts

AWS RESOURCE ACCESS:
    Read-only (Scan, GetItem, Query) on Location, Slot Occupancy, and
    Published Layout Snapshot.

Full details: docs/LAMBDA_REFERENCE.md
"""
import os
import re
from datetime import date, datetime, timezone
from http import HTTPStatus

from botocore.exceptions import BotoCoreError, ClientError

from shared import availability as engine
from shared import staff_token, tenant
from shared.availability import (  # noqa: F401 - re-exported for tests
    _DATE_PATTERN,
    _QUERY_FIELDS,
    _MAX_IDENTIFIER_LENGTH,
    _TENANT_ID,
    _AvailabilityConflict,
    _AvailabilityServiceFailure,
    _activation_token,
    _active_tables,
    _candidate_slots,
    _layout_slots,
    _public_availability,
    _query_occupancies,
    _read_location,
    _schedule_name,
    _validate_activation_state,
)
from shared.responses import json_response

_OPTIONAL_QUERY_FIELDS = frozenset({"walkIn", "partySize", "staff"})
_PARTY_SIZE = re.compile(r"[1-9][0-9]?")

# Fail fast on a misconfigured function (the engine reads these per call).
ENVIRONMENT = os.environ["ENVIRONMENT"]
LOCATION_TABLE_NAME = os.environ["LOCATION_TABLE_NAME"]
SLOT_OCCUPANCY_TABLE_NAME = os.environ["SLOT_OCCUPANCY_TABLE_NAME"]
PUBLISHED_LAYOUT_SNAPSHOT_TABLE_NAME = os.environ[
    "PUBLISHED_LAYOUT_SNAPSHOT_TABLE_NAME"
]


def _availability_response(status_code, body, *, headers=None):
    return json_response(
        status_code,
        body,
        headers={
            "Cache-Control": "no-store",
            **(headers or {}),
        },
    )


def _availability_error(status_code, message):
    return _availability_response(status_code, {"error": message})


def _utc_now():
    return datetime.now(timezone.utc)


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


def _location_id(event):
    path_parameters = event.get("pathParameters")
    if not isinstance(path_parameters, dict):
        path_parameters = {}
    value = path_parameters.get("locationId")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("locationId is required")
    value = value.strip()
    if len(value) > _MAX_IDENTIFIER_LENGTH or "#" in value:
        raise ValueError("locationId is invalid")
    return value


def _requested_date(event):
    query = event.get("queryStringParameters")
    if query is None:
        query = {}
    if not isinstance(query, dict):
        raise ValueError("query parameters must be an object")

    missing_fields = sorted(_QUERY_FIELDS - set(query))
    if missing_fields:
        raise ValueError(
            f"missing required query parameters: {', '.join(missing_fields)}"
        )

    unsupported_fields = sorted(set(query) - _QUERY_FIELDS - _OPTIONAL_QUERY_FIELDS)
    if unsupported_fields:
        raise ValueError(
            f"unsupported query parameters: {', '.join(unsupported_fields)}"
        )

    value = query["date"]
    if not isinstance(value, str) or _DATE_PATTERN.fullmatch(value) is None:
        raise ValueError("date must use YYYY-MM-DD")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError("date must be a real calendar date") from None
    if parsed.isoformat() != value:
        raise ValueError("date must use YYYY-MM-DD")
    return value


def _walk_in(event):
    """?walkIn=true - the staff drop-in view: one slot, starting now (rounded
    down to 5 minutes), whatever the opening hours (free tables only - nothing
    about guests).
    ?walkIn=running keeps the older staff list for the waitlist and for moving
    a seated walk-in: it also has the running slot and the ones inside the
    lead time. Returns False, "dropIn" or "running"."""
    value = (event.get("queryStringParameters") or {}).get("walkIn")
    if value is None:
        return False
    if value == "running":
        return "running"
    if value not in ("true", "1"):
        raise ValueError("walkIn must be true or running")
    return "dropIn"


def _party_size(event):
    """?partySize=N - the online guest view: only the tables and table
    combinations that party may book online (shared/booking_rules.py)."""
    value = (event.get("queryStringParameters") or {}).get("partySize")
    if value is None:
        return None
    if not isinstance(value, str) or not _PARTY_SIZE.fullmatch(value) or int(value) > 50:
        raise ValueError("partySize must be a whole number between 1 and 50")
    return int(value)


def _staff_view(event):
    """?staff=true - the staff view: fully booked periods (special day kind
    `closed_hours`) do not apply. Public like the rest of the route: it only
    changes what is listed, the booking routes enforce the rule themselves."""
    value = (event.get("queryStringParameters") or {}).get("staff")
    if value is None:
        return False
    if value != "true":
        raise ValueError("staff must be true")
    return True


def _request_details(event):
    details = {
        "locationId": _location_id(event),
        "date": _requested_date(event),
    }
    walk_in = _walk_in(event)
    party_size = _party_size(event)
    if _staff_view(event):
        details["staff"] = True
    if walk_in and party_size is not None:
        raise ValueError("walkIn and partySize can't be combined")
    if walk_in:
        details["walkIn"] = walk_in
    if party_size is not None:
        details["partySize"] = party_size
    return details


def _availability_from_occupancy(context):
    occupancies = []
    if context["slots"] and context["tables"]:
        occupancies = _query_occupancies(
            context["locationId"],
            context["date"],
        )
    return _availability_response(
        HTTPStatus.OK.value,
        _public_availability(context, occupancies, party_size=context.get("partySize")),
    )


def _handle_availability(details):
    location = _read_location(details["locationId"])
    if location is None:
        return _availability_error(
            HTTPStatus.NOT_FOUND.value,
            "location not found",
        )

    now = _utc_now()
    if details.get("walkIn") == "dropIn":
        # The drop-in view: one slot starting now, with the tables free
        # until its end (shared/availability.py walk_in_context).
        walk_in = engine.walk_in_context(
            details["locationId"], details["date"], now, location=location)
        return _availability_from_occupancy(walk_in)
    if details.get("walkIn") == "running":
        slots = engine.candidate_slots(details, location, now, include_started=True)
    else:
        slots = _candidate_slots(details, location, now)
    closed = []
    if not (details.get("walkIn") or details.get("staff")):
        # The online view (guest sites, the phone assistant); walk-ins are staff.
        slots, closed = engine.split_booked(details, location, slots)
    now = now.astimezone(timezone.utc)
    if slots:
        slots, active_tables = _layout_slots(
            details["locationId"],
            slots,
            now,
        )
    else:
        active_tables = []
    return _availability_from_occupancy(
        {
            "locationId": details["locationId"],
            "date": details["date"],
            "timezone": location["timezoneName"],
            "slots": slots,
            "tables": active_tables,
            **engine.location_rules(location, details["date"]),
            "partySize": details.get("partySize"),
            "closedTimes": closed,
        }
    )


def handler(event, context):
    if _request_method(event) != "GET":
        return _availability_response(
            HTTPStatus.METHOD_NOT_ALLOWED.value,
            {"error": "method not allowed"},
            headers={"Allow": "GET"},
        )

    try:
        details = _request_details(event)
        # Admin sends the staff token: their own restaurant is bookable in
        # admin before the DPA is accepted (the guest site stays gated).
        ctx = tenant.for_public(
            details["locationId"],
            feature="reservations",
            staff_tenant=lambda: staff_token.tenant_of(event),
        )
        _TENANT_ID.set(ctx.tenant_id)
        return _handle_availability(details)
    except tenant.TenantError as exc:
        if exc.status == HTTPStatus.NOT_FOUND.value:
            return _availability_error(
                HTTPStatus.NOT_FOUND.value,
                "location not found",
            )
        return exc.response()
    except ValueError as exc:
        return _availability_error(HTTPStatus.BAD_REQUEST.value, str(exc))
    except _AvailabilityConflict as exc:
        return _availability_error(HTTPStatus.CONFLICT.value, str(exc))
    except (BotoCoreError, ClientError, _AvailabilityServiceFailure):
        return _availability_error(
            HTTPStatus.SERVICE_UNAVAILABLE.value,
            "availability service unavailable",
        )
