"""Per-location booking rules that sit next to the opening hours.

specialDays        Closed days, periods fully booked online, special
                   opening hours and days without online booking, each with
                   an optional public note.
tableRules         Per table: who may book it online (party size range,
                   online on/off). Tables without a rule use the defaults
                   below.
tableCombinations  Tables the restaurant lets guests book together online,
                   with the party size range the combination is for.
bookingTimeRules   Booking length per start time, extension and last
                   seating (see "booking time rules" below).

Online guests always pick their table(s), but only among the options these
rules allow; staff (phone bookings, walk-ins, moves) may use any free
tables with enough seats.

Written by create-location (PUT /locations/{id}, owners only), read by the
availability engine, get-availability, create-pending-reservation,
block-table and tenant-site-config. Validation raises ValueError with a
message: create-location answers 400 with it, readers treat a stored
violation as an inconsistent record.
"""

import re
import uuid
from datetime import date, timedelta
from decimal import Decimal

# `hours`: intervals are the day's opening hours; `closed_hours`: intervals are
# FULLY BOOKED periods: the restaurant is open its normal hours, but online
# guests cannot book into them (staff can; `online=True` below takes them out).
SPECIAL_KINDS = ("closed", "closed_hours", "hours", "no_online")
_KINDS_WITH_INTERVALS = ("closed_hours", "hours")
MAX_SPECIAL_DAYS = 366
SPECIAL_DAYS_AHEAD = 730  # how far ahead a special day may be set (days)
PUBLIC_SPECIAL_DAYS = 60  # how far ahead the guest site is told (days)
NOTE_MAX = 80
MAX_INTERVALS = 6
MAX_TABLE_RULES = 300
MAX_COMBINATIONS = 100
MIN_COMBINATION_TABLES = 2
MAX_COMBINATION_TABLES = 6  # shared/reservations.py MAX_TABLES
MAX_PARTY = 50

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_TIME = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d\Z")
_TABLE_ID_MAX = 128
_SPECIAL_FIELDS = frozenset({"date", "kind", "intervals", "note"})
_RULE_FIELDS = frozenset({"minParty", "maxParty", "online"})
_COMBINATION_FIELDS = frozenset({"tableIds", "minParty", "maxParty"})


def whole_number(value, field, low, high):
    message = f"{field} must be a whole number between {low} and {high}"
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ValueError(message)
    if isinstance(value, Decimal) and (
        not value.is_finite() or value != value.to_integral_value()
    ):
        raise ValueError(message)
    number = int(value)
    if not low <= number <= high:
        raise ValueError(message)
    return number


def _table_id(value, field):
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > _TABLE_ID_MAX
        or "#" in value
    ):
        raise ValueError(f"{field} must use table ids from the layout")
    return value


def _party_range(source, field):
    low = whole_number(source.get("minParty"), f"{field} minParty", 1, MAX_PARTY)
    high = whole_number(source.get("maxParty"), f"{field} maxParty", 1, MAX_PARTY)
    if low > high:
        raise ValueError(f"{field} minParty must not be larger than maxParty")
    return low, high


def _intervals(value, field):
    if not isinstance(value, list) or not value:
        raise ValueError(f"{field} needs at least one opening interval")
    if len(value) > MAX_INTERVALS:
        raise ValueError(f"{field} has more than {MAX_INTERVALS} intervals")
    intervals = []
    for interval in value:
        if not isinstance(interval, dict) or set(interval) != {"opensAt", "closesAt"}:
            raise ValueError(f"{field} intervals require opensAt and closesAt")
        opens_at, closes_at = interval["opensAt"], interval["closesAt"]
        if (
            not isinstance(opens_at, str)
            or not _TIME.fullmatch(opens_at)
            or not isinstance(closes_at, str)
            or not _TIME.fullmatch(closes_at)
        ):
            raise ValueError(f"{field} times must use 24-hour HH:MM")
        if opens_at >= closes_at:
            raise ValueError(f"{field} opening time must precede closing time")
        intervals.append({"opensAt": opens_at, "closesAt": closes_at})
    intervals.sort(key=lambda item: item["opensAt"])
    for previous, current in zip(intervals, intervals[1:]):
        if previous["closesAt"] > current["opensAt"]:
            raise ValueError(f"{field} intervals must not overlap")
    return intervals


# --- special days ----------------------------------------------------------------

def validate_special_days(value, *, today=None):
    """The location's special days, sorted by date, or None when there are
    none. With ``today`` (the location's local date, on writes) days before
    it are dropped and days more than two years ahead refused."""
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("specialDays must be a list")
    if len(value) > MAX_SPECIAL_DAYS:
        raise ValueError(f"specialDays must have at most {MAX_SPECIAL_DAYS} days")
    seen = set()
    days = []
    for entry in value:
        if not isinstance(entry, dict):
            raise ValueError("specialDays entries must be objects")
        unknown = sorted(set(entry) - _SPECIAL_FIELDS)
        if unknown:
            raise ValueError(f"specialDays entries have unsupported fields: {', '.join(unknown)}")
        day = entry.get("date")
        if not isinstance(day, str) or not _DATE.fullmatch(day):
            raise ValueError("specialDays dates must use YYYY-MM-DD")
        try:
            parsed = date.fromisoformat(day)
        except ValueError:
            raise ValueError("specialDays dates must be real calendar dates") from None
        if day in seen:
            raise ValueError(f"specialDays has {day} more than once")
        seen.add(day)
        kind = entry.get("kind")
        if kind not in SPECIAL_KINDS:
            raise ValueError("specialDays kind must be closed, closed_hours, hours or no_online")
        item = {"date": day, "kind": kind}
        if kind in _KINDS_WITH_INTERVALS:
            item["intervals"] = _intervals(entry.get("intervals"), f"specialDays {day}")
        elif entry.get("intervals") not in (None, []):
            raise ValueError(f"specialDays {day}: only kind hours and closed_hours have intervals")
        note = entry.get("note")
        if note is not None:
            if not isinstance(note, str):
                raise ValueError("specialDays note must be text")
            note = " ".join(note.split())
            if len(note) > NOTE_MAX:
                raise ValueError(f"specialDays note must be at most {NOTE_MAX} characters")
            if note:
                item["note"] = note
        if today is not None:
            if parsed < today:
                continue
            if parsed > today + timedelta(days=SPECIAL_DAYS_AHEAD):
                raise ValueError("specialDays dates must be within two years")
        days.append(item)
    days.sort(key=lambda item: item["date"])
    return days or None


def special_days_by_date(days):
    """{date: entry} of validated special days (None -> {})."""
    return {entry["date"]: entry for entry in days or ()}


def day_intervals(business_hours, weekday, special, online=False):
    """The opening intervals that apply on one date: a special day's hours,
    none when closed, otherwise the weekday's hours (also on a day without
    online booking - staff still book it). ``online`` (the online guest's
    view) takes a `closed_hours` day's fully booked periods out of them."""
    if special is None:
        return business_hours[weekday]
    if special["kind"] == "closed":
        return []
    if special["kind"] == "hours":
        return special["intervals"]
    if online and special["kind"] == "closed_hours":
        weekly = [_interval_span(interval) for interval in business_hours[weekday]]
        return _span_intervals(cut_spans(sorted(weekly), closed_periods(special)))
    return business_hours[weekday]


# --- fully booked periods (`closed_hours`) --------------------------------------

def closed_periods(special):
    """The (from, to) minutes of a date that a `closed_hours` day closes to
    online guests (none for other days). A period ending 23:59 covers the rest
    of the evening, also the hours after midnight."""
    if special is None or special.get("kind") != "closed_hours":
        return []
    periods = []
    for interval in special["intervals"]:
        start, end = _minute(interval["opensAt"]), _minute(interval["closesAt"])
        periods.append((start, 2 * 1440 if end == _LAST_MINUTE else end))
    return periods


def cut_spans(spans, periods):
    """(opens, closes) minute spans with the periods taken out."""
    for start, end in periods:
        spans = [
            piece
            for opens, closes in spans
            for piece in ((opens, min(closes, start)), (max(opens, end), closes))
            if piece[0] < piece[1]
        ]
    return spans


# --- opening hours past midnight ------------------------------------------------
#
# A weekly interval whose closesAt is earlier than its opensAt runs past
# midnight: saturday 18:00-02:00 is open Saturday 18:00 to Sunday 02:00
# ("00:00" closes at midnight). It is stored exactly as written, so every
# existing same-day interval keeps its meaning. Only the last interval of a
# day can do this, and what runs into the next day must end before that
# day's first opening. Special days' own intervals stay within their date; a
# `closed_hours` day keeps the weekday's hours past midnight.

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
DAY_END = "24:00"  # sorts after every HH:MM: the end of an interval that runs past midnight
_LAST_MINUTE = 23 * 60 + 59


def overnight(interval):
    """True when the interval closes after midnight, on the next day."""
    return interval["closesAt"] < interval["opensAt"] or interval["closesAt"] == "00:00"


def end_on_day(interval):
    """closesAt for comparisons within the opening day ("24:00" past midnight)."""
    return DAY_END if overnight(interval) else interval["closesAt"]


def week_problem(business_hours):
    """None, or (weekday, problem) for weekly hours that are not usable:
    "same" (opens and closes at the same time), "overlap" (within a day, also
    an interval after one that runs past midnight) or "next_day" (the hours
    after midnight run into the next day's first opening). Expects all seven
    days with well-formed HH:MM intervals."""
    for day in WEEKDAYS:
        intervals = sorted(business_hours[day], key=lambda item: item["opensAt"])
        for interval in intervals:
            if interval["opensAt"] == interval["closesAt"]:
                return day, "same"
        for previous, current in zip(intervals, intervals[1:]):
            if end_on_day(previous) > current["opensAt"]:
                return day, "overlap"
    for index, day in enumerate(WEEKDAYS):
        following = business_hours[WEEKDAYS[(index + 1) % 7]]
        for interval in business_hours[day]:
            if (overnight(interval) and following
                    and interval["closesAt"] > min(item["opensAt"] for item in following)):
                return day, "next_day"
    return None


def _minute(value):
    return int(value[:2]) * 60 + int(value[3:])


def _clock(minute):
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _interval_span(interval):
    opens, closes = _minute(interval["opensAt"]), _minute(interval["closesAt"])
    return opens, closes + 1440 if overnight(interval) else closes


def _span_intervals(spans):
    """Stored-form intervals of spans that open within their own date (a
    closing after midnight reads as in the weekly hours)."""
    return [{"opensAt": _clock(opens), "closesAt": _clock(closes % 1440)} for opens, closes in spans]


def _day_spans(business_hours, special_by_date, day, online=False):
    return [_interval_span(interval) for interval in day_intervals(
        business_hours, WEEKDAYS[day.weekday()], special_by_date.get(day.isoformat()), online)]


def own_spans(business_hours, special_by_date, day, online=False):
    """The opening spans that START on ``day`` as (opens, closes) minutes
    from its midnight (closes above 1440 past midnight). ``online``: without
    the fully booked periods; those of the next date end the evening where
    they begin."""
    spans = _day_spans(business_hours, special_by_date, day, online)
    if not online or not any(closes > 1440 for _, closes in spans):
        return spans
    following = closed_periods(special_by_date.get((day + timedelta(days=1)).isoformat()))
    # What would reopen after such a period belongs to the next date.
    return [piece for piece in cut_spans(spans, [(a + 1440, b + 1440) for a, b in following])
            if piece[0] < 1440]


def date_spans(business_hours, special_by_date, day, online=False):
    """The opening spans that cover ``day`` (a date) as (opens, closes)
    minutes from its midnight, sorted: the previous date's hours that run
    past midnight (opens below 0) and this date's own (closes above 1440
    when they run past midnight). ``special_by_date`` is {iso date: special
    day}. This date's own hours win: the previous evening ends at this
    date's first opening at the latest (a special day's hours may start
    before the weekly evening would have closed). ``online``: without the
    fully booked periods; this date's also apply to the previous evening's
    hours after midnight."""
    own = own_spans(business_hours, special_by_date, day, online)
    first = min((opens for opens, _ in own), default=1440)
    previous = []
    for opens, closes in _day_spans(business_hours, special_by_date, day - timedelta(days=1), online):
        closes = min(closes - 1440, first)
        if closes > 0:
            previous.append((opens - 1440, closes))
    periods = closed_periods(special_by_date.get(day.isoformat())) if online else []
    spans = [piece for piece in cut_spans(previous, periods) if piece[1] > 0]
    merged = []
    for opens, closes in sorted(spans + own):
        if merged and merged[-1][0] < 0 and merged[-1][1] == opens:
            # the evening runs straight into this date's first opening
            merged[-1] = (merged[-1][0], closes)
        else:
            merged.append((opens, closes))
    return merged


def date_intervals(business_hours, special_by_date, day):
    """The HH:MM intervals bookable within ``day``: after midnight from
    00:00 until the previous evening's closing, and this evening's hours
    cut at 23:59. For reading only: bookings use ``date_spans``."""
    out = []
    for opens, closes in date_spans(business_hours, special_by_date, day):
        opens, closes = max(opens, 0), min(closes, _LAST_MINUTE)
        if opens < closes:
            out.append({"opensAt": _clock(opens), "closesAt": _clock(closes)})
    return out


def own_intervals(business_hours, special_by_date, day, online=False):
    """``own_spans`` as HH:MM intervals (a closing after midnight reads as in
    the weekly hours)."""
    return _span_intervals(sorted(own_spans(business_hours, special_by_date, day, online)))


def day_status(special, business_hours=None, special_by_date=None):
    """What guests and clients are told about a special day (None on a normal
    day). A `closed_hours` day is told in the kinds every guest site knows:
    `hours` with the intervals online guests can book, or `closed` when
    nothing remains, both with the fully booked periods as
    ``closedIntervals``. It needs the weekly ``business_hours`` (and the other
    special days, whose booked periods may end its evening)."""
    if special is None:
        return None
    kind, intervals = special["kind"], None
    if kind == "hours":
        intervals = [dict(interval) for interval in special["intervals"]]
    elif kind == "closed_hours":
        day = date.fromisoformat(special["date"])
        weekday = WEEKDAYS[day.weekday()]
        hours = {weekday: (business_hours or {}).get(weekday) or []}
        intervals = own_intervals(hours, {**(special_by_date or {}), special["date"]: special}, day,
                                  online=True)
        kind = "hours" if intervals else "closed"
    status = {"kind": kind}
    if intervals:
        status["intervals"] = intervals
    if special["kind"] == "closed_hours":
        status["closedIntervals"] = [dict(interval) for interval in special["intervals"]]
    if special.get("note"):
        status["note"] = special["note"]
    return status


def public_special_days(days, today, business_hours=None, *, ahead=PUBLIC_SPECIAL_DAYS):
    """Special days from ``today`` through ``ahead`` days later, for the
    guest site (date list, opening hours), in their public form
    (``day_status``). A `closed_hours` day whose weekly hours cannot be read
    is told `closed`: one odd value never hides the other special days."""
    last = today + timedelta(days=ahead)
    by_date = special_days_by_date(days)
    upcoming = []
    for entry in days or ():
        if today <= date.fromisoformat(entry["date"]) <= last:
            try:
                status = day_status(entry, business_hours, by_date)
            except (AttributeError, KeyError, TypeError, ValueError):
                # only closed_hours reads the weekly hours; never show a booked period as free
                status = day_status({**entry, "kind": "closed"})
                status["closedIntervals"] = [dict(interval) for interval in entry["intervals"]]
            upcoming.append({"date": entry["date"], **status})
    return upcoming


# --- online table rules ------------------------------------------------------------

def validate_table_rules(value):
    """{tableId: {minParty, maxParty, online}} or None when there are none."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("tableRules must be an object keyed by table id")
    if len(value) > MAX_TABLE_RULES:
        raise ValueError(f"tableRules must have at most {MAX_TABLE_RULES} tables")
    rules = {}
    for table_id, rule in value.items():
        _table_id(table_id, "tableRules")
        if not isinstance(rule, dict) or set(rule) != _RULE_FIELDS:
            raise ValueError("tableRules entries need minParty, maxParty and online")
        low, high = _party_range(rule, "tableRules")
        if not isinstance(rule["online"], bool):
            raise ValueError("tableRules online must be true or false")
        rules[table_id] = {"minParty": low, "maxParty": high, "online": rule["online"]}
    return rules or None


def validate_table_combinations(value):
    """[{tableIds (sorted), minParty, maxParty}] or None when there are none."""
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("tableCombinations must be a list")
    if len(value) > MAX_COMBINATIONS:
        raise ValueError(f"tableCombinations must have at most {MAX_COMBINATIONS} combinations")
    seen = set()
    combinations = []
    for combination in value:
        if not isinstance(combination, dict) or set(combination) != _COMBINATION_FIELDS:
            raise ValueError("tableCombinations entries need tableIds, minParty and maxParty")
        table_ids = combination["tableIds"]
        if (
            not isinstance(table_ids, list)
            or not MIN_COMBINATION_TABLES <= len(table_ids) <= MAX_COMBINATION_TABLES
        ):
            raise ValueError(
                f"a table combination has {MIN_COMBINATION_TABLES} to "
                f"{MAX_COMBINATION_TABLES} tables"
            )
        table_ids = sorted(_table_id(table_id, "tableCombinations") for table_id in table_ids)
        if len(set(table_ids)) != len(table_ids):
            raise ValueError("a table combination lists a table more than once")
        if tuple(table_ids) in seen:
            raise ValueError("tableCombinations lists the same tables more than once")
        seen.add(tuple(table_ids))
        low, high = _party_range(combination, "tableCombinations")
        combinations.append({"tableIds": table_ids, "minParty": low, "maxParty": high})
    combinations.sort(key=lambda item: item["tableIds"])
    return combinations or None


def default_min_party(seats):
    """Smallest party a table is offered to online without a rule: half
    its seats, rounded up - one guest can't take the 10-seat table."""
    return max(1, (int(seats) + 1) // 2)


def table_rule(rules, table_id, seats):
    """The online rule in force for one table (its own rule or the
    default); the largest party never exceeds the table's seats."""
    seats = int(seats)
    rule = (rules or {}).get(table_id)
    if rule is None:
        return {"minParty": default_min_party(seats), "maxParty": seats, "online": True}
    return {
        "minParty": rule["minParty"],
        "maxParty": min(rule["maxParty"], seats),
        "online": rule["online"],
    }


def online_options(free, party_size, rules, combinations):
    """The ways a guest may book ``party_size`` online among the ``free``
    tables ({tableId: seats}): one table whose online range fits, or a
    whole restaurant-defined combination whose range fits (whatever its
    tables' own rules say). Best fit first: fewest seats, then fewest
    tables."""
    options = []
    for table_id, seats in free.items():
        rule = table_rule(rules, table_id, seats)
        if rule["online"] and rule["minParty"] <= party_size <= rule["maxParty"]:
            options.append({"tableIds": [table_id], "seats": int(seats)})
    for combination in combinations or ():
        if all(table_id in free for table_id in combination["tableIds"]):
            seats = sum(int(free[table_id]) for table_id in combination["tableIds"])
            if combination["minParty"] <= party_size <= min(combination["maxParty"], seats):
                options.append({"tableIds": list(combination["tableIds"]), "seats": seats})
    options.sort(key=lambda option: (option["seats"], len(option["tableIds"]), option["tableIds"]))
    return options


# --- booking time rules (issue 3) ----------------------------------------------------
#
# bookingTimeRules = {
#   defaultMinutes, extension: {allowed, maxMinutes}, lastSeatingMinutes,
#   windows: [{id, name, weekdays, startTime, endTime, dateFrom?, dateTo?,
#              durationMinutes, extension: {allowed, maxMinutes}, priority}]}
#
# The rule of a booking is chosen by its LOCAL start time: the windows whose
# weekday, date range and [startTime, endTime) contain it; a window with a
# date range beats a recurring one, then the higher priority wins. Two
# windows that could tie are refused on save, so resolution is deterministic.
# A booking starting before a window keeps its own rule when it runs into
# the window; only an extension may not run into a window without extension.
# Without bookingTimeRules the location keeps bookingDurationHours and no
# extension (locations from before this feature).

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
TIME_STEP = 15  # minutes: durations, window times and extensions
MIN_MINUTES = 15
MAX_MINUTES = 480
MAX_EXTENSION_MINUTES = 240
MAX_LAST_SEATING_MINUTES = 480
DEFAULT_LAST_SEATING_MINUTES = 120  # last start this long before closing
MAX_WINDOWS = 20
MAX_PRIORITY = 100
WINDOW_NAME_MAX = 40
_WINDOW_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_TIME_RULE_FIELDS = frozenset({"defaultMinutes", "extension", "lastSeatingMinutes", "windows"})
_WINDOW_FIELDS = frozenset({"id", "name", "weekdays", "startTime", "endTime", "dateFrom",
                            "dateTo", "durationMinutes", "extension", "priority"})


def minute_of_day(value):
    return int(value[:2]) * 60 + int(value[3:])


def _minutes(value, field, low, high):
    number = whole_number(value, field, low, high)
    if number % TIME_STEP:
        raise ValueError(f"{field} must be in steps of {TIME_STEP} minutes")
    return number


def _extension(value, field):
    if not isinstance(value, dict) or not set(value) <= {"allowed", "maxMinutes"} \
            or not isinstance(value.get("allowed"), bool):
        raise ValueError(f"{field} needs allowed (true or false) and maxMinutes")
    if not value["allowed"]:
        return {"allowed": False, "maxMinutes": 0}
    return {"allowed": True, "maxMinutes": _minutes(
        value.get("maxMinutes"), f"{field} maxMinutes", TIME_STEP, MAX_EXTENSION_MINUTES)}


def _window_time(value, field):
    if not isinstance(value, str) or not _TIME.fullmatch(value):
        raise ValueError(f"{field} must use 24-hour HH:MM")
    if minute_of_day(value) % TIME_STEP:
        raise ValueError(f"{field} must be in steps of {TIME_STEP} minutes")
    return value


def _window_date(value, field):
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise ValueError(f"{field} must use YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{field} must be a real calendar date") from None
    return value


def _window(entry, index):
    field = f"bookingTimeRules windows[{index}]"
    if not isinstance(entry, dict):
        raise ValueError(f"{field} must be an object")
    unknown = sorted(set(entry) - _WINDOW_FIELDS)
    if unknown:
        raise ValueError(f"{field} has unsupported fields: {', '.join(unknown)}")
    window_id = entry.get("id")
    if window_id is None:
        window_id = uuid.uuid4().hex
    elif not isinstance(window_id, str) or not _WINDOW_ID.fullmatch(window_id):
        raise ValueError(f"{field} id must be 1-64 letters, digits, - or _")
    name = entry.get("name")
    if not isinstance(name, str) or not " ".join(name.split()):
        raise ValueError(f"{field} needs a name")
    name = " ".join(name.split())
    if len(name) > WINDOW_NAME_MAX:
        raise ValueError(f"{field} name must be at most {WINDOW_NAME_MAX} characters")
    weekdays = entry.get("weekdays")
    if not isinstance(weekdays, list) or not weekdays or any(d not in WEEKDAYS for d in weekdays) \
            or len(set(weekdays)) != len(weekdays):
        raise ValueError(f"{field} weekdays must be distinct weekday names, at least one")
    start = _window_time(entry.get("startTime"), f"{field} startTime")
    end = _window_time(entry.get("endTime"), f"{field} endTime")
    if start >= end:
        raise ValueError(f"{field} startTime must be before endTime (a window can't cross midnight)")
    window = {
        "id": window_id,
        "name": name,
        "weekdays": [d for d in WEEKDAYS if d in weekdays],
        "startTime": start,
        "endTime": end,
        "durationMinutes": _minutes(entry.get("durationMinutes"), f"{field} durationMinutes",
                                    MIN_MINUTES, MAX_MINUTES),
        "extension": _extension(entry.get("extension"), f"{field} extension"),
        "priority": whole_number(entry.get("priority", 0), f"{field} priority", 0, MAX_PRIORITY),
    }
    for key in ("dateFrom", "dateTo"):
        if entry.get(key) is not None:
            window[key] = _window_date(entry[key], f"{field} {key}")
    if window.get("dateFrom") and window.get("dateTo") and window["dateFrom"] > window["dateTo"]:
        raise ValueError(f"{field} dateFrom must not be after dateTo")
    return window


def _dated(window):
    return "dateFrom" in window or "dateTo" in window


def windows_overlap(first, second):
    """True when one start time could fall in both windows."""
    return (
        bool(set(first["weekdays"]) & set(second["weekdays"]))
        and first["startTime"] < second["endTime"] and second["startTime"] < first["endTime"]
        and first.get("dateFrom", "0000-01-01") <= second.get("dateTo", "9999-12-31")
        and second.get("dateFrom", "0000-01-01") <= first.get("dateTo", "9999-12-31")
    )


def validate_booking_time_rules(value):
    """The validated bookingTimeRules, or None (the location then keeps its
    bookingDurationHours without extension). A window without id gets one."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("bookingTimeRules must be an object")
    unknown = sorted(set(value) - _TIME_RULE_FIELDS)
    if unknown:
        raise ValueError(f"bookingTimeRules has unsupported fields: {', '.join(unknown)}")
    windows = value.get("windows") or []
    if not isinstance(windows, list):
        raise ValueError("bookingTimeRules windows must be a list")
    if len(windows) > MAX_WINDOWS:
        raise ValueError(f"bookingTimeRules has more than {MAX_WINDOWS} windows")
    windows = [_window(entry, index) for index, entry in enumerate(windows)]
    if len({w["id"] for w in windows}) != len(windows):
        raise ValueError("bookingTimeRules window ids must be unique")
    for i, first in enumerate(windows):
        for second in windows[i + 1:]:
            if (windows_overlap(first, second) and _dated(first) == _dated(second)
                    and first["priority"] == second["priority"]):
                raise ValueError(
                    f"bookingTimeRules windows {first['name']} and {second['name']} overlap "
                    "with the same priority; give one a higher priority"
                )
    return {
        "defaultMinutes": _minutes(value.get("defaultMinutes"), "bookingTimeRules defaultMinutes",
                                   MIN_MINUTES, MAX_MINUTES),
        "extension": _extension(value.get("extension"), "bookingTimeRules extension"),
        "lastSeatingMinutes": _minutes(value.get("lastSeatingMinutes", DEFAULT_LAST_SEATING_MINUTES),
                                       "bookingTimeRules lastSeatingMinutes", 0,
                                       MAX_LAST_SEATING_MINUTES),
        "windows": windows,
    }


def _window_applies(window, local_date, minute):
    day = local_date.isoformat()
    return (
        WEEKDAYS[local_date.weekday()] in window["weekdays"]
        and minute_of_day(window["startTime"]) <= minute < minute_of_day(window["endTime"])
        and window.get("dateFrom", day) <= day <= window.get("dateTo", day)
    )


def day_windows(rules, local_date):
    """The windows that apply on one date (any time of day)."""
    return [w for w in (rules or {}).get("windows") or ()
            if _window_applies(w, local_date, minute_of_day(w["startTime"]))]


def resolve_booking_rule(rules, fallback_minutes, local_date, start_minute):
    """The rule snapshot for a booking starting at ``start_minute`` (local
    minute of day) on ``local_date``: {windowId, name, durationMinutes,
    extensionAllowed, maxExtensionMinutes}; windowId and name only for a
    window. ``fallback_minutes`` (bookingDurationHours * 60) applies without
    bookingTimeRules."""
    if not rules:
        return {"durationMinutes": int(fallback_minutes), "extensionAllowed": False,
                "maxExtensionMinutes": 0}
    matching = [w for w in rules["windows"] if _window_applies(w, local_date, start_minute)]
    if matching:
        window = max(matching, key=lambda w: (_dated(w), w["priority"]))
        return {"windowId": window["id"], "name": window["name"],
                "durationMinutes": window["durationMinutes"],
                "extensionAllowed": window["extension"]["allowed"],
                "maxExtensionMinutes": window["extension"]["maxMinutes"]}
    return {"durationMinutes": rules["defaultMinutes"],
            "extensionAllowed": rules["extension"]["allowed"],
            "maxExtensionMinutes": rules["extension"]["maxMinutes"]}


def last_seating_minutes(rules):
    return (rules or {}).get("lastSeatingMinutes", DEFAULT_LAST_SEATING_MINUTES)


def max_duration_minutes(rules, fallback_minutes):
    """The longest booking length any start can get."""
    if not rules:
        return int(fallback_minutes)
    return max([rules["defaultMinutes"]] + [w["durationMinutes"] for w in rules["windows"]])


def shortest_duration_minutes(rules, fallback_minutes):
    if not rules:
        return int(fallback_minutes)
    return min([rules["defaultMinutes"]] + [w["durationMinutes"] for w in rules["windows"]])


def blocking_window(rules, local_date, from_minute, to_minute):
    """A window without extension that the added time [from, to) of an
    extension would run into, or None. Minutes from ``local_date``'s
    midnight; above 1440 the next date's windows count."""
    for days in (0, 1):
        for window in day_windows(rules, local_date + timedelta(days=days)):
            if (not window["extension"]["allowed"]
                    and from_minute < minute_of_day(window["endTime"]) + days * 1440
                    and minute_of_day(window["startTime"]) + days * 1440 < to_minute):
                return window
    return None
