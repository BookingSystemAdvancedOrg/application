"""Menu dish visibility: the manual ``active`` toggle plus an optional
schedule window ``availableFrom`` / ``availableUntil`` on ``MENU#`` items.

Both schedule fields are UTC strings ("2026-03-29T01:00:00Z"); a missing
attribute means no bound. The window is [availableFrom, availableUntil):
the start is inclusive, the end exclusive ("until 14:00" is gone at 14:00).
Toggle off wins over the window. Read time decides visibility, no jobs flip flags.

``inactiveUntil`` (UTC string, only meaningful while ``active`` is false) is a
different concept from the window: a pause that ends by itself. While
active=false and now < inactiveUntil the dish is unavailable; once it has
lapsed the stored flag is ignored and the window still applies. A missing
value means paused until someone switches the dish on. Nothing writes back;
every reader goes through is_available.

``serving`` (optional) limits a dish to weekly periods in the location's
local time (see "serving periods" below); a dish without its own follows its
category's. It is separate from is_available: whoever shows or sells a dish
to be eaten now uses is_orderable (both checks, and the location's categories
row); catering for a later date and marketing use is_available only.
The window above is the validity of the whole setting: no availableUntil
means "tills vidare".
"""

import re
import secrets
from decimal import Decimal
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from shared import prices

SCHEDULE_FIELDS = ("availableFrom", "availableUntil")
PAUSE_FIELD = "inactiveUntil"
PAUSE_MAX_DAYS = 366


def parse_utc(value):
    """A "...Z" timestamp -> aware UTC datetime; anything else ValueError."""
    if not isinstance(value, str) or not value.endswith("Z") or len(value) > 40:
        raise ValueError("timestamp must be a UTC date-time ending in Z")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise ValueError("timestamp must be a UTC date-time ending in Z") from None
    if "T" not in value:
        raise ValueError("timestamp must be a UTC date-time ending in Z")
    return parsed.astimezone(timezone.utc)


def _format(value):
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def validate_schedule(body, stored=None):
    """Validates the schedule fields present in ``body`` (a create or a
    partial PUT, checked against the ``stored`` item). Returns
    {field: normalized string or None}; None means clear the field."""
    fields = {}
    for field in SCHEDULE_FIELDS:
        if field not in body:
            continue
        value = body[field]
        if value is None:
            fields[field] = None
            continue
        try:
            fields[field] = _format(parse_utc(value))
        except ValueError:
            raise ValueError(f"{field} must be a UTC date-time ending in Z or null") from None

    merged = {field: (stored or {}).get(field) for field in SCHEDULE_FIELDS}
    merged.update(fields)
    start, end = merged["availableFrom"], merged["availableUntil"]
    if start and end and parse_utc(end) <= parse_utc(start):
        raise ValueError("availableUntil must be after availableFrom")
    return fields


def is_paused(item, now):
    """True while a dish is switched off (indefinitely or until a future
    ``inactiveUntil``). A malformed stored value raises ValueError."""
    if item.get("active") is True:
        return False
    until = item.get(PAUSE_FIELD)
    return until is None or now < parse_utc(until)


def effective_active(item, now):
    """The manual toggle as seen at ``now``: a lapsed pause counts as on.
    No schedule window (see is_available)."""
    return not is_paused(item, now)


def is_available(item, now):
    """True when a guest may see and order the dish at ``now`` (aware UTC).
    A malformed stored bound raises ValueError."""
    if is_paused(item, now):
        return False
    start, end = item.get("availableFrom"), item.get("availableUntil")
    if start is not None and now < parse_utc(start):
        return False
    if end is not None and now >= parse_utc(end):
        return False
    return True


def validate_pause(body, stored, now):
    """The ``inactiveUntil`` change for a create or partial PUT: {} (leave as
    is) or {"inactiveUntil": normalised string or None}. Resulting active
    true clears the pause (a non-null value with it is refused); switching to
    false without the field clears an old value ("Tills vidare")."""
    stored = stored or {}
    message = "inactiveUntil must be a future UTC date-time within 366 days, or null"
    active = body["active"] if "active" in body else stored.get("active")
    value = body.get(PAUSE_FIELD)
    if active is True:
        if value is not None:
            raise ValueError("inactiveUntil needs active to be false")
        return {PAUSE_FIELD: None} if stored.get(PAUSE_FIELD) is not None else {}
    if PAUSE_FIELD not in body:
        # Turning a dish off again without a time means indefinitely.
        return {PAUSE_FIELD: None} if "active" in body and stored.get(PAUSE_FIELD) is not None else {}
    if value is None:
        return {PAUSE_FIELD: None}
    try:
        until = parse_utc(value)
    except ValueError:
        raise ValueError(message) from None
    if until <= now or until > now + timedelta(days=PAUSE_MAX_DAYS):
        raise ValueError(message)
    return {PAUSE_FIELD: _format(until)}


# --- serving periods ------------------------------------------------------------
# On a dish or on a category entry (the dish's own wins, effective_serving).
# ``serving``: missing = served whenever the dish is otherwise available.
# Else 1-6 periods {days: [ISO weekdays, 1 = Monday], from: "HH:MM",
# to: "HH:MM"}, wall clock of the location. Start inclusive, end exclusive.
# to < from runs past midnight and belongs to the day it starts ("00:00" as
# ``to`` = until midnight). Comparing wall clock time makes DST follow the
# clock on the wall: a skipped hour is never served, a repeated hour is
# served both times.

SERVING_FIELD = "serving"
SERVING_MAX = 6
DEFAULT_TIMEZONE = "Europe/Stockholm"
_CLOCK = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")


def _minutes(value, field):
    if not isinstance(value, str) or not _CLOCK.fullmatch(value):
        raise ValueError(f"serving {field} must be a time HH:MM (00:00-23:59)")
    return int(value[:2]) * 60 + int(value[3:])


def _serving_period(raw):
    if not isinstance(raw, dict) or set(raw) != {"days", "from", "to"}:
        raise ValueError("each serving period needs days, from and to")
    days = raw["days"]
    if not isinstance(days, list) or not 1 <= len(days) <= 7:
        raise ValueError("serving days must be a list of 1-7 weekdays (1 = Monday)")
    days = [_whole(d, 1, 7, "serving day") for d in days]
    if len(set(days)) != len(days):
        raise ValueError("serving days must be unique")
    if _minutes(raw["from"], "from") == _minutes(raw["to"], "to"):
        raise ValueError("serving from and to must differ")
    return {"days": sorted(days), "from": raw["from"], "to": raw["to"]}


def _periods(raw):
    if not isinstance(raw, list) or len(raw) > SERVING_MAX:
        raise ValueError(f"serving must be a list of at most {SERVING_MAX} periods")
    return [_serving_period(p) for p in raw]


def validate_serving(body):
    """The ``serving`` field when present in ``body``; null or an empty list
    clears it."""
    if SERVING_FIELD not in body:
        return {}
    raw = body[SERVING_FIELD]
    return {SERVING_FIELD: (None if raw is None else _periods(raw) or None)}


def serving_view(item):
    """The stored periods with plain ints, or None. Malformed -> ValueError."""
    raw = item.get(SERVING_FIELD)
    return None if raw is None else _periods(raw) or None


def _zone(name):
    try:
        return ZoneInfo(name or DEFAULT_TIMEZONE)
    except Exception:  # noqa: BLE001 - a broken stored zone falls back to Sweden
        return ZoneInfo(DEFAULT_TIMEZONE)


def effective_serving(item, categories_row):
    """The periods that limit a dish: its own, else its category's in the
    location's categories row (None without a stored row), else None (always).
    A malformed stored value that is needed raises ValueError."""
    own = serving_view(item)
    if own is not None:
        return own
    category = find_category(categories_row, item.get("category"))
    return None if category is None else serving_view(category)


def is_served(item, categories_row, now, timezone_name):
    """True when ``now`` (aware) is inside one of the dish's effective serving
    periods (effective_serving) in the location's time zone, or it has none.
    A malformed stored value raises ValueError."""
    periods = effective_serving(item, categories_row)
    if periods is None:
        return True
    local = now.astimezone(_zone(timezone_name))
    today, minute = local.isoweekday(), local.hour * 60 + local.minute
    yesterday = (today - 2) % 7 + 1
    for period in periods:
        start, end = _minutes(period["from"], "from"), _minutes(period["to"], "to")
        if start < end:
            if today in period["days"] and start <= minute < end:
                return True
        elif (today in period["days"] and minute >= start) or (yesterday in period["days"] and minute < end):
            return True
    return False


def is_orderable(item, categories_row, now, timezone_name):
    """True when the dish may be shown and sold to be had now: is_available
    and inside its effective serving periods."""
    return is_available(item, now) and is_served(item, categories_row, now, timezone_name)


WEEKDAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_DAY_MINUTES = 24 * 60


def _clock(minute):
    minute %= _DAY_MINUTES
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _merge(spans):
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def availability(periods):
    """Serving periods in the shape of a location's businessHours (all seven
    days, each [{opensAt, closesAt}], [] = not served), or None without
    periods (always). Hours past midnight stay on the day they start
    (closesAt earlier than opensAt). A day's overlapping or touching periods
    are merged. One interval can't say 24 hours or more: such a span ends at
    midnight (a whole day reads 00:00-23:59) and the rest is listed on the
    next day, so every minute is_served accepts is shown."""
    if periods is None:
        return None
    days = [[] for _ in WEEKDAY_NAMES]
    for period in periods:
        start, end = _minutes(period["from"], "from"), _minutes(period["to"], "to")
        for number in period["days"]:
            days[number - 1].append((start, end if end > start else end + _DAY_MINUTES))
    # carry[i]: minutes from 00:00 that day i takes over from a too long span
    # the day before (Sunday's reaches Monday). It only grows, so this ends.
    carry = [0] * len(days)
    while True:
        week = [_merge(spans + ([(0, rest)] if rest else [])) for spans, rest in zip(days, carry)]
        rests = [max((end - _DAY_MINUTES for start, end in week[i - 1] if end - start >= _DAY_MINUTES), default=0)
                 for i in range(len(days))]
        if rests == carry:
            break
        carry = rests
    out = {}
    for name, merged in zip(WEEKDAY_NAMES, week):
        spans = [(start, _DAY_MINUTES if end - start >= _DAY_MINUTES else end) for start, end in merged]
        out[name] = [{"opensAt": _clock(start),
                      "closesAt": _clock(_DAY_MINUTES - 1 if (start, end) == (0, _DAY_MINUTES) else end)}
                     for start, end in spans]
    return out


# --- kitchen ticket routing (shared/routing.py) ----------------------------------
# ``station``: a station id of the location, "none" (no ticket) or missing
# (follow the category's station). ``components``: a combo's parts, each
# {name, station?}; a part without a station follows the dish.

ROUTING_FIELDS = ("station", "components")
STATION_NONE = "none"
COMPONENTS_MAX = 8
COMPONENT_NAME_MAX = 60
_STATION_ID = re.compile(r"[a-z0-9]{2,16}")


def valid_station(value):
    return isinstance(value, str) and _STATION_ID.fullmatch(value) is not None


def _component(raw):
    if not isinstance(raw, dict) or set(raw) - {"name", "station"}:
        raise ValueError("each component needs a name and an optional station")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > COMPONENT_NAME_MAX:
        raise ValueError(f"component name must be 1-{COMPONENT_NAME_MAX} characters")
    station = raw.get("station")
    if station is not None and not valid_station(station):
        raise ValueError("component station must be a station id, \"none\" or null")
    return {"name": name.strip(), **({"station": station} if station else {})}


def validate_routing(body):
    """The routing fields present in ``body``; None (or no components)
    clears the field."""
    fields = {}
    if "station" in body:
        station = body["station"]
        if station is not None and not valid_station(station):
            raise ValueError("station must be a station id, \"none\" or null")
        fields["station"] = station
    if "components" in body:
        raw = body["components"]
        if raw is not None and (not isinstance(raw, list) or len(raw) > COMPONENTS_MAX):
            raise ValueError(f"components must be a list of at most {COMPONENTS_MAX}")
        fields["components"] = [_component(c) for c in raw] if raw else None
    return fields


def routing_view(item):
    return {"station": item.get("station"), "components": item.get("components") or []}


# --- prices, allergens and option groups -------------------------------------------
# ``allergens``: codes of the 14 EU allergens (EU 1169/2011 annex II, the
# same codes as catering). ``options``: option groups the guest picks from
# when ordering, e.g. Storlek (required, one choice) or Extra (optional, up
# to three), each choice with a price delta in kronor (0 = free).

ALLERGENS = ("gluten", "crustaceans", "eggs", "fish", "peanuts", "soy", "milk", "nuts", "celery", "mustard",
             "sesame", "sulphites", "lupin", "molluscs")
OPTION_FIELDS = ("allergens", "allergensNone", "options")
OPTION_GROUPS_MAX = 10
OPTION_CHOICES_MAX = 20
OPTION_NAME_MAX = 40


def price_kr(value, field="price"):
    """A JSON number (Decimal) in kronor: 0 or more, at most two decimals and
    at most prices.MAX_ITEM_PRICE_KR. Text ("abc", "89,50"), booleans and NaN are refused."""
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ValueError(f"{field} must be a number")
    value = Decimal(value)
    if not value.is_finite() or value < 0:
        raise ValueError(f"{field} must be zero or greater")
    if value > prices.MAX_ITEM_PRICE_KR:
        raise ValueError(f"{field} may be at most {prices.MAX_ITEM_PRICE_KR} kr")
    if value != value.quantize(Decimal("0.01")):
        raise ValueError(f"{field} must have at most two decimal places")
    if value == value.to_integral_value():
        return Decimal(int(value))
    return value.quantize(Decimal("0.01")).normalize()


def _option_name(value, field):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > OPTION_NAME_MAX:
        raise ValueError(f"{field} must be 1-{OPTION_NAME_MAX} characters")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{field} contains control characters")
    return " ".join(value.split())


def _whole(value, low, high, field):
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)) or Decimal(value) != int(value) \
            or not low <= int(value) <= high:
        raise ValueError(f"{field} must be a whole number {low}-{high}")
    return int(value)


def _option_group(raw):
    if not isinstance(raw, dict) or set(raw) - {"name", "required", "maxChoices", "choices"}:
        raise ValueError("each option group needs name, required, maxChoices and choices")
    name = _option_name(raw.get("name"), "option group name")
    required = raw.get("required", False)
    if not isinstance(required, bool):
        raise ValueError("required must be true or false")
    choices = raw.get("choices")
    if not isinstance(choices, list) or not 1 <= len(choices) <= OPTION_CHOICES_MAX:
        raise ValueError(f"choices must be a list of 1-{OPTION_CHOICES_MAX}")
    out, seen = [], set()
    for choice in choices:
        if not isinstance(choice, dict) or set(choice) - {"name", "price"}:
            raise ValueError("each choice needs name and price")
        choice_name = _option_name(choice.get("name"), "choice name")
        if choice_name.lower() in seen:
            raise ValueError("choice names must be unique in a group")
        seen.add(choice_name.lower())
        out.append({"name": choice_name, "price": price_kr(choice.get("price", 0), "choice price")})
    max_choices = _whole(raw.get("maxChoices", 1), 1, len(out), "maxChoices")
    return {"name": name, "required": required, "maxChoices": max_choices, "choices": out}


def validate_options(body):
    """The allergen and option fields present in ``body``; None or an empty
    list clears the field."""
    fields = {}
    if "allergens" in body:
        raw = body["allergens"]
        if raw is not None and (not isinstance(raw, list) or any(a not in ALLERGENS for a in raw)
                                or len(set(raw)) != len(raw)):
            raise ValueError("allergens must be a list of EU allergen codes")
        fields["allergens"] = [a for a in ALLERGENS if a in raw] if raw else None
    if "allergensNone" in body:
        if body["allergensNone"] is not None and not isinstance(body["allergensNone"], bool):
            raise ValueError("allergensNone must be true or false")
        fields["allergensNone"] = True if body["allergensNone"] else None
    if fields.get("allergens"):
        check_allergens({**body, "allergens": fields["allergens"]})
        fields["allergensNone"] = None  # naming allergens answers the question
    if "options" in body:
        raw = body["options"]
        if raw is not None and (not isinstance(raw, list) or len(raw) > OPTION_GROUPS_MAX):
            raise ValueError(f"options must be a list of at most {OPTION_GROUPS_MAX} groups")
        groups = [_option_group(g) for g in raw] if raw else None
        if groups and len({g["name"].lower() for g in groups}) != len(groups):
            raise ValueError("option group names must be unique")
        fields["options"] = groups
    return fields


def check_allergens(item):
    if item.get("allergensNone") is True and item.get("allergens"):
        raise ValueError("allergensNone cannot be true together with allergens")


def options_view(item):
    """``allergensNone`` is there only when the restaurant answered "none of
    the 14"; no allergens and no flag means nobody has answered."""
    return {"allergens": list(item.get("allergens") or []),
            **({"allergensNone": True} if item.get("allergensNone") is True and not item.get("allergens") else {}),
            "options": [{"name": g["name"], "required": g.get("required") is True,
                         "maxChoices": int(g.get("maxChoices") or 1),
                         "choices": [{"name": c["name"], "price": c["price"]} for c in g.get("choices") or []]}
                        for g in item.get("options") or []]}


def choose_options(item, picked):
    """The guest's picks [{group, choice}] for a stored dish -> (extra öre per
    unit, [{group, choice, price (öre)}] in the menu's order). A group or
    choice that is not on the dish, too many picks in a group or a required
    group without a pick -> ValueError("option_invalid")."""
    groups = item.get("options") or []
    picked = picked or []
    wanted = {}
    for pick in picked:
        wanted.setdefault(pick["group"], []).append(pick["choice"])
    names = {g.get("name") for g in groups}
    if any(group not in names for group in wanted):
        raise ValueError("option_invalid")
    chosen, extra = [], 0
    for group in groups:
        mine = wanted.get(group.get("name"), [])
        if len(mine) != len(set(mine)) or len(mine) > int(group.get("maxChoices") or 1):
            raise ValueError("option_invalid")
        if group.get("required") is True and not mine:
            raise ValueError("option_required")
        for choice in group.get("choices") or []:
            if choice.get("name") in mine:
                ore = Decimal(choice.get("price") or 0) * 100
                if ore != ore.to_integral_value() or ore < 0:
                    raise ValueError("option_invalid")
                chosen.append({"group": group["name"], "choice": choice["name"], "price": int(ore)})
                extra += int(ore)
        if len([c for c in chosen if c["group"] == group.get("name")]) != len(mine):
            raise ValueError("option_invalid")
    return extra, chosen


# --- categories (Menu table, PK LOCATION#<l> SK CATEGORIES) -------------------------
# A location's own categories in display order. Without a stored row a
# location has the four defaults, whose ids match the old fixed enum (and
# the kitchen routing's courses, shared/routing.py). ``course`` (optional)
# says when a category is served at the table (staff table orders,
# shared/tab_tickets.py): a custom "Pizza" can be a main course. The four
# defaults are their own course unless the owner picked another
# (category_course); only a chosen course is stored and returned.
# ``description`` (optional) is a text under the heading; ``serving``
# (optional, "serving periods" above) are the hours of every dish in the
# category that has none of its own. Both are stored only when set.

CATEGORIES_SK = "CATEGORIES"
CATEGORIES_MAX = 30
CATEGORY_NAME_MAX = 40
CATEGORY_DESCRIPTION_MAX = 200
DEFAULT_CATEGORIES = (("starters", "Förrätter"), ("mains", "Varmrätter"), ("desserts", "Efterrätter"),
                      ("drinks", "Drycker"))
_CATEGORY_ID = re.compile(r"[a-z0-9]{2,32}")
CATEGORY_COURSES = ("starters", "mains", "desserts", "drinks", "other")


def valid_category_id(value):
    return isinstance(value, str) and _CATEGORY_ID.fullmatch(value) is not None


def default_categories():
    return [{"categoryId": cid, "name": name} for cid, name in DEFAULT_CATEGORIES]


def category_course(category):
    """The category's course: its own ``course``, else a default category's
    id (starters, mains, desserts, drinks), else None."""
    course = (category or {}).get("course")
    if course in CATEGORY_COURSES:
        return course
    cid = (category or {}).get("categoryId")
    return cid if cid in CATEGORY_COURSES and cid != "other" else None


class CorruptCategory(Exception):
    """A stored category value that a save would have to keep is malformed."""


def _control_chars(value):
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _category_description(value):
    """The text with collapsed whitespace; None, "" or [] (cleared) -> None."""
    if value is None or value == []:
        return None
    message = f"category description must be at most {CATEGORY_DESCRIPTION_MAX} characters of text"
    if not isinstance(value, str) or _control_chars(value):
        raise ValueError(message)
    value = " ".join(value.split())
    if len(value) > CATEGORY_DESCRIPTION_MAX:
        raise ValueError(message)
    return value or None


def _category_serving(value):
    if value is None or value == "":
        return None
    return _periods(value) or None


_CATEGORY_EXTRAS = (("description", _category_description), (SERVING_FIELD, _category_serving))


def _category_view(category):
    """Only a course the owner chose is returned; a default category's
    course is its id (category_course), so its view stays as before.
    description and serving only when set; malformed -> ValueError."""
    out = {"categoryId": category["categoryId"], "name": category["name"]}
    if category.get("course") in CATEGORY_COURSES:
        out["course"] = category["course"]
    for field, clean in _CATEGORY_EXTRAS:
        value = clean(category.get(field))
        if value is not None:
            out[field] = value
    return out


def categories_key(location_id):
    return {"PK": f"LOCATION#{location_id}", "SK": CATEGORIES_SK}


def _stored_categories(row):
    """The row's entries as stored; the four defaults without a row."""
    return (row.get("categories") or []) if row else default_categories()


def find_category(row, category_id):
    """The stored entry of ``category_id`` in the categories row (or None).
    A row whose list is malformed raises ValueError."""
    categories = _stored_categories(row)
    if not isinstance(categories, list):
        raise ValueError("stored categories are malformed")
    return next((c for c in categories if isinstance(c, dict) and c.get("categoryId") == category_id), None)


def category_names(row):
    """{categoryId: name}; unlike categories_view it does not read the
    description or the hours, so a malformed one can't fail the caller."""
    return {c["categoryId"]: c["name"] for c in _stored_categories(row)}


def categories_version(row):
    return int((row or {}).get("version") or 0)


def categories_view(row):
    """The stored row (or None) -> {categories, version}."""
    return {"categories": [_category_view(c) for c in _stored_categories(row)],
            "version": categories_version(row)}


def validate_categories(raw, stored_row=None):
    """PUT body {categories: [{categoryId?, name, course?, description?,
    serving?}], version} -> (list, version). A new category has no categoryId
    and gets one here; course is one of CATEGORY_COURSES or null (no course
    of its own). description or serving ABSENT for a category in
    ``stored_row`` keeps the stored value (an old admin tab must not wipe
    it; a malformed stored one raises CorruptCategory); null, "" or []
    clears it."""
    if not isinstance(raw, dict) or set(raw) - {"categories", "version"} or "categories" not in raw:
        raise ValueError("body needs categories and version")
    version = _whole(raw.get("version", 0), 0, 10**9, "version")
    cats = raw["categories"]
    if not isinstance(cats, list) or not 1 <= len(cats) <= CATEGORIES_MAX:
        raise ValueError(f"categories must be a list of 1-{CATEGORIES_MAX}")
    previous = {c.get("categoryId"): c for c in _stored_categories(stored_row) if isinstance(c, dict)}
    out, ids, names = [], set(), set()
    for cat in cats:
        if not isinstance(cat, dict) or set(cat) - {"categoryId", "name", "course", "description", SERVING_FIELD}:
            raise ValueError("each category needs a name")
        cid = cat.get("categoryId")
        stored = {}
        if cid is None:
            cid = "c" + secrets.token_hex(5)
        elif valid_category_id(cid):
            stored = previous.get(cid) or {}
        if not valid_category_id(cid) or cid in ids:
            raise ValueError("categoryId is invalid")
        name = cat.get("name")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > CATEGORY_NAME_MAX \
                or _control_chars(name):
            raise ValueError(f"category name must be 1-{CATEGORY_NAME_MAX} characters")
        name = " ".join(name.split())
        if name.lower() in names:
            raise ValueError("category names must be unique")
        ids.add(cid)
        names.add(name.lower())
        course = cat.get("course")
        if course is not None and course not in CATEGORY_COURSES:
            raise ValueError(f"course must be one of {', '.join(CATEGORY_COURSES)} or null")
        entry = {"categoryId": cid, "name": name, **({"course": course} if course else {})}
        for field, clean in _CATEGORY_EXTRAS:
            if field in cat:
                value = clean(cat[field])
            else:
                try:
                    value = clean(stored.get(field))
                except ValueError:
                    raise CorruptCategory(f"stored category {field} is malformed") from None
            if value is not None:
                entry[field] = value
        out.append(entry)
    return out, version
