"""Catering: settings, discount tiers, pricing, the request record and its
status machine, magic links and history (infrastructure docs/CATERING-FLOW.md).

Flow:
    requested         guest sends a request from the calculator (owner: SMS + e-mail)
    offer_sent        owner sends offer version N (capacity for the date held)
    change_requested  guest asks for changes (owner revises and sends N+1)
    customer_signed   customer-first orders: the customer signed version N, the
                      restaurant signs next (shared/catering_signing.py)
    signed            both parties signed version N (binding); a private guest pays next
    confirmed         private guest paid (Stripe Checkout) / company invoiced (Stripe)
    delivered         owner marked it delivered (closed once it is also paid)
    closed            delivered and paid
    declined          owner declined the request
    rejected          guest declined the offer
    expired           request or offer ran out
    cancelled         restaurant cancelled after confirmation (refund / credit note)

Every status write is conditional on `status` and `version` (version + 1) and
appends an AUDIT# entry to catering-request-history. A write the guest or the
restaurant should hear about sets `notice` on the head item; the table's
stream delivers it to the notification function (same contract as
reservations and orders).

Amounts are öre. Prices include VAT, per line (vat_rate_for: 12 % with
service, food only by the takeaway rule; delivery and cleaning follow the
food). Only the server prices (price_request, POST .../catering/quote).

Equipment return: the guest chooses to bring dishes and equipment back
cleaned (free) or not cleaned: then the cleaning fee is trays x the
location's `cleaningFeePerTray` (a tray, a GN pan, holds about
TRAY_PORTIONS portions; the restaurant sets the count on the offer,
prefilled with estimate_trays). The request and every offer version keep
the choice, the trays and the fee (öre), so a signed version never changes
when the owner changes the fee later. Offers from before the trays keep
their fixed `totals.cleaningFee`.

Three dates, never mixed up (labels in every surface):
    Leverans                         deliveryDate + deliveryTime, the customer's wish
    Sista dag att signera            validUntil: last day the customer can sign
    Fakturan ska vara betald senast  invoiceDueDate: companies only, the invoice due date

The guest never sees per-dish prices (guest_quote, guest_offer,
guest_menu): dishes with portions, fee lines and three totals only
(GUEST_TOTALS_ONLY, on since phase D).
"""

import base64
import hashlib
import hmac
import json
import math
import os
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

import boto3
from boto3.dynamodb.conditions import Key
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

from shared import dynamo, geo, orders, safe_compare
from shared import image_focus
from shared import menu as menu_rules
from shared.menu_image import own_image_key

CURRENCY = "sek"
VAT_RATE = 12
MAX_LINES = 40
MAX_LINE_QTY = 5000
MAX_TOTAL_ORE = 50_000_000  # 500 000 kr - typo guard
NOTES_MAX = 1000
MESSAGE_MAX = 1000
TERMS_MAX = 4000

REQUESTED = "requested"
OFFER_SENT = "offer_sent"
CUSTOMER_SIGNED = "customer_signed"  # customer-first: the customer signed, the restaurant has not yet
CHANGE_REQUESTED = "change_requested"
SIGNED = "signed"
CONFIRMED = "confirmed"
DELIVERED = "delivered"
CLOSED = "closed"
DECLINED = "declined"
REJECTED = "rejected"
EXPIRED = "expired"
CANCELLED = "cancelled"
OPEN = (REQUESTED, OFFER_SENT, CUSTOMER_SIGNED, CHANGE_REQUESTED, SIGNED, CONFIRMED, DELIVERED)
HOLDS_CAPACITY = (OFFER_SENT, CUSTOMER_SIGNED, CHANGE_REQUESTED, SIGNED, CONFIRMED, DELIVERED)

# Signing order of a version (signing.signOrder). Absent = the restaurant signed first (legacy).
CUSTOMER_FIRST = "customer_first"
RESTAURANT_FIRST = "restaurant_first"

# D4 for what guests read as JSON (GET .../catering/menu, POST .../quote, the
# POST .../requests answer, the guest view of .../customer): True since
# 2026-11-30 (see catering_signing.NEW_SIGN_ORDER), live sites run 0.8.2.
# True means
# no per-dish prices (menu pricePerPortion / pricePerGuest, line unitPrice),
# no subtotal, discount or offer.totals. False keeps the fields the old
# site-kit (0.5 to 0.7) reads. Server-rendered
# surfaces (Stripe lines, e-mails, the PDF) and the guest-privacy export are
# totals only either way.
GUEST_TOTALS_ONLY = True

TRAY_PORTIONS = 14  # portions in one GN pan (bleck), for the tray estimate (mirrored in admin)
MAX_TRAYS = 200
MAX_INVOICE_DAYS_AFTER_DELIVERY = 120
# Sista dag att signera at most this many days after the offer is sent: an
# offer is not left open for signing longer than that.
MAX_SIGN_DAYS = 90
MIN_MINUTES_AHEAD = 60  # Leverans today: at least this far from now

PRIVATE = "private"
COMPANY = "company"
PICKUP = "pickup"
DELIVERY = "delivery"
CLEANED = "cleaned"
NOT_CLEANED = "not_cleaned"
EQUIPMENT_RETURNS = (CLEANED, NOT_CLEANED)

# notice types (guest and/or owner messages, shared/catering_messages.py)
N_REQUEST_RECEIVED = "catering_request_received"
N_OFFER_SENT = "catering_offer_sent"
N_CHANGE_REQUESTED = "catering_change_requested"
N_REJECTED = "catering_rejected"
N_DECLINED = "catering_declined"
N_SIGNED = "catering_signed"
N_CONFIRMED = "catering_confirmed"
N_CANCELLED = "catering_cancelled"
N_EXPIRED = "catering_expired"
N_OWNER_REMINDER = "catering_owner_reminder"  # issue 5 M5: lifecycle reminders
N_SIGN_REMINDER = "catering_sign_reminder"
N_DAY_BEFORE = "catering_day_before"
N_REFUNDED = "catering_refunded"  # the restaurant refunded (part of) a paid request without cancelling
N_CUSTOMER_SIGNED = "catering_customer_signed"  # customer-first: the owner signs next
N_COUNTERSIGN_REMINDER = "catering_countersign_reminder"
NOTICE_TYPES = (N_REQUEST_RECEIVED, N_OFFER_SENT, N_CHANGE_REQUESTED, N_REJECTED, N_DECLINED,
                N_SIGNED, N_CONFIRMED, N_CANCELLED, N_EXPIRED, N_OWNER_REMINDER, N_SIGN_REMINDER, N_DAY_BEFORE,
                N_REFUNDED, N_CUSTOMER_SIGNED, N_COUNTERSIGN_REMINDER)

_ID = re.compile(r"[0-9a-f]{32}")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TIME = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_ORG = re.compile(r"\d{6}-?\d{4}")
_POSTAL = re.compile(r"\d{3} ?\d{2}")
_ser = TypeSerializer()
_deser = TypeDeserializer()


class NotFound(Exception):
    pass


class InvalidState(Exception):
    def __init__(self, code, field=None):
        super().__init__(code)
        self.code = code
        self.field = field


class Unavailable(Exception):
    """Catering can't be requested (409 with the reason)."""

    def __init__(self, code, field=None):
        super().__init__(code)
        self.code = code
        self.field = field


class FieldError(ValueError):
    """A 400 about one input field (the body names it in `field`)."""

    def __init__(self, message, field):
        super().__init__(message)
        self.field = field


def bad_request(exc):
    """400 for a ValueError: {"error", "code", "field"?}; a FieldError names its field."""
    from shared import http, responses  # noqa: PLC0415 - only the API functions need them
    body = responses.error_fields(400, str(exc))
    if getattr(exc, "field", None):
        body["field"] = exc.field
    return http.respond(400, body)


def state_error(status, exc):
    """An InvalidState / Unavailable as {"error": code, "field"?}."""
    from shared import http  # noqa: PLC0415
    return http.respond(status, {"error": exc.code, **({"field": exc.field} if getattr(exc, "field", None) else {})})


# --- basics ----------------------------------------------------------------------------

def requests_table():
    return os.environ["CATERING_REQUESTS_TABLE_NAME"]


def history_table():
    return os.environ["CATERING_REQUEST_HISTORY_TABLE_NAME"]


def now_utc():
    return datetime.now(timezone.utc)


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso(value):
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)


def new_id():
    return uuid.uuid4().hex


def valid_id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def request_id_for(tenant_id, location_id, client_id):
    """The id of a client's requestId: the same POST always names the same request."""
    return hashlib.sha256(f"catering|{tenant_id}|{location_id}|{client_id}".encode("utf-8")).hexdigest()[:32]


def location_pk(location_id):
    return f"LOCATION#{location_id}"


def request_key(location_id, request_id):
    return {"PK": location_pk(location_id), "SK": f"REQUEST#{request_id}"}


def capacity_key(location_id, day):
    return {"PK": location_pk(location_id), "SK": f"CAPACITY#{day}"}


def serialize(item):
    return {k: _ser.serialize(v) for k, v in item.items() if v is not None}


def deserialize(raw):
    return {k: _deser.deserialize(v) for k, v in (raw or {}).items()}


def notice(kind, at, **extra):
    if kind not in NOTICE_TYPES:
        raise ValueError(f"unknown notice {kind}")
    return {"id": new_id(), "type": kind, "at": iso(at), **extra}


def whole(value, low, high, field):
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a whole number")
    if isinstance(value, Decimal):
        if value != value.to_integral_value():
            raise ValueError(f"{field} must be a whole number")
        value = int(value)
    if not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{field} must be a whole number between {low} and {high}")
    return value


def text(value, field, *, required=False, max_length=200):
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ValueError(f"{field} is required")
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    value = value.strip()
    if len(value) > max_length:
        raise ValueError(f"{field} may be at most {max_length} characters")
    return value


def kronor_to_ore(value, field):
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ValueError(f"{field} must be a number")
    ore = Decimal(value) * 100
    if ore != ore.to_integral_value() or ore < 0:
        raise ValueError(f"{field} must be at least 0 with at most two decimals")
    return int(ore)


# --- settings (location item `cateringSettings`) -------------------------------------------

DEFAULT_SETTINGS = {
    "enabled": False,
    "minPortions": 10,
    "maxPortions": 300,
    "advanceDays": 5,
    "maxPortionsPerDay": None,
    "pickup": True,
    "delivery": True,
    "deliveryArea": "",
    "maxDistanceKm": 25,
    "priceWithinLimit": 395,
    "priceBeyondLimit": 795,
    "allowOutsideArea": False,
    "cleaningFee": 0,  # legacy fixed fee (kr): kept for older admins, no new offer uses it
    "cleaningFeePerTray": 99,  # kr per GN pan (bleck) returned not cleaned
    "offerValidDays": 7,  # Sista dag att signera: days after the offer is sent
    "paymentTermsDays": 30,  # Fakturan ska vara betald senast: days after Leverans (companies)
    "requestExpiryHours": 72,
    "terms": "",
    "notifyEmail": None,
    "notifyPhone": None,
    # Issue 5: pricing, tiers and lead time go by guests (C4).
    "minGuests": 15,
    "leadTimeRules": [],  # [{fromGuests, toGuests|null, days}]; empty = advanceDays
    "deliveryBands": [],  # [{upToKm, price}]; empty = derived from the flat prices
    "maxDeliveryKm": None,  # always the last band's upToKm
    "defaultServiceIncluded": True,  # 12 % as today until the accountant confirms 6 % for food only
    "ownerReminderHours": 24,  # 0 = off
    "signReminderDaysBefore": 2,  # 0 = off
    "dayBeforeReminder": True,
    "originAddress": "",  # where deliveries start; empty = the location's address
}
RETIRED_SETTINGS = frozenset({"allowSimpleAcceptance"})
MAX_LEAD_TIME_RULES = 10
MAX_DELIVERY_BANDS = 10


def validate_settings(raw, *, phone_normalizer=None):
    """Owner input (merged over the defaults) -> stored settings."""
    if not isinstance(raw, dict):
        raise ValueError("cateringSettings must be an object")
    # BankID is the only way to accept an offer (2026-12-18): the retired switch is still
    # sent by old admin clients and found in stored settings, and is dropped silently.
    raw = {k: v for k, v in raw.items() if k not in RETIRED_SETTINGS}
    unknown = sorted(set(raw) - set(DEFAULT_SETTINGS))
    if unknown:
        raise ValueError(f"unsupported catering settings: {', '.join(unknown)}")
    s = {**DEFAULT_SETTINGS, **raw}
    out = {}
    for flag in ("enabled", "pickup", "delivery", "allowOutsideArea", "defaultServiceIncluded",
                 "dayBeforeReminder"):
        if not isinstance(s[flag], bool):
            raise ValueError(f"{flag} must be true or false")
        out[flag] = s[flag]
    out["minPortions"] = whole(s["minPortions"], 1, 5000, "minPortions")
    out["maxPortions"] = whole(s["maxPortions"], 1, 5000, "maxPortions")
    if out["minPortions"] > out["maxPortions"]:
        raise ValueError("minPortions must not be more than maxPortions")
    out["advanceDays"] = whole(s["advanceDays"], 0, 90, "advanceDays")
    out["maxPortionsPerDay"] = (None if s["maxPortionsPerDay"] is None
                                else whole(s["maxPortionsPerDay"], 1, 100000, "maxPortionsPerDay"))
    out["deliveryArea"] = text(s["deliveryArea"], "deliveryArea", max_length=80) or ""
    out["maxDistanceKm"] = whole(s["maxDistanceKm"], 0, 1000, "maxDistanceKm")
    out["priceWithinLimit"] = whole(s["priceWithinLimit"], 0, 100000, "priceWithinLimit")
    out["priceBeyondLimit"] = whole(s["priceBeyondLimit"], 0, 100000, "priceBeyondLimit")
    out["cleaningFee"] = whole(s["cleaningFee"], 0, 100000, "cleaningFee")
    out["cleaningFeePerTray"] = whole(s["cleaningFeePerTray"], 0, 10000, "cleaningFeePerTray")
    out["offerValidDays"] = whole(s["offerValidDays"], 1, 60, "offerValidDays")
    out["paymentTermsDays"] = whole(s["paymentTermsDays"], 0, 90, "paymentTermsDays")
    out["requestExpiryHours"] = whole(s["requestExpiryHours"], 12, 720, "requestExpiryHours")
    out["terms"] = text(s["terms"], "terms", max_length=TERMS_MAX) or ""
    email = text(s["notifyEmail"], "notifyEmail", max_length=254)
    if email and not _EMAIL.fullmatch(email):
        raise ValueError("notifyEmail must be a valid email address")
    out["notifyEmail"] = email.lower() if email else None
    phone = text(s["notifyPhone"], "notifyPhone", max_length=30)
    out["notifyPhone"] = phone_normalizer(phone) if phone and phone_normalizer else phone
    if out["enabled"] and not (out["pickup"] or out["delivery"]):
        raise ValueError("enabled catering needs pickup or delivery")
    out["minGuests"] = whole(s["minGuests"], 1, 5000, "minGuests")
    out["originAddress"] = text(s["originAddress"], "originAddress", max_length=200) or ""
    out["leadTimeRules"] = _lead_time_rules(s["leadTimeRules"])
    _delivery_bands(s, out)
    # A default reminder is clamped inside a short expiry, so settings that
    # never set it (older locations, partial saves) always stay valid.
    if "ownerReminderHours" not in raw:
        s["ownerReminderHours"] = min(s["ownerReminderHours"], out["requestExpiryHours"] - 1)
    if "signReminderDaysBefore" not in raw:
        s["signReminderDaysBefore"] = min(s["signReminderDaysBefore"], out["offerValidDays"] - 1)
    out["ownerReminderHours"] = whole(s["ownerReminderHours"], 0, 168, "ownerReminderHours")
    if out["ownerReminderHours"] >= out["requestExpiryHours"]:
        raise ValueError("ownerReminderHours must be less than requestExpiryHours")
    out["signReminderDaysBefore"] = whole(s["signReminderDaysBefore"], 0, 59, "signReminderDaysBefore")
    if out["signReminderDaysBefore"] >= out["offerValidDays"]:
        raise ValueError("signReminderDaysBefore must be less than offerValidDays")
    return out


def _lead_time_rules(raw):
    """Contiguous guest ranges, ascending; only the last may be open (toGuests null)."""
    if not isinstance(raw, list) or len(raw) > MAX_LEAD_TIME_RULES:
        raise ValueError(f"leadTimeRules must be a list of at most {MAX_LEAD_TIME_RULES} rules")
    rules = []
    for entry in raw:
        if not isinstance(entry, dict) or set(entry) - {"fromGuests", "toGuests", "days"}:
            raise ValueError("each lead time rule needs fromGuests, toGuests and days")
        rule = {"fromGuests": whole(entry.get("fromGuests"), 1, 5000, "fromGuests"),
                "toGuests": None if entry.get("toGuests") is None else whole(entry["toGuests"], 1, 5000, "toGuests"),
                "days": whole(entry.get("days"), 0, 90, "days")}
        if rule["toGuests"] is not None and rule["toGuests"] < rule["fromGuests"]:
            raise ValueError("toGuests must not be less than fromGuests")
        rules.append(rule)
    rules.sort(key=lambda r: r["fromGuests"])
    for prev, nxt in zip(rules, rules[1:]):
        if prev["toGuests"] is None or nxt["fromGuests"] != prev["toGuests"] + 1:
            raise ValueError("leadTimeRules must not overlap or leave gaps")
    return rules


def _delivery_bands(s, out):
    """deliveryBands + maxDeliveryKm. Without bands (older settings) the flat
    prices become one band, or two when delivery beyond the limit was allowed
    (then without an upper limit, i.e. up to 1000 km). The flat fields are
    then derived back from the bands, so the current request pricing
    (within/beyond zone) stays in step until it moves to bands."""
    raw = s["deliveryBands"]
    if not isinstance(raw, list) or len(raw) > MAX_DELIVERY_BANDS:
        raise ValueError(f"deliveryBands must be a list of at most {MAX_DELIVERY_BANDS} bands")
    if not raw:
        raw = [{"upToKm": max(1, out["maxDistanceKm"]), "price": out["priceWithinLimit"]}]
        if out["allowOutsideArea"] and raw[0]["upToKm"] < 1000:
            raw.append({"upToKm": 1000, "price": out["priceBeyondLimit"]})
        maximum = raw[-1]["upToKm"]
    else:
        maximum = s["maxDeliveryKm"]
    bands = []
    for entry in raw:
        if not isinstance(entry, dict) or set(entry) != {"upToKm", "price"}:
            raise ValueError("each delivery band needs upToKm and price")
        bands.append({"upToKm": whole(entry["upToKm"], 1, 1000, "upToKm"),
                      "price": whole(entry["price"], 0, 100000, "price")})
    if any(b["upToKm"] <= a["upToKm"] for a, b in zip(bands, bands[1:])):
        raise ValueError("deliveryBands must be in ascending order of upToKm")
    if maximum is not None and whole(maximum, 1, 1000, "maxDeliveryKm") != bands[-1]["upToKm"]:
        raise ValueError("maxDeliveryKm must be the last band's upToKm")
    out["deliveryBands"] = bands
    out["maxDeliveryKm"] = bands[-1]["upToKm"]
    out["maxDistanceKm"] = bands[0]["upToKm"]
    out["priceWithinLimit"] = bands[0]["price"]
    out["priceBeyondLimit"] = bands[-1]["price"]
    out["allowOutsideArea"] = len(bands) > 1


def settings_of(location):
    raw = (location or {}).get("cateringSettings")
    try:
        return validate_settings(raw if isinstance(raw, dict) else {})
    except ValueError:
        return dict(DEFAULT_SETTINGS)


def public_settings(settings):
    keys = ("enabled", "minPortions", "maxPortions", "advanceDays", "pickup", "delivery", "deliveryArea",
            "maxDistanceKm", "priceWithinLimit", "priceBeyondLimit", "allowOutsideArea", "cleaningFeePerTray", "terms",
            "offerValidDays", "paymentTermsDays", "minGuests", "leadTimeRules", "deliveryBands", "maxDeliveryKm",
            "defaultServiceIncluded")
    return {k: settings[k] for k in keys}


# --- discount tiers (catering-discount-tiers table) ---------------------------------------

def tiers_table():
    return os.environ["CATERING_DISCOUNT_TIERS_TABLE_NAME"]


def validate_tier(raw):
    if not isinstance(raw, dict):
        raise ValueError("tier must be an object")
    unknown = sorted(set(raw) - {"name", "fromPortions", "toPortions", "discountPercent", "active"})
    if unknown:
        raise ValueError(f"unsupported fields: {', '.join(unknown)}")
    tier = {
        "name": text(raw.get("name"), "name", required=True, max_length=40),
        "fromPortions": whole(raw.get("fromPortions"), 1, 5000, "fromPortions"),
        "toPortions": None if raw.get("toPortions") is None else whole(raw["toPortions"], 1, 5000, "toPortions"),
        "discountPercent": whole(raw.get("discountPercent", 0), 0, 50, "discountPercent"),
        "active": raw.get("active", True),
    }
    if not isinstance(tier["active"], bool):
        raise ValueError("active must be true or false")
    if tier["toPortions"] is not None and tier["toPortions"] < tier["fromPortions"]:
        raise ValueError("toPortions must not be less than fromPortions")
    return tier


def list_tiers(location_id):
    items = dynamo.table(tiers_table()).query(
        KeyConditionExpression=Key("PK").eq(location_pk(location_id)) & Key("SK").begins_with("TIER#"),
        ConsistentRead=True,
    ).get("Items") or []
    out = []
    for item in items:
        try:
            tier = validate_tier({k: item.get(k) for k in ("name", "fromPortions", "toPortions",
                                                            "discountPercent", "active")})
        except ValueError:
            continue
        out.append({"tierId": item["SK"].removeprefix("TIER#"), **tier})
    return sorted(out, key=lambda t: (t["fromPortions"], t["name"]))


def tier_for(tiers, guests):
    """The best active tier for this many guests (C4: the stored
    fromPortions/toPortions are guest counts since issue 5)."""
    best = None
    for tier in tiers:
        if not tier["active"] or guests < tier["fromPortions"]:
            continue
        if tier["toPortions"] is not None and guests > tier["toPortions"]:
            continue
        if best is None or tier["discountPercent"] > best["discountPercent"]:
            best = tier
    return best


# --- catering menu (catering-menu table: DISH# and PACKAGE# per location) ------------------

# EU 1169/2011 annex II (the 14 allergens) and the dietary labels the admin offers.
ALLERGENS = ("gluten", "crustaceans", "eggs", "fish", "peanuts", "soy", "milk", "nuts", "celery", "mustard",
             "sesame", "sulphites", "lupin", "molluscs")
DIETARY = ("vegetarian", "vegan", "gluten_free", "lactose_free")
MAX_DISHES = 200
MAX_PACKAGES = 50
MAX_PACKAGE_DISHES = 40
MAX_MENU_PRICE = 10000  # kronor per portion / guest - typo guard
DISH = "DISH#"
PACKAGE = "PACKAGE#"
_DISH_FIELDS = ("name", "description", "pricePerPortion", "allergens", "dietary", "active", "sort",
                "sourceMenuItemId", "imageKey", "imageFocus")
_PACKAGE_FIELDS = ("name", "description", "pricePerGuest", "dishIds", "minGuests", "active", "sort")


def menu_table():
    return os.environ["CATERING_MENU_TABLE_NAME"]


def menu_key(location_id, prefix, item_id):
    return {"PK": location_pk(location_id), "SK": f"{prefix}{item_id}"}


def _price(value, field):
    kronor_to_ore(value, field)  # at least 0, at most two decimals
    if Decimal(value) > MAX_MENU_PRICE:
        raise ValueError(f"{field} may be at most {MAX_MENU_PRICE}")
    return Decimal(value)


def _codes(value, allowed, field):
    if value is None:
        return []
    if not isinstance(value, list) or any(v not in allowed for v in value):
        raise ValueError(f"{field} must be a list of: {', '.join(allowed)}")
    return [v for v in allowed if v in value]


def _common(raw, fields):
    if not isinstance(raw, dict):
        raise ValueError("body must be an object")
    unknown = sorted(set(raw) - set(fields) - {"version"})
    if unknown:
        raise ValueError(f"unsupported fields: {', '.join(unknown)}")
    active = raw.get("active", True)
    if not isinstance(active, bool):
        raise ValueError("active must be true or false")
    return {"name": text(raw.get("name"), "name", required=True, max_length=120),
            "description": text(raw.get("description"), "description", max_length=500) or "",
            "active": active, "sort": whole(raw.get("sort", 0), 0, 10000, "sort")}


def validate_dish(raw, tenant_id=None, location_id=None):
    """The whole DISH# item (a PUT replaces it, so a left-out imageKey removes the photo).
    imageKey must be this tenant's own menu image for `location_id`; imageFocus is
    only kept with a key."""
    dish = _common(raw, _DISH_FIELDS)
    dish["pricePerPortion"] = _price(raw.get("pricePerPortion"), "pricePerPortion")
    dish["allergens"] = _codes(raw.get("allergens"), ALLERGENS, "allergens")
    dish["dietary"] = _codes(raw.get("dietary"), DIETARY, "dietary")
    source = text(raw.get("sourceMenuItemId"), "sourceMenuItemId", max_length=128)
    if source:
        dish["sourceMenuItemId"] = source
    image_key = own_image_key(raw.get("imageKey"), tenant_id, location_id)
    if image_key:
        dish["imageKey"] = image_key
        focus = image_focus.validate(raw).get(image_focus.FIELD)  # only checked with a key
        if focus:
            dish["imageFocus"] = focus
    return dish


def validate_package(raw, dish_ids):
    """`dish_ids`: the location's existing dish ids (a package only lists those)."""
    package = _common(raw, _PACKAGE_FIELDS)
    package["pricePerGuest"] = _price(raw.get("pricePerGuest"), "pricePerGuest")
    wanted = raw.get("dishIds")
    if not isinstance(wanted, list) or not wanted or len(wanted) > MAX_PACKAGE_DISHES:
        raise ValueError(f"dishIds must list 1 to {MAX_PACKAGE_DISHES} dishes")
    if len(set(wanted)) != len(wanted) or any(d not in dish_ids for d in wanted):
        raise ValueError("dishIds must be distinct dishes of this location")
    package["dishIds"] = list(wanted)
    if raw.get("minGuests") is not None:
        package["minGuests"] = whole(raw["minGuests"], 1, 5000, "minGuests")
    return package


def _menu_view(item, prefix, id_field):
    out = {k: v for k, v in item.items() if k not in ("PK", "SK")}
    return {id_field: item["SK"].removeprefix(prefix), **out}


_GUEST_DISH = ("dishId", "name", "description", "pricePerPortion", "allergens", "dietary", "imageKey", "imageFocus")
_GUEST_PACKAGE = ("packageId", "name", "description", "pricePerGuest", "dishIds", "minGuests")


def list_catering_menu(location_id, *, active_only=False):
    """{dishes, packages} sorted by sort then name. Active only = what a
    guest may order (guest fields only): active dishes, and active packages
    whose dishes are all active."""
    table = dynamo.table(menu_table())
    request = {"KeyConditionExpression": Key("PK").eq(location_pk(location_id)), "ConsistentRead": not active_only}
    items = []
    while True:
        page = table.query(**request)
        items += page.get("Items") or []
        if "LastEvaluatedKey" not in page:
            break
        request["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    dishes = [_menu_view(i, DISH, "dishId") for i in items if i["SK"].startswith(DISH)]
    packages = [_menu_view(i, PACKAGE, "packageId") for i in items if i["SK"].startswith(PACKAGE)]
    if active_only:
        dishes = [d for d in dishes if d.get("active") is True]
        live = {d["dishId"] for d in dishes}
        packages = [p for p in packages if p.get("active") is True and set(p.get("dishIds") or []) <= live]
    order = lambda x: (int(x.get("sort") or 0), str(x.get("name") or "").lower())  # noqa: E731
    dishes, packages = sorted(dishes, key=order), sorted(packages, key=order)
    if active_only:
        dishes = [{k: d[k] for k in _GUEST_DISH if k in d} for d in dishes]
        packages = [{k: p[k] for k in _GUEST_PACKAGE if k in p} for p in packages]
    return {"dishes": dishes, "packages": packages}


_PRICE_KEYS = ("pricePerPortion", "pricePerGuest")


def guest_menu(menu):
    """The public catering menu (GET .../catering/menu): what a guest may
    order, without prices (D4: the guest sees totals only, priced by the
    server's quote). With GUEST_TOTALS_ONLY off the prices stay (old site-kit)."""
    if not GUEST_TOTALS_ONLY:
        return {"dishes": [dict(d) for d in menu["dishes"]], "packages": [dict(p) for p in menu["packages"]]}
    return {"dishes": [{k: v for k, v in d.items() if k not in _PRICE_KEYS} for d in menu["dishes"]],
            "packages": [{k: v for k, v in p.items() if k not in _PRICE_KEYS} for p in menu["packages"]]}


# --- pricing (issue 5, M2: the server is the only source of prices) --------------------------

def vat_rate_for(service_included, day):
    """C5: catering with service (staff, serving) is a restaurant service, 12 %.
    Food without service follows the rule for takeaway orders (6 % from
    2026-04-01 to 2027-12-31, else 12 %; shared/orders.py). Delivery and
    cleaning are ancillary and follow the food. `day` is the delivery date."""
    if service_included:
        return orders.VAT_RESTAURANT
    return orders.vat_rate(False, orders.PICKUP, day)


def vat_of(gross, rate=VAT_RATE):
    return int((Decimal(gross) * rate / (100 + rate)).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def totals(lines, discount_percent, delivery_fee, cleaning_fee=0, vat_rate=VAT_RATE):
    """{subtotal, discountPercent, discount, deliveryFee, cleaningFee, total,
    vat, vatRate, vatBreakdown} in öre. The discount is on the dishes only,
    not on the fees. Prices include VAT; every line of one offer has the
    same rate (C5), so the breakdown has one row."""
    subtotal = sum(int(line["unitPrice"]) * int(line["quantity"]) for line in lines)
    discount = int((Decimal(subtotal) * int(discount_percent) / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    total = subtotal - discount + int(delivery_fee) + int(cleaning_fee)
    vat = vat_of(total, vat_rate)
    return {"subtotal": subtotal, "discountPercent": int(discount_percent), "discount": discount,
            "deliveryFee": int(delivery_fee), "cleaningFee": int(cleaning_fee), "total": total,
            "vat": vat, "vatRate": vat_rate,
            "vatBreakdown": [{"rate": vat_rate, "gross": total, "net": total - vat, "vat": vat}]}


def equipment_return(value):
    """The guest's choice; a request without one (an older site) is cleaned."""
    if value is None:
        return CLEANED
    if value not in EQUIPMENT_RETURNS:
        raise ValueError("equipmentReturn must be cleaned or not_cleaned")
    return value


def portions_for_trays(lines):
    """Portions that go in trays: lines from the menu (dish, package, legacy
    item); an offer of only custom lines counts all of them."""
    menu = [line for line in lines if any(line.get(r) for r in ("dishId", "menuItemId", "packageId"))]
    return sum(int(line["quantity"]) for line in (menu or lines))


def estimate_trays(lines):
    """GN pans (bleck) the food needs: one per TRAY_PORTIONS portions, at
    least one when there is anything (D1; admin cateringApi.ts mirrors it)."""
    if not lines:
        return 0
    return max(1, math.ceil(portions_for_trays(lines) / TRAY_PORTIONS))


def cleaning_fee(settings, choice, trays=0):
    """Öre: trays x the price per tray, only when the equipment comes back not cleaned."""
    if choice != NOT_CLEANED:
        return 0
    return int(trays) * int(settings.get("cleaningFeePerTray") or 0) * 100


def delivery_band(settings, km):
    """The first band that reaches `km`; beyond the last one there is no delivery."""
    for band in settings["deliveryBands"]:
        if km <= band["upToKm"]:
            return band
    raise Unavailable("catering_outside_area")


def origin_text(settings, location):
    return settings.get("originAddress") or (location or {}).get("address") or ""


def delivery_quote(settings, location, fulfilment, address, before_lookup=None):
    """(fee öre or None, distanceKm or None, band or None). None fee = the
    distance can't be trusted (shared/geo.py): the restaurant sets the fee
    by hand when it reviews the request."""
    if fulfilment != DELIVERY:
        return 0, None, None
    origin = origin_text(settings, location)
    stored = (location or {}).get("cateringOrigin") or {}
    position = [float(v) for v in stored["position"]] if stored.get("text") == origin and stored.get("position") \
        else None
    km = geo.distance_km(origin, geo.address_text(address), position, before_lookup) if address else None
    if km is None:
        return None, None, None
    band = delivery_band(settings, km)
    return band["price"] * 100, km, band


def read_menu(location_id, item_ids):
    menu_table = os.environ["MENU_TABLE_NAME"]
    keys = [{"PK": {"S": location_pk(location_id)}, "SK": {"S": f"MENU#{i}"}} for i in item_ids]
    found = {}
    request = {menu_table: {"Keys": keys, "ConsistentRead": True}}
    for _ in range(5):
        response = dynamo.client().batch_get_item(RequestItems=request)
        for raw in (response.get("Responses") or {}).get(menu_table, []):
            item = deserialize(raw)
            found[item.get("menuItemId")] = item
        request = response.get("UnprocessedKeys") or {}
        if not request:
            return found
    raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "menu"}},
                      "BatchGetItem")


_SELECTIONS = (("packages", "packageId"), ("dishes", "dishId"), ("items", "menuItemId"))


def validate_selection(data, guests, split=False):
    """packages [{packageId, quantity?}] (quantity = guests on that package,
    default all guests), dishes [{dishId, quantity}] (portions) and, until
    the menu migration, legacy regular-menu items [{menuItemId, quantity}].
    With `split` (D5, "Fördela mängden") dishes and items take
    {id, percent} instead of a quantity: integers 1-100 adding up to exactly
    100, and the portions come from the guests (split_portions).
    -> {"packages": [(id, qty, None)], "dishes": [(id, qty, percent|None)], "items": [...]}"""
    if not isinstance(split, bool):
        raise ValueError("split must be true or false")
    out, lines, shares = {}, 0, []
    for key, id_field in _SELECTIONS:
        raw = data.get(key)
        if raw is None:
            out[key] = []
            continue
        if not isinstance(raw, list):
            raise ValueError(f"{key} must be a list")
        quantities, order = {}, []
        for entry in raw:
            if not isinstance(entry, dict) or set(entry) - {id_field, "quantity", "percent"}:
                raise ValueError(f"each of {key} needs {id_field} and quantity")
            item_id = entry.get(id_field)
            if not isinstance(item_id, str) or not item_id.strip() or len(item_id) > 128 or "#" in item_id:
                raise ValueError(f"{id_field} is invalid")
            if key == "packages" and entry.get("percent") is not None:
                raise ValueError("percent is only for dishes")
            if split and key != "packages":
                if entry.get("quantity") is not None:
                    raise FieldError("quantity is set from percent when split is on", "split")
                amount = whole(entry.get("percent"), 1, 100, "percent")
            else:
                if entry.get("percent") is not None:
                    raise FieldError("percent needs split", "split")
                qty = entry.get("quantity", guests if key == "packages" else None)
                amount = whole(qty, 1, MAX_LINE_QTY, "quantity")
            if item_id not in quantities:
                order.append(item_id)
                quantities[item_id] = 0
            quantities[item_id] += amount
        out[key] = [(i, quantities[i]) for i in order]
        lines += len(order)
        if split and key != "packages":
            shares += [(key, i, quantities[i]) for i in order]
    if not lines:
        raise ValueError("choose at least one package or dish")
    if lines > MAX_LINES:
        raise ValueError(f"at most {MAX_LINES} lines")
    if split:
        if not shares:
            raise FieldError("split needs at least one dish", "split")
        if sum(p for _, _, p in shares) != 100:
            raise FieldError("percents must add up to 100", "split")
        portions = split_portions(guests, [p for _, _, p in shares])
        by_key = {}
        for (key, item_id, percent), qty in zip(shares, portions):
            by_key.setdefault(key, []).append((item_id, qty, percent))
        for key, _ in _SELECTIONS[1:]:
            out[key] = by_key.get(key, [])
    out = {key: [entry if len(entry) == 3 else (*entry, None) for entry in out[key]] for key, _ in _SELECTIONS}
    return out


def split_portions(guests, percents):
    """Portions per line from percents of the guests, by largest remainder:
    the sum is exactly `guests` (round(guests x p / 100) with the ties
    fixed so nothing is lost), each line at least one portion (then the sum
    may exceed guests only when there are more lines than guests)."""
    exact = [int(guests) * int(p) for p in percents]
    portions = [e // 100 for e in exact]
    left = int(guests) - sum(portions)
    for i in sorted(range(len(percents)), key=lambda i: (-(exact[i] % 100), i))[:max(0, left)]:
        portions[i] += 1
    for i, qty in enumerate(portions):
        if qty == 0:
            largest = max(range(len(portions)), key=lambda k: (portions[k], -k))
            if portions[largest] > 1:
                portions[largest] -= 1
            portions[i] = 1
    return portions


def _lines(location_id, selection, now, guests):
    lines = []
    if selection["packages"] or selection["dishes"]:
        menu = list_catering_menu(location_id, active_only=True)
        packages = {p["packageId"]: p for p in menu["packages"]}
        dishes = {d["dishId"]: d for d in menu["dishes"]}
        for package_id, qty, _ in selection["packages"]:
            package = packages.get(package_id)
            if not package:
                raise ValueError("catering_item_unavailable")
            if qty > guests:
                raise ValueError(f"{package['name']} is for at most {guests} guests")
            if qty < int(package.get("minGuests") or 1):
                raise ValueError(f"{package['name']} needs at least {int(package['minGuests'])} guests")
            lines.append({"kind": "package", "packageId": package_id, "name": str(package["name"])[:120],
                          "unitPrice": kronor_to_ore(package["pricePerGuest"], "pricePerGuest"), "quantity": qty})
        for dish_id, qty, percent in selection["dishes"]:
            dish = dishes.get(dish_id)
            if not dish:
                raise ValueError("catering_item_unavailable")
            lines.append({"kind": "dish", "dishId": dish_id, "name": str(dish["name"])[:120],
                          "unitPrice": kronor_to_ore(dish["pricePerPortion"], "pricePerPortion"), "quantity": qty,
                          **({"percent": percent} if percent is not None else {})})
    if selection["items"]:
        # Legacy: dishes of the regular menu, accepted until migrate_catering_menu.py has run.
        menu = read_menu(location_id, [i for i, _, _ in selection["items"]])
        for item_id, qty, percent in selection["items"]:
            item = menu.get(item_id)
            try:
                if not item or not menu_rules.is_available(item, now) or item.get("alcohol") is True:
                    raise ValueError("menu_item_unavailable")
                unit = kronor_to_ore(item.get("price"), "price")
            except ValueError:
                raise ValueError("menu_item_unavailable") from None
            lines.append({"kind": "menu", "menuItemId": item_id, "name": str(item.get("name") or "")[:120],
                          "unitPrice": unit, "quantity": qty, **({"percent": percent} if percent is not None else {})})
    return lines


def validate_guests(settings, value):
    """C4/M3: the number of guests drives tiers and lead time; at least minGuests."""
    if value is None or value == "":
        raise ValueError("guests is required")
    guests = whole(value, 1, 5000, "guests")
    if guests < settings["minGuests"]:
        raise ValueError(f"at least {settings['minGuests']} guests")
    return guests


def lead_days(settings, guests):
    """Days of notice for this many guests: the matching rule, else advanceDays."""
    for rule in settings["leadTimeRules"]:
        if rule["fromGuests"] <= guests and (rule["toGuests"] is None or guests <= rule["toGuests"]):
            return rule["days"]
    return settings["advanceDays"]


def local_today(location, now):
    return now.astimezone(ZoneInfo((location or {}).get("timezone") or "Europe/Stockholm")).date()


def earliest_date(settings, location, guests, now):
    """First deliverable date in the restaurant's time zone (a calendar date,
    so DST changes never move it)."""
    return (local_today(location, now) + timedelta(days=lead_days(settings, guests))).isoformat()


def price_request(location_id, settings, tiers, location, selection, guests, fulfilment, address,
                  equipment=CLEANED, day=None, now=None, before_lookup=None):
    """The full price breakdown and its snapshot: lines (packages x guests,
    dishes x portions, with the guest's percent when split), the tier
    discount by guests, the delivery band from the road distance, the
    cleaning fee (estimated trays x the price per tray) and the VAT per
    line. `day` is the delivery date (VAT), today when the guest has not
    picked one yet. Staff only as it is: guests get guest_quote()."""
    now = now or now_utc()
    lines = _lines(location_id, selection, now, guests)
    portions = sum(line["quantity"] for line in lines)
    if portions > settings["maxPortions"]:
        raise ValueError(f"at most {settings['maxPortions']} portions")
    # The discount follows what is ordered: never more guests than portions, so a large
    # guest count with a small order does not unlock a tier.
    tier_guests = min(guests, portions)
    tier = tier_for(tiers, tier_guests)
    fee, km, band = delivery_quote(settings, location, fulfilment, address, before_lookup)
    service = bool(settings["defaultServiceIncluded"])
    rate = vat_rate_for(service, day or local_today(location, now))
    for line in lines:
        line["vatRate"] = rate
    trays = estimate_trays(lines)
    result = totals(lines, tier["discountPercent"] if tier else 0, fee or 0, cleaning_fee(settings, equipment, trays),
                    rate)
    if result["total"] > MAX_TOTAL_ORE:
        raise ValueError("order total is too large")
    split = any(line.get("percent") is not None for line in lines)
    return {"lines": lines, "guests": guests, "portions": portions, "tierName": tier["name"] if tier else None,
            "equipmentReturn": equipment, **result, "serviceIncluded": service,
            "cleaningTrays": trays, "cleaningFeePerTray": int(settings.get("cleaningFeePerTray") or 0) * 100,
            **({"split": True} if split else {}),
            "distanceKm": Decimal(str(km)) if km is not None else None,
            "deliveryFeeManual": fulfilment == DELIVERY and fee is None,
            "ruleRefs": {"tierId": tier["tierId"] if tier and tier.get("tierId") else None, "tierGuests": tier_guests,
                         "deliveryBand": band, "minGuests": settings["minGuests"],
                         "leadTimeDays": lead_days(settings, guests),
                         "vat": "with_service" if service else "food"}}


def check_date(settings, location, day, now, guests):
    if day is None or day == "":
        raise ValueError("deliveryDate is required")
    try:
        wanted = date.fromisoformat(day)
    except (TypeError, ValueError):
        raise ValueError("deliveryDate must be YYYY-MM-DD") from None
    today = local_today(location, now)
    if wanted < today + timedelta(days=lead_days(settings, guests)):
        raise Unavailable("catering_too_soon", field="deliveryDate")
    if wanted > today + timedelta(days=365):
        raise ValueError("deliveryDate must be within a year")
    if closed_day(location, day):
        raise Unavailable("catering_closed_day", field="deliveryDate")
    return wanted


def closed_day(location, day):
    """A special day of kind `closed`. Fully booked periods (`closed_hours`)
    are about tables: the restaurant is open and takes catering."""
    return any(isinstance(special, dict) and special.get("date") == str(day) and special.get("kind") == "closed"
               for special in (location or {}).get("specialDays") or [])


def _tz(location):
    return ZoneInfo((location or {}).get("timezone") or "Europe/Stockholm")


def check_time(location, day, time_, now):
    """Leverans (D2.1): the local date and time must be at least
    MIN_MINUTES_AHEAD from now; only bites on a delivery today (lead time 0)."""
    if not isinstance(time_, str) or not _TIME.fullmatch(time_):
        raise ValueError("deliveryTime must be HH:MM")
    wanted = day if isinstance(day, date) else date.fromisoformat(str(day))
    hour, minute = (int(x) for x in time_.split(":"))
    at = datetime.combine(wanted, datetime.min.time().replace(hour=hour, minute=minute), tzinfo=_tz(location))
    if at < now + timedelta(minutes=MIN_MINUTES_AHEAD):
        raise Unavailable("catering_too_soon", field="deliveryTime")


def _day(value):
    return value if isinstance(value, date) else date.fromisoformat(str(value))


def default_valid_until(today, days, delivery_date):
    """Sista dag att signera (D2.2): `days` (offerValidDays) after today, but
    never later than 2 days before Leverans and never before tomorrow; when
    Leverans is too close, the day before it (today at the earliest). Admin
    defaultValidUntil mirrors it (same table tests)."""
    d = today + timedelta(days=min(int(days), MAX_SIGN_DAYS))
    if delivery_date:
        delivery = _day(delivery_date)
        latest = delivery - timedelta(days=2)
        if d > latest:
            d = latest
        if d < today + timedelta(days=1):
            d = delivery - timedelta(days=1)
        if d < today:
            d = today
    return d.isoformat()


def check_valid_until(valid, delivery_date, today, *, legacy=False):
    """Sista dag att signera: today or later and before Leverans (Leverans
    today allows today). `legacy`: versions locked before the rule (sent by
    /offer/send) may end on the delivery day as they did."""
    try:
        valid_day = date.fromisoformat(str(valid)) if valid else None
    except (TypeError, ValueError):
        valid_day = None
    if valid_day is None:
        raise ValueError("validUntil must be YYYY-MM-DD")
    if valid_day < today:
        raise ValueError("validUntil must not be in the past")
    if valid_day > today + timedelta(days=MAX_SIGN_DAYS):
        # Offers are not left open for signing longer than MAX_SIGN_DAYS.
        raise ValueError(f"validUntil must be at most {MAX_SIGN_DAYS} days from today")
    if delivery_date:
        delivery = _day(delivery_date)
        if legacy:
            if valid_day > delivery:
                raise ValueError("validUntil must not be after the delivery date")
        elif not (valid_day < delivery or (delivery == today and valid_day == today)):
            raise ValueError("validUntil must be before the delivery date")
    return valid_day


def last_signing_day(valid_until, delivery_date, lock_day, customer_first_order):
    """The last day the contract can become binding: countersignBy (customer
    first: the restaurant signs last) or validUntil (legacy: the customer)."""
    if customer_first_order:
        return _day(countersign_by(valid_until, delivery_date, lock_day))
    return _day(valid_until)


def default_invoice_due(delivery_date, terms_days, today, after=None):
    """Fakturan ska vara betald senast (D2.3, companies): Leverans +
    paymentTermsDays (30, faktura 30 dagar), today at the earliest and,
    with `after` (last_signing_day), at least the day after it."""
    due = _day(delivery_date) + timedelta(days=int(terms_days or 0)) if delivery_date else \
        today + timedelta(days=int(terms_days or 0))
    due = max(due, today)
    if after is not None:
        due = max(due, _day(after) + timedelta(days=1))
    return due.isoformat()


def check_invoice_due(due, delivery_date, today, after=None):
    """`after`: the last signing day (last_signing_day). The due date must be
    later, so the contract can still become binding on that day
    (invoice_due_ok) and the customer never signs one that cannot."""
    try:
        due_day = date.fromisoformat(str(due)) if due else None
    except (TypeError, ValueError):
        due_day = None
    if due_day is None:
        raise ValueError("invoiceDueDate must be YYYY-MM-DD")
    if due_day < today:
        raise ValueError("invoiceDueDate must not be before today")
    if after is not None and due_day <= _day(after):
        raise ValueError(f"invoiceDueDate must be after {_day(after).isoformat()}, the last day to sign")
    if delivery_date and due_day > _day(delivery_date) + timedelta(days=MAX_INVOICE_DAYS_AFTER_DELIVERY):
        raise ValueError(f"invoiceDueDate must be at most {MAX_INVOICE_DAYS_AFTER_DELIVERY} days after the "
                         "delivery date")
    return due_day


def countersign_by(valid_until, delivery_date, lock_day, max_days=90):
    """Last day the restaurant can countersign a customer-first offer (S3):
    the day before Leverans, never before the customer's deadline, never
    more than `max_days` (MAX_SIGN_DAYS) after the lock. Leverans on the
    lock day: that day."""
    valid = _day(valid_until)
    if not delivery_date:
        return valid.isoformat()
    delivery = _day(delivery_date)
    if delivery <= lock_day:
        return max(delivery, valid).isoformat()
    return max(valid, min(delivery - timedelta(days=1), lock_day + timedelta(days=max_days))).isoformat()


def pay_by(binding_day, delivery_date):
    """Private customer-first: pay online by the day before Leverans (S4),
    but never the binding day itself (a contract signed late in the evening
    must not expire unpaid minutes later): the day after it at the earliest,
    Leverans at the latest (the binding day when that is Leverans)."""
    earliest = binding_day + timedelta(days=1)
    if not delivery_date:
        return earliest.isoformat()
    delivery = _day(delivery_date)
    return min(max(earliest, delivery - timedelta(days=1)), max(delivery, binding_day)).isoformat()


def invoice_due_ok(item, today):
    """A company's invoice due date must still be at least tomorrow when the
    contract becomes binding (409 invoice_due_passed otherwise)."""
    due = item.get("invoiceDueDate") or (item.get("offer") or {}).get("invoiceDueDate")
    if item.get("customerType") != COMPANY or not due:
        return True
    return _day(due) >= today + timedelta(days=1)


def capacity_left(location_id, settings, day):
    limit = settings["maxPortionsPerDay"]
    if limit is None:
        return None
    item = dynamo.table(requests_table()).get_item(Key=capacity_key(location_id, day),
                                                   ConsistentRead=True).get("Item") or {}
    return limit - int(item.get("heldPortions") or 0)


def capacity_change(location_id, settings, day, delta):
    """Transaction item adding `delta` held portions on the day (None when
    nothing to do). Raises nothing itself; the condition fails the
    transaction when the day is full."""
    if not delta:
        return None
    update = {
        "TableName": requests_table(),
        "Key": serialize(capacity_key(location_id, day)),
        "UpdateExpression": "ADD heldPortions :d",
        "ExpressionAttributeValues": serialize({":d": int(delta)}),
    }
    limit = settings.get("maxPortionsPerDay")
    if delta > 0 and limit is not None and delta > int(limit):
        raise InvalidState("capacity_full")
    if delta > 0 and limit is not None:
        update["ConditionExpression"] = "attribute_not_exists(heldPortions) OR heldPortions <= :room"
        update["ExpressionAttributeValues"] = serialize({":d": int(delta), ":room": int(limit) - int(delta)})
    return {"Update": update}


# --- the record ------------------------------------------------------------------------------

def load(location_id, request_id):
    if not valid_id(request_id):
        raise NotFound
    item = dynamo.table(requests_table()).get_item(Key=request_key(location_id, request_id),
                                                   ConsistentRead=True).get("Item")
    if not item or item.get("locationId") != location_id:
        raise NotFound
    return item


def list_requests(location_id, *, consistent=True):
    """consistent=False reads at half the price and may miss the last second."""
    tbl = dynamo.table(requests_table())
    request = {"KeyConditionExpression": Key("PK").eq(location_pk(location_id))
               & Key("SK").begins_with("REQUEST#"), "ConsistentRead": consistent}
    items = []
    while True:
        page = tbl.query(**request)
        items.extend(page.get("Items") or [])
        if "LastEvaluatedKey" not in page:
            return items
        request["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def audit_put(request_id, action, actor, at, **extra):
    """Append-only history entry (transaction item)."""
    # time_ns keeps entries written in the same second in order
    sk = f"AUDIT#{iso(at)}#{time.time_ns():020d}"
    entry = {"PK": f"REQUEST#{request_id}", "SK": sk, "action": action, "by": actor, "at": iso(at),
             **{k: v for k, v in extra.items() if v is not None}}
    return {"Put": {"TableName": history_table(), "Item": serialize(entry),
                    "ConditionExpression": "attribute_not_exists(SK)"}}


def offer_key(request_id, version):
    return {"PK": f"REQUEST#{request_id}", "SK": f"OFFER#v{int(version):04d}"}


def load_offer(request_id, version):
    item = dynamo.table(history_table()).get_item(Key=offer_key(request_id, version),
                                                  ConsistentRead=True).get("Item")
    if not item:
        raise NotFound
    return item


def history(request_id, limit=200):
    items = dynamo.table(history_table()).query(
        KeyConditionExpression=Key("PK").eq(f"REQUEST#{request_id}") & Key("SK").begins_with("AUDIT#"),
        ScanIndexForward=False, Limit=limit,
    ).get("Items") or []
    # Webhook entries (AUDIT#STRIPE#..., AUDIT#SIGNING#...) sort after the dated
    # keys, so order by time; the sort is stable, keeping the key order for ties.
    items = sorted(items, key=lambda i: str(i.get("at") or ""), reverse=True)
    return [{k: v for k, v in i.items() if k not in ("PK", "SK")} for i in items]


def head_update(item, *, to_status=None, sets=None, removes=(), values=None, names=None, expected=None):
    """Transaction item: conditional on the status (expected, default the
    current one) and the version the caller read; bumps the version."""
    names = {"#s": "status", "#v": "version", **(names or {})}
    values = {":expected": expected or item["status"], ":version": int(item.get("version") or 0),
              ":one": 1, **(values or {})}
    parts = list(sets or [])
    if to_status:
        parts.append("#s = :to")
        values[":to"] = to_status
    parts.append("#v = :version + :one")
    expression = "SET " + ", ".join(parts)
    if removes:
        expression += " REMOVE " + ", ".join(removes)
    return {"Update": {
        "TableName": requests_table(),
        "Key": serialize(request_key(item["locationId"], item["requestId"])),
        "UpdateExpression": expression,
        "ConditionExpression": "attribute_exists(PK) AND #s = :expected AND #v = :version",
        "ExpressionAttributeNames": names,
        "ExpressionAttributeValues": serialize(values),
    }}


def transact(items):
    items = [i for i in items if i]
    try:
        dynamo.client().transact_write_items(TransactItems=items)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
            raise
        reasons = exc.response.get("CancellationReasons") or []
        for i, reason in enumerate(reasons):
            if isinstance(reason, dict) and reason.get("Code") in ("ConditionalCheckFailed", "TransactionConflict"):
                key = deserialize(next(iter(items[i].values())).get("Key") or {})
                if str(key.get("SK", "")).startswith("CAPACITY#"):
                    raise InvalidState("capacity_full") from None
                raise InvalidState("changed_retry") from None
        raise


# --- magic link ------------------------------------------------------------------------------

_link_cache = {"key": None, "at": 0.0}


class LinkKeyUnavailable(RuntimeError):
    pass


def _link_key():
    now = time.monotonic()
    if _link_cache["key"] is None or now - _link_cache["at"] > 300:
        # notification calls it CATERING_LINK_SIGNING_KEY_SECRET_ARN (it holds two link keys)
        arn = os.environ.get("LINK_SIGNING_KEY_SECRET_ARN") or os.environ.get("CATERING_LINK_SIGNING_KEY_SECRET_ARN")
        if not arn:
            raise LinkKeyUnavailable("LINK_SIGNING_KEY_SECRET_ARN is not set")
        secret = boto3.client("secretsmanager").get_secret_value(SecretId=arn).get("SecretString")
        if not isinstance(secret, str) or len(secret) < 32:
            raise LinkKeyUnavailable("catering link key missing or too short")
        _link_cache.update(key=secret.encode("utf-8"), at=now)
    return _link_cache["key"]


def reset_cache():
    _link_cache.update(key=None, at=0.0)


def request_hash(content):
    """Keyed hash of what a guest asked for: tells a repeated POST from a changed one. Keyed, so it
    says nothing about the guest once the request is anonymised."""
    message = "catering-request|v1|" + json.dumps(plain(content), sort_keys=True, default=str)
    return hmac.new(_link_key(), message.encode("utf-8"), hashlib.sha256).hexdigest()


def token_for(item):
    message = f"{item['locationId']}#{item['requestId']}#{int(item.get('linkVersion') or 1)}".encode("utf-8")
    return base64.urlsafe_b64encode(hmac.new(_link_key(), message, hashlib.sha256).digest()).rstrip(b"=").decode()


def token_matches(item, token):
    if not isinstance(token, str) or not token or len(token) > 256:
        return False
    return safe_compare.equal(token_for(item), token)


def guest_url(site_base, item, *, slug=None):
    if not site_base:
        return None
    query = f"?restaurang={slug}" if slug else ""
    return f"{site_base.rstrip('/')}/catering/{item['locationId']}/{item['requestId']}{query}#t={token_for(item)}"


def admin_url(admin_base, item):
    if not admin_base:
        return None
    return f"{admin_base.rstrip('/')}/catering/{item['locationId']}/{item['requestId']}"


# --- offer document --------------------------------------------------------------------------

def _document_kind(line):
    """How the PDF counts a line: package (guests), custom (a plain number,
    e.g. staff); dishes and menu items (portions) need no kind."""
    if line.get("packageId"):
        return "package"
    if not any(line.get(ref) for ref in ("dishId", "menuItemId")):
        return "custom"
    return None


def offer_document(item, offer, tenant_row, location, settings):
    """The exact content the guest signs: who sells, to whom, what, when,
    for how much, on which terms. Its SHA-256 is the document id shown in
    BankID and stored with the signature."""
    return {
        "type": "catering-offer",
        "requestId": item["requestId"],
        "version": int(offer["version"]),
        "seller": {"name": (tenant_row or {}).get("legalName") or (tenant_row or {}).get("name"),
                   "orgNumber": (tenant_row or {}).get("orgNumber"),
                   "location": (location or {}).get("name")},
        "customer": {"type": item.get("customerType"), "name": item.get("customerName"),
                     "companyName": item.get("companyName"), "orgNumber": item.get("orgNumber"),
                     "email": item.get("customerEmail")},
        "delivery": {"date": offer.get("deliveryDate") or item.get("deliveryDate"),
                     "time": offer.get("deliveryTime") or item.get("deliveryTime"),
                     "fulfilment": item.get("fulfilment"), "address": item.get("deliveryAddress")},
        # unitPrice stays in the signed record (the restaurant's own); the PDF of a
        # v2 document (priceView "totals") never prints it.
        "lines": [{"name": line["name"], "unitPrice": int(line["unitPrice"]), "quantity": int(line["quantity"]),
                   **({"vatRate": int(line["vatRate"])} if line.get("vatRate") is not None else {}),
                   **({"kind": _document_kind(line)} if offer.get("signOrder") and _document_kind(line) else {})}
                  for line in offer["lines"]],
        "totals": {k: int(offer["totals"][k]) for k in ("subtotal", "discount", "deliveryFee", "total", "vat")},
        **_equipment_terms(offer),
        **_issue5_terms(item, offer),
        **_v2_terms(item, offer),
        "currency": CURRENCY,
        "validUntil": offer["validUntil"],
        "paymentTermsDays": int(settings.get("paymentTermsDays") or 0) if item.get("customerType") == COMPANY else 0,
        "terms": offer.get("terms") or "",
        "message": offer.get("message") or "",
    }


def _equipment_terms(offer):
    """Signed with the offer. Left out of offers sent before the choice
    existed, so their document (and its hash) reads as it did."""
    if not offer.get("equipmentReturn"):
        return {}
    out = {"equipmentReturn": offer["equipmentReturn"], "cleaningFee": int(offer["totals"].get("cleaningFee") or 0)}
    if offer.get("cleaningTrays") is not None:  # D1: trays x price per tray (öre)
        out.update(cleaningTrays=int(offer["cleaningTrays"]), cleaningFeePerTray=int(offer.get("cleaningFeePerTray") or 0))
    return out


def _v2_terms(item, offer):
    """Catering v2 (every version locked since D1 to D6 carries signOrder):
    who signs first, the three dates and that the PDF shows totals only.
    Left out of older offers, so their document (and its hash) reads as it did."""
    if not offer.get("signOrder"):
        return {}
    out = {"signOrder": offer["signOrder"], "signingDeadline": offer["validUntil"], "priceView": "totals",
           "discountPercent": int(offer["totals"].get("discountPercent") or 0)}
    if item.get("customerType") == COMPANY and offer.get("invoiceDueDate"):
        out["invoiceDueDate"] = offer["invoiceDueDate"]
    return out


def _issue5_terms(item, offer):
    """VAT rate, service, guests and the company signatory (issue 5). Left
    out of older offers, so their document (and its hash) reads as it did."""
    if offer.get("serviceIncluded") is None:
        return {}
    out = {"serviceIncluded": bool(offer["serviceIncluded"]), "vatRate": int(offer["totals"]["vatRate"]),
           "guests": int(item["guests"]) if item.get("guests") else None}
    if item.get("signatory"):
        out["signatory"] = {k: item["signatory"].get(k) for k in ("name", "role")}
    return out


def plain(value):
    """DynamoDB's Decimals back to int/float, so a document read back from
    the table hashes exactly like the one that was signed."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v) for v in value]
    return value


def document_hash(document):
    canonical = json.dumps(plain(document), ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def money(ore):
    text_ = f"{int(ore) / 100:,.2f}".replace(",", " ").replace(".", ",")
    return (text_[:-3] if text_.endswith(",00") else text_) + " kr"


# --- views -----------------------------------------------------------------------------------

_GUEST_FIELDS = ("requestId", "locationId", "status", "customerType", "customerName", "companyName",
                 "orgNumber", "invoiceReference", "deliveryDate", "deliveryTime", "fulfilment",
                 "deliveryZone", "deliveryAddress", "guests", "notes", "request", "createdAt",
                 "currentOfferVersion", "validUntil", "signedAt", "signedOfferVersion", "paid",
                 "invoiceNumber", "invoiceUrl", "invoiceStatus", "declineReason", "cancelReason",
                 "changeMessage", "delivered", "equipmentReturn", "serviceIncluded", "restaurantSignedAt",
                 "signatory", "paidWith", "customerSignedAt")
# personalNumberMasked: staff only (staff_view returns signing; the guest view does not)
_SIGNER_FIELDS = ("name", "personalNumberMasked", "role", "method", "signedAt")
SIGNING_OPEN_SECONDS = 180  # BankID keeps an order open (and a completion collectable) about 3 minutes


def signing_open(item, role, now=None):
    """`role` has a BankID order on the current version that may have been
    signed in the app without a page collecting it (an orderRef, no signedAt,
    started under SIGNING_OPEN_SECONDS ago), or a completion that was saved
    (signedAt) but not yet recorded. The pages poll once on load (and when
    they become visible again) while it is set."""
    s = item.get("signing") or {}
    if int(s.get("offerVersion") or 0) != int(item.get("currentOfferVersion") or 0) \
            or (s.get("signatures") or {}).get(role):
        return False
    from shared import signing  # noqa: PLC0415 - catering stays importable without the signing modules
    if signing.retired(s.get("order")):
        return False  # nothing to collect: the party starts again with BankID (catering_signing.begin)
    session = ((s.get("order") or {}).get("sessions") or {}).get(role) or {}
    if session.get("signedAt"):
        return True  # a completion saved but not recorded (record() failed): a poll finishes it
    if not session.get("orderRef"):
        return False
    started = int(session.get("startedAt") or 0)
    return (now if now is not None else time.time()) - started < SIGNING_OPEN_SECONDS


def _signing_view(item):
    """Who has signed the current version, without evidence keys or provider state."""
    s = item.get("signing") or {}
    if not s.get("order"):
        return None
    sigs = s.get("signatures") or {}
    return {"offerVersion": int(s["offerVersion"]), "pdfSha256": s.get("pdfSha256"),
            **{role: {k: sigs[role].get(k) for k in _SIGNER_FIELDS if sigs[role].get(k) is not None}
               for role in ("restaurant", "customer") if sigs.get(role)}}


def customer_first(item):
    """The current version is signed customer first (signing.signOrder); absent = legacy."""
    return (item.get("signing") or {}).get("signOrder") == CUSTOMER_FIRST


def offer_at_customer(item):
    """The current version has reached the guest. Customer first: sent at
    lock. Legacy: the restaurant signed it and sent it; versions locked
    before the send step went out on the restaurant's signature (no
    signing.sendRequired)."""
    if customer_first(item):
        return bool(item.get("sentToCustomerAt"))
    if not item.get("restaurantSignedAt"):
        return False
    return bool(item.get("sentToCustomerAt")) or not (item.get("signing") or {}).get("sendRequired")


def guest_saw_offer(item):
    """An earlier version reached the guest: guestOfferSent (set on every
    send, kept through revisions and change requests) or the current
    version is at the guest right now."""
    return bool(item.get("guestOfferSent")) or offer_at_customer(item)


def guest_channels(item):
    """How the guest hears about an offer: the e-mail always (when the request
    has one), the SMS only to a Nordic mobile number (sms.textable), the same
    test the notification uses. A landline or foreign number: e-mail only."""
    from shared import sms  # local: sms reads the environment, catering is imported everywhere
    return ["email"] * bool(item.get("customerEmail")) + ["sms"] * bool(sms.textable(item.get("customerPhone")))


def offer_sent_notice(item, now, version, **extra):
    """catering_offer_sent for version; revised only when an earlier version
    actually reached the guest (not by version number: restaurant first can
    lock several versions before sending one)."""
    return notice(N_OFFER_SENT, now, version=version, **({"revised": True} if guest_saw_offer(item) else {}),
                  **extra)


_GUEST_QUOTE = ("guests", "portions", "split", "tierName", "discountPercent", "deliveryFee", "deliveryFeeManual",
                "distanceKm", "equipmentReturn", "cleaningTrays", "cleaningFeePerTray", "cleaningFee", "vat",
                "vatRate", "total", "serviceIncluded", "earliestDate")
_GUEST_LINE = ("kind", "dishId", "packageId", "menuItemId", "name", "quantity", "percent")
# D4: never in anything a guest can read while GUEST_TOTALS_ONLY (guard tests walk every guest
# response for these); the guest-privacy export strips them (and "discount") always.
PRICE_FIELDS = ("unitPrice", "pricePerPortion", "pricePerGuest", "subtotal")
# What the old site-kit (0.7.x) reads while GUEST_TOTALS_ONLY is False, with the values dev served.
_LEGACY_QUOTE = ("subtotal", "discount")
_LEGACY_LINE = ("unitPrice",)


def _line_kind(line):
    if line.get("kind"):
        return line["kind"]
    return next((k for ref, k in (("packageId", "package"), ("dishId", "dish"), ("menuItemId", "menu"))
                 if line.get(ref)), "custom")


def _guest_lines(lines, keys=_GUEST_LINE):
    legacy = () if GUEST_TOTALS_ONLY else _LEGACY_LINE
    return [{**{k: line[k] for k in (*keys, *legacy) if line.get(k) is not None}, "kind": _line_kind(line)}
            for line in lines or []]


def guest_quote(priced):
    """The guest's projection of a price snapshot (quote, request): dishes
    with portions (and percent), fees as their own amounts and three totals
    (totalExVat, vat, total). No unit prices, no subtotal, no discount amount
    (with GUEST_TOTALS_ONLY off: the old site-kit's unitPrice, subtotal, discount)."""
    priced = priced or {}
    keys = _GUEST_QUOTE if GUEST_TOTALS_ONLY else (*_GUEST_QUOTE, *_LEGACY_QUOTE)
    out = {k: priced[k] for k in keys if k in priced}
    out["lines"] = _guest_lines(priced.get("lines"))
    out["split"] = bool(priced.get("split"))
    if priced.get("total") is not None:
        out["totalExVat"] = int(priced["total"]) - int(priced.get("vat") or 0)
    return out


def guest_offer(item, offer):
    """The guest's projection of an offer version (D4). With
    GUEST_TOTALS_ONLY off also the old site-kit's line unitPrice and totals
    (the stored offer totals, as dev served them)."""
    t = offer.get("totals") or {}
    out = {
        "version": int(offer["version"]),
        "lines": _guest_lines(offer.get("lines"), ("name", "quantity")),
        "deliveryFee": int(t.get("deliveryFee") or 0),
        "discountPercent": int(t.get("discountPercent") or 0),
        "equipmentReturn": offer.get("equipmentReturn"),
        "cleaningFee": int(t.get("cleaningFee") or 0),
        "totalExVat": int(t.get("total") or 0) - int(t.get("vat") or 0),
        "vat": int(t.get("vat") or 0),
        "vatRate": int(t.get("vatRate") or VAT_RATE),
        "total": int(t.get("total") or 0),
        "validUntil": offer.get("validUntil"),
        "deliveryDate": offer.get("deliveryDate") or item.get("deliveryDate"),
        "deliveryTime": offer.get("deliveryTime") or item.get("deliveryTime"),
        "message": offer.get("message"),
        "terms": offer.get("terms"),
        "documentHash": offer.get("documentHash"),
        "sentAt": offer.get("createdAt"),
    }
    if offer.get("cleaningTrays") is not None:
        out.update(cleaningTrays=int(offer["cleaningTrays"]), cleaningFeePerTray=int(offer.get("cleaningFeePerTray") or 0))
    if item.get("customerType") == COMPANY and offer.get("invoiceDueDate"):
        out["invoiceDueDate"] = offer["invoiceDueDate"]
    if not GUEST_TOTALS_ONLY and "totals" in offer:
        out["totals"] = offer["totals"]  # old site-kit: offer.totals.{total, vat, discount, ...}
    return out


def guest_view(item, offer=None, location=None, settings=None):
    view = {k: item.get(k) for k in _GUEST_FIELDS if item.get(k) is not None}
    if item.get("request"):
        view["request"] = guest_quote(item["request"])
    cf = customer_first(item)
    if not offer_at_customer(item):
        # To the guest the restaurant has not signed until it sent the version.
        view.pop("restaurantSignedAt", None)
    signer = (item.get("signature") or {}).get("name")
    if signer:
        view["signedBy"] = signer
        view["signedMethod"] = (item.get("signature") or {}).get("method") or "bankid"
    if offer:
        view["offer"] = guest_offer(item, offer)
    if location:
        view["location"] = {k: location.get(k) for k in ("name", "address", "phoneNumber", "email")}
    if item.get("customerType") == COMPANY:
        if settings:
            view["paymentTermsDays"] = settings.get("paymentTermsDays")  # older sites; new ones show invoiceDueDate
        due = item.get("invoiceDueDate") or (item.get("offer") or {}).get("invoiceDueDate")
        if due:
            view["invoiceDueDate"] = due
    elif item.get("payBy"):
        view["payBy"] = item["payBy"]
    signing_view = _signing_view(item)
    current = bool(signing_view) and signing_view["offerVersion"] == int(item.get("currentOfferVersion") or 0)
    # Customer first: the guest signs as soon as the version is sent. Legacy: after the
    # restaurant has signed and sent it, the current version only (offers sent before
    # issue 5 M4 have no signing order: the restaurant sends them again).
    view["canSign"] = item.get("status") == OFFER_SENT and current and offer_at_customer(item) \
        and (cf or "restaurant" in signing_view)
    view["signingOpen"] = view["canSign"] and signing_open(item, "customer")
    view["canPay"] = item.get("status") == SIGNED and item.get("customerType") == PRIVATE
    view["customerSigned"] = item.get("status") == CUSTOMER_SIGNED or bool(item.get("signature"))
    if cf:  # absent = legacy (the restaurant signs first)
        view["signOrder"] = CUSTOMER_FIRST
    view["documents"] = [d for d, ok in (("offer", view["canSign"] or view["customerSigned"]
                                          or bool(item.get("signedPdfKey"))),
                                         ("signed", bool(item.get("signedPdfKey")))) if ok]
    return view


def staff_view(item):
    # staleSigningOrder: provider state with the callback token, like signing
    # guestOfferSent: internal, picks the guest's "revised offer" wording
    view = {k: v for k, v in item.items() if k not in ("PK", "SK", "signing", "notice", "staleSigningOrder",
                                                       "guestOfferSent", "requestHash")}
    view.pop("signature", None)
    sig = item.get("signature") or {}
    if sig:
        view["signature"] = {k: sig.get(k) for k in ("name", "personalNumberMasked", "signedAt", "documentHash",
                                                     "method", "role", "pdfSha256") if sig.get(k) is not None}
    signing_view = _signing_view(item)
    if signing_view:
        view["signing"] = signing_view
    if item.get("status") in (OFFER_SENT, CUSTOMER_SIGNED) and signing_open(item, "restaurant"):
        view["signingOpen"] = True
    if customer_first(item):  # absent = legacy (the restaurant signs first)
        view["signOrder"] = CUSTOMER_FIRST
    if offer_at_customer(item):
        # Versions from before the send step went out on the restaurant's signature.
        view["sentToCustomerAt"] = item.get("sentToCustomerAt") or item["restaurantSignedAt"]
        view["guestChannels"] = guest_channels(item)  # what the guest was told by (e-post, sms)
    else:
        view.pop("sentToCustomerAt", None)
    return view
