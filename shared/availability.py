"""Booking availability engine - shared by every function that needs to know
which tables are free at which times.

Used by get-availability (the public slot list) and by the reservation
functions (create, move), so a booking is validated with exactly the same
rules the guest was shown: business hours in the location's time zone (DST
safe), the 21-day horizon, the layout version effective at the slot
(including a scheduled cutover), and existing reservation / manual holds.

Callers set ``_TENANT_ID`` (the tenant that owns the location) before use.

ENV_VARS read at call time (so importing this module never fails):
    ENVIRONMENT, LOCATION_TABLE_NAME, SLOT_OCCUPANCY_TABLE_NAME,
    PUBLISHED_LAYOUT_SNAPSHOT_TABLE_NAME
"""

import contextvars
import hashlib
import json
import os
import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from boto3.dynamodb.conditions import Key

from shared import booking_rules, table_names, tenant
from shared.dynamo import table


def _environment():
    return os.environ["ENVIRONMENT"]


_DATE_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_TIME_PATTERN = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d\Z")
_QUERY_FIELDS = frozenset({"date"})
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
_MANUAL_SOURCE = "manual_block"
_MANUAL_ID_PATTERN = re.compile(
    r"MANUAL_BLOCK#[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-"
    r"[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z"
)
# The booking window and the floor-plan rule are one hard platform rule, the
# same in every environment and for every restaurant (owner, 2026-11-20):
# - a booking (online, by staff, by the phone agent) starts on a local date
#   from today through today + BOOKING_HORIZON_DAYS, any time on that day;
# - a replacement floor plan takes effect at the earliest at local midnight
#   starting the day after that, counted from the day it is scheduled.
# So no booking that exists when a switch is booked lands on a changed plan.
BOOKING_HORIZON_DAYS = 21
# A floor on a stored pending cutover, from the target's publication time.
# Local midnight 22 days after any moment of the publication day is more than
# 21 days later, less at most one hour when summer time starts in between.
LAYOUT_CHANGE_FLOOR = timedelta(days=BOOKING_HORIZON_DAYS) - timedelta(hours=1)
# Switches published before the rule reached dev were booked with dev's old
# five-minute delay; they keep that floor so none is stranded. Remove this
# once no such switch can still be pending (after 2027-01-31).
_LEGACY_RULE_BEFORE = datetime(2026, 11, 23, tzinfo=timezone.utc)
_LEGACY_FLOOR = timedelta(minutes=5)


def last_bookable_date(today):
    """The last local date with bookable start times, seen from `today` (the
    location's local date)."""
    return today + timedelta(days=BOOKING_HORIZON_DAYS)


def earliest_layout_change_date(today):
    """The first local date a replacement floor plan may take effect: the day
    after the last bookable date, so no booking that can exist today lands on
    a layout that changed under it."""
    return last_bookable_date(today) + timedelta(days=1)


def earliest_layout_cutover(now, zone):
    """Local midnight (``zone``) starting earliest_layout_change_date of
    ``now``'s local date, as UTC: the first moment a replacement scheduled
    at ``now`` may take effect."""
    day = earliest_layout_change_date(now.astimezone(zone).date())
    return datetime(day.year, day.month, day.day, tzinfo=zone).astimezone(timezone.utc)


def layout_cutover_floor(published_at):
    """The earliest cutover a stored pending switch of a snapshot published
    at ``published_at`` (aware) may carry. Readers and the cutover worker
    check it; activate-layout-version enforces the exact rule."""
    if published_at < _LEGACY_RULE_BEFORE:
        return published_at + _LEGACY_FLOOR
    return published_at + LAYOUT_CHANGE_FLOOR


# Start times sit on the clock's half hours (14:00, 14:30 - never 14:02),
# and a booking must start at least LEAD_TIME from now - online and by staff
# alike. Only staff walk-ins (the guest is standing there) skip the lead time,
# the grid and the opening hours (walk_in_context).
SLOT_STEP_MINUTES = 30
LEAD_TIME = timedelta(minutes=30)
# No booking may START less than bookingTimeRules.lastSeatingMinutes (default
# 120) before closing, even when the booking length is shorter (the kitchen
# and the room need the last guests seated). With a longer booking length
# that length wins, since the whole booking must fit before closing anyway.


class _AvailabilityServiceFailure(Exception):
    """An AWS dependency returned an unusable result."""


class _AvailabilityConflict(Exception):
    """Stored location or layout state is internally inconsistent."""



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
    if not isinstance(value, str) or not value or value != value.strip():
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


def _clock_time(minute):
    return f"{minute // 60:02d}:{minute % 60:02d}"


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


# The tenant that owns the requested location (resolved per request).
_TENANT_ID = contextvars.ContextVar("tenant_id")


def _location_key(location_id):
    return tenant.location_key(_TENANT_ID.get(), location_id)


def _validate_location(item, location_id):
    expected_key = _location_key(location_id)
    if (
        item.get("PK") != expected_key["PK"]
        or item.get("SK") != expected_key["SK"]
        or item.get("locationId") != location_id
    ):
        raise _AvailabilityConflict("location record is inconsistent")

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
        grace_period = _canonical_number(item.get("gracePeriodHours"))
        if grace_period < 0:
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
        table_rules = booking_rules.validate_table_rules(item.get("tableRules"))
        combinations = booking_rules.validate_table_combinations(
            item.get("tableCombinations")
        )
        time_rules = booking_rules.validate_booking_time_rules(item.get("bookingTimeRules"))
        max_online = item.get("maxPartySizeOnline")
        if max_online is not None:
            max_online = booking_rules.whole_number(
                max_online, "maxPartySizeOnline", 1, booking_rules.MAX_PARTY
            )
    except (ArithmeticError, TypeError, ValueError):
        raise _AvailabilityConflict(
            "location record is inconsistent"
        ) from None

    return {
        "businessHours": business_hours,
        "durationMinutes": int(duration_minutes),
        "bookingTimeRules": time_rules,
        "timezone": location_timezone,
        "timezoneName": timezone_name,
        "specialDays": booking_rules.special_days_by_date(special_days),
        "tableRules": table_rules or {},
        "tableCombinations": combinations or [],
        "maxPartySizeOnline": max_online,
    }


def _read_location(location_id):
    response = table(os.environ["LOCATION_TABLE_NAME"]).get_item(
        Key=_location_key(location_id),
        ConsistentRead=True,
    )
    if not isinstance(response, dict):
        raise _AvailabilityServiceFailure
    item = response.get("Item")
    if item is None:
        return None
    if not isinstance(item, dict):
        raise _AvailabilityServiceFailure
    return _validate_location(item, location_id)


def _resolve_local_instant(naive_value, location_timezone):
    candidates = set()
    for fold in (0, 1):
        candidate = naive_value.replace(tzinfo=location_timezone, fold=fold)
        utc_candidate = candidate.astimezone(timezone.utc)
        round_trip = utc_candidate.astimezone(location_timezone)
        if round_trip.replace(tzinfo=None) == naive_value:
            candidates.add(utc_candidate)
    if len(candidates) != 1:
        raise ValueError
    return candidates.pop()


def _local_utc(location_timezone, day, minute):
    """UTC instant of ``minute`` counted from local midnight of ``day``
    (1440 and above is the next date); ValueError in a DST gap or fold."""
    return _resolve_local_instant(datetime.combine(day, time()) + timedelta(minutes=minute), location_timezone)


def booking_instants(location, date_str, start_minute, end_minute):
    """(start, end) in UTC of a booking on ``date_str``, both in minutes from
    that date's local midnight (an end above 1440 is on the next date).

    The end is always the real time after the start, so on a night when the
    clocks change a booking is offered only when its clock times also say so:
    ending in the repeated hour means its first pass, ending on the very
    minute the clocks jump forward (02:00 that reads 03:00) is allowed, and
    ValueError for one that would run across the change."""
    zone, day = location["timezone"], date.fromisoformat(date_str)
    start = _local_utc(zone, day, start_minute)
    end = start + timedelta(minutes=end_minute - start_minute)
    wanted = datetime.combine(day, time()) + timedelta(minutes=end_minute)
    minute = timedelta(minutes=1)
    if (end.astimezone(zone).replace(tzinfo=None) != wanted
            and (end - minute).astimezone(zone).replace(tzinfo=None) + minute != wanted):
        raise ValueError("the booking runs across a clock change")
    return start, end


def _first_step(minute):
    return -(-minute // SLOT_STEP_MINUTES) * SLOT_STEP_MINUTES


_DAY_END = 23 * 60 + 59  # how a booking that ends at midnight is stored
_MIDNIGHT = 24 * 60


def _stored_end(minute):
    """A booking to midnight is stored as ending 23:59 on its own date (one
    minute short); one that runs past it keeps its real end."""
    return _DAY_END if minute == _MIDNIGHT else minute


def _interval_starts(opens_at, closes_at, duration_at, last_seating, keep_start):
    """(start minute, booking minutes) inside one opening interval: the
    half-hour grid, each start with the length its rule gives it
    (``duration_at``), up to ``last_seating`` minutes (or that length, if
    longer) before closing, plus ``keep_start`` (an existing booking's own
    time, which may predate the grid or the rule) when the booking fits the
    interval. ``closes_at`` above 1440 is a closing after midnight: a booking
    that starts before midnight may end after it, up to closing. Starts after
    midnight belong to the next date."""
    def fits(start):
        return start + duration_at(start) <= closes_at

    starts = [start for start in range(_first_step(opens_at), min(closes_at, _DAY_END), SLOT_STEP_MINUTES)
              if start != keep_start and fits(start) and start <= closes_at - last_seating]
    if keep_start is not None and opens_at <= keep_start and fits(keep_start):
        starts.append(keep_start)
        starts.sort()
    return [(start, _stored_end(start + duration_at(start)) - start) for start in starts]


def _slot(location, date_str, start_minute, end_minute, rule):
    """One slot dict; ValueError when a clock change falls in it. ``endMinute``
    counts from the date's midnight, so it is above 1440 for a slot that ends
    on the next date, and then ``midnightUtc`` is that midnight."""
    start_utc, end_utc = booking_instants(location, date_str, start_minute, end_minute)
    slot = {
        "startTime": _clock_time(start_minute),
        "endTime": _clock_time(end_minute % _MIDNIGHT),
        "startMinute": start_minute,
        "endMinute": end_minute,
        "startUtc": start_utc,
        "endUtc": end_utc,
        "durationMinutes": end_minute - start_minute,
        "rule": rule,
    }
    if end_minute > _MIDNIGHT:
        slot["midnightUtc"] = _local_utc(location["timezone"], date.fromisoformat(date_str), _MIDNIGHT)
    return slot


def _candidate_slots(details, location, now, *, earliest=None, keep_start=None, keep_minutes=None):
    """Bookable slots of one day: starts every SLOT_STEP_MINUTES on the
    clock's half hours inside opening hours, each as long as the booking
    time rule of its start says (``rule``), the whole booking before
    closing, starting no earlier than ``earliest`` (default now + LEAD_TIME).
    ``keep_start`` (minute of day) adds one existing booking's own start,
    with its own length ``keep_minutes`` when given."""
    if (
        not isinstance(now, datetime)
        or now.tzinfo is None
        or now.utcoffset() is None
    ):
        raise _AvailabilityServiceFailure
    now = now.astimezone(timezone.utc)
    earliest = (now + LEAD_TIME) if earliest is None else earliest.astimezone(timezone.utc)
    requested_date = date.fromisoformat(details["date"])
    local_today = now.astimezone(location["timezone"]).date()
    if requested_date < local_today and not (
            # Past midnight, a booking from last evening that still runs keeps its own time.
            keep_start is not None and requested_date == local_today - timedelta(days=1)):
        raise ValueError("date must not be in the past")
    # Whole local days: the last bookable date is bookable all day, and a
    # floor-plan switch never starts before the local midnight after it.
    if requested_date > last_bookable_date(local_today):
        raise ValueError(
            f"date must not be more than {BOOKING_HORIZON_DAYS} days ahead"
        )

    time_rules = location.get("bookingTimeRules")
    rules = {}

    def rule_at(minute):
        if minute not in rules:
            rules[minute] = booking_rules.resolve_booking_rule(
                time_rules, location["durationMinutes"], requested_date, minute)
            if minute == keep_start and keep_minutes:
                rules[minute] = {**rules[minute], "durationMinutes": keep_minutes}
        return rules[minute]

    last_seating = booking_rules.last_seating_minutes(time_rules)
    slots = []
    # Hours past midnight: from 00:00 until the previous evening's closing,
    # and this evening's own hours up to its closing (shared/booking_rules.py).
    for opens_at, closes_at in booking_rules.date_spans(
            location["businessHours"], location.get("specialDays") or {}, requested_date):
        opens_at = max(opens_at, 0)
        starts = _interval_starts(opens_at, closes_at, lambda m: rule_at(m)["durationMinutes"],
                                  last_seating, keep_start)
        for start_minute, duration in starts:
            try:
                slot = _slot(location, details["date"], start_minute, start_minute + duration, rule_at(start_minute))
            except ValueError:
                continue
            if earliest <= slot["startUtc"]:
                slots.append(slot)
    return slots


def split_booked(details, location, slots):
    """The online guest's view of a day's ``slots``: (the slots that fit
    outside the fully booked periods of a `closed_hours` day, the start times
    ("HH:MM") of the others, which guest sites show as fully booked). The
    slots themselves come from the normal hours, so the last seating counts
    from the real closing; a booking may end exactly where a period begins."""
    requested = date.fromisoformat(details["date"])
    spans = booking_rules.date_spans(
        location["businessHours"], location.get("specialDays") or {}, requested, online=True)
    free, booked = [], set()
    for slot in slots:
        if any(opens <= slot["startMinute"] and slot["endMinute"] <= closes for opens, closes in spans):
            free.append(slot)
        else:
            booked.add(slot["startTime"])
    return free, sorted(booked)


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
        raise _AvailabilityServiceFailure
    item = response.get("Item")
    if item is not None and not isinstance(item, dict):
        raise _AvailabilityServiceFailure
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
            "environment": _environment(),
            "snapshotTable": os.environ["PUBLISHED_LAYOUT_SNAPSHOT_TABLE_NAME"],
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
        raise _AvailabilityConflict(
            "layout activation state is inconsistent"
        )
    try:
        current_version = _positive_integer(state.get("currentVersion"))
        revision = _positive_integer(state.get("revision"))
        updated_by = _stored_string(state, "updatedBy")
        updated_at = state.get("updatedAt")
        _parse_utc_timestamp(updated_at)
    except (ArithmeticError, TypeError, ValueError):
        raise _AvailabilityConflict(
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
        raise _AvailabilityConflict(
            "layout activation state is inconsistent"
        )
    if _environment() not in _ENVIRONMENTS:
        raise _AvailabilityServiceFailure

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
        raise _AvailabilityConflict(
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
    table_details = None
    if element_type == "floor":
        _stored_string(element, "name")
        _canonical_number(element.get("level"), integer=True)
    else:
        if "floorId" in element:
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
        seats = _positive_integer(element.get("seats"))
        _stored_string(element, "zone")
        table_details = {"tableId": element_id, "seats": seats}

    if element_type in _LABELLED_ELEMENT_TYPES and "label" in element:
        _stored_string(element, "label")

    _stored_string(element, "updatedBy")
    _parse_utc_timestamp(element.get("updatedAt"))
    return {
        "elementId": element_id,
        "type": element_type,
        **({"floorId": floor_id} if floor_id is not None else {}),
    }, table_details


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
        raise _AvailabilityConflict("published layout record is inconsistent")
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
        if (
            not isinstance(elements, list)
            or snapshot.get("validPositions") != []
        ):
            raise ValueError
        seen_ids = set()
        validated_elements = []
        tables = []
        for element in elements:
            validated_element, table_details = _validate_layout_element(
                element
            )
            element_id = validated_element["elementId"]
            if element_id in seen_ids:
                raise ValueError
            seen_ids.add(element_id)
            validated_elements.append(validated_element)
            if table_details is not None:
                tables.append(table_details)
        _validate_floor_relationships(validated_elements)
        # Names come from the RAW elements (validated ones drop label and
        # level): every table on a floor, so every table gets a label.
        names = table_names.labels_by_id(elements)
        for table_details in tables:
            table_details["label"] = names[table_details["tableId"]]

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
        raise _AvailabilityConflict(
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
        "tables": sorted(tables, key=lambda item: item["tableId"]),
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
        raise _AvailabilityConflict(
            "published layout record is inconsistent"
        )
    return details["tables"]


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
        raise _AvailabilityConflict(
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
        raise _AvailabilityConflict(
            "published layout record is inconsistent"
        )
    return details["tables"]


def _slot_layout(slot, version, tables):
    return {
        **slot,
        "layoutVersion": version,
        "tables": tables,
    }


def _layout_slots(location_id, slots, now):
    snapshot_table = table(os.environ["PUBLISHED_LAYOUT_SNAPSHOT_TABLE_NAME"])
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
                return (
                    [_slot_layout(slot, None, []) for slot in slots],
                    [],
                )
            if attempt == 0:
                continue
            raise _AvailabilityConflict("active layout changed; retry request")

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
        if pending is not None and pending["status"] == _SCHEDULED:
            cutover = pending["parsedCutover"]
            if any(slot["startUtc"] >= cutover or slot.get("midnightUtc") == cutover for slot in slots):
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
            raise _AvailabilityConflict("active layout changed; retry request")

        if (
            pending is not None
            and pending["status"] == _SCHEDULED
            and pending["parsedCutover"] <= now
        ):
            raise _AvailabilityConflict(
                "layout activation cutover is overdue; retry request"
            )

        if current_snapshot is None:
            raise _AvailabilityConflict(
                "published layout record is inconsistent"
            )
        current_tables = _validate_current_snapshot(
            current_snapshot,
            location_id,
            state,
            now,
        )

        pending_tables = None
        if pending_snapshot is not None:
            pending_tables = _validate_pending_snapshot(
                pending_snapshot,
                location_id,
                state,
            )

        if pending is not None and pending["status"] == _SCHEDULING:
            cutover = pending["parsedCutover"]
            abandoned = cutover + _ABANDONED_SCHEDULING_AFTER <= now
            if not abandoned and any(
                slot["endUtc"] > cutover for slot in slots
            ):
                raise _AvailabilityConflict(
                    "layout activation is still being scheduled; retry request"
                )

        resolved_slots = []
        for slot in slots:
            if pending is None or pending["status"] == _SCHEDULING:
                resolved_slots.append(
                    _slot_layout(
                        slot,
                        state["currentVersion"],
                        current_tables,
                    )
                )
                continue

            cutover = pending["parsedCutover"]
            if slot["endUtc"] <= cutover:
                resolved_slots.append(
                    _slot_layout(
                        slot,
                        state["currentVersion"],
                        current_tables,
                    )
                )
            elif slot["startUtc"] >= cutover:
                resolved_slots.append(
                    _slot_layout(
                        slot,
                        pending["version"],
                        pending_tables,
                    )
                )
            elif slot.get("midnightUtc") == cutover:
                # An evening that runs into the first night of the new plan:
                # only tables both plans have, so nobody loses theirs at midnight.
                kept = {table_details["tableId"] for table_details in pending_tables}
                resolved_slots.append(
                    _slot_layout(
                        slot,
                        state["currentVersion"],
                        [t for t in current_tables if t["tableId"] in kept],
                    )
                )

        tables_by_id = {}
        for slot in resolved_slots:
            for table_details in slot["tables"]:
                tables_by_id.setdefault(
                    table_details["tableId"],
                    table_details,
                )
        return (
            resolved_slots,
            [tables_by_id[key] for key in sorted(tables_by_id)],
        )
    raise _AvailabilityConflict("active layout changed; retry request")


def _active_tables(location_id, now):
    probe = {
        "startUtc": now,
        "endUtc": now,
    }
    _, tables = _layout_slots(location_id, [probe], now)
    return tables


def _valid_occupancy_last_key(last_key, partition_key, prefix):
    return (
        isinstance(last_key, dict)
        and set(last_key) == {"PK", "SK"}
        and last_key.get("PK") == partition_key
        and isinstance(last_key.get("SK"), str)
        and last_key["SK"].startswith(prefix)
    )


def _query_occupancies(location_id, requested_date):
    partition_key = f"LOCATION#{location_id}"
    prefix = f"SLOT#{requested_date}#"
    occupancy_table = table(os.environ["SLOT_OCCUPANCY_TABLE_NAME"])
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
            raise _AvailabilityServiceFailure
        page = response.get("Items")
        if not isinstance(page, list):
            raise _AvailabilityServiceFailure
        items.extend(page)

        last_key = response.get("LastEvaluatedKey")
        if last_key is None:
            return _live_occupancies(items)
        if (
            not _valid_occupancy_last_key(
                last_key,
                partition_key,
                prefix,
            )
            or any(last_key == previous for previous in seen_last_keys)
        ):
            raise _AvailabilityServiceFailure
        seen_last_keys.append(last_key)
        request["ExclusiveStartKey"] = last_key


def _now_epoch():
    return datetime.now(timezone.utc).timestamp()


def _live_occupancies(items, now_epoch=None):
    """Rows of a table hold whose time ran out (holdExpiresAt passed) no
    longer occupy anything - the tables are free again right away, even
    before the sweep deletes the row."""
    now_epoch = _now_epoch() if now_epoch is None else now_epoch
    live = []
    for item in items:
        expires = item.get("holdExpiresAt") if isinstance(item, dict) else None
        try:
            if expires is not None and float(expires) <= now_epoch:
                continue
        except (TypeError, ValueError, ArithmeticError):
            pass
        live.append(item)
    return live


def _next_date(date_str):
    return (date.fromisoformat(date_str) + timedelta(days=1)).isoformat()


def _occupancy_key_details(item, location_id, requested_date):
    """The table and minutes of a row, counted from ``requested_date``'s
    midnight: a row of the next date starts at 1440."""
    partition_key = f"LOCATION#{location_id}"
    if not isinstance(item, dict) or item.get("PK") != partition_key:
        raise _AvailabilityConflict("slot occupancy record is inconsistent")
    sort_key = item.get("SK")
    if not isinstance(sort_key, str):
        raise _AvailabilityConflict("slot occupancy record is inconsistent")
    parts = sort_key.split("#")
    if len(parts) != 4 or parts[0] != "SLOT":
        raise _AvailabilityConflict("slot occupancy record is inconsistent")

    raw_date, raw_range, table_id = parts[1:]
    try:
        if (
            raw_date not in (requested_date, _next_date(requested_date))
            or _DATE_PATTERN.fullmatch(raw_date) is None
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
            or table_id != table_id.strip()
            or len(table_id) > _MAX_IDENTIFIER_LENGTH
        ):
            raise ValueError
    except ValueError:
        raise _AvailabilityConflict(
            "slot occupancy record is inconsistent"
        ) from None

    offset = 0 if raw_date == requested_date else _MIDNIGHT
    return {
        "tableId": table_id,
        "startMinute": _minute_of_day(start_time) + offset,
        "endMinute": _minute_of_day(end_time) + offset,
    }


def _validate_occupancy(item, location_id, requested_date):
    details = _occupancy_key_details(item, location_id, requested_date)
    try:
        reservation_id = _stored_string(
            item,
            "reservationId",
            max_length=256,
        )
        _positive_integer(item.get("ttl"))

        source = item.get("source")
        if source is None:
            if reservation_id.startswith("MANUAL_BLOCK#"):
                raise ValueError
        elif source == _MANUAL_SOURCE:
            if _MANUAL_ID_PATTERN.fullmatch(reservation_id) is None:
                raise ValueError
            _stored_string(item, "createdBy")
            _parse_utc_timestamp(item.get("createdAt"))
        else:
            raise ValueError

        seated = item.get("seatedFrom")
        if seated is not None:
            seated = int(_canonical_number(seated, positive=False, integer=True))
            if not 0 <= seated < details["startMinute"] % _MIDNIGHT:
                raise ValueError
            details = {**details, "startMinute": seated + details["startMinute"] // _MIDNIGHT * _MIDNIGHT}
    except (ArithmeticError, TypeError, ValueError):
        raise _AvailabilityConflict(
            "slot occupancy record is inconsistent"
        ) from None
    return details


def _intervals_overlap(first_start, first_end, second_start, second_end):
    return first_start < second_end and second_start < first_end


def _why_unavailable(slot_tables, offered, occupied_how, party_size, rules):
    """Why each table of the slot that isn't offered to this party can't be
    chosen - ordered by tableId like ``tables``."""
    reasons = []
    for table_details in sorted(slot_tables, key=lambda t: t["tableId"]):
        table_id = table_details["tableId"]
        named = {"label": table_details["label"]} if table_details.get("label") else {}
        if table_id in offered:
            continue
        if table_id in occupied_how:
            reasons.append({"tableId": table_id, **named, "reason": occupied_how[table_id]})
            continue
        rule = booking_rules.table_rule(rules, table_id, table_details["seats"])
        if not rule["online"]:
            reasons.append({"tableId": table_id, **named, "reason": "phone"})
            continue
        entry = {"tableId": table_id, **named, "minParty": int(rule["minParty"]), "maxParty": int(rule["maxParty"])}
        if party_size > rule["maxParty"]:
            entry["reason"] = "too_small"
        elif party_size < rule["minParty"]:
            entry["reason"] = "too_large"
        else:  # fits on its own rules yet isn't offered - cannot happen today
            entry["reason"] = "unavailable"
        reasons.append(entry)
    return reasons


def _public_availability(context, occupancies, *, party_size=None):
    """The availability response. Without ``party_size`` (staff view)
    every slot lists its free tables. With it (the online guest view) a slot
    also lists ``options`` - the single tables and restaurant-defined
    combinations that party may book online (booking_rules.online_options) -
    its ``tables`` are only the tables in those options, and slots without
    any option are left out. A day without online booking has no slots in
    the guest view. ``day`` is present on a special day.

    The guest view also says why every other table of the slot can't be
    chosen (``unavailable``), so the booking page can explain it instead of
    just greying the table out: "booked" (a guest's booking or a table
    someone is holding), "blocked" (staff blocked it), "phone" (not
    bookable online), "too_small" / "too_large" (outside the party sizes it
    takes online - ``minParty``/``maxParty`` say which). Nothing about other
    guests is revealed."""
    day = context.get("day")
    guest_view = party_size is not None
    max_online = context.get("maxPartySizeOnline")
    online_closed = guest_view and (
        (day is not None and day["kind"] == "no_online")
        or (max_online is not None and party_size > max_online)
    )
    occupied_by_table = {item["tableId"]: [] for item in context["tables"]}
    for item in occupancies:
        details = _validate_occupancy(
            item,
            context["locationId"],
            context["date"],
        )
        if details["tableId"] in occupied_by_table:
            occupied_by_table[details["tableId"]].append(
                (details["startMinute"], details["endMinute"], item.get("source") == _MANUAL_SOURCE)
            )

    public_slots = []
    for slot in context["slots"]:
        available_tables = []
        occupied_how = {}
        for table_details in slot["tables"]:
            intervals = occupied_by_table[table_details["tableId"]]
            overlapping = [
                manual
                for start_minute, end_minute, manual in intervals
                if _intervals_overlap(
                    slot["startMinute"],
                    slot["endMinute"],
                    start_minute,
                    end_minute,
                )
            ]
            if not overlapping:
                available_tables.append(dict(table_details))
            else:
                occupied_how[table_details["tableId"]] = "blocked" if all(overlapping) else "booked"

        options = None
        if guest_view:
            if online_closed:
                continue
            options = booking_rules.online_options(
                {t["tableId"]: int(t["seats"]) for t in available_tables},
                party_size,
                context.get("tableRules"),
                context.get("tableCombinations"),
            )
            offered = {table_id for option in options for table_id in option["tableIds"]}
            available_tables = [t for t in available_tables if t["tableId"] in offered]
            unavailable = _why_unavailable(
                slot["tables"], offered, occupied_how, party_size, context.get("tableRules"))

        if available_tables:
            public_slot = {
                "startTime": slot["startTime"],
                "endTime": slot["endTime"],
                "durationMinutes": slot["durationMinutes"],
                "extendable": slot["rule"]["extensionAllowed"],
                "ruleName": slot["rule"].get("name"),
                "layoutVersion": slot["layoutVersion"],
                "tables": available_tables,
            }
            if options is not None:
                public_slot["options"] = options
                if unavailable:
                    public_slot["unavailable"] = unavailable
            public_slots.append(public_slot)

    response = {
        "locationId": context["locationId"],
        "date": context["date"],
        "timezone": context["timezone"],
        "slots": public_slots,
    }
    if day is not None:
        response["day"] = day
    if context.get("closedTimes") and not online_closed:
        response["closedTimes"] = context["closedTimes"]
    return response


# --- public API ---------------------------------------------------------------

AvailabilityConflict = _AvailabilityConflict
AvailabilityServiceFailure = _AvailabilityServiceFailure
intervals_overlap = _intervals_overlap
minute_of_day = _minute_of_day
query_occupancies = _query_occupancies
next_date = _next_date
validate_occupancy = _validate_occupancy


def context_occupancies(context):
    """The live slot rows that matter to a day context: its date's, and the
    next date's when one of its slots runs past midnight."""
    if not context["slots"]:
        return []
    rows = query_occupancies(context["locationId"], context["date"])
    if any(slot["endMinute"] > _MIDNIGHT for slot in context["slots"]):
        rows = rows + query_occupancies(context["locationId"], _next_date(context["date"]))
    return rows


def booked_minutes(start_time, end_time):
    """Minutes from "HH:MM" to "HH:MM"; an end at or before the start is on
    the next date."""
    minutes = _minute_of_day(end_time) - _minute_of_day(start_time)
    return minutes if minutes > 0 else minutes + _MIDNIGHT


def set_tenant(tenant_id):
    """The tenant that owns the location(s) read by this request."""
    _TENANT_ID.set(tenant_id)


def candidate_slots(details, location, now, *, include_started=False, keep_start=None,
                    keep_minutes=None):
    """Slots for a day. ``include_started`` (staff walk-ins, a booking
    keeping its own time) also returns slots starting within LEAD_TIME and
    ones that have started but not ended; otherwise a slot must start at
    least LEAD_TIME from now. ``keep_start`` ("HH:MM") adds a booking's own
    start time even when it is off the half-hour grid (made before it);
    ``keep_minutes`` keeps that booking's own length (its rule snapshot and
    any extension) instead of today's rule."""
    now = now.astimezone(timezone.utc)
    keep = _minute_of_day(keep_start) if keep_start else None
    if not include_started:
        return _candidate_slots(details, location, now, keep_start=keep, keep_minutes=keep_minutes)
    longest = max(booking_rules.max_duration_minutes(location.get("bookingTimeRules"),
                                                     location["durationMinutes"]), keep_minutes or 0)
    started = now - timedelta(minutes=longest)
    slots = _candidate_slots(details, location, now, earliest=started, keep_start=keep,
                             keep_minutes=keep_minutes)
    return [s for s in slots if s["endUtc"] > now]


def day_context(location_id, requested_date, now, *, include_started=False, keep_start=None,
                keep_minutes=None, online=False):
    """Bookable slots of one location and date with each slot's tables, or
    None when the location doesn't exist. ``include_started`` also returns
    slots inside the lead time and the running ones (staff walk-ins, a
    booking keeping its own time); otherwise every slot starts at least
    LEAD_TIME from now. ``keep_start`` - see candidate_slots. ``online``
    (anything an online guest or the phone assistant books) leaves out the
    slots in fully booked periods and lists their starts in ``closedTimes``
    (split_booked); staff get every slot. Raises
    ValueError (date out of range), AvailabilityConflict,
    AvailabilityServiceFailure."""
    location = _read_location(location_id)
    if location is None:
        return None
    now = now.astimezone(timezone.utc)
    slots = candidate_slots({"date": requested_date}, location, now,
                            include_started=include_started, keep_start=keep_start,
                            keep_minutes=keep_minutes)
    closed = []
    if online:
        slots, closed = split_booked({"date": requested_date}, location, slots)
    if slots:
        slots, active_tables = _layout_slots(location_id, slots, now)
    else:
        active_tables = []
    return {
        "closedTimes": closed,
        "locationId": location_id,
        "date": requested_date,
        "timezone": location["timezoneName"],
        "slots": slots,
        "tables": active_tables,
        **location_rules(location, requested_date),
    }


WALK_IN_TODAY_ERROR = "a walk-in is booked for today"
WALK_IN_STEP_MINUTES = 5
# How much older than "now" the posted drop-in start may be: the time staff
# take between seeing the slot and saving it.
WALK_IN_MAX_AGE_MINUTES = 10


def closes_after_midnight(location, date_str):
    """Minutes from ``date_str``'s midnight to the closing of its evening when
    that is after midnight (Saturday 18:00-02:00: 1560), else None."""
    return max((closes for opens, closes in booking_rules.date_spans(
        location["businessHours"], location.get("specialDays") or {}, date.fromisoformat(date_str))
        if closes > _MIDNIGHT), default=None)


def _own_slot(location, requested_date, start_minute, minutes=None, *, by_midnight=False):
    """One slot from ``start_minute``, whatever the opening hours, lead time,
    last seating or grid say: as long as ``minutes`` or the booking time rule
    of that minute. It passes midnight only on an evening that is open past
    it (not ``by_midnight``), else it ends 23:59. None when nothing is left of
    the day or a clock change falls in it."""
    rule = booking_rules.resolve_booking_rule(
        location.get("bookingTimeRules"), location["durationMinutes"], date.fromisoformat(requested_date),
        start_minute)
    end_minute = _stored_end(start_minute + (minutes or rule["durationMinutes"]))
    if not minutes and end_minute > _MIDNIGHT and (
            by_midnight or closes_after_midnight(location, requested_date) is None):
        end_minute = _DAY_END
    if end_minute <= start_minute:
        return None
    try:
        return _slot(location, requested_date, start_minute, end_minute, rule)
    except ValueError:
        return None


def _one_slot_context(location_id, requested_date, now, location, slot):
    slots, active_tables = _layout_slots(location_id, [slot], now) if slot else ([], [])
    return {
        "locationId": location_id,
        "date": requested_date,
        "timezone": location["timezoneName"],
        "slots": slots,
        "tables": active_tables,
        **location_rules(location, requested_date),
    }


def walk_in_context(location_id, requested_date, now, *, location=None, start_time=None):
    """The drop-in view of today, or None when the location doesn't exist.

    A drop-in sits down now, so it has one slot: today (local), starting at
    the local time now rounded down to 5 minutes (12:38 -> 12:35), whatever
    the opening hours, special days, lead time or last seating say. Its
    length is the booking time rule of that minute, past midnight only on an
    evening open past it (else it ends 23:59); a table
    is free when nothing (booking, hold or block) overlaps it. A clock change
    inside it leaves no slot.

    ``start_time`` ("HH:MM", the staff POST) asks for the slot staff were
    shown: that start when it is the current one or at most
    WALK_IN_MAX_AGE_MINUTES older (on the 5-minute steps, never newer), else
    no slot. GET availability?walkIn=true and the staff POST both use this.
    Raises ValueError for another date than today (local), the same
    AvailabilityConflict / AvailabilityServiceFailure as day_context."""
    if location is None:
        location = _read_location(location_id)
    if location is None:
        return None
    now = now.astimezone(timezone.utc)
    local_now = now.astimezone(location["timezone"])
    if requested_date != local_now.date().isoformat():
        raise ValueError(WALK_IN_TODAY_ERROR)
    current = local_now.hour * 60 + local_now.minute
    current -= current % WALK_IN_STEP_MINUTES
    start = current if start_time is None else _minute_of_day(start_time)
    slot = None
    if start % WALK_IN_STEP_MINUTES == 0 and current - WALK_IN_MAX_AGE_MINUTES <= start <= current:
        slot = _own_slot(location, requested_date, start)
    context = _one_slot_context(location_id, requested_date, now, location, slot)
    if slot and slot["endMinute"] > _MIDNIGHT and not any(s["tables"] for s in context["slots"]):
        # A new floor plan takes over at midnight without any of tonight's tables.
        slot = _own_slot(location, requested_date, start, by_midnight=True)
        context = _one_slot_context(location_id, requested_date, now, location, slot)
    return context


def own_time_context(location_id, requested_date, now, start_time, minutes):
    """The day context of one booking's own start and length, for a drop-in
    that keeps its time (new tables, more guests): it may sit outside opening
    hours and off the half-hour grid. No slot once it has ended. None when
    the location doesn't exist."""
    location = _read_location(location_id)
    if location is None:
        return None
    now = now.astimezone(timezone.utc)
    slot = _own_slot(location, requested_date, _minute_of_day(start_time), minutes)
    if slot and slot["endUtc"] <= now:
        slot = None
    return _one_slot_context(location_id, requested_date, now, location, slot)


def read_location(location_id):
    """The validated location (hours, rules, time zone) or None."""
    return _read_location(location_id)


def closing_minute(location, date_str, start_minute):
    """Closing minute (above 1440 after midnight) of the opening interval a
    booking starting at ``start_minute`` belongs to on ``date_str`` (special
    days included), or None when no interval contains it."""
    for opens, closes in booking_rules.date_spans(
            location["businessHours"], location.get("specialDays") or {}, date.fromisoformat(date_str)):
        if opens <= start_minute < closes:
            return closes
    return None


def location_rules(location, requested_date):
    """The rules of one date a response or booking needs besides its slots:
    the special-day status (None on a normal day), the online table rules
    and combinations, and the largest party bookable online."""
    return {
        "day": booking_rules.day_status(
            (location.get("specialDays") or {}).get(requested_date),
            location.get("businessHours"),
            location.get("specialDays"),
        ),
        "tableRules": location.get("tableRules") or {},
        "tableCombinations": location.get("tableCombinations") or [],
        "maxPartySizeOnline": location.get("maxPartySizeOnline"),
    }


def free_tables(context, occupancies, *, ignore_reservation_id=None):
    """{startTime: {tableId: seats}} of tables free in each slot. Holds of
    ``ignore_reservation_id`` are ignored (moving an existing booking)."""
    occupied = {t["tableId"]: [] for t in context["tables"]}
    for item in occupancies:
        details = _validate_occupancy(item, context["locationId"], context["date"])
        if ignore_reservation_id and item.get("reservationId") == ignore_reservation_id:
            continue
        if details["tableId"] in occupied:
            occupied[details["tableId"]].append(
                (details["startMinute"], details["endMinute"])
            )
    result = {}
    for slot in context["slots"]:
        free = {}
        for t in slot["tables"]:
            if not any(
                _intervals_overlap(slot["startMinute"], slot["endMinute"], s, e)
                for s, e in occupied[t["tableId"]]
            ):
                free[t["tableId"]] = int(t["seats"])
        result[slot["startTime"]] = free
    return result
