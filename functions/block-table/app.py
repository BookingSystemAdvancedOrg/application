"""block-table

TRIGGER:
    API Gateway -- POST /locations/{locationId}/tables/{tableId}/block --
    Auth: JWT

PURPOSE:
    Lets authorized staff create or remove one manual hold for a canonical
    booking slot: a start on the clock's half hours, like every booking.
    The exact request body is ``date``, ``startTime``, and the
    desired ``blocked`` boolean. The slot end is derived from the booking
    time rule of the start (shared/booking_rules.py), like a booking's.
    Creation validates the table against the published layout effective
    for the complete slot and records that layout version.
    A manual hold must never overwrite or delete a real reservation hold.

    Multi-tenant (shared/tenant.py): the caller's tenant (token tenant_id)
    must be active with the "reservations" feature; the caller's profile
    must belong to that tenant; the location is read under the tenant's key,
    so another tenant's location answers 404. Staff only on their assigned
    location.

ENV_VARS:
    ENVIRONMENT -- "dev" or "prod"
    LOCATION_TABLE_NAME -- Location timezone, hours, and booking time rules
    USER_TABLE_NAME -- Caller role, status, and assigned location
    SLOT_OCCUPANCY_TABLE_NAME -- Manual hold storage
    PUBLISHED_LAYOUT_SNAPSHOT_TABLE_NAME -- Slot-effective layout/table
        validation

AWS RESOURCE ACCESS:
    Read-only on Location, User, and Published Layout Snapshot; full
    dynamodb:* on Slot Occupancy.

Full details: docs/LAMBDA_REFERENCE.md
"""

import base64
import binascii
import contextvars
import hashlib
import json
import os
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from http import HTTPStatus
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError

from shared import booking_rules, dynamo, tenant
from shared import reservations as r
from shared.availability import (
    SLOT_STEP_MINUTES,
    _live_occupancies,
    booking_instants,
    layout_cutover_floor,
)
from shared.auth import (
    Unauthorized,
    get_claims,
    get_sub,
)
from shared.dynamo import table
from shared.responses import json_response
from shared import super_context
from shared import super_access

ENVIRONMENT = os.environ["ENVIRONMENT"]
LOCATION_TABLE_NAME = os.environ["LOCATION_TABLE_NAME"]
USER_TABLE_NAME = os.environ["USER_TABLE_NAME"]
SLOT_OCCUPANCY_TABLE_NAME = os.environ["SLOT_OCCUPANCY_TABLE_NAME"]
PUBLISHED_LAYOUT_SNAPSHOT_TABLE_NAME = os.environ[
    "PUBLISHED_LAYOUT_SNAPSHOT_TABLE_NAME"
]

_ALLOWED_GROUPS = ("staff_user", "owner_user")
# Profile role values per group ("staff" is the admin app's, "staff_user"
# the spec's - both mean staff).
_GROUP_TO_ROLES = {
    "staff_user": ("staff", "staff_user"),
    "owner_user": ("owner_user",),
}
# The tenant of the request being handled (set by the handler from the token).
_TENANT_ID = contextvars.ContextVar("tenant_id")
_REQUEST_FIELDS = frozenset({"date", "startTime", "blocked"})
_DATE_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_TIME_PATTERN = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d\Z")
_MANUAL_ID_PATTERN = re.compile(
    r"MANUAL_BLOCK#[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-"
    r"[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z"
)
_MAX_IDENTIFIER_LENGTH = 128
_WEEKDAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)
_ACTIVATION_STATE_SK = "LAYOUT#ACTIVATION"
_ACTIVATION_STATE_TYPE = "layoutActivationState"
_SCHEDULE_NAME_PREFIX = "expire-layout-version-"
_SCHEDULE_GROUP = "default"
_SCHEDULING = "scheduling"
# A 'scheduling' intent still unstaged this long after its cutover is
# abandoned: expire-layout-version stops recovering it 10 minutes after the
# cutover, so nothing activates it until the owner resumes it with a new
# cutover. The current layout keeps serving instead of every request failing.
_ABANDONED_SCHEDULING_AFTER = timedelta(minutes=15)
_SCHEDULED = "scheduled"
_PENDING_TARGET_PREVIOUS_LIFECYCLE = (
    "pendingTargetPreviousLifecycle"
)
_LIFECYCLE_FIELDS = frozenset(
    {"effectiveFrom", "effectiveTo", "expiresAt"}
)
_PENDING_STATE_FIELDS = frozenset(
    {
        "pendingVersion",
        "pendingStatus",
        "activationToken",
        "cutoverAt",
        "scheduleName",
        "scheduleArn",
        _PENDING_TARGET_PREVIOUS_LIFECYCLE,
    }
)
_ARCHIVE_FIELDS = frozenset({"archivedBy", "archivedAt"})
_ENVIRONMENTS = frozenset({"dev", "prod"})
_MANUAL_SOURCE = "manual_block"
_SNAPSHOT_REQUIRED_FIELDS = frozenset(
    {
        "PK",
        "SK",
        "version",
        "label",
        "isCurrent",
        "effectiveFrom",
        "effectiveTo",
        "expiresAt",
        "elements",
        "validPositions",
        "createdBy",
        "createdAt",
        "updatedBy",
        "updatedAt",
    }
)
_GEOMETRY_FIELDS = (
    "x",
    "y",
    "z",
    "width",
    "height",
    "depth",
    "rotationY",
)
_DIMENSION_FIELDS = frozenset({"width", "height", "depth"})
_ELEMENT_TYPES = frozenset(
    {
        "floor",
        "floorArea",
        "wall",
        "door",
        "window",
        "table",
        "cashRegister",
    }
)
_TABLE_SHAPES = frozenset({"rect", "round"})
_DOOR_KINDS = frozenset({"entrance", "kitchen"})
_LABELLED_ELEMENT_TYPES = frozenset({"table", "cashRegister"})
_VARIANT_FIELDS = frozenset(
    {
        "name",
        "level",
        "floorId",
        "shape",
        "seats",
        "zone",
        "label",
        "wallId",
        "kind",
    }
)
_AMBIGUOUS_DYNAMO_CODES = {
    "InternalFailure",
    "InternalServerError",
    "RequestTimeout",
    "RequestTimeoutException",
    "ServiceUnavailable",
}


class _ForbiddenAction(Exception):
    """The authenticated caller cannot act on the requested location."""


class _BlockServiceFailure(Exception):
    """An AWS dependency returned an unusable result."""


class _BlockConflict(Exception):
    """Stored state is inconsistent or conflicts with the requested hold."""


def _block_response(status_code, body, *, headers=None):
    return json_response(
        status_code,
        body,
        headers={
            "Cache-Control": "no-store",
            **(headers or {}),
        },
    )


def _block_error(status_code, message):
    return _block_response(status_code, {"error": message})


def _empty_response(status_code):
    return {
        "statusCode": status_code,
        "headers": {"Cache-Control": "no-store"},
        "body": "",
    }


def _utc_now():
    return datetime.now(timezone.utc)


def _isoformat(value):
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _stored_string(source, field, *, max_length=_MAX_IDENTIFIER_LENGTH):
    value = source.get(field)
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > max_length
    ):
        raise ValueError
    return value


def _canonical_number(value, *, positive=False, integer=False):
    if (
        isinstance(value, bool)
        or not isinstance(value, Decimal)
        or not value.is_finite()
    ):
        raise ValueError

    sign, raw_digits, exponent = value.as_tuple()
    digits = list(raw_digits)
    while len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        exponent += 1

    if not any(digits):
        normalized = Decimal(0)
    else:
        normalized = Decimal((sign, tuple(digits), exponent))
        if (
            len(digits) > 38
            or normalized.adjusted() > 125
            or normalized.adjusted() < -130
        ):
            raise ValueError

    if positive and normalized <= 0:
        raise ValueError
    if integer and normalized != normalized.to_integral_value():
        raise ValueError
    return normalized


def _parse_utc_timestamp(value, *, nullable=False):
    if nullable and value is None:
        return None
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
    ):
        raise ValueError
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (OverflowError, ValueError):
        raise ValueError from None
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise ValueError
    return parsed.astimezone(timezone.utc)


def _minute_of_day(value):
    return int(value[:2]) * 60 + int(value[3:])


def _validate_business_hours(value):
    if not isinstance(value, dict) or set(value) != set(_WEEKDAYS):
        raise ValueError

    for day in _WEEKDAYS:
        intervals = value[day]
        if not isinstance(intervals, list):
            raise ValueError

        previous_close = None
        for interval in intervals:
            if not isinstance(interval, dict) or set(interval) != {
                "opensAt",
                "closesAt",
            }:
                raise ValueError
            opens_at = interval.get("opensAt")
            closes_at = interval.get("closesAt")
            if (
                not isinstance(opens_at, str)
                or _TIME_PATTERN.fullmatch(opens_at) is None
                or not isinstance(closes_at, str)
                or _TIME_PATTERN.fullmatch(closes_at) is None
                or opens_at == closes_at
                or previous_close is not None
                and previous_close > opens_at
            ):
                raise ValueError
            # past midnight (closes before it opens) only as the last interval
            previous_close = booking_rules.end_on_day(interval)
    return value


def _location_key(location_id):
    return tenant.location_key(_TENANT_ID.get(), location_id)


def _validate_location(item, location_id):
    expected_key = _location_key(location_id)
    if (
        item.get("PK") != expected_key["PK"]
        or item.get("SK") != expected_key["SK"]
        or item.get("locationId") != location_id
    ):
        raise _BlockConflict("location record is inconsistent")

    try:
        _stored_string(item, "name")
        _stored_string(item, "address")
        timezone_name = _stored_string(item, "timezone")
        try:
            location_timezone = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError:
            raise ValueError from None
        business_hours = _validate_business_hours(item.get("businessHours"))
        duration_hours = _canonical_number(
            item.get("bookingDurationHours"),
            positive=True,
        )
        grace_period_hours = _canonical_number(
            item.get("gracePeriodHours")
        )
        if grace_period_hours < 0:
            raise ValueError
        _stored_string(item, "createdBy")
        _parse_utc_timestamp(item.get("createdAt"))

        present_audit = {"updatedBy", "updatedAt"} & set(item)
        if present_audit and present_audit != {"updatedBy", "updatedAt"}:
            raise ValueError
        if present_audit:
            _stored_string(item, "updatedBy")
            _parse_utc_timestamp(item.get("updatedAt"))

        duration_minutes = duration_hours * Decimal(60)
        if (
            duration_minutes != duration_minutes.to_integral_value()
            or duration_minutes < 1
            or duration_minutes >= 24 * 60
        ):
            raise ValueError
        special_days = booking_rules.validate_special_days(item.get("specialDays"))
        time_rules = booking_rules.validate_booking_time_rules(item.get("bookingTimeRules"))
    except (ArithmeticError, TypeError, ValueError):
        raise _BlockConflict("location record is inconsistent") from None

    return {
        "item": item,
        "businessHours": business_hours,
        "durationMinutes": int(duration_minutes),
        "bookingTimeRules": time_rules,
        "timezone": location_timezone,
        "specialDays": booking_rules.special_days_by_date(special_days),
    }


def _read_location(location_id):
    response = table(LOCATION_TABLE_NAME).get_item(
        Key=_location_key(location_id),
        ConsistentRead=True,
    )
    if not isinstance(response, dict):
        raise _BlockServiceFailure
    item = response.get("Item")
    if item is None:
        return None
    if not isinstance(item, dict):
        raise _BlockServiceFailure
    return _validate_location(item, location_id)


def _slot_details(request_details, location, now):
    if (
        not isinstance(now, datetime)
        or now.tzinfo is None
        or now.utcoffset() is None
    ):
        raise _BlockServiceFailure
    now = now.astimezone(timezone.utc)

    requested_date = date.fromisoformat(request_details["date"])
    start_minute = _minute_of_day(request_details["startTime"])
    # The same length a booking starting then gets (shared/booking_rules.py).
    duration_minutes = booking_rules.resolve_booking_rule(
        location["bookingTimeRules"], location["durationMinutes"], requested_date, start_minute,
    )["durationMinutes"]
    end_minute = start_minute + duration_minutes

    canonical = False
    # A closed day has no slots to block; special hours replace the weekday's;
    # hours past midnight count from 00:00 on the next date.
    for opens_at, closes_at in booking_rules.date_spans(
            location["businessHours"], location.get("specialDays") or {}, requested_date):
        # The same start times guests and staff book: the clock's half
        # hours (shared/availability.py).
        if (
            start_minute >= opens_at
            and end_minute <= closes_at
            and start_minute % SLOT_STEP_MINUTES == 0
        ):
            canonical = True
            break
    if not canonical:
        raise ValueError("requested slot is outside the booking schedule")
    # To midnight is stored as 23:59, as for a booking.
    if end_minute == 24 * 60:
        end_minute -= 1
    start_utc, end_utc = booking_instants(location, request_details["date"], start_minute, end_minute)
    if start_utc <= now:
        raise ValueError("requested slot must be in the future")

    end_time = f"{end_minute // 60 % 24:02d}:{end_minute % 60:02d}"
    location_id = request_details["locationId"]
    table_id = request_details["tableId"]
    # One row, or two for a block that runs past midnight (shared/reservations.py slot_rows).
    rows = sorted(r.slot_rows(request_details["date"], request_details["startTime"], end_time, [table_id]))
    keys = [r.slot_key(location_id, *row) for row in rows]
    slot = {
        **keys[0],
        "date": request_details["date"],
        "startTime": request_details["startTime"],
        "endTime": end_time,
        "tableId": table_id,
        "ttl": int(end_utc.timestamp()),
        "startUtc": start_utc,
        "endUtc": end_utc,
    }
    if len(keys) > 1:
        slot["otherRow"] = keys[1]["SK"]
        slot["midnightUtc"] = booking_instants(location, rows[1][0], 0, 1)[0]
    return slot


def _positive_integer(value):
    return int(_canonical_number(value, positive=True, integer=True))


def _activation_state_key(location_id):
    return {
        "PK": f"LOCATION#{location_id}",
        "SK": _ACTIVATION_STATE_SK,
    }


def _read_snapshot_item(snapshot_table, key):
    response = snapshot_table.get_item(Key=key, ConsistentRead=True)
    if not isinstance(response, dict):
        raise _BlockServiceFailure
    item = response.get("Item")
    if item is not None and not isinstance(item, dict):
        raise _BlockServiceFailure
    return item


def _schedule_name(activation_token):
    suffix_length = 64 - len(_SCHEDULE_NAME_PREFIX)
    return f"{_SCHEDULE_NAME_PREFIX}{activation_token[:suffix_length]}"


def _activation_token(
    location_id,
    current_version,
    pending_version,
    revision,
    cutover_at,
):
    identity = json.dumps(
        {
            "environment": ENVIRONMENT,
            "snapshotTable": PUBLISHED_LAYOUT_SNAPSHOT_TABLE_NAME,
            "locationId": location_id,
            "currentVersion": current_version,
            "pendingVersion": pending_version,
            "revision": revision,
            "cutoverAt": cutover_at,
        },
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _pending_target_previous_lifecycle(state):
    if _PENDING_TARGET_PREVIOUS_LIFECYCLE not in state:
        return None

    lifecycle = state.get(_PENDING_TARGET_PREVIOUS_LIFECYCLE)
    if (
        not isinstance(lifecycle, dict)
        or set(lifecycle) != _LIFECYCLE_FIELDS
    ):
        raise ValueError
    for field in _LIFECYCLE_FIELDS:
        _parse_utc_timestamp(lifecycle.get(field), nullable=True)
    return lifecycle


def _validate_activation_state(state, location_id):
    if (
        state.get("PK") != f"LOCATION#{location_id}"
        or state.get("SK") != _ACTIVATION_STATE_SK
        or state.get("recordType") != _ACTIVATION_STATE_TYPE
    ):
        raise _BlockConflict("layout activation state is inconsistent")
    try:
        current_version = _positive_integer(state.get("currentVersion"))
        revision = _positive_integer(state.get("revision"))
        updated_by = _stored_string(state, "updatedBy")
        updated_at = state.get("updatedAt")
        _parse_utc_timestamp(updated_at)
    except (ArithmeticError, TypeError, ValueError):
        raise _BlockConflict(
            "layout activation state is inconsistent"
        ) from None

    present_pending_fields = set(state) & (
        _PENDING_STATE_FIELDS
        - {_PENDING_TARGET_PREVIOUS_LIFECYCLE}
    )
    if not present_pending_fields:
        return {
            "currentVersion": current_version,
            "revision": revision,
            "updatedBy": updated_by,
            "updatedAt": updated_at,
            "pending": None,
        }

    required_pending_fields = _PENDING_STATE_FIELDS - {
        "scheduleArn",
        _PENDING_TARGET_PREVIOUS_LIFECYCLE,
    }
    if not required_pending_fields.issubset(state):
        raise _BlockConflict("layout activation state is inconsistent")
    if ENVIRONMENT not in _ENVIRONMENTS:
        raise _BlockServiceFailure

    try:
        pending_version = _positive_integer(state.get("pendingVersion"))
        if pending_version == current_version:
            raise ValueError

        pending_status = _stored_string(state, "pendingStatus")
        if pending_status not in {_SCHEDULING, _SCHEDULED}:
            raise ValueError

        activation_token = _stored_string(state, "activationToken")
        if len(activation_token) != 64 or any(
            value not in "0123456789abcdef" for value in activation_token
        ):
            raise ValueError

        cutover_at = state.get("cutoverAt")
        parsed_cutover = _parse_utc_timestamp(cutover_at)
        if parsed_cutover.second != 0 or parsed_cutover.microsecond != 0:
            raise ValueError

        operation_revision = (
            revision if pending_status == _SCHEDULING else revision - 1
        )
        if operation_revision <= 0 or activation_token != _activation_token(
            location_id,
            current_version,
            pending_version,
            operation_revision,
            cutover_at,
        ):
            raise ValueError

        schedule_name = _stored_string(
            state,
            "scheduleName",
            max_length=64,
        )
        if schedule_name != _schedule_name(activation_token):
            raise ValueError

        schedule_arn = None
        if "scheduleArn" in state:
            schedule_arn = _stored_string(
                state,
                "scheduleArn",
                max_length=2048,
            )
        if pending_status == _SCHEDULING:
            if "scheduleArn" in state:
                raise ValueError
        elif (
            schedule_arn is None
            or ":scheduler:" not in schedule_arn
            or not schedule_arn.endswith(
                f":schedule/{_SCHEDULE_GROUP}/{schedule_name}"
            )
        ):
            raise ValueError
        target_previous_lifecycle = (
            _pending_target_previous_lifecycle(state)
        )
    except (ArithmeticError, TypeError, ValueError):
        raise _BlockConflict(
            "layout activation state is inconsistent"
        ) from None

    return {
        "currentVersion": current_version,
        "revision": revision,
        "updatedBy": updated_by,
        "updatedAt": updated_at,
        "pending": {
            "version": pending_version,
            "status": pending_status,
            "activationToken": activation_token,
            "cutoverAt": cutover_at,
            "parsedCutover": parsed_cutover,
            "scheduleName": schedule_name,
            "scheduleArn": schedule_arn,
            "targetPreviousLifecycle": target_previous_lifecycle,
        },
    }


def _validate_layout_element(element):
    if not isinstance(element, dict):
        raise ValueError

    element_id = _stored_string(element, "elementId")
    element_type = element.get("type")
    if element_type not in _ELEMENT_TYPES:
        raise ValueError

    allowed_variant_fields = set()
    if element_type == "floor":
        allowed_variant_fields.update({"name", "level"})
    else:
        allowed_variant_fields.add("floorId")

    if element_type in {"door", "window"}:
        allowed_variant_fields.add("wallId")
        if element_type == "door":
            allowed_variant_fields.add("kind")
    elif element_type == "table":
        allowed_variant_fields.update({"shape", "seats", "zone"})
    if element_type in _LABELLED_ELEMENT_TYPES:
        allowed_variant_fields.add("label")
    if (set(element) & _VARIANT_FIELDS) - allowed_variant_fields:
        raise ValueError

    for field in _GEOMETRY_FIELDS:
        _canonical_number(
            element.get(field),
            positive=field in _DIMENSION_FIELDS,
        )

    floor_id = None
    if element_type == "floor":
        _stored_string(element, "name")
        _canonical_number(element.get("level"), integer=True)
    elif "floorId" in element:
        floor_id = _stored_string(element, "floorId")

    if element_type in {"door", "window"}:
        _stored_string(element, "wallId")
        if element_type == "door" and "kind" in element:
            kind = element.get("kind")
            if not isinstance(kind, str) or kind not in _DOOR_KINDS:
                raise ValueError
    elif element_type == "table":
        if element.get("shape") not in _TABLE_SHAPES:
            raise ValueError
        _canonical_number(element.get("seats"), positive=True, integer=True)
        _stored_string(element, "zone")

    if element_type in _LABELLED_ELEMENT_TYPES and "label" in element:
        _stored_string(element, "label")

    _stored_string(element, "updatedBy")
    _parse_utc_timestamp(element.get("updatedAt"))
    return {
        "elementId": element_id,
        "type": element_type,
        **({"floorId": floor_id} if floor_id is not None else {}),
    }


def _validate_floor_relationships(elements):
    floor_ids = {
        element["elementId"]
        for element in elements
        if element["type"] == "floor"
    }

    for element in elements:
        if element["type"] == "floor":
            continue

        floor_id = element.get("floorId")
        if floor_ids:
            if floor_id not in floor_ids:
                raise ValueError
        elif floor_id is not None:
            raise ValueError


def _validate_layout_snapshot(snapshot, location_id, version):
    if (
        not isinstance(snapshot, dict)
        or not _SNAPSHOT_REQUIRED_FIELDS.issubset(snapshot)
    ):
        raise _BlockConflict("published layout record is inconsistent")
    try:
        stored_version = _positive_integer(snapshot.get("version"))
        if (
            stored_version != version
            or snapshot.get("PK") != f"LOCATION#{location_id}"
            or snapshot.get("SK") != f"LAYOUT#v{version}"
            or not isinstance(snapshot.get("isCurrent"), bool)
        ):
            raise ValueError

        _stored_string(snapshot, "label")
        effective_from = _parse_utc_timestamp(
            snapshot.get("effectiveFrom"),
            nullable=True,
        )
        if snapshot["isCurrent"] and effective_from is None:
            raise ValueError
        effective_to = _parse_utc_timestamp(
            snapshot.get("effectiveTo"),
            nullable=True,
        )
        expires_at = _parse_utc_timestamp(
            snapshot.get("expiresAt"),
            nullable=True,
        )

        elements = snapshot.get("elements")
        if not isinstance(elements, list) or snapshot.get("validPositions") != []:
            raise ValueError
        seen_ids = set()
        validated_elements = []
        table_ids = set()
        for element in elements:
            validated_element = _validate_layout_element(element)
            element_id = validated_element["elementId"]
            if element_id in seen_ids:
                raise ValueError
            seen_ids.add(element_id)
            validated_elements.append(validated_element)
            if validated_element["type"] == "table":
                table_ids.add(element_id)
        _validate_floor_relationships(validated_elements)

        _stored_string(snapshot, "createdBy")
        created_at = _parse_utc_timestamp(snapshot.get("createdAt"))
        _stored_string(snapshot, "updatedBy")
        _parse_utc_timestamp(snapshot.get("updatedAt"))

        present_archive_fields = set(snapshot) & _ARCHIVE_FIELDS
        if present_archive_fields and present_archive_fields != _ARCHIVE_FIELDS:
            raise ValueError
        archived = bool(present_archive_fields)
        if archived:
            _stored_string(snapshot, "archivedBy")
            _parse_utc_timestamp(snapshot.get("archivedAt"))
    except (ArithmeticError, TypeError, ValueError):
        raise _BlockConflict(
            "published layout record is inconsistent"
        ) from None

    return {
        "isCurrent": snapshot["isCurrent"],
        "effectiveFrom": effective_from,
        "effectiveFromValue": snapshot.get("effectiveFrom"),
        "effectiveTo": effective_to,
        "effectiveToValue": snapshot.get("effectiveTo"),
        "expiresAt": expires_at,
        "expiresAtValue": snapshot.get("expiresAt"),
        "createdAt": created_at,
        "archived": archived,
        "tableIds": table_ids,
    }


def _validate_current_snapshot(snapshot, location_id, state, now):
    details = _validate_layout_snapshot(
        snapshot,
        location_id,
        state["currentVersion"],
    )
    pending = state["pending"]
    inconsistent_lifecycle = (
        details["isCurrent"] is not True
        or details["archived"]
        or details["effectiveFrom"] > now
    )
    if pending is None or pending["status"] == _SCHEDULING:
        inconsistent_lifecycle = inconsistent_lifecycle or (
            details["effectiveTo"] is not None
            or details["expiresAt"] is not None
        )
    else:
        inconsistent_lifecycle = inconsistent_lifecycle or (
            details["effectiveToValue"] != pending["cutoverAt"]
            or details["expiresAtValue"] != pending["cutoverAt"]
        )
    if inconsistent_lifecycle:
        raise _BlockConflict("published layout record is inconsistent")
    return details


def _validate_pending_snapshot(snapshot, location_id, state):
    pending = state["pending"]
    details = _validate_layout_snapshot(
        snapshot,
        location_id,
        pending["version"],
    )
    try:
        eligible_at = layout_cutover_floor(details["createdAt"])
    except OverflowError:
        raise _BlockConflict(
            "published layout record is inconsistent"
        ) from None
    if (
        details["isCurrent"] is not False
        or details["archived"]
        or details["effectiveFromValue"] != pending["cutoverAt"]
        or details["effectiveTo"] is not None
        or details["expiresAt"] is not None
        or pending["parsedCutover"] < eligible_at
    ):
        raise _BlockConflict("published layout record is inconsistent")
    return details


def _effective_table_layout(location_id, table_id, slot, now):
    snapshot_table = table(PUBLISHED_LAYOUT_SNAPSHOT_TABLE_NAME)
    for attempt in range(2):
        stored_state = _read_snapshot_item(
            snapshot_table,
            _activation_state_key(location_id),
        )
        if stored_state is None:
            confirmed_state = _read_snapshot_item(
                snapshot_table,
                _activation_state_key(location_id),
            )
            if confirmed_state is None:
                return None
            if attempt == 0:
                continue
            raise _BlockConflict("active layout changed; retry request")

        state = _validate_activation_state(stored_state, location_id)
        current_snapshot = _read_snapshot_item(
            snapshot_table,
            {
                "PK": f"LOCATION#{location_id}",
                "SK": f"LAYOUT#v{state['currentVersion']}",
            },
        )

        pending = state["pending"]
        pending_snapshot = None
        if (
            pending is not None
            and pending["status"] == _SCHEDULED
            and (slot["startUtc"] >= pending["parsedCutover"]
                 or slot.get("midnightUtc") == pending["parsedCutover"])
        ):
            pending_snapshot = _read_snapshot_item(
                snapshot_table,
                {
                    "PK": f"LOCATION#{location_id}",
                    "SK": f"LAYOUT#v{pending['version']}",
                },
            )

        stored_confirmation = _read_snapshot_item(
            snapshot_table,
            _activation_state_key(location_id),
        )
        confirmed_state = (
            _validate_activation_state(stored_confirmation, location_id)
            if stored_confirmation is not None
            else None
        )
        if confirmed_state != state:
            if attempt == 0:
                continue
            raise _BlockConflict("active layout changed; retry request")

        if (
            pending is not None
            and pending["status"] == _SCHEDULED
            and pending["parsedCutover"] <= now
        ):
            raise _BlockConflict(
                "layout activation cutover is overdue; retry request"
            )

        if current_snapshot is None:
            raise _BlockConflict("published layout record is inconsistent")
        current = _validate_current_snapshot(
            current_snapshot,
            location_id,
            state,
            now,
        )

        if pending is not None and pending["status"] == _SCHEDULING:
            abandoned = (
                pending["parsedCutover"] + _ABANDONED_SCHEDULING_AFTER <= now
            )
            if not abandoned and slot["endUtc"] > pending["parsedCutover"]:
                raise _BlockConflict(
                    "layout activation is still being scheduled; retry request"
                )
            return (
                state["currentVersion"]
                if table_id in current["tableIds"]
                else None
            )

        if pending is None:
            return (
                state["currentVersion"]
                if table_id in current["tableIds"]
                else None
            )

        cutover = pending["parsedCutover"]
        if slot["endUtc"] <= cutover:
            return (
                state["currentVersion"]
                if table_id in current["tableIds"]
                else None
            )
        over_midnight = slot.get("midnightUtc") == cutover
        if slot["startUtc"] < cutover and not over_midnight:
            raise _BlockConflict(
                "requested slot crosses a layout activation cutover"
            )
        if pending_snapshot is None:
            raise _BlockConflict("published layout record is inconsistent")
        target = _validate_pending_snapshot(
            pending_snapshot,
            location_id,
            state,
        )
        if table_id not in target["tableIds"]:
            return None
        if over_midnight:  # tonight's plan, on a table the next plan keeps
            return state["currentVersion"] if table_id in current["tableIds"] else None
        return pending["version"]
    raise _BlockConflict("active layout changed; retry request")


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


def _reject_json_constant(_value):
    raise ValueError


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
        body = json.loads(raw_body, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError):
        raise ValueError("request body must be valid JSON") from None

    if not isinstance(body, dict):
        raise ValueError("request body must be a JSON object")
    return body


def _request_body(event):
    body = _parse_json_body(event)
    missing_fields = sorted(_REQUEST_FIELDS - set(body))
    if missing_fields:
        raise ValueError(f"missing required fields: {', '.join(missing_fields)}")

    unsupported_fields = sorted(set(body) - _REQUEST_FIELDS)
    if unsupported_fields:
        raise ValueError(
            f"unsupported fields: {', '.join(unsupported_fields)}"
        )

    requested_date = body["date"]
    if (
        not isinstance(requested_date, str)
        or _DATE_PATTERN.fullmatch(requested_date) is None
    ):
        raise ValueError("date must use YYYY-MM-DD")
    try:
        parsed_date = date.fromisoformat(requested_date)
    except ValueError:
        raise ValueError("date must be a real calendar date") from None
    if parsed_date.isoformat() != requested_date:
        raise ValueError("date must use YYYY-MM-DD")

    start_time = body["startTime"]
    if (
        not isinstance(start_time, str)
        or _TIME_PATTERN.fullmatch(start_time) is None
    ):
        raise ValueError("startTime must use 24-hour HH:MM")

    blocked = body["blocked"]
    if not isinstance(blocked, bool):
        raise ValueError("blocked must be a boolean")

    return {
        "date": requested_date,
        "startTime": start_time,
        "blocked": blocked,
    }


def _path_identifier(event, field):
    path_parameters = event.get("pathParameters")
    if not isinstance(path_parameters, dict):
        path_parameters = {}
    value = path_parameters.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} is required")
    value = value.strip()
    if len(value) > _MAX_IDENTIFIER_LENGTH or "#" in value:
        raise ValueError(f"{field} is invalid")
    return value


def _request_details(event):
    return {
        "locationId": _path_identifier(event, "locationId"),
        "tableId": _path_identifier(event, "tableId"),
        **_request_body(event),
    }


def _caller_identity(event):
    get_claims(event)
    caller_sub = get_sub(event).strip()
    if len(caller_sub) > _MAX_IDENTIFIER_LENGTH or "#" in caller_sub:
        raise Unauthorized("JWT subject is invalid")

    ctx = tenant.for_jwt(event, feature="reservations", area=("bokningar", "layout"))
    _TENANT_ID.set(ctx.tenant_id)
    return caller_sub, ctx.role


def _read_user_profile(caller_sub):
    response = table(USER_TABLE_NAME).get_item(
        Key={"PK": f"USER#{caller_sub}", "SK": "PROFILE"},
        ConsistentRead=True,
    )
    if not isinstance(response, dict):
        raise _BlockServiceFailure
    profile = response.get("Item")
    if profile is None:
        raise _ForbiddenAction
    if not isinstance(profile, dict):
        raise _BlockServiceFailure
    return profile


def _authorize_location(caller_sub, caller_group, location_id):
    if super_context.active() is not None:     # no user profile: the location must be the restaurant's
        if not tenant.get_location(_TENANT_ID.get(), location_id):
            raise _ForbiddenAction
        return
    profile = _read_user_profile(caller_sub)
    if (
        profile.get("PK") != f"USER#{caller_sub}"
        or profile.get("SK") != "PROFILE"
        or profile.get("cognitoSub") != caller_sub
    ):
        raise _BlockServiceFailure
    if profile.get("tenantId") != _TENANT_ID.get():
        raise _ForbiddenAction

    status = profile.get("status")
    if status == "disabled":
        raise _ForbiddenAction
    if status != "active":
        raise _BlockServiceFailure

    if profile.get("role") not in _GROUP_TO_ROLES[caller_group]:
        raise _ForbiddenAction

    # Owners created by onboarding have no locationId attribute at all.
    assigned_location = profile.get("locationId", "")
    if not isinstance(assigned_location, str):
        raise _BlockServiceFailure
    if caller_group == "staff_user":
        if assigned_location != location_id:
            raise _ForbiddenAction
    elif assigned_location:
        raise _ForbiddenAction


def _new_manual_id():
    return f"MANUAL_BLOCK#{uuid.uuid4()}"


def _manual_item(slot, caller_sub, now, layout_version):
    return {
        "PK": slot["PK"],
        "SK": slot["SK"],
        "reservationId": _new_manual_id(),
        "source": _MANUAL_SOURCE,
        "layoutVersion": layout_version,
        "ttl": slot["ttl"],
        "createdBy": caller_sub,
        "createdAt": _isoformat(now),
        **({"otherRow": slot["otherRow"]} if "otherRow" in slot else {}),
    }


def _manual_rows(item):
    """The block's row, and its other half on the other side of midnight."""
    if "otherRow" not in item:
        return [item]
    return [item, {**item, "SK": item["otherRow"], "otherRow": item["SK"]}]


def _valid_occupancy_last_key(last_key, partition_key, prefix):
    return (
        isinstance(last_key, dict)
        and set(last_key) == {"PK", "SK"}
        and last_key.get("PK") == partition_key
        and isinstance(last_key.get("SK"), str)
        and last_key["SK"].startswith(prefix)
    )


def _query_occupancies(partition_key, prefix):
    occupancy_table = table(SLOT_OCCUPANCY_TABLE_NAME)
    request = {
        "KeyConditionExpression": (
            Key("PK").eq(partition_key) & Key("SK").begins_with(prefix)
        ),
        "ConsistentRead": True,
    }
    items = []
    seen_last_keys = []
    while True:
        response = occupancy_table.query(**request)
        if not isinstance(response, dict):
            raise _BlockServiceFailure
        page = response.get("Items")
        if not isinstance(page, list):
            raise _BlockServiceFailure
        items.extend(page)

        last_key = response.get("LastEvaluatedKey")
        if last_key is None:
            # A table hold whose 15 minutes ran out occupies nothing.
            return _live_occupancies(items, _utc_now().timestamp())
        if (
            not _valid_occupancy_last_key(
                last_key,
                partition_key,
                prefix,
            )
            or any(last_key == previous for previous in seen_last_keys)
        ):
            raise _BlockServiceFailure
        seen_last_keys.append(last_key)
        request["ExclusiveStartKey"] = last_key


def _occupancy_key_details(item, partition_key):
    if not isinstance(item, dict) or item.get("PK") != partition_key:
        raise _BlockConflict("slot occupancy record is inconsistent")
    sort_key = item.get("SK")
    if not isinstance(sort_key, str):
        raise _BlockConflict("slot occupancy record is inconsistent")
    parts = sort_key.split("#")
    if len(parts) != 4 or parts[0] != "SLOT":
        raise _BlockConflict("slot occupancy record is inconsistent")

    raw_date, raw_range, table_id = parts[1:]
    try:
        if (
            _DATE_PATTERN.fullmatch(raw_date) is None
            or date.fromisoformat(raw_date).isoformat() != raw_date
            or raw_range.count("-") != 1
        ):
            raise ValueError
        start_time, end_time = raw_range.split("-")
        if (
            _TIME_PATTERN.fullmatch(start_time) is None
            or _TIME_PATTERN.fullmatch(end_time) is None
            or start_time >= end_time
            or not table_id
            or len(table_id) > _MAX_IDENTIFIER_LENGTH
        ):
            raise ValueError
    except ValueError:
        raise _BlockConflict(
            "slot occupancy record is inconsistent"
        ) from None
    return {
        "date": raw_date,
        "startTime": start_time,
        "endTime": end_time,
        "startMinute": _minute_of_day(start_time),
        "endMinute": _minute_of_day(end_time),
        "tableId": table_id,
    }


def _validate_occupancy_item(item, partition_key):
    key_details = _occupancy_key_details(item, partition_key)
    try:
        _stored_string(item, "reservationId", max_length=256)
        _positive_integer(item.get("ttl"))
    except (ArithmeticError, TypeError, ValueError):
        raise _BlockConflict(
            "slot occupancy record is inconsistent"
        ) from None
    return key_details


def _is_manual_item(item, partition_key):
    _validate_occupancy_item(item, partition_key)
    if item.get("source") != _MANUAL_SOURCE:
        return False
    try:
        reservation_id = _stored_string(
            item,
            "reservationId",
            max_length=256,
        )
        if _MANUAL_ID_PATTERN.fullmatch(reservation_id) is None:
            raise ValueError
        if "layoutVersion" in item:
            _positive_integer(item.get("layoutVersion"))
        _stored_string(item, "createdBy")
        _parse_utc_timestamp(item.get("createdAt"))
    except (ArithmeticError, TypeError, ValueError):
        raise _BlockConflict(
            "slot occupancy record is inconsistent"
        ) from None
    return True


def _intervals_overlap(first_start, first_end, second_start, second_end):
    return first_start < second_end and second_start < first_end


def _existing_block_for_slot(slot):
    wanted = [slot["SK"]] + ([slot["otherRow"]] if "otherRow" in slot else [])
    found = {}
    for own_key in wanted:
        _, date_str, clock, _ = own_key.split("#")
        requested_start, requested_end = (_minute_of_day(value) for value in clock.split("-"))
        for item in _query_occupancies(slot["PK"], f"SLOT#{date_str}#"):
            key_details = _occupancy_key_details(item, slot["PK"])
            if key_details["tableId"] != slot["tableId"]:
                continue
            if not _intervals_overlap(
                requested_start,
                requested_end,
                key_details["startMinute"],
                key_details["endMinute"],
            ):
                continue

            _validate_occupancy_item(item, slot["PK"])
            if item.get("SK") == own_key and _is_manual_item(item, slot["PK"]):
                if _positive_integer(item.get("ttl")) != slot["ttl"]:
                    raise _BlockConflict(
                        "slot occupancy record is inconsistent"
                    )
                if own_key in found:
                    raise _BlockConflict("slot occupancy record is inconsistent")
                found[own_key] = item
                continue
            raise _BlockConflict("slot is already occupied")
    if not found:
        return None
    if len(found) != len(wanted) or len({item["reservationId"] for item in found.values()}) != 1:
        raise _BlockConflict("slot is already occupied")
    return found[slot["SK"]]


def _lock_versions(slot):
    """The table's lock versions, read BEFORE the occupancy
    check: bookings, moves and extensions bump them, so a block committed with
    them can never overlap one of them (shared/reservations.py)."""
    return r.read_locks(
        slot["PK"].removeprefix("LOCATION#"), r.night_locks(slot["date"], [slot["tableId"]])
    )


def _put_manual_item(item, versions):
    # The row of a table hold whose time ran out may be taken over, like a
    # booking does (shared/reservations.py hold_items). The table's lock is
    # bumped in the same transaction (409 when another writer got there first).
    location_id = item["PK"].removeprefix("LOCATION#")
    rows = _manual_rows(item)
    puts = [{"Put": {
        "TableName": SLOT_OCCUPANCY_TABLE_NAME,
        "Item": r.serialize(row),
        "ConditionExpression": (
            "(attribute_not_exists(PK) AND attribute_not_exists(SK)) "
            "OR holdExpiresAt <= :now"
        ),
        "ExpressionAttributeValues": r.serialize({":now": int(_utc_now().timestamp())}),
    }} for row in rows]
    locked = []
    for row in rows:
        _, date_str, clock, table_id = row["SK"].split("#")
        locked.append((date_str, *clock.split("-"), table_id))
    try:
        dynamo.client().transact_write_items(
            TransactItems=r.bump_locks(location_id, versions, locked) + puts
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
            raise
        codes = [reason.get("Code") for reason in exc.response.get("CancellationReasons") or []]
        if "ConditionalCheckFailed" in codes[-len(puts):]:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem"
            ) from None
        if any(code in ("ConditionalCheckFailed", "TransactionConflict") for code in codes):
            raise _BlockConflict("slot changed; retry request") from None
        raise


def _is_conditional_failure(exc):
    return (
        isinstance(exc, ClientError)
        and exc.response.get("Error", {}).get("Code")
        == "ConditionalCheckFailedException"
    )


def _is_ambiguous_dynamo_error(exc):
    if isinstance(exc, ClientError):
        error_code = exc.response.get("Error", {}).get("Code")
        status_code = exc.response.get("ResponseMetadata", {}).get(
            "HTTPStatusCode"
        )
        return (
            error_code in _AMBIGUOUS_DYNAMO_CODES
            or isinstance(status_code, int)
            and status_code >= 500
        )
    return isinstance(exc, BotoCoreError)


def _reconcile_put(slot, item, *, retry):
    versions = _lock_versions(slot)
    existing = _existing_block_for_slot(slot)
    if existing is not None:
        return False
    if not retry:
        raise _BlockServiceFailure

    try:
        _put_manual_item(item, versions)
        return True
    except (BotoCoreError, ClientError) as exc:
        if not _is_conditional_failure(exc) and not _is_ambiguous_dynamo_error(
            exc
        ):
            raise _BlockServiceFailure from None
        existing = _existing_block_for_slot(slot)
        if existing is not None:
            return False
        raise _BlockServiceFailure from None


def _create_manual_block(slot, item):
    versions = _lock_versions(slot)
    existing = _existing_block_for_slot(slot)
    if existing is not None:
        return False

    try:
        _put_manual_item(item, versions)
        return True
    except (BotoCoreError, ClientError) as exc:
        if _is_conditional_failure(exc) or _is_ambiguous_dynamo_error(exc):
            return _reconcile_put(slot, item, retry=True)
        raise _BlockServiceFailure from None


def _unblock_candidate(request_details):
    partition_key = f"LOCATION#{request_details['locationId']}"
    prefix = (
        f"SLOT#{request_details['date']}#"
        f"{request_details['startTime']}-"
    )
    candidates = []
    for item in _query_occupancies(partition_key, prefix):
        key_details = _occupancy_key_details(item, partition_key)
        if key_details["tableId"] == request_details["tableId"]:
            _validate_occupancy_item(item, partition_key)
            candidates.append(item)

    if len(candidates) > 1:
        raise _BlockConflict("slot occupancy record is inconsistent")
    if not candidates:
        return None
    candidate = candidates[0]
    if not _is_manual_item(candidate, partition_key):
        raise _BlockConflict("slot is occupied by a reservation")
    return candidate


def _expected_manual_condition(item):
    condition = {
        "ConditionExpression": (
            "attribute_exists(PK) AND attribute_exists(SK) "
            "AND #reservationId = :reservationId "
            "AND #source = :source AND #ttl = :ttl "
            "AND #createdBy = :createdBy AND #createdAt = :createdAt"
        ),
        "ExpressionAttributeNames": {
            "#reservationId": "reservationId",
            "#source": "source",
            "#ttl": "ttl",
            "#createdBy": "createdBy",
            "#createdAt": "createdAt",
        },
        "ExpressionAttributeValues": {
            ":reservationId": item["reservationId"],
            ":source": item["source"],
            ":ttl": item["ttl"],
            ":createdBy": item["createdBy"],
            ":createdAt": item["createdAt"],
        },
    }
    condition["ExpressionAttributeNames"]["#layoutVersion"] = "layoutVersion"
    if "layoutVersion" in item:
        condition["ConditionExpression"] += (
            " AND #layoutVersion = :layoutVersion"
        )
        condition["ExpressionAttributeValues"][":layoutVersion"] = item[
            "layoutVersion"
        ]
    else:
        condition["ConditionExpression"] += (
            " AND attribute_not_exists(#layoutVersion)"
        )
    return condition


def _delete_manual_item(item):
    rows = _manual_rows(item)
    if len(rows) > 1:
        # A half that is already gone (TTL, an older release) never keeps the other one locked.
        try:
            dynamo.client().transact_write_items(TransactItems=[{"Delete": {
                "TableName": SLOT_OCCUPANCY_TABLE_NAME,
                "Key": r.serialize({"PK": row["PK"], "SK": row["SK"]}),
                "ConditionExpression": "attribute_not_exists(PK) OR reservationId = :id",
                "ExpressionAttributeValues": r.serialize({":id": item["reservationId"]}),
            }} for row in rows])
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
                raise
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException"}}, "DeleteItem"
            ) from None
        return
    table(SLOT_OCCUPANCY_TABLE_NAME).delete_item(
        Key={"PK": item["PK"], "SK": item["SK"]},
        **_expected_manual_condition(item),
    )


def _reconcile_delete(request_details, expected, *, retry):
    current = _unblock_candidate(request_details)
    if current is None:
        return
    if current != expected:
        raise _BlockConflict("slot changed; retry request")
    if not retry:
        raise _BlockServiceFailure

    try:
        _delete_manual_item(expected)
        return
    except (BotoCoreError, ClientError) as exc:
        if not _is_conditional_failure(exc) and not _is_ambiguous_dynamo_error(
            exc
        ):
            raise _BlockServiceFailure from None
        current = _unblock_candidate(request_details)
        if current is None:
            return
        if current != expected:
            raise _BlockConflict("slot changed; retry request") from None
        raise _BlockServiceFailure from None


def _remove_manual_block(request_details):
    current = _unblock_candidate(request_details)
    if current is None:
        return
    try:
        _delete_manual_item(current)
    except (BotoCoreError, ClientError) as exc:
        if _is_conditional_failure(exc) or _is_ambiguous_dynamo_error(exc):
            _reconcile_delete(request_details, current, retry=True)
            return
        raise _BlockServiceFailure from None


def _public_block(slot):
    return {
        "locationId": slot["PK"].removeprefix("LOCATION#"),
        "tableId": slot["tableId"],
        "date": slot["date"],
        "startTime": slot["startTime"],
        "endTime": slot["endTime"],
        "blocked": True,
    }


def _handle_block_request(details, caller_sub):
    location = _read_location(details["locationId"])
    if location is None:
        return _block_error(HTTPStatus.NOT_FOUND.value, "location not found")

    if details["blocked"] is False:
        _remove_manual_block(details)
        return _empty_response(HTTPStatus.NO_CONTENT.value)

    now = _utc_now()
    slot = _slot_details(details, location, now)
    layout_version = _effective_table_layout(
        details["locationId"],
        details["tableId"],
        slot,
        now.astimezone(timezone.utc),
    )
    if layout_version is None:
        return _block_error(HTTPStatus.NOT_FOUND.value, "table not found")

    item = _manual_item(slot, caller_sub, now, layout_version)
    created = _create_manual_block(slot, item)
    status = HTTPStatus.CREATED.value if created else HTTPStatus.OK.value
    return _block_response(status, _public_block(slot))


@super_access.guard
def handler(event, context):
    if _request_method(event) != "POST":
        return _block_response(
            HTTPStatus.METHOD_NOT_ALLOWED.value,
            {"error": "method not allowed"},
            headers={"Allow": "POST"},
        )

    try:
        caller_sub, caller_group = _caller_identity(event)
    except Unauthorized as exc:
        return _block_error(HTTPStatus.UNAUTHORIZED.value, str(exc))
    except _ForbiddenAction:
        return _block_error(HTTPStatus.FORBIDDEN.value, "forbidden")
    except tenant.TenantError as exc:
        return exc.response()
    except (BotoCoreError, ClientError):
        return _block_error(
            HTTPStatus.SERVICE_UNAVAILABLE.value,
            "block-table service unavailable",
        )

    try:
        details = _request_details(event)
        _authorize_location(
            caller_sub,
            caller_group,
            details["locationId"],
        )
        return _handle_block_request(details, caller_sub)
    except ValueError as exc:
        return _block_error(HTTPStatus.BAD_REQUEST.value, str(exc))
    except _ForbiddenAction:
        return _block_error(HTTPStatus.FORBIDDEN.value, "forbidden")
    except _BlockConflict as exc:
        return _block_error(HTTPStatus.CONFLICT.value, str(exc))
    except (BotoCoreError, ClientError, _BlockServiceFailure):
        return _block_error(
            HTTPStatus.SERVICE_UNAVAILABLE.value,
            "block-table service unavailable",
        )
