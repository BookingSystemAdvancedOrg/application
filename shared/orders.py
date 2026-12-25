"""Food orders: the location's ordering policy, pricing from the menu, VAT,
signed status links, the order record and its views.

One way to order online:
    pickup  the guest orders and pays from anywhere (the restaurant's site)
            and collects at the counter when the "ready" SMS arrives

QR ordering at the table is off (owner decision 2026-11-17: ordering and
paying at the table needs a certified register). New orders are pickup
only; guests on site order and pay in the restaurant's own till. Orders
placed at a table before that keep mode "table" with tableId/tableLabel,
and every view, ticket, message and statistic still shows their table.

Order record (order table, one partition per location):
    PK LOCATION#<locationId>   SK ORDER#<date>#<orderId>       the order
    PK LOCATION#<locationId>   SK OID#<orderId>                 pointer -> date
    PK LOCATION#<locationId>   SK COUNTER#<date>                daily order number
    PK LOCATION#<locationId>   SK SLOTS#<date>                  orders per pickup time (a number per slot)

Lifecycle:
    status         pending_payment -> confirmed -> preparing -> ready -> completed
                   pending_payment -> failed       (checkout expired / payment failed)
                   confirmed|preparing|ready -> cancelled   (staff; refunded)
    paymentStatus  processing -> paid -> [partly_refunded ->] refunded | processing -> failed
                   (partly_refunded / refunded follow the card part: owner
                   refunds, cancel, Stripe Dashboard)

Prices are always read from the menu here - what the browser sent is never
trusted. Amounts are öre (Stripe's minor unit for SEK).

VAT (Sweden): alcohol 25 %; other food and drink 12 % when served at the
table (restaurant service, past table orders) and 6 % for takeaway between 2026-04-01 and
2027-12-31 (temporary food VAT cut), 12 % otherwise. Rates are per line, so
a receipt shows the split.

Location policy (location item, ``ordering``, edited by the owner):
    enabled          bool
    pickup           bool  online orders for pickup (must be on when enabled)
    (a stored or sent ``table`` flag from before 2026-11-17 is accepted and ignored)
    prepMinutes      5-180  estimate shown to the guest
    lastOrderMinutes 0-120  stop taking orders this long before closing
    maxPerSlot       1-500  most orders per 15 minute pickup time (absent = no limit)
Staff can pause ordering for a while (``orderingPausedUntil`` on the
location) when the kitchen is full.

Pickup later the same day (``pickupAt`` on the order, optional): one of
``pickup_times``. The kitchen starts at ``kitchen_at`` (pickupAt less
prepMinutes): until then the order waits. Without pickupAt an order is for
as soon as possible.

Orders per pickup time (``slotAt`` on the order: the 15 minutes it is ready
in, pickupAt or now + prepMinutes): counted in the transaction that writes
the order, given back in the one that fails or cancels it, so the count is
always the orders that exist. Counted without a limit too: one that is
turned on mid-service is right at once.
"""

import base64
import hashlib
import hmac
import json
import os
import random
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from boto3.dynamodb.conditions import Attr, Key
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

from shared import booking_rules, dynamo, http, manage_link, menu, safe_compare
from shared import payment_methods

_deserializer = TypeDeserializer()
_serializer = TypeSerializer()

CURRENCY = "sek"
MAX_QUANTITY = 20
MAX_LINES = 30
MAX_ORDER_ORE = 5_000_000  # 50 000 kr - a typo guard, not a business rule
CHECKOUT_MINUTES = 30
# Past Stripe's webhook retries (3 days): a payment or an expiry reported late still finds its order,
# so it is recorded and a reserved gift card part is given back.
PENDING_TTL_MINUTES = 4 * 24 * 60
MAX_PAUSE_MINUTES = 240
PICKUP_STEP_MINUTES = 15
MAX_PER_SLOT = 500
_SLOT_ROW_DAYS = 7  # past every write that can still give a place back (PENDING_TTL_MINUTES)
# The guest fills in the form and pays, and the kitchen presses "Påbörja", a few minutes after the time
# was offered or the ticket came: the chosen time still holds this much later.
PICKUP_GRACE = timedelta(minutes=10)

PICKUP = "pickup"
TABLE = "table"  # past QR table orders only; new orders cannot use it
MODES = (PICKUP,)

PENDING_PAYMENT = "pending_payment"
CONFIRMED = "confirmed"
PREPARING = "preparing"
READY = "ready"
COMPLETED = "completed"
CANCELLED = "cancelled"
FAILED = "failed"
OPEN_STATUSES = (CONFIRMED, PREPARING, READY)
# Staff moves: from -> allowed targets
TRANSITIONS = {
    CONFIRMED: (PREPARING, READY, COMPLETED, CANCELLED),
    PREPARING: (READY, COMPLETED, CANCELLED),
    READY: (COMPLETED, CANCELLED),
}

PAY_PROCESSING = "processing"
PAY_PAID = "paid"
PAY_FAILED = "failed"
PAY_PARTLY_REFUNDED = "partly_refunded"  # part of the card payment refunded (owner refund)
PAY_REFUNDED = "refunded"

NOTICE_CONFIRMED = "order_confirmed"   # paid: receipt email (no SMS - the kitchen hasn't seen it yet)
NOTICE_STARTED = "order_started"       # staff pressed "Påbörja": the confirmation SMS (email if no SMS possible)
NOTICE_READY = "order_ready"           # SMS (email if no SMS possible) - pickup only
NOTICE_CANCELLED = "order_cancelled"   # SMS + email, refund
NOTICE_REFUNDED = "order_refunded"     # email: the restaurant refunded (part of) the order
NOTICE_REFUND_FAILED = "order_refund_failed"  # email to the RESTAURANT: a refund came back (refund.failed)
# email to the RESTAURANT: a cancelled order's gift card is void, its part is paid back by hand
NOTICE_GIFT_CARD_UNRETURNED = "order_gift_card_unreturned"
NOTICE_TYPES = (NOTICE_CONFIRMED, NOTICE_STARTED, NOTICE_READY, NOTICE_CANCELLED, NOTICE_REFUNDED,
                NOTICE_REFUND_FAILED, NOTICE_GIFT_CARD_UNRETURNED)

VAT_ALCOHOL = 25
VAT_RESTAURANT = 12
VAT_FOOD_REDUCED = 6
_REDUCED_FROM = date(2026, 4, 1)
_REDUCED_UNTIL = date(2027, 12, 31)

_ID = re.compile(r"[0-9a-f]{32}")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_MENU_ID_MAX = 128


# QR ordering at the table is off: POST /order with mode "table" or a
# tableCode, and the old table-codes routes, answer 410 with this code and
# a guest text that sends them to the till (order and pay at the counter).
TABLE_ORDERING_OFF = "table_ordering_off"
TABLE_ORDERING_OFF_TEXT = "Beställ och betala i kassan i restaurangen."


def table_ordering_off():
    """410 for anything that would order (or set up ordering) at the table."""
    return http.respond(410, {"error": TABLE_ORDERING_OFF, "message": TABLE_ORDERING_OFF_TEXT})


class NotFound(Exception):
    pass


class InvalidState(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Closed(Exception):
    """Ordering is not possible right now (409 with the reason)."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


# --- small helpers ---------------------------------------------------------------------

def order_table():
    return os.environ["ORDER_TABLE_NAME"]


def now_utc():
    return datetime.now(timezone.utc)


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def new_id():
    return uuid.uuid4().hex


def valid_order_id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def location_pk(location_id):
    return f"LOCATION#{location_id}"


def request_order_id(tenant_id, location_id, request_id):
    """The order id of a client's requestId: the same request always names the same order."""
    return hashlib.sha256(f"order|{tenant_id}|{location_id}|{request_id}".encode("utf-8")).hexdigest()[:32]


def order_key(location_id, date_str, order_id):
    return {"PK": location_pk(location_id), "SK": f"ORDER#{date_str}#{order_id}"}


def pointer_key(location_id, order_id):
    return {"PK": location_pk(location_id), "SK": f"OID#{order_id}"}


def request_key(location_id, order_id):
    """The lease of the POST that is placing this order right now (requestId)."""
    return {"PK": location_pk(location_id), "SK": f"REQ#{order_id}"}


def counter_key(location_id, date_str):
    return {"PK": location_pk(location_id), "SK": f"COUNTER#{date_str}"}


def notice(kind, at, **extra):
    if kind not in NOTICE_TYPES:
        raise ValueError(f"unknown notice type {kind}")
    return {"id": new_id(), "type": kind, "at": iso(at), **{k: v for k, v in extra.items() if v}}


def history_entry(action, actor, at, **extra):
    entry = {"action": action, "by": actor, "at": iso(at)}
    entry.update({k: v for k, v in extra.items() if v is not None})
    return entry


def _whole(value, low, high, field):
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a whole number")
    if isinstance(value, Decimal):
        if value != value.to_integral_value():
            raise ValueError(f"{field} must be a whole number")
        value = int(value)
    if not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{field} must be a whole number between {low} and {high}")
    return value


# --- policy --------------------------------------------------------------------------

def validate_policy(raw):
    """Owner input -> stored policy (raises ValueError). None removes it."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("ordering must be an object")
    # "table" (QR ordering at the table) is accepted from older admin builds
    # and stored policies, and ignored: it is off for good.
    allowed = {"enabled", "pickup", "table", "prepMinutes", "lastOrderMinutes", "maxPerSlot"}
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ValueError(f"unsupported ordering fields: {', '.join(unknown)}")
    policy = {}
    if not isinstance(raw.get("table", False), bool):
        raise ValueError("ordering.table must be true or false")
    for flag, default in (("enabled", False), ("pickup", True)):
        value = raw.get(flag, default)
        if not isinstance(value, bool):
            raise ValueError(f"ordering.{flag} must be true or false")
        policy[flag] = value
    policy["prepMinutes"] = _whole(raw.get("prepMinutes", 20), 5, 180, "ordering.prepMinutes")
    policy["lastOrderMinutes"] = _whole(raw.get("lastOrderMinutes", 15), 0, 120,
                                        "ordering.lastOrderMinutes")
    if raw.get("maxPerSlot") is not None:
        policy["maxPerSlot"] = _whole(raw["maxPerSlot"], 1, MAX_PER_SLOT, "ordering.maxPerSlot")
    if policy["enabled"] and not policy["pickup"]:
        raise ValueError("enabled ordering needs pickup orders")
    return policy


def policy_of(location):
    """The location's policy, or None when off / missing / unreadable."""
    try:
        policy = validate_policy((location or {}).get("ordering"))
    except ValueError:
        return None
    return policy if policy and policy["enabled"] else None


def stripe_account(tenant_row, location=None):
    """Connected account the order is paid to, or None (ordering impossible):
    the location's own account (a separate company in the group) or the
    tenant's when it can take charges."""
    own = (location or {}).get("stripeAccountId")
    if isinstance(own, str) and own.startswith("acct_"):
        return own
    state = (tenant_row or {}).get("stripe") or {}
    account = state.get("accountId")
    if isinstance(account, str) and account.startswith("acct_") and state.get("chargesEnabled"):
        return account
    return None


def _timezone(location):
    try:
        return ZoneInfo((location or {}).get("timezone") or "Europe/Stockholm")
    except Exception:  # noqa: BLE001 - a broken stored zone falls back to Sweden
        return ZoneInfo("Europe/Stockholm")


def local_now(location, now):
    return now.astimezone(_timezone(location))


def awaiting_payment(item, now):
    """Unpaid with a checkout that can still be paid (the record itself is kept longer, PENDING_TTL_MINUTES)."""
    return item.get("status") == PENDING_PAYMENT and \
        str(item.get("createdAt") or "") >= iso(now - timedelta(minutes=2 * CHECKOUT_MINUTES))


def paused_until(location, now):
    raw = (location or {}).get("orderingPausedUntil")
    if not isinstance(raw, str):
        return None
    try:
        until = parse_iso(raw)
    except ValueError:
        return None
    return until if until > now else None


def _spans_today(location, local):
    """(opens, closes) minutes from today's midnight, yesterday's hours past
    midnight included (shared/booking_rules.py date_spans)."""
    hours = (location or {}).get("businessHours")
    if not isinstance(hours, dict):
        return []
    try:
        special_days = booking_rules.special_days_by_date(
            booking_rules.validate_special_days((location or {}).get("specialDays")))
    except ValueError:
        special_days = {}
    try:
        return booking_rules.date_spans(hours, special_days, local.date())
    except (KeyError, TypeError, ValueError, IndexError):
        return []


def availability(location, tenant_row, now):
    """What the guest site shows: {open, reason, pickup, prepMinutes,
    closesAt, pausedUntil}. ``reason`` when closed: disabled | no_payments
    | paused | closed."""
    policy = policy_of(location)
    if not policy:
        return {"open": False, "reason": "disabled", "pickup": False}
    base = {"pickup": policy["pickup"], "prepMinutes": policy["prepMinutes"]}
    if not stripe_account(tenant_row, location):
        return {**base, "open": False, "reason": "no_payments"}
    paused = paused_until(location, now)
    if paused:
        return {**base, "open": False, "reason": "paused", "pausedUntil": iso(paused)}
    local = local_now(location, now)
    minute = local.hour * 60 + local.minute
    for opens, closes in _spans_today(location, local):
        last = closes - policy["lastOrderMinutes"]
        if opens <= minute < last:
            return {**base, "open": True, "closesAt": _clock(closes),
                    "lastOrderAt": _clock(last)}
    return {**base, "open": False, "reason": "closed"}


def _clock(minute):
    """HH:MM of a minute from today's midnight (past midnight wraps: 1560 -> 02:00)."""
    minute %= 1440
    return f"{minute // 60:02d}:{minute % 60:02d}"


def require_open(location, tenant_row, mode, now):
    """Raises Closed unless an order in ``mode`` can be taken now; returns
    the policy."""
    state = availability(location, tenant_row, now)
    if not state["open"]:
        raise Closed(f"ordering_{state['reason']}")
    if not state.get(mode):
        raise Closed(f"ordering_{mode}_off")
    return policy_of(location)


def pickup_times(location, tenant_row, now, *, grace=timedelta(0)):
    """The times today (aware UTC, 15 minute steps on the wall clock) a guest
    can choose to collect at: the kitchen, starting prepMinutes before, starts
    while open, not before now and not during a pause, and the time is at the
    last order at the latest. Also while closed or paused right now, so lunch
    can be ordered in the morning."""
    policy = policy_of(location)
    if not policy or not stripe_account(tenant_row, location):
        return []
    prep = timedelta(minutes=policy["prepMinutes"])
    earliest = max(now - grace, paused_until(location, now) or now - grace) + prep
    local = local_now(location, now)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    times = []
    for opens, closes in _spans_today(location, local):
        first = max(opens + policy["prepMinutes"], 0)
        first += -first % PICKUP_STEP_MINUTES
        for minute in range(first, min(closes - policy["lastOrderMinutes"], 1439) + 1, PICKUP_STEP_MINUTES):
            at = (midnight + timedelta(minutes=minute)).astimezone(timezone.utc)
            if at >= earliest and at not in times:  # twice when the clock skips an hour
                times.append(at)
    return times


def require_pickup_time(location, tenant_row, mode, raw, now):
    """The guest's pickupAt as aware UTC. ValueError when it is not a time;
    Closed when nothing can be ordered or that time cannot be kept."""
    try:
        wanted = menu.parse_utc(raw)
    except ValueError:
        raise ValueError("pickupAt must be a UTC date-time ending in Z") from None
    state = availability(location, tenant_row, now)
    if state.get("reason") in ("disabled", "no_payments"):
        raise Closed(f"ordering_{state['reason']}")
    if not state.get(mode):
        raise Closed(f"ordering_{mode}_off")
    if wanted not in pickup_times(location, tenant_row, now, grace=PICKUP_GRACE):
        raise Closed("pickup_time_unavailable")
    return wanted


# --- orders per pickup time -----------------------------------------------------------

def slot_of(at):
    """The 15 minutes a time falls in (aware UTC)."""
    step = PICKUP_STEP_MINUTES * 60
    return datetime.fromtimestamp(int(at.timestamp()) // step * step, timezone.utc)


def _slots_key(location_id, slot, zone):
    return {"PK": location_pk(location_id), "SK": f"SLOTS#{local_now(zone, slot).date().isoformat()}"}


def _asap_slot(policy, now):
    return slot_of(now + timedelta(minutes=policy["prepMinutes"]))


def full_slots(location, slots):
    """Those of ``slots`` that have as many orders as the owner allows."""
    limit = (policy_of(location) or {}).get("maxPerSlot")
    if not limit:
        return set()
    counts = {}
    for sk in {_slots_key(location["locationId"], slot, location)["SK"] for slot in slots}:
        counts.update(dynamo.table(order_table()).get_item(
            Key={"PK": location_pk(location["locationId"]), "SK": sk}, ConsistentRead=True).get("Item") or {})
    return {slot for slot in slots if counts.get(iso(slot), 0) >= limit}


def ordering_state(location, tenant_row, now):
    """What the guest can choose now: availability plus pickupTimes, less the
    full ones. As soon as possible is full: closed with reason "full", and the
    first free time is offered like when the kitchen has paused."""
    state = availability(location, tenant_row, now)
    times = pickup_times(location, tenant_row, now)
    asap = _asap_slot(state, now) if state["open"] else None
    full = full_slots(location, [*(slot_of(at) for at in times), *([asap] if asap else [])])
    if asap in full:
        state = {**state, "open": False, "reason": "full"}
    return {**state, "pickupTimes": [iso(at) for at in times if slot_of(at) not in full]}


def require_slot(location, policy, pickup_at, now):
    """The slot of a new order (pickup_at None = as soon as possible). Closed
    when it is full; place_order checks again as it counts."""
    slot = slot_of(pickup_at) if pickup_at else _asap_slot(policy, now)
    if full_slots(location, [slot]):
        raise Closed("pickup_time_unavailable")
    return slot


def _typed(values):
    return {k: _serializer.serialize(v) for k, v in values.items()}


def _slot_update(item, delta, limit=None):
    slot = parse_iso(item["slotAt"])
    values = {":delta": delta, ":ttl": int((slot + timedelta(days=_SLOT_ROW_DAYS)).timestamp())}
    update = {"TableName": order_table(), "Key": _typed(_slots_key(item["locationId"], slot, item)),
              "UpdateExpression": "SET #ttl = :ttl ADD #slot :delta",
              "ExpressionAttributeNames": {"#slot": item["slotAt"], "#ttl": "ttl"}}
    if limit:
        update["ConditionExpression"] = "attribute_not_exists(#slot) OR #slot < :limit"
        values[":limit"] = limit
    return {"Update": {**update, "ExpressionAttributeValues": _typed(values)}}


def _cancel_reasons(exc):
    return [reason.get("Code") for reason in exc.response.get("CancellationReasons") or []]


def _transact(items):
    """One transaction. Orders of the same day meet on its SLOTS row: a
    conflict is tried again, a failed condition is the caller's."""
    for attempt in range(7):
        try:
            return dynamo.client().transact_write_items(TransactItems=items)
        except ClientError as exc:
            reasons = _cancel_reasons(exc)
            if "ConditionalCheckFailed" in reasons or "TransactionConflict" not in reasons or attempt == 6:
                raise
        time.sleep(random.uniform(0.01, 0.03 * 2 ** attempt))


def place_order(item, pointer, limit=None):
    """Writes a new order with its pointer and counts it in its slot, all or
    nothing. Closed when somebody else took the last place."""
    try:
        _transact([
            *({"Put": {"TableName": order_table(), "Item": _typed({k: v for k, v in row.items() if v is not None}),
                       "ConditionExpression": "attribute_not_exists(PK)"}} for row in (item, pointer)),
            _slot_update(item, 1, limit)])
    except ClientError as exc:
        if _cancel_reasons(exc)[2:] == ["ConditionalCheckFailed"]:
            raise Closed("pickup_time_unavailable") from None
        raise


def end_order(item, **update):
    """update_item for the write that fails or cancels an order: its place in
    the slot is free again in the same transaction. The caller's condition on
    the status lets only one such write through. Returns the new item."""
    if not item.get("slotAt"):  # from before orders were counted
        return dynamo.table(order_table()).update_item(ReturnValues="ALL_NEW", **update)["Attributes"]
    typed = {**update, "TableName": order_table(), "Key": _typed(update["Key"]),
             "ExpressionAttributeValues": _typed(update["ExpressionAttributeValues"])}
    try:
        _transact([{"Update": typed}, _slot_update(item, -1)])
    except ClientError as exc:
        if _cancel_reasons(exc)[:1] == ["ConditionalCheckFailed"]:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem") from exc
        raise
    return load(item["locationId"], item["orderId"])


def _prep(item):
    return timedelta(minutes=int(item.get("prepMinutes") or 20))


def kitchen_at(item):
    """When the kitchen starts on an order for later (aware UTC), or None."""
    return parse_iso(item["pickupAt"]) - _prep(item) if item.get("pickupAt") else None


def ready_estimate(item, now):
    """When an order the kitchen can start on now is ready: the guest's
    chosen time, or now + prepMinutes without one or when it can no longer
    be kept (paid or started too late)."""
    soonest = now + _prep(item)
    if item.get("pickupAt") and soonest <= parse_iso(item["pickupAt"]) + PICKUP_GRACE:
        return item["pickupAt"]
    return iso(soonest)


# --- VAT -----------------------------------------------------------------------------

def vat_rate(alcohol, mode, on_date):
    if alcohol:
        return VAT_ALCOHOL
    if mode == TABLE:
        return VAT_RESTAURANT
    return VAT_FOOD_REDUCED if _REDUCED_FROM <= on_date <= _REDUCED_UNTIL else VAT_RESTAURANT


def vat_breakdown(lines):
    """[{rate, gross, net, vat}] per rate, öre. VAT is computed on the gross
    (prices include VAT): vat = gross * rate / (100 + rate), rounded."""
    by_rate = {}
    for line in lines:
        by_rate[line["vatRate"]] = by_rate.get(line["vatRate"], 0) + line["total"]
    out = []
    for rate in sorted(by_rate):
        gross = by_rate[rate]
        vat = int((Decimal(gross) * rate / (100 + rate)).quantize(Decimal(1), rounding=ROUND_HALF_UP))
        out.append({"rate": rate, "gross": gross, "net": gross - vat, "vat": vat})
    return out


# --- request validation --------------------------------------------------------------------

LINE_TEXT_MAX = 140


def _line_text(value, field):
    """A line's note ("ingen lök") or allergy ("jordnötsallergi"): one line
    of text, no control characters; empty -> None."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text")
    text = " ".join("".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in value).split())
    if len(text) > LINE_TEXT_MAX:
        raise ValueError(f"{field} must be at most {LINE_TEXT_MAX} characters")
    return text or None


MAX_OPTION_PICKS = 30


def _line_options(raw):
    """[{group, choice}] the guest picked -> a sorted list (checked against
    the dish in price_lines)."""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_OPTION_PICKS:
        raise ValueError(f"options must be a list of at most {MAX_OPTION_PICKS}")
    out = []
    for pick in raw:
        if not isinstance(pick, dict) or set(pick) != {"group", "choice"} \
                or not all(isinstance(pick[k], str) and 0 < len(pick[k]) <= menu.OPTION_NAME_MAX for k in pick):
            raise ValueError("each option needs group and choice")
        out.append({"group": pick["group"], "choice": pick["choice"]})
    return sorted(out, key=lambda p: (p["group"], p["choice"]))


def validate_lines(raw):
    """[{menuItemId, quantity, note?, allergy?, options?}] -> [(menuItemId,
    quantity, {note?, allergy?, options?})]. Lines with the same dish, note,
    allergy and options are summed; a dish may appear at most 20 times in all."""
    if not isinstance(raw, list) or not raw:
        raise ValueError("items must be a non-empty list")
    if len(raw) > MAX_LINES:
        raise ValueError(f"items may have at most {MAX_LINES} lines")
    quantities, extras, per_dish = {}, {}, {}
    order = []
    for entry in raw:
        if not isinstance(entry, dict) or set(entry) - {"menuItemId", "quantity", "note", "allergy", "options"}:
            raise ValueError("each item needs menuItemId and quantity")
        item_id = entry.get("menuItemId")
        if not isinstance(item_id, str) or not item_id.strip() or len(item_id) > _MENU_ID_MAX \
                or "#" in item_id:
            raise ValueError("menuItemId is invalid")
        quantity = _whole(entry.get("quantity"), 1, MAX_QUANTITY, "quantity")
        extra = {k: v for k in ("note", "allergy") if (v := _line_text(entry.get(k), k))}
        picks = _line_options(entry.get("options"))
        if picks:
            extra["options"] = picks
        key = (item_id, extra.get("note"), extra.get("allergy"),
               tuple((p["group"], p["choice"]) for p in picks))
        if key not in quantities:
            order.append(key)
            quantities[key] = 0
            extras[key] = extra
        quantities[key] += quantity
        per_dish[item_id] = per_dish.get(item_id, 0) + quantity
        if per_dish[item_id] > MAX_QUANTITY:
            raise ValueError(f"quantity must be at most {MAX_QUANTITY} per dish")
    return [(key[0], quantities[key], extras[key]) for key in order]


def line_label(line):
    """The line's name with the guest's options, for receipts and checkout:
    "Pizza Margherita (Stor, Extra ost)"."""
    picks = [p.get("choice") for p in line.get("options") or [] if isinstance(p, dict) and p.get("choice")]
    name = str(line.get("name") or "")
    return f"{name} ({', '.join(picks)})" if picks else name


def _price_ore(value):
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ValueError("price")
    ore = Decimal(value) * 100
    if ore != ore.to_integral_value() or ore < 0:
        raise ValueError("price")
    return int(ore)


def price_lines(location_id, wanted, mode, on_date, *, timezone_name, at=None):
    """Reads the dishes from the menu and prices the order. Unknown,
    inactive or out-of-schedule dishes, and dishes outside their serving
    periods (own, else the category's) now (or ``at``, the pickup time) in
    the location's ``timezone_name``, ->
    ValueError("menu_item_unavailable").
    The location's categories row comes in the same read: each line keeps
    its category's name, so the kitchen routing can send a category that
    sounds like drinks ("Öl") to Dryck (shared/routing.py)."""
    menu_table = os.environ["MENU_TABLE_NAME"]
    keys = [{"PK": {"S": location_pk(location_id)}, "SK": {"S": f"MENU#{item_id}"}}
            for item_id in dict.fromkeys(w[0] for w in wanted)]
    keys.append({"PK": {"S": location_pk(location_id)}, "SK": {"S": menu.CATEGORIES_SK}})
    found, categories_row = {}, None
    request = {menu_table: {"Keys": keys, "ConsistentRead": True}}
    for _ in range(5):
        response = dynamo.client().batch_get_item(RequestItems=request)
        for raw in (response.get("Responses") or {}).get(menu_table, []):
            item = {k: _deserializer.deserialize(v) for k, v in raw.items()}
            if item.get("SK") == menu.CATEGORIES_SK:
                categories_row = item
                continue
            found[item.get("menuItemId")] = item
        request = response.get("UnprocessedKeys") or {}
        if not request:
            break
    else:
        raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException",
                                     "Message": "menu read incomplete"}}, "BatchGetItem")
    category_names = menu.category_names(categories_row)
    now = at or now_utc()
    lines = []
    for item_id, quantity, *rest in wanted:
        item = found.get(item_id)
        if not item or item.get("SK") != f"MENU#{item_id}":
            raise ValueError("menu_item_unavailable")
        try:
            available = menu.is_orderable(item, categories_row, now, timezone_name)
        except ValueError:
            available = False  # a corrupt stored bound is unavailable, not a 400 with its text
        if not available:
            raise ValueError("menu_item_unavailable")
        try:
            unit = _price_ore(item.get("price"))
        except ValueError:
            raise ValueError("menu_item_unavailable") from None
        extra = dict(rest[0]) if rest else {}
        # Option prices come from the menu too, never from the browser.
        option_ore, chosen = menu.choose_options(item, extra.pop("options", None))
        unit += option_ore
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("menu_item_unavailable")
        alcohol = item.get("alcohol") is True
        if alcohol and mode == PICKUP:
            # Restaurants may serve alcohol, not sell it to take away.
            raise ValueError("alcohol_not_for_pickup")
        lines.append({
            "menuItemId": item_id,
            "name": name.strip()[:120],
            "unitPrice": unit,
            "quantity": quantity,
            "total": unit * quantity,
            "vatRate": vat_rate(alcohol, mode, on_date),
            **({"alcohol": True} if alcohol else {}),
            **extra,
            **({"options": chosen} if chosen else {}),
            # Kitchen ticket routing, as the dish was when ordered (shared/routing.py).
            **({"category": item["category"]} if isinstance(item.get("category"), str) else {}),
            **({"categoryName": category_names[item["category"]]}
               if isinstance(item.get("category"), str) and item["category"] in category_names else {}),
            **({k: item[k] for k in menu.ROUTING_FIELDS if item.get(k)}),
        })
    total = sum(line["total"] for line in lines)
    if total <= 0:
        raise ValueError("order total must be more than 0 kr")
    if total > MAX_ORDER_ORE:
        raise ValueError("order total is too large")
    return lines, total


# --- signed codes (guest status link) ----------------------------------------------

def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sign(*parts):
    message = "|".join(str(p) for p in parts).encode("utf-8")
    # The guest-link key (shared/manage_link.py) with its own prefix per use,
    # so a signature made for one purpose never verifies for another.
    return _b64(hmac.new(manage_link._key(), message, hashlib.sha256).digest())


def status_token(item):
    return _sign("order-status", "v1", item["tenantId"], item["locationId"], item["orderId"])


def request_hash(content):
    """Keyed hash of what a guest asked for: tells a repeated POST from a changed one. Keyed, so it
    says nothing about the guest once the order is anonymised."""
    return _sign("order-request", "v1", json.dumps(content, sort_keys=True, default=str))


def token_matches(item, token):
    if not isinstance(token, str) or not token or len(token) > 256 or not item.get("tenantId"):
        return False
    return safe_compare.equal(status_token(item), token)


def status_url(site_base, item, *, slug=None):
    if not site_base:
        return None
    query = f"?restaurang={slug}" if slug else ""
    return (f"{site_base.rstrip('/')}/bestallning/{item['locationId']}/{item['orderId']}"
            f"{query}#{status_token(item)}")


# --- reading ----------------------------------------------------------------------------

def load(location_id, order_id):
    if not valid_order_id(order_id):
        raise NotFound
    tbl = dynamo.table(order_table())
    pointer = tbl.get_item(Key=pointer_key(location_id, order_id), ConsistentRead=True).get("Item")
    if not pointer or not isinstance(pointer.get("date"), str):
        raise NotFound
    item = tbl.get_item(Key=order_key(location_id, pointer["date"], order_id),
                        ConsistentRead=True).get("Item")
    if not item or item.get("locationId") != location_id:
        raise NotFound
    return item


def list_day(location_id, date_str):
    if not isinstance(date_str, str) or not _DATE.fullmatch(date_str):
        raise ValueError("date must be YYYY-MM-DD")
    try:
        date.fromisoformat(date_str)
    except ValueError:
        raise ValueError("date must be YYYY-MM-DD") from None
    tbl = dynamo.table(order_table())
    request = {
        "KeyConditionExpression": Key("PK").eq(location_pk(location_id))
        & Key("SK").begins_with(f"ORDER#{date_str}#"),
        "ConsistentRead": True,
    }
    items = []
    while True:
        page = tbl.query(**request)
        items.extend(page.get("Items") or [])
        if "LastEvaluatedKey" not in page:
            return items
        request["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def list_late(location_id, today):
    """The last LATE_DAYS' orders that were paid too late and are not settled,
    oldest first (they are on their own day, not on today's list)."""
    request = {
        "KeyConditionExpression": Key("PK").eq(location_pk(location_id)) & Key("SK").between(
            f"ORDER#{(today - timedelta(days=LATE_DAYS)).isoformat()}#", f"ORDER#{today.isoformat()}#~"),
        "FilterExpression": Attr("paidLate").eq(True),
    }
    items = []
    while True:
        page = dynamo.table(order_table()).query(**request)
        items.extend(i for i in page.get("Items") or [] if late_open(i))
        if "LastEvaluatedKey" not in page:
            return items
        request["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def next_number(location_id, date_str):
    """The day's next order number (1, 2, ...) - shown to the guest and on
    the kitchen screen."""
    result = dynamo.table(order_table()).update_item(
        Key=counter_key(location_id, date_str),
        UpdateExpression="ADD #n :one",
        ExpressionAttributeNames={"#n": "lastNumber"},
        ExpressionAttributeValues={":one": 1},
        ReturnValues="UPDATED_NEW",
    )
    return int(result["Attributes"]["lastNumber"])


# --- views -----------------------------------------------------------------------------

def _lines_view(item):
    return [{k: line[k] for k in ("menuItemId", "name", "unitPrice", "quantity", "total", "vatRate", "note",
                                  "allergy", "options") if k in line} for line in item.get("lines") or []]


# unreturnedOre is the restaurant's to do: the guest gets refundIssue instead.
GUEST_GIFT_FIELDS = ("last4", "debitedOre", "refundedOre")
STAFF_GIFT_FIELDS = (*GUEST_GIFT_FIELDS, "refundedAt", "unreturnedOre")
# How far back a late paid order is looked for (an unpaid one can be paid for PENDING_TTL_MINUTES).
LATE_DAYS = 14


def guest_view(item, location=None):
    view = {
        "orderId": item["orderId"],
        "locationId": item["locationId"],
        "number": item.get("number"),
        "status": item["status"],
        "paymentStatus": item.get("paymentStatus"),
        "mode": item["mode"],
        "tableLabel": item.get("tableLabel"),
        "lines": _lines_view(item),
        "totalAmount": item["totalAmount"],
        # Welcome-offer code: percent, saved amount (the lines are already discounted).
        "discount": item.get("discount"),
        "vat": item.get("vat") or [],
        "currency": item.get("currency", CURRENCY),
        "customerName": item.get("customerName"),
        "createdAt": item.get("createdAt"),
        "confirmedAt": item.get("confirmedAt"),
        # The guest's chosen time later the same day; absent = as soon as possible.
        "pickupAt": item.get("pickupAt"),
        "readyEstimate": item.get("readyEstimate"),
        "readyAt": item.get("readyAt"),
        "language": item.get("language", "sv"),
        # How it was paid (Swish, Klarna, Apple Pay, "Visa ****4242"...).
        "paidWith": payment_methods.view(item.get("paidWith")),
        # The gift card's part of totalAmount; the card paid the rest. A failed
        # order took nothing (its debit is given back).
        "giftCard": _gift_view(item.get("giftCard"), GUEST_GIFT_FIELDS) if item["status"] != FAILED else None,
        # A refund came back to the restaurant (refund.failed), or the gift card
        # of a cancelled order is void: the site then says the restaurant pays
        # back another way, never a method promise.
        "refundIssue": True if by_hand_total(item) else None,
        # ... and the restaurant says it has.
        "refundHandled": True if by_hand_total(item) and not repay_amount(item) else None,
        # Paid back the way the guest paid (öre); the gift card's part is giftCard.refundedOre.
        "refundedOre": max(int((item.get("refund") or {}).get("amount") or 0) - failed_refund_total(item), 0) or None,
        # Paid after the order's day: never cooked, the restaurant refunds it.
        "paidLate": True if item.get("paidLate") else None,
    }
    if location:
        view["location"] = {k: location.get(k) for k in ("name", "address", "phoneNumber")}
    return {k: v for k, v in view.items() if v is not None}


def _refund_view(record):
    if not isinstance(record, dict):
        return None
    view = {k: record[k] for k in ("amount", "at", "refundId", "status", "count") if k in record}
    view["items"] = [{k: e[k] for k in ("amount", "at", "by", "reason", "external") if k in e}
                     for e in record.get("items") or []]
    if record.get("pending"):
        view["pending"] = {k: record["pending"][k] for k in ("amount", "at") if k in record["pending"]}
    return view


def _gift_view(gift, fields=STAFF_GIFT_FIELDS):
    if not isinstance(gift, dict):
        return None
    return {k: gift[k] for k in fields if k in gift}


def staff_view(item):
    view = guest_view(item)
    kitchen = kitchen_at(item)
    view.update({
        # Until then an order for later waits: its ticket shows and prints at this time.
        "kitchenAt": iso(kitchen) if kitchen else None,
        "date": item.get("date"),
        "customerPhone": item.get("customerPhone"),
        "customerEmail": item.get("customerEmail"),
        "notes": item.get("notes"),
        "tableId": item.get("tableId"),
        "completedAt": item.get("completedAt"),
        "cancelledAt": item.get("cancelledAt"),
        "refund": _refund_view(item.get("refund")),
        "giftCard": _gift_view(item.get("giftCard")),
        "paymentMethod": item.get("paymentMethod"),
        # Refunds Stripe gave back to the balance (Swish can refuse one after
        # accepting it): the restaurant pays the guest back another way.
        "refundFailed": [{k: e[k] for k in ("amount", "at", "refundId", "method") if k in e}
                         for e in item.get("refundFailed") or []] or None,
        "history": item.get("history") or [],
        # What an owner refund can still give back (card part, öre).
        "refundable": refundable_amount(item),
        # ... and with the gift card's part: sent back as ``left`` with a refund.
        "refundLeft": refundable_amount(item) + gift_refundable(item),
        # What came back or a void gift card could not take, less what the
        # restaurant has marked as paid by hand; 0 = handled.
        "repayOre": repay_amount(item) if by_hand_total(item) else None,
        "lateOpen": late_open(item) if item.get("paidLate") else None,
    })
    if view.get("giftCard"):
        view["giftCard"]["refundableOre"] = gift_refundable(item)
    return {k: v for k, v in view.items() if v is not None}


def failed_refund_total(item):
    """öre of refunds Stripe gave back to the balance (refundFailed)."""
    return sum(int(e.get("amount") or 0) for e in item.get("refundFailed") or [] if isinstance(e, dict))


def by_hand_total(item):
    """öre the restaurant has to pay the guest another way: failed refunds and
    what a void gift card could not take. Only grows."""
    return failed_refund_total(item) + int((item.get("giftCard") or {}).get("unreturnedOre") or 0)


def repay_amount(item):
    """... less what is marked as paid (refundHandled.amount)."""
    return max(by_hand_total(item) - int((item.get("refundHandled") or {}).get("amount") or 0), 0)


def late_open(item):
    """Paid after its day and the guest does not have all the money back yet."""
    return repay_amount(item) > 0 or refundable_amount(item) + gift_refundable(item) > 0


def gift_returned(item):
    """öre of the gift card's part that is settled: back on the card, or for
    the restaurant to pay by hand because the card is void."""
    gift = item.get("giftCard") or {}
    return int(gift.get("refundedOre") or 0) + int(gift.get("unreturnedOre") or 0)


def gift_refundable(item):
    if item.get("status") not in (CONFIRMED, PREPARING, READY, COMPLETED) or item.get("paymentStatus") not in (
            PAY_PAID, PAY_PARTLY_REFUNDED, PAY_REFUNDED):
        return 0
    return max(int((item.get("giftCard") or {}).get("debitedOre") or 0) - gift_returned(item), 0)


def refundable_amount(item):
    if item.get("status") not in (CONFIRMED, PREPARING, READY, COMPLETED) or item.get("paymentStatus") not in (
            PAY_PAID, PAY_PARTLY_REFUNDED) or item.get("paymentIntentId") in (None, "-"):
        return 0
    charged = int(item.get("totalAmount") or 0) - int((item.get("giftCard") or {}).get("debitedOre") or 0)
    return max(charged - int((item.get("refund") or {}).get("amount") or 0), 0)
