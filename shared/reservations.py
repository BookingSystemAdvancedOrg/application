"""Reservation core shared by the reservation functions.

Data (see docs/RESERVATIONS.md):

  Reservation table
    LOCATION#<l> / RESERVATION#<date>#<id>   the booking (guest PII, tables,
                                             times, status, audit history)
    LOCATION#<l> / RID#<id>                  pointer id -> date, so a booking
                                             is read by key without its date
  Slot Occupancy table
    LOCATION#<l> / SLOT#<date>#<s-e>#<table> one hold per booked table - the
                                             rows get-availability excludes
    LOCATION#<l> / LOCK#<date>#<table>       per table and date version
                                             counter; every reservation write
                                             bumps it with a condition on the
                                             value read before the
                                             availability check

Double-booking protection: a booking reads the lock versions of its tables,
then the day's holds (consistent reads), checks availability with the shared
engine and commits everything in ONE transaction that also requires the lock
versions to be unchanged. Two concurrent writers to the same table and date
can never both commit - the loser gets 409 and the guest picks again.
A booking that runs past midnight has a row and a lock on both dates
(slot_rows).
Manual blocks (block-table) take the same lock.
"""

import os
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

from shared import availability, booking_rules, dynamo, email_address, table_names, tenant

# --- status ------------------------------------------------------------------

PENDING = "pending"  # card guarantee being collected (M4)
RESERVED = "reserved"
ARRIVED = "arrived"
NO_SHOW = "no_show"  # no guarantee on file: nothing to charge
CANCELLED_BY_GUEST = "cancelled_no_charge"
CANCELLED_BY_RESTAURANT = "cancelled_by_restaurant"
# Charged outcomes are written by the payment functions (M4).
CANCELLED_CHARGED = "cancelled_charged"
CANCELLED_CHARGE_FAILED = "cancelled_charge_failed"
NO_SHOW_CHARGED = "no_show_charged"
NO_SHOW_CHARGE_FAILED = "no_show_charge_failed"
EXPIRED = "expired"  # pending card guarantee never completed - tables released
# The guest picked and confirmed their table(s) and is filling in their
# details: the tables are claimed (same locks/rows as a booking) for
# HOLD_MINUTES, no guest data yet. POST .../reservations with the holdId
# turns it into the booking; DELETE .../holds/{id} or the clock releases it.
HELD = "held"
HOLD_MINUTES = 15

ACTIVE = frozenset({PENDING, RESERVED})
HOLDS_TABLES = frozenset({HELD, PENDING, RESERVED, ARRIVED})

SOURCES = frozenset({"online", "phone", "walk_in", "staff"})
LANGUAGES = frozenset({"sv", "en"})

MAX_TABLES = 6
MAX_PARTY_SIZE = 50
_NAME_MAX = 100
_NOTES_MAX = 500
_E164 = re.compile(r"\+[1-9]\d{7,14}")
_ID = re.compile(r"[0-9a-f]{32}")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TIME = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")
_TABLE_ID_MAX = 128
_DEFAULT_RETENTION_DAYS = 395  # ~13 months after the visit

_serializer = TypeSerializer()
_deserializer = TypeDeserializer()


class Conflict(Exception):
    """409: ``table_taken`` (a hold or table lock changed - pick again) or
    ``changed_retry`` (the booking itself changed meanwhile)."""

    def __init__(self, code="table_taken"):
        super().__init__(code)
        self.code = code


class NotFound(Exception):
    """No such reservation for this location (404)."""


class InvalidState(Exception):
    """The action isn't allowed in the reservation's current state (409)."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


# --- small helpers -------------------------------------------------------------

def reservation_table():
    return os.environ["RESERVATION_TABLE_NAME"]


def occupancy_table():
    return os.environ["SLOT_OCCUPANCY_TABLE_NAME"]


def now_utc():
    return datetime.now(timezone.utc)


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def new_id():
    return uuid.uuid4().hex


# --- guest notices --------------------------------------------------------------
#
# A write that the guest should hear about sets ``notice`` on the booking:
# {"id": <new uuid>, "type": <one of NOTICE_TYPES>, "at": <iso>}. The
# Reservation table's stream delivers records whose NewImage has a notice
# to the notification function, which sends only when the id is new
# (OldImage.notice.id differs) - so unrelated later writes never resend.

NOTICE_CONFIRMED = "confirmed"
NOTICE_CHANGED = "changed"
NOTICE_CANCELLED_BY_GUEST = "cancelled_by_guest"
NOTICE_CANCELLED_BY_RESTAURANT = "cancelled_by_restaurant"
NOTICE_REMINDER = "reminder"
NOTICE_FEE_CHARGED = "fee_charged"   # guest receipt for a no-show / late-cancel fee
NOTICE_FEE_FAILED = "fee_failed"     # restaurant only: the fee could not be charged
NOTICE_FEE_REFUNDED = "fee_refunded"  # guest: the restaurant refunded (part of) the fee
NOTICE_FEE_REFUND_FAILED = "fee_refund_failed"  # restaurant only: a refund came back (refund.failed)
NOTICE_CHANGED_BY_GUEST = "changed_by_guest"  # guest changed it from the manage link: guest + restaurant
NOTICE_CARD_ADDED = "card_added"  # guest: the card of a booking that grew past the threshold is saved
NOTICE_TYPES = frozenset({NOTICE_CONFIRMED, NOTICE_CHANGED, NOTICE_CANCELLED_BY_GUEST,
                          NOTICE_CANCELLED_BY_RESTAURANT, NOTICE_REMINDER,
                          NOTICE_FEE_CHARGED, NOTICE_FEE_FAILED, NOTICE_FEE_REFUNDED,
                          NOTICE_FEE_REFUND_FAILED,
                          NOTICE_CHANGED_BY_GUEST, NOTICE_CARD_ADDED})


def notice(kind, at):
    if kind not in NOTICE_TYPES:
        raise ValueError(f"unknown notice type {kind}")
    return {"id": new_id(), "type": kind, "at": iso(at)}


def can_be_notified(item):
    return bool(item.get("customerEmail") or item.get("customerPhone"))


_ASSISTANT_TEXTS = frozenset({NOTICE_CONFIRMED, NOTICE_CHANGED, NOTICE_CANCELLED_BY_GUEST})


def always_texted(item, kind):
    """The guest of a booking the phone assistant made hears about it by SMS
    whatever the restaurant's SMS setting says: without an e-mail address it
    is the only way."""
    return (kind in _ASSISTANT_TEXTS and tenant.is_system_sub(item.get("createdBy"))
            and not item.get("customerEmail"))


def notify_flag(data):
    """Staff actions notify the guest unless the body says notifyGuest=false."""
    value = data.get("notifyGuest", True)
    if not isinstance(value, bool):
        raise ValueError("notifyGuest must be true or false")
    return value


def retention_ttl(ends_at):
    days = int(os.environ.get("RESERVATION_RETENTION_DAYS", _DEFAULT_RETENTION_DAYS))
    return int((ends_at + timedelta(days=days)).timestamp())


def location_pk(location_id):
    return f"LOCATION#{location_id}"


def reservation_key(location_id, date_str, reservation_id):
    return {"PK": location_pk(location_id), "SK": f"RESERVATION#{date_str}#{reservation_id}"}


def pointer_key(location_id, reservation_id):
    return {"PK": location_pk(location_id), "SK": f"RID#{reservation_id}"}


def slot_key(location_id, date_str, start, end, table_id):
    return {"PK": location_pk(location_id), "SK": f"SLOT#{date_str}#{start}-{end}#{table_id}"}


def lock_key(location_id, date_str, table_id):
    return {"PK": location_pk(location_id), "SK": f"LOCK#{date_str}#{table_id}"}


def valid_reservation_id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


# --- request validation ----------------------------------------------------------

_SE_MOBILE_NO_ZERO = re.compile(r"7\d{8}")


def normalize_phone(raw):
    """E.164. Swedish national numbers (07x..., 08...) get +46, and so does a
    Swedish mobile number typed without the 0 ("70 123 45 67"). Swedish
    numbers need 7-9 digits after +46, mobile numbers (7...) exactly 9. Same
    rules as normalizePhone in site-kit (src/shared/phone.ts)."""
    if not isinstance(raw, str):
        raise ValueError("phone must be a string")
    digits = re.sub(r"[\s\-.]", "", raw.strip())
    digits = re.sub(r"^(\+\d{1,3})\(0\)", r"\1", digits)  # +46 (0)70... -> +4670...
    digits = digits.replace("(", "").replace(")", "")
    if digits.startswith("00"):
        digits = "+" + digits[2:]
    elif digits.startswith("0"):
        digits = "+46" + digits[1:]
    elif _SE_MOBILE_NO_ZERO.fullmatch(digits):
        digits = "+46" + digits
    if digits.startswith("+460"):
        digits = "+46" + digits[4:]  # +46 070... -> +4670...
    if not _E164.fullmatch(digits) or not _valid_swedish(digits):
        raise ValueError("phone must be a valid phone number, e.g. +46701234567")
    return digits


def _valid_swedish(e164):
    if not e164.startswith("+46"):
        return True
    national = e164[3:]
    if not 7 <= len(national) <= 9:
        return False
    return not national.startswith("7") or len(national) == 9


def _text(body, field, *, required, max_length):
    value = body.get(field)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ValueError(f"{field} is required")
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    value = " ".join(value.split()) if field != "notes" else value.strip()
    if len(value) > max_length:
        raise ValueError(f"{field} must be at most {max_length} characters")
    return value


def validate_date(value, field="date"):
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise ValueError(f"{field} must use YYYY-MM-DD")
    try:
        if datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d") != value:
            raise ValueError
    except ValueError:
        raise ValueError(f"{field} must be a real calendar date") from None
    return value


def validate_time(value, field="startTime"):
    if not isinstance(value, str) or not _TIME.fullmatch(value):
        raise ValueError(f"{field} must use HH:MM")
    return value


def validate_table_ids(value):
    if not isinstance(value, list) or not value:
        raise ValueError("tableIds must be a non-empty list")
    if len(value) > MAX_TABLES:
        raise ValueError(f"at most {MAX_TABLES} tables per booking")
    ids = []
    for item in value:
        if (
            not isinstance(item, str)
            or not item
            or item != item.strip()
            or len(item) > _TABLE_ID_MAX
            or "#" in item
        ):
            raise ValueError("tableIds must be table ids from the availability response")
        ids.append(item)
    if len(set(ids)) != len(ids):
        raise ValueError("tableIds must not repeat")
    return sorted(ids)


def validate_party_size(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_PARTY_SIZE:
        raise ValueError(f"partySize must be a whole number between 1 and {MAX_PARTY_SIZE}")
    return value


def validate_guest(body, *, require_contact, stored_email=None):
    """Guest fields. Online bookings need name, email and phone; staff
    bookings (phone / walk-in) need only a name. An edit passes the stored_email,
    which is kept even if it would not be accepted as new input."""
    name = _text(body, "name", required=True, max_length=_NAME_MAX)
    email = _text(body, "email", required=require_contact, max_length=254)
    if email is not None:
        email = email.lower()
        if email != stored_email and not email_address.is_valid(email):
            raise ValueError("email must be a valid email address")
    raw_phone = body.get("phone")
    phone = None
    if raw_phone not in (None, ""):
        phone = normalize_phone(raw_phone)
    elif require_contact:
        raise ValueError("phone is required")
    notes = _text(body, "notes", required=False, max_length=_NOTES_MAX)
    language = body.get("language", "sv")
    if language not in LANGUAGES:
        raise ValueError("language must be sv or en")
    marketing = body.get("marketingOptIn", False)
    if not isinstance(marketing, bool):
        raise ValueError("marketingOptIn must be true or false")
    return {
        "customerName": name,
        "customerEmail": email,
        "customerPhone": phone,
        "notes": notes,
        "language": language,
        "marketingOptIn": marketing,
    }


# --- availability against the engine ------------------------------------------------

def find_slot(context, start_time):
    for slot in context["slots"]:
        if slot["startTime"] == start_time:
            return slot
    return None


def check_tables(context, free, start_time, table_ids, party_size, max_party_size):
    """Raises ValueError for an impossible request (unknown slot/table, too
    many guests) and Conflict when a table is taken."""
    slot = find_slot(context, start_time)
    if slot is None:
        raise ValueError("startTime is not a bookable time for this date")
    seats_by_table = {t["tableId"]: int(t["seats"]) for t in slot["tables"]}
    unknown = [t for t in table_ids if t not in seats_by_table]
    if unknown:
        raise ValueError("tableIds contains a table that isn't bookable at this time")
    if max_party_size and party_size > max_party_size:
        raise ValueError(f"partySize must be at most {max_party_size} for online bookings")
    taken = [t for t in table_ids if t not in free.get(start_time, {})]
    if taken:
        raise Conflict("table_taken")
    seats = sum(seats_by_table[t] for t in table_ids)
    if party_size > seats:
        raise ValueError(f"the selected tables seat {seats}; choose more tables for {party_size} guests")
    return slot, seats


# --- locks -------------------------------------------------------------------------

# A booking that runs past midnight has one slot row and one lock per date and
# table: 22:30-23:59 on its own date and 00:00-00:30 on the next. So the
# availability of either date sees it, and two writers that overlap on either
# side of midnight always meet on a lock. A row and a lock are named by
# (date, start, end, table) and (date, table).

def slot_rows(date_str, start, end, table_ids):
    """The slot rows of a booking: {(date, start, end, table)}."""
    if start < end:
        spans = [(date_str, start, end)]
    else:
        spans = [(date_str, start, DAY_END), (availability.next_date(date_str), "00:00", end)]
    return {(*span, t) for span in spans for t in table_ids or []}


def item_rows(item):
    return slot_rows(item["date"], item["startTime"], item["endTime"], item.get("tableIds"))


def night_locks(date_str, table_ids):
    """The locks a booking on ``date_str`` can need before its end is known:
    its own date's and the next one's."""
    return {(d, t) for d in (date_str, availability.next_date(date_str)) for t in table_ids or []}


def read_locks(location_id, locks):
    """{(date, table): version} (0 when never locked), strongly consistent:
    read BEFORE the holds so a change in between is caught."""
    if not locks:
        return {}
    keys = [lock_key(location_id, d, t) for d, t in sorted(locks)]
    response = dynamo.client().batch_get_item(
        RequestItems={
            occupancy_table(): {
                "Keys": [{k: _serializer.serialize(v) for k, v in key.items()} for key in keys],
                "ConsistentRead": True,
            }
        }
    )
    if response.get("UnprocessedKeys"):
        raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "BatchGetItem")
    versions = {lock: 0 for lock in locks}
    for raw in response.get("Responses", {}).get(occupancy_table(), []):
        item = {k: _deserializer.deserialize(v) for k, v in raw.items()}
        _, date_str, table_id = item["SK"].split("#", 2)
        versions[(date_str, table_id)] = int(item.get("version", 0))
    return versions


def bump_locks(location_id, versions, rows):
    """Transaction items: bump the lock of every date and table in ``rows``
    iff unchanged since ``versions`` was read."""
    items = []
    for date_str, table_id in sorted({(d, t) for d, _s, _e, t in rows}):
        version = versions[(date_str, table_id)]
        expires = int((datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                       + timedelta(days=3)).timestamp())
        if version:
            condition = "version = :seen"
            values = {":seen": version, ":next": version + 1, ":ttl": expires}
        else:
            condition = "attribute_not_exists(PK)"
            values = {":next": 1, ":ttl": expires}
        items.append({
            "Update": {
                "TableName": occupancy_table(),
                "Key": serialize(lock_key(location_id, date_str, table_id)),
                "UpdateExpression": "SET version = :next, #ttl = :ttl",
                "ConditionExpression": condition,
                "ExpressionAttributeNames": {"#ttl": "ttl"},
                "ExpressionAttributeValues": serialize(values),
            }
        })
    return items


def serialize(item):
    return {k: _serializer.serialize(v) for k, v in item.items() if v is not None}


def _item_table(op):
    body = next(iter(op.values()))
    return body.get("TableName")


def transact(items):
    """Run a transaction. A failed condition or a concurrent transaction on
    the same item (TransactionConflict) becomes Conflict: ``table_taken``
    when it hit a hold/lock, ``changed_retry`` when it hit the booking."""
    try:
        dynamo.client().transact_write_items(TransactItems=items)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
            raise
        reasons = exc.response.get("CancellationReasons") or []
        failed = [
            i for i, reason in enumerate(reasons)
            if isinstance(reason, dict)
            and reason.get("Code") in ("ConditionalCheckFailed", "TransactionConflict")
        ]
        if not failed:
            raise
        tables = {_item_table(items[i]) for i in failed if i < len(items)}
        code = "table_taken" if not tables or occupancy_table() in tables else "changed_retry"
        raise Conflict(code) from None


# --- holds ---------------------------------------------------------------------------

def _row_key(location_id, row):
    return serialize(slot_key(location_id, *row))


def hold_items(location_id, rows, reservation_id, ends_at, *, now=None, hold_expires=None):
    """Claim slot rows. A row left by a table hold whose time ran
    out (holdExpiresAt passed) may be taken over - availability already
    shows those tables free. ``hold_expires`` marks this claim as such a
    hold (epoch seconds on the row)."""
    ttl = int(ends_at.timestamp())
    now_epoch = int((now or now_utc()).timestamp())
    return [
        {
            "Put": {
                "TableName": occupancy_table(),
                "Item": serialize({
                    **slot_key(location_id, *row),
                    "reservationId": reservation_id,
                    "ttl": ttl,
                    "holdExpiresAt": int(hold_expires.timestamp()) if hold_expires else None,
                }),
                "ConditionExpression": "attribute_not_exists(PK) OR holdExpiresAt <= :now",
                "ExpressionAttributeValues": serialize({":now": now_epoch}),
            }
        }
        for row in sorted(rows)
    ]


def drop_items(location_id, rows, reservation_id):
    """Delete slot rows of a reservation (a row TTL already removed is fine)."""
    return [
        {
            "Delete": {
                "TableName": occupancy_table(),
                "Key": _row_key(location_id, row),
                "ConditionExpression": "attribute_not_exists(PK) OR reservationId = :rid",
                "ExpressionAttributeValues": serialize({":rid": reservation_id}),
            }
        }
        for row in sorted(rows)
    ]


def keep_hold_items(item):
    """The table hold became a booking: its slot rows stop expiring. Only
    rows this reservation still owns - a row someone took over after the
    hold ran out fails the transaction (Conflict -> hold_expired)."""
    return [
        {
            "Update": {
                "TableName": occupancy_table(),
                "Key": _row_key(item["locationId"], row),
                "UpdateExpression": "REMOVE holdExpiresAt",
                "ConditionExpression": "reservationId = :rid",
                "ExpressionAttributeValues": serialize({":rid": item["reservationId"]}),
            }
        }
        for row in sorted(item_rows(item))
    ]


def _owned_rows(item):
    """The slot rows that still belong to this reservation (consistent
    read). A table hold's rows can be taken over by another guest once its
    time ran out - releasing must leave those alone instead of failing."""
    rows = item_rows(item)
    if not rows:
        return set()
    response = dynamo.client().batch_get_item(RequestItems={occupancy_table(): {
        "Keys": [_row_key(item["locationId"], row) for row in sorted(rows)], "ConsistentRead": True}})
    if response.get("UnprocessedKeys"):
        raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "BatchGetItem")
    owned = set()
    for raw in response.get("Responses", {}).get(occupancy_table(), []):
        row = {k: _deserializer.deserialize(v) for k, v in raw.items()}
        if row.get("reservationId") == item["reservationId"]:
            owned.add(row["SK"])
    return {row for row in rows if slot_key(item["locationId"], *row)["SK"] in owned}


def release_items(item):
    """Transaction items that give the reservation's tables back: its locks
    bumped and its slot rows deleted (only rows it still owns; nothing to
    delete once released by a no-show or cancel)."""
    location_id, rows = item["locationId"], item_rows(item)
    ops = bump_locks(location_id, read_locks(location_id, {(d, t) for d, _s, _e, t in rows}), rows)
    if item.get("holdsReleased"):
        return ops
    if item.get("status") == HELD or item.get("fromHold"):
        rows = _owned_rows(item)
    return ops + drop_items(location_id, rows, item["reservationId"])


# --- reading -------------------------------------------------------------------------

def load(location_id, reservation_id):
    """The reservation (consistent read) or raise NotFound."""
    if not valid_reservation_id(reservation_id):
        raise NotFound
    tbl = dynamo.table(reservation_table())
    pointer = tbl.get_item(Key=pointer_key(location_id, reservation_id), ConsistentRead=True).get("Item")
    if not pointer or not isinstance(pointer.get("date"), str):
        raise NotFound
    item = tbl.get_item(
        Key=reservation_key(location_id, pointer["date"], reservation_id), ConsistentRead=True
    ).get("Item")
    if not item or item.get("locationId") != location_id:
        raise NotFound
    return item


def list_day(location_id, date_str):
    tbl = dynamo.table(reservation_table())
    from boto3.dynamodb.conditions import Key

    request = {
        "KeyConditionExpression": Key("PK").eq(location_pk(location_id))
        & Key("SK").begins_with(f"RESERVATION#{date_str}#"),
        "ConsistentRead": True,
    }
    items = []
    while True:
        page = tbl.query(**request)
        items.extend(page.get("Items") or [])
        if "LastEvaluatedKey" not in page:
            break
        request["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    # Table holds (a guest still filling in the form, or one that ran out)
    # are not bookings - staff never see them.
    items = [i for i in items if i.get("status") != HELD and not i.get("holdOnly")]
    return sorted(items, key=lambda i: (i.get("startTime", ""), i.get("customerName") or "", i["reservationId"]))


PHONE_RANGE_MAX_DAYS = 62
PHONE_RANGE_MAX_ITEMS = 10
PHONE_RANGE_MAX_PAGES = 20


def list_for_phone(location_id, from_date, to_date, phone, *, limit=PHONE_RANGE_MAX_ITEMS):
    """One guest's bookings from `from_date` to `to_date` (the phone agent's
    "my booking" lookup): one key-range query over the location's days with
    the number as a filter, never a read per day. Bounded: at most `limit`
    bookings (earliest first) and PHONE_RANGE_MAX_PAGES pages."""
    tbl = dynamo.table(reservation_table())
    from boto3.dynamodb.conditions import Attr, Key

    request = {
        "KeyConditionExpression": Key("PK").eq(location_pk(location_id))
        & Key("SK").between(f"RESERVATION#{from_date}#", f"RESERVATION#{to_date}#￿"),
        "FilterExpression": Attr("customerPhone").eq(phone),
        "ConsistentRead": True,
    }
    items = []
    for _ in range(PHONE_RANGE_MAX_PAGES):
        page = tbl.query(**request)
        items.extend(i for i in page.get("Items") or [] if i.get("status") != HELD and not i.get("holdOnly"))
        if len(items) >= limit or "LastEvaluatedKey" not in page:
            break
        request["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    items.sort(key=lambda i: (i.get("date", ""), i.get("startTime", ""), i["reservationId"]))
    return items[:limit]


# --- views ---------------------------------------------------------------------------

_STAFF_FIELDS = (
    "reservationId", "locationId", "date", "startTime", "endTime", "bookedFor",
    "endsAt", "timezone", "tableIds", "tableLabels", "seats", "partySize", "layoutVersion",
    "customerName", "customerEmail", "customerPhone", "notes", "language",
    "marketingOptIn", "source", "status", "createdAt", "createdBy", "updatedAt",
    "updatedBy", "history", "guarantee", "payment", "pendingExpiresAt", "extendedMinutes",
    "cardNeeded", "leftAt", "refundFailed",
)


def _card_on_file(item):
    return bool(item.get("stripePaymentMethodId"))


def booking_rule(item):
    """The booking time rule snapshot taken when the booking was made
    ({windowId?, name?, durationMinutes, extensionAllowed,
    maxExtensionMinutes}). Bookings from before the snapshot keep their own
    length and can't be extended (staff may override)."""
    rule = item.get("bookingRule")
    if isinstance(rule, dict):
        out = {"durationMinutes": int(rule["durationMinutes"]),
               "extensionAllowed": bool(rule.get("extensionAllowed")),
               "maxExtensionMinutes": int(rule.get("maxExtensionMinutes") or 0)}
        out.update({k: rule[k] for k in ("windowId", "name") if rule.get(k)})
        return out
    minutes = int((parse_iso(item["endsAt"]) - parse_iso(item["bookedFor"])).total_seconds() // 60)
    return {"durationMinutes": minutes, "extensionAllowed": False, "maxExtensionMinutes": 0}


DAY_END = "23:59"  # how a booking that ends at midnight is stored
STAY_UNTIL_LATEST = 6 * 60  # table_orders.LATE_NIGHT_UNTIL_HOUR: then the night is over


def evening_closes_at(location, date_str):
    """When the evening of ``date_str`` closes (UTC, 06:00 at the latest) if
    that is after midnight, else None; also None for unreadable hours."""
    try:
        zone = ZoneInfo(location.get("timezone") or "Europe/Stockholm")
        next_date = date.fromisoformat(date_str) + timedelta(days=1)
        spans = booking_rules.date_spans(location["businessHours"],
                                         booking_rules.special_days_by_date(location.get("specialDays")), next_date)
    except (KeyError, TypeError, ValueError, AttributeError, ZoneInfoNotFoundError):
        return None
    closes = [min(closes, STAY_UNTIL_LATEST) for opens, closes in spans if opens < 0]
    if not closes:
        return None
    # Wall clock, then UTC: a night when the clocks change still ends at closing time.
    return (datetime.combine(next_date, time(), zone) + timedelta(minutes=max(closes))).astimezone(timezone.utc)


def stay_ends_at(item, location, ends_at):
    """When a seated guest's stay is over: the booking's end (``ends_at``),
    or closing time when the end is midnight on an evening whose opening
    hours run past it (bookings made before 2026-12-26 were cut there)."""
    if item.get("endTime") != DAY_END:
        return ends_at
    return evening_closes_at(location, item.get("date")) or ends_at


def staff_view(item):
    view = {f: item.get(f) for f in _STAFF_FIELDS if f in item}
    view["cardOnFile"] = _card_on_file(item)
    if _card_on_file(item) and isinstance(item.get("guaranteeCard"), dict):
        from shared import payment_methods  # local: keep this module's imports small
        # Which card secures the booking: "Visa ****4242", Apple Pay, Google Pay.
        card = payment_methods.view(item["guaranteeCard"])
        if card:
            view["guaranteeCard"] = card
    if item.get("bookedFor") and item.get("endsAt"):
        view["bookingRule"] = booking_rule(item)
    if isinstance(item.get("guaranteeLink"), dict):
        from shared import guarantee  # local: guarantee imports this module
        # Who texted the card link, how often, and whether staff may send it
        # again; never the url (a bearer link to the card page).
        view["guaranteeLink"] = guarantee.link_view(item, now_utc())
    if isinstance(item.get("cardLink"), dict):
        from shared import card_link  # local: card_link imports this module
        # The card link of a booking that grew past the threshold: never the url.
        view["cardLink"] = card_link.view(item, now_utc())
    return view


def guest_view(item, location=None, *, now=None):
    now = now or now_utc()
    view = {
        "reservationId": item["reservationId"],
        "status": item["status"],
        "date": item["date"],
        "startTime": item["startTime"],
        "endTime": item["endTime"],
        "timezone": item.get("timezone"),
        "partySize": item.get("partySize"),
        "tableIds": item.get("tableIds") or [],
        "customerName": item.get("customerName"),
        "cancellable": item["status"] in ACTIVE and parse_iso(item["bookedFor"]) > now,
    }
    labels = table_names.stored_labels(item)
    if labels is not None:
        view["tableLabels"] = labels
    rule = booking_rule(item)
    view.update({
        "durationMinutes": int((parse_iso(item["endsAt"]) - parse_iso(item["bookedFor"])).total_seconds() // 60),
        "extendable": rule["extensionAllowed"],
        "ruleName": rule.get("name"),
    })
    snap = item.get("guarantee")
    if isinstance(snap, dict):
        from shared import guarantee  # local: guarantee imports this module
        view["guarantee"] = {
            "cardOnFile": _card_on_file(item),
            "noShowFee": int(snap.get("noShowFee") or 0),
            "lateCancelFee": int(snap.get("lateCancelFee") or 0),
            # Kronor per guest (the totals above are öre for the whole party).
            "noShowFeePerPerson": int(snap.get("noShowFeePerPerson") or 0),
            "lateCancelFeePerPerson": int(snap.get("lateCancelFeePerPerson") or 0),
            "cancelCutoffHours": int(snap.get("cancelCutoffHours") or 0),
            # Last moment to cancel for free (UTC) - the late-cancellation fee applies after it.
            "freeCancelUntil": guarantee.free_cancel_until(item),
            "currency": snap.get("currency", "sek"),
            # What cancelling NOW would cost (öre) - shown before the guest confirms.
            "cancellationFee": guarantee.late_cancel_fee(item, now) if item["status"] in ACTIVE else 0,
        }
    if isinstance(item.get("payment"), dict):
        pay = item["payment"]
        view["fee"] = {"kind": pay.get("kind"), "status": pay.get("status"),
                       "amount": int(pay.get("amount") or 0),
                       "refundedAmount": int(pay.get("refundedAmount") or 0)}
    from shared import guest_change  # local: guest_change imports this module
    # The guest may change party, time or table from the manage link (shared/guest_change.py).
    view["changeable"] = guest_change.closed_reason(item, now) is None
    pending = guest_change.open_hold(item, now)
    if pending:
        view["changeHold"] = pending
    if location:
        view["location"] = {
            "locationId": location.get("locationId"),
            "name": location.get("name"),
            "address": location.get("address"),
            "phoneNumber": location.get("phoneNumber"),
            "email": location.get("email"),
        }
    return view


def history_entry(action, actor, at, **extra):
    entry = {"action": action, "by": actor, "at": iso(at)}
    entry.update({k: v for k, v in extra.items() if v is not None})
    return entry
