"""table-order

TRIGGER:
    API Gateway -- Auth: JWT (owner_user, staff_user of the location's tenant;
    staff only on their own location; plan feature "ordering", staff area
    "bestallningar")
    GET   /locations/{locationId}/table-orders[?version=N]
          Open tabs, tabs closed in the last 12 hours, and every table of the
          published layout with its open tab and today's guest. With
          ?version=N and nothing changed: {unchanged: true, version} (one read).
    GET   /locations/{locationId}/table-orders/menu
          The menu staff order from (available dishes, course, station).
    GET   /locations/{locationId}/table-orders/closed?date=YYYY-MM-DD
    POST  /locations/{locationId}/table-orders                    open a tab (with
          plan feature "reservations" only where a guest has arrived, else 409
          table_not_seated)
    GET   /locations/{locationId}/table-orders/{tabId}
    PATCH /locations/{locationId}/table-orders/{tabId}            held items, covers, guest, note
    POST  /locations/{locationId}/table-orders/{tabId}/items      add (and send) items
    POST  /locations/{locationId}/table-orders/{tabId}/send       fire held courses
    POST  /locations/{locationId}/table-orders/{tabId}/void       void sent items (Makulera)
    POST  /locations/{locationId}/table-orders/{tabId}/move       another table (Flytta)
    POST  /locations/{locationId}/table-orders/{tabId}/close      paid in the restaurant's own till
                                                                  (the guest has left: leftAt, tables free)
    POST  /locations/{locationId}/table-orders/guests/{reservationId}/left      "Har gått" without an order
    POST  /locations/{locationId}/table-orders/guests/{reservationId}/returned  undo it
    POST  /locations/{locationId}/table-orders/guests/{reservationId}/move      {tableIds} other tables for a seated
                                                                  party, its open orders along (Bokningar)
    POST  /locations/{locationId}/table-orders/{tabId}/reopen     within 15 minutes of close
    POST  /locations/{locationId}/table-orders/{tabId}/rounds/{n}/dispatch   tickets again

PURPOSE:
    Staff take a table's order at the table; food goes to the kitchen and
    drinks to the bar as tickets (shared/tab_tickets.py, the same stations,
    kitchen display and printers as online orders). The guest pays
    afterwards in the restaurant's own system: Booqy takes no payment and
    prints nothing that looks like a receipt here, closing only records
    "paid elsewhere". Rules and rows: shared/table_orders.py and
    docs/TABLE_ORDERS.md.

    Every write carries a requestId (a double tap or a retry never makes a
    second round or ticket) and is conditional on the tab's version; close,
    move, void and PATCH take the version the screen showed (409
    changed_retry with the fresh tab). Tickets are made after the write; a
    failure there leaves the round "not dispatched" for "Skicka igen".

ENV_VARS:
    ENVIRONMENT, TABLE_ORDER_TABLE_NAME, MENU_TABLE_NAME, PRINT_TABLE_NAME,
    PUBLISHED_LAYOUT_SNAPSHOT_TABLE_NAME, RESERVATION_TABLE_NAME,
    TENANT_TABLE_NAME, LOCATION_TABLE_NAME, LOCATION_ID_INDEX_NAME,
    USER_TABLE_NAME
"""

import copy
import json
import logging
import os
from datetime import date, timedelta

from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError

from shared import availability, departure, dynamo, http, menu, reservations, routing, tab_tickets as tt, tenant
from shared import table_orders as t
from shared import super_access

logger = logging.getLogger()
logger.setLevel(logging.INFO)

_COLLECTION = "/locations/{locationId}/table-orders"
_ITEM = "/locations/{locationId}/table-orders/{proxy+}"
_NO_CHANGE = object()
_names = {}


# --- collaborators -------------------------------------------------------------------

def _actor(ctx):
    sub = ctx.sub
    if sub not in _names:
        name = None
        table_name = os.environ.get("USER_TABLE_NAME")
        if table_name:
            try:
                profile = dynamo.table(table_name).get_item(Key={"PK": f"USER#{sub}", "SK": "PROFILE"}).get("Item")
                name = (profile or {}).get("name")
            except (BotoCoreError, ClientError):
                name = None
        name = name or ctx.claims.get("given_name") or ctx.claims.get("name")
        _names[sub] = t.first_name(name)
    return {"sub": sub, "name": _names[sub]}


def _ticket_states(location_id, tab_id):
    try:
        states = tt.round_ticket_states(location_id, tab_id) or {}
    except Exception:  # noqa: BLE001 - ticket states are a hint, never fail the screen
        logger.exception("ticket states unavailable")
        return {}
    return {int(k): v for k, v in states.items()}


def _ready_courses(tab, states):
    """Courses whose every sent round has all tickets ready."""
    rounds = {int(r["round"]): r for r in tab.get("rounds") or [] if r.get("kind") in (t.ORDER, t.FIRE)}
    ready, seen = set(), set()
    for number, round_ in rounds.items():
        tickets = states.get(number) or []
        done = bool(tickets) and all(x.get("status") == "ready" for x in tickets)
        for course in round_.get("courses") or []:
            if course in seen and course not in ready:
                continue
            seen.add(course)
            if done:
                ready.add(course)
            else:
                ready.discard(course)
    return ready


def _cooking_courses(tab, states):
    """Courses with a ticket the kitchen screen shows as Tillagas."""
    out = set()
    for round_ in tab.get("rounds") or []:
        if round_.get("kind") in (t.ORDER, t.FIRE) and any(
                x.get("status") == "preparing" for x in states.get(int(round_["round"])) or []):
            out.update(round_.get("courses") or [])
    return out


def _resolver(location_id):
    try:
        config = routing.get_config(location_id)
    except Exception:  # noqa: BLE001 - the facade loads its own config then
        logger.exception("routing config unavailable")
        config = None

    def resolve(line):
        try:
            return tt.resolve_item(location_id, line, config)
        except Exception:  # noqa: BLE001 - an item without a station still goes on the tab
            logger.exception("station resolve failed")
            return None, None
    return resolve


# --- responses -----------------------------------------------------------------------

def _send_result(location_id, tab, round_number, warnings, *, replayed=False, status=200):
    view = t.tab_view(tab, _ticket_states(location_id, tab["tabId"]))
    body = {"tab": view, "round": next((r for r in view["rounds"] if round_number is not None
                                        and int(r["round"]) == int(round_number)), None),
            "warnings": warnings}
    if replayed:
        body["replayed"] = True
    return http.respond(status, body)


def _warning_texts(result_warnings, stations):
    names = {s["stationId"]: s for s in stations}
    out = []
    for warning in result_warnings or []:
        code = warning.get("code")
        station = names.get(warning.get("stationId")) or {}
        name = station.get("stationName") or "Stationen"
        if code == "station_no_printer":
            text = warning.get("text") if isinstance(warning.get("text"), str) and warning["text"].strip() else (
                f"{name} har ingen skrivare, bongen skrevs ut i köket." if station.get("fallback")
                else f"{name} har ingen skrivare. Bongen syns på köksskärmen. "
                     "Koppla en skrivare i Inställningar > Skrivare.")
        else:
            code = "dispatch_failed"
            text = _DISPATCH_FAILED_TEXT
        out.append({"code": code, **({"stationId": warning["stationId"]} if warning.get("stationId") else {}),
                    "text": text})
    for station in stations:
        if station.get("fallback") and not any(w.get("stationId") == station["stationId"] for w in out):
            out.append({"code": "station_no_printer", "stationId": station["stationId"],
                        "text": f"{station['stationName']} har ingen skrivare, bongen skrevs ut i köket."})
    return out


_DISPATCH_FAILED_TEXT = "Bongen kunde inte skickas. Tryck Skicka igen."
_FAILED = [{"code": "dispatch_failed", "text": _DISPATCH_FAILED_TEXT}]


def _dispatch(ctx, location_id, tab, round_number, now):
    """Tickets for one round, then rounds[n].dispatched. Returns (tab,
    warnings). Print problems never fail the request."""
    round_ = next(r for r in tab["rounds"] if int(r["round"]) == int(round_number))
    fn = {t.ORDER: "dispatch_round", t.FIRE: "dispatch_round", t.VOID_ROUND: "dispatch_void",
          t.MOVE: "dispatch_move"}[round_["kind"]]
    try:
        result = getattr(tt, fn)(ctx.tenant_id, location_id, copy.deepcopy(tab), copy.deepcopy(round_), now) or {}
    except Exception:  # noqa: BLE001 - the round stays "not dispatched" and can be sent again
        logger.exception(json.dumps({"tableOrder": "dispatch_failed", "tabId": tab["tabId"],
                                     "round": int(round_number)}))
        return tab, list(_FAILED)
    stations = [{"stationId": str(s.get("stationId")), "stationName": str(s.get("stationName") or ""),
                 "printers": int(s.get("printers") or 0), "fallback": s.get("fallback") is True}
                for s in result.get("stations") or []]
    try:
        tab = t.set_dispatched(location_id, tab, round_number, stations)
    except (BotoCoreError, ClientError):
        logger.exception("dispatched flag not saved")
    return tab, _warning_texts(result.get("warnings"), stations)


def _replay(ctx, location_id, request, now, *, send_result=True):
    tab = t.load(location_id, request["tabId"])
    number = request.get("round")
    warnings = []
    if number is not None:
        number = int(number)
        round_ = next((r for r in tab["rounds"] if int(r["round"]) == number), None)
        if round_ is not None and not round_.get("dispatched"):
            tab, warnings = _dispatch(ctx, location_id, tab, number, now)
    if not send_result:
        return http.respond(200, {"tab": t.tab_view(tab, _ticket_states(location_id, tab["tabId"])),
                                  "replayed": True})
    return _send_result(location_id, tab, number, warnings, replayed=True)


def _with_tab(error, tab):
    if "tab" not in error.extra and error.code in ("tab_closed", "held_items", "changed_retry"):
        error.extra["tab"] = t.tab_view(tab)
    return error


# --- reading -------------------------------------------------------------------------

def _list(event, location_id, ctx):
    params = http.query(event)
    if set(params) - {"version"}:
        raise t.invalid("unsupported query parameters")
    version = t.state_version(location_id)
    if params.get("version") not in (None, ""):
        try:
            since = int(params["version"])
        except ValueError:
            raise t.invalid("version must be a number") from None
        if since == version:
            return http.respond(200, {"unchanged": True, "version": version})
    now = t.now_utc()
    today = t.local_date(ctx.location, now)
    first = (date.fromisoformat(today) - timedelta(days=t.CLOSED_LOOKBACK_DAYS)).isoformat()
    locks = t.open_locks(location_id, now)
    at_tables = t.load_by_locks(location_id, locks)
    open_ids = {x["tabId"] for x in at_tables}
    locks = {table_id: lock for table_id, lock in locks.items() if lock.get("tabId") in open_ids}
    # Freed from their tables when the stay ended, still to be paid (shared/table_auto_free.py).
    parked = [x for x in t.parked_tabs(location_id) if x["tabId"] not in open_ids]
    open_tabs = sorted(at_tables + parked, key=lambda x: (x.get("openedAt") or "", x["tabId"]))
    since_close = t.iso(now - timedelta(hours=t.CLOSED_TODAY_HOURS))
    closed = [x for x in t.tabs_between(location_id, first, today)
              if x.get("status") == t.CLOSED and (x.get("closedAt") or "") >= since_close]
    closed.sort(key=lambda x: x.get("closedAt") or "", reverse=True)
    tables = t.read_tables(location_id)
    bookings = departure.guest_bookings(location_id, ctx.location, now) if tables else []
    guests = t.guests_by_table(bookings, now, ctx.location) if tables else {}
    following = t.next_bookings(bookings, guests, now, ctx.location)
    # Only when tonight's hours pass midnight: how far a stay may be extended.
    closes = reservations.evening_closes_at(ctx.location, t.late_night_date(ctx.location, now) or today)
    return http.respond(200, {
        "version": version,
        "serverTime": t.iso(now),
        "tabs": [t.tab_view(x, _ticket_states(location_id, x["tabId"])) for x in open_tabs],
        "closedToday": [t.tab_view(x) for x in closed[:t.CLOSED_TODAY_MAX]],
        "tables": t.table_states(tables, locks, guests, following),
        **({"eveningClosesAt": t.iso(closes)} if closes and closes > now else {}),
    })


def _closed(event, location_id, ctx):
    params = http.query(event)
    if set(params) - {"date"}:
        raise t.invalid("unsupported query parameters")
    now = t.now_utc()
    day = t.valid_date(params["date"]) if params.get("date") else t.local_date(ctx.location, now)
    before = (date.fromisoformat(day) - timedelta(days=t.CLOSED_LOOKBACK_DAYS)).isoformat()
    tabs = [x for x in t.tabs_between(location_id, before, day) if x.get("status") == t.CLOSED
            and x.get("closedAt") and t.local_date(ctx.location, t.parse_iso(x["closedAt"])) == day]
    tabs.sort(key=lambda x: x["closedAt"], reverse=True)
    return http.respond(200, {"tabs": [t.tab_view(x) for x in tabs]})


def _menu_rows(location_id):
    tbl = dynamo.table(os.environ["MENU_TABLE_NAME"])
    request = {"KeyConditionExpression": Key("PK").eq(t.pk(location_id)) & Key("SK").begins_with("MENU#")}
    rows = []
    while True:
        page = tbl.query(**request)
        rows.extend(page.get("Items") or [])
        if "LastEvaluatedKey" not in page:
            break
        request["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    categories = tbl.get_item(Key=menu.categories_key(location_id)).get("Item")
    return rows, categories


def _available(rows, categories_row, now, timezone_name):
    out = []
    for row in rows:
        try:
            if menu.is_orderable(row, categories_row, now, timezone_name):
                out.append(row)
        except ValueError:
            continue
    return out


def _menu(location_id, ctx):
    now = t.now_utc()
    rows, categories_row = _menu_rows(location_id)
    items = _available(rows, categories_row, now, ctx.location.get("timezone"))
    categories = t.categories_with_course(categories_row)
    return http.respond(200, tt.menu_view(location_id, items, categories))


def _get(location_id, tab_id):
    tab = t.load(location_id, tab_id)
    return http.respond(200, {"tab": t.tab_view(tab, _ticket_states(location_id, tab_id))})


# --- writing -------------------------------------------------------------------------

def _request_id(data):
    if "requestId" not in data:
        raise t.invalid("requestId is required")
    return t.normalize_request_id(data["requestId"])


def _expected(data):
    if "expectedVersion" not in data:
        raise t.invalid("expectedVersion is required")
    return t._whole(data["expectedVersion"], 0, 10**9, "expectedVersion")


def _tables_or_error(location_id, ctx):
    tables = t.read_tables(location_id)
    if not tables:
        if ctx.is_owner:
            raise t.TabError("no_tables")
        raise t.TabError("no_tables", message=t.MESSAGES["no_tables_staff"])
    return tables


def _table(tables, table_id):
    found = next((x for x in tables if x["tableId"] == table_id), None)
    if not found:
        raise t.TabError("table_not_found")
    return found


def _open_conflict(location_id, table, now):
    """409 table_has_open_order with that tab, or None when the table is free."""
    lock = t.open_locks(location_id, now).get(table["tableId"])
    if not lock:
        return None
    try:
        other = t.load(location_id, lock["tabId"])
    except t.TabError:
        other = None
    if other is None or other.get("status") != t.OPEN:
        # A lock whose tab is gone (expired) or closed holds nobody's table.
        t.release_orphan_lock(location_id, lock)
        return None
    return t.TabError("table_has_open_order",
                      message=f"{t.table_title(table['label'])} har redan en öppen beställning.",
                      tab=t.tab_view(other, _ticket_states(location_id, other["tabId"])))


def _needs_arrival(ctx):
    """Only tenants with the "reservations" feature can mark a guest arrived;
    without it a new tab needs no guest."""
    return bool(((ctx.tenant.get("entitlements") or {}).get("features") or {}).get("reservations"))


def _guest(location_id, ctx, data, table, now, today):
    """(reservationId, guestName, covers) of a new tab. With the
    "reservations" feature only a table where a guest has arrived takes one:
    the booking named in the request when it is arrived at this table, else
    (none named) the table's arrived booking (guests_by_table). Nobody
    arrived: 409 table_not_seated (a reserved or pending booking does not
    count). A named booking is never swapped for another guest: arrived but
    at another table (or today's guest sits there instead of last night's
    named one) is 409 guest_moved, not arrived is table_not_seated. Without
    the feature the named booking, else the table's guest now, else nobody.
    Just after midnight last night's arrived guest still counts, but today's
    arrived guest on the table wins (unnamed). Typed name and covers win."""
    reservation_id = data.get("reservationId")
    needs_arrival = _needs_arrival(ctx)
    booking = last_night = None
    if reservation_id is not None:
        if not reservations.valid_reservation_id(reservation_id):
            raise t.TabError("booking_not_found")
        try:
            item = reservations.load(location_id, reservation_id)
        except reservations.NotFound:
            raise t.TabError("booking_not_found") from None
        if departure.has_left(item) and needs_arrival:
            # Paid and gone: the table is free for someone else.
            raise t.TabError("table_not_seated")
        seated_here = item.get("status") == reservations.ARRIVED and table["tableId"] in (item.get("tableIds") or [])
        last_evening = item.get("date") == t.late_night_date(ctx.location, now)
        waited_for = last_evening and item.get("status") in (reservations.RESERVED, reservations.PENDING) \
            and now < reservations.parse_iso(item["endsAt"])
        if (item.get("date") == today or waited_for) and item.get("status") in (
                reservations.ARRIVED, reservations.RESERVED, reservations.PENDING):
            if seated_here or not needs_arrival:
                booking = t.guest_view(item, location=ctx.location)
            elif item.get("status") != reservations.ARRIVED:
                # Staff confirmed this guest: never someone else's tab instead.
                raise t.TabError("table_not_seated")
            else:
                raise t.TabError("guest_moved")
        elif last_evening and t.still_seated(item, now, ctx.location):
            if needs_arrival and not seated_here:
                raise t.TabError("guest_moved")
            last_night = item if seated_here else None
        else:
            raise t.TabError("booking_not_found")
    if booking is None:
        bookings = departure.guest_bookings(location_id, ctx.location, now)
        if last_night:
            # The named one over others from last night; never over today's.
            bookings = [x for x in bookings if x.get("date") == today] + [last_night]
        match = t.guests_by_table(bookings, now, ctx.location).get(table["tableId"])
        if match and not match.get("upcoming") and (not needs_arrival or match["status"] == reservations.ARRIVED):
            booking = match
        if needs_arrival and last_night and (booking or {}).get("reservationId") != last_night["reservationId"]:
            # Today's guest sits there now, not the one staff confirmed.
            raise t.TabError("guest_moved")
    if booking is None and needs_arrival:
        raise t.TabError("table_not_seated")
    name = t.clean_text(data.get("guestName"), "guestName", t.GUEST_NAME_MAX)
    covers = t.parse_covers(data.get("covers"))
    if booking:
        name = name or booking["name"] or None
        covers = covers or (min(booking["partySize"], t.MAX_COVERS) or None)
    return (booking or {}).get("reservationId"), name, covers


def _open(event, location_id, ctx):
    data = http.body(event, allowed={"requestId", "tableId", "covers", "guestName", "reservationId", "note", "items"})
    request_id = _request_id(data)
    now = t.now_utc()
    existing = _known_request(location_id, request_id, "open")
    if existing:
        return _replay(ctx, location_id, existing, now)
    table_id = t.table_id_value(data.get("tableId"))
    wanted = t.parse_new_items(data.get("items"), allow_empty=True)
    note = t.clean_text(data.get("note"), "note", t.TAB_NOTE_MAX)
    table = _table(_tables_or_error(location_id, ctx), table_id)
    conflict = _open_conflict(location_id, table, now)
    if conflict:
        raise conflict
    today = t.local_date(ctx.location, now)
    reservation_id, guest_name, covers = _guest(location_id, ctx, data, table, now, today)
    actor = _actor(ctx)
    priced = t.price_items(location_id, wanted, now, timezone_name=ctx.location.get("timezone"),
                           resolve=_resolver(location_id)) if wanted else []
    tab = t.new_tab(tab_id=t.new_id(), tenant_id=ctx.tenant_id, location_id=location_id, table=table, actor=actor,
                    now=now, opened_date=today, covers=covers, guest_name=guest_name,
                    reservation_id=reservation_id, note=note)
    round_ = t.add_items(tab, priced, actor, now) if priced else None
    if not priced:
        t._touch(tab, now)
    number = round_["round"] if round_ else None
    ops = [t.request_op(location_id, request_id, tab["tabId"], number, "open", now),
           t.lock_put_op(location_id, tab, now),
           t.pointer_put_op(location_id, tab),
           t.tab_put_op(location_id, tab),
           t.state_op(location_id)]
    for attempt in range(3):
        try:
            t.transact([*ops, *_seat_ops(location_id, ctx, reservation_id)])
            break
        except t.TransactionFailed as exc:
            existing = t.get_request(location_id, request_id)
            if existing:
                return _replay(ctx, location_id, existing, now)
            conflict = _open_conflict(location_id, table, now)
            if conflict:
                raise conflict from None
            # Another write in this location was in flight (DynamoDB
            # TransactionConflict) or an orphan lock was just cleared: try again.
            if attempt == 2:
                raise
            logger.info(json.dumps({"tableOrder": "open_retry", "reasons": exc.reasons}))
    logger.info(json.dumps({"tableOrder": "open", "tabId": tab["tabId"], "items": len(priced), "round": number}))
    warnings = []
    if number is not None:
        tab, warnings = _dispatch(ctx, location_id, tab, number, now)
    return _send_result(location_id, tab, number, warnings, status=201)


def _mutate(location_id, ctx, tab_id, request_id, action, apply, now, *, expected=None, extra_ops=None,
            attempts=3):
    """Load, apply, write (conditional on the version) with the REQ row in
    the same transaction. Returns (tab, round number or None) or ("replay",
    request row). ``apply(tab)`` changes the tab and returns a round number,
    None, or _NO_CHANGE (nothing to write)."""
    for _ in range(attempts if expected is None else 1):
        tab = t.load(location_id, tab_id)
        if expected is not None and int(tab["version"]) != expected:
            raise t.TabError("changed_retry", tab=t.tab_view(tab, _ticket_states(location_id, tab_id)))
        before = int(tab["version"])
        original = copy.deepcopy(tab)
        try:
            number = apply(tab)
        except t.TabError as exc:
            raise _with_tab(exc, original)
        if number is _NO_CHANGE:
            return tab, None
        tab_put = t.tab_put_op(location_id, tab, before)
        base = [t.request_op(location_id, request_id, tab_id, number, action, now), tab_put,
                t.state_op(location_id), t.pointer_put_op(location_id, tab, refresh=True)]
        tab_op = next(i for i, op in enumerate(base) if op is tab_put)
        # After the base ops come the table locks, the only ops a lock conflict can fail.
        locks = (extra_ops(original, tab) if extra_ops else
                 [t.lock_put_op(location_id, tab, now, own=True)] if tab["status"] == t.OPEN
                 and not tab.get("parkedAt") else [])
        ops = base + locks
        try:
            t.transact(ops)
        except t.TransactionFailed as exc:
            existing = t.get_request(location_id, request_id)
            if existing:
                return "replay", existing
            failed = [r == "ConditionalCheckFailed" for r in exc.reasons]
            if len(failed) > len(base) and not failed[tab_op] and any(failed[len(base):]):
                raise _LockConflict(original) from None
            if expected is not None:
                fresh = t.load(location_id, tab_id)
                raise t.TabError("changed_retry", tab=t.tab_view(fresh, _ticket_states(location_id, tab_id))) \
                    from None
            continue
        return tab, number
    fresh = t.load(location_id, tab_id)
    raise t.TabError("changed_retry", tab=t.tab_view(fresh, _ticket_states(location_id, tab_id)))


class _LockConflict(Exception):
    def __init__(self, tab):
        super().__init__("lock")
        self.tab = tab


def _finish(ctx, location_id, outcome, now, *, send_result=True):
    if outcome[0] == "replay":
        return _replay(ctx, location_id, outcome[1], now, send_result=send_result)
    tab, number = outcome
    warnings = []
    if number is not None:
        tab, warnings = _dispatch(ctx, location_id, tab, number, now)
    if not send_result:
        body = {"tab": t.tab_view(tab, _ticket_states(location_id, tab["tabId"]))}
        if number is not None:
            body["round"] = next((r for r in body["tab"]["rounds"] if int(r["round"]) == int(number)), None)
            body["warnings"] = warnings
        return http.respond(200, body)
    return _send_result(location_id, tab, number, warnings)


def _known_request(location_id, request_id, action, tab_id=None):
    """The REQ row of an earlier try of this same request, or None. A
    requestId that was used for another action or tab is refused: replaying
    it would answer with the wrong tab (a client bug, never a retry)."""
    existing = t.get_request(location_id, request_id)
    if existing and (existing.get("action") != action or (tab_id is not None and existing.get("tabId") != tab_id)):
        raise t.invalid("requestId was already used for another change")
    return existing


def _start(event, location_id, ctx, allowed, tab_id, action):
    data = http.body(event, allowed=allowed | {"requestId"})
    request_id = _request_id(data)
    now = t.now_utc()
    return data, request_id, now, _known_request(location_id, request_id, action, tab_id)


def _not_parked(tab):
    """A parked (Ej betald) order has left its table and holds no table lock:
    nothing goes to the kitchen for it until Flytta puts it on a table again."""
    if tab.get("status") == t.OPEN and tab.get("parkedAt"):
        raise t.TabError("tab_parked")


def _add(event, location_id, ctx, tab_id):
    data, request_id, now, existing = _start(event, location_id, ctx, {"items"}, tab_id, "add")
    if existing:
        return _replay(ctx, location_id, existing, now)
    wanted = t.parse_new_items(data.get("items"))
    tab = t.load(location_id, tab_id)
    if tab["status"] != t.OPEN:
        raise t.TabError("tab_closed", tab=t.tab_view(tab))
    states = _ticket_states(location_id, tab_id)
    ready = _ready_courses(tab, states)
    cooking = _cooking_courses(tab, states)
    priced = t.price_items(location_id, wanted, now, timezone_name=ctx.location.get("timezone"),
                           resolve=_resolver(location_id))
    actor = _actor(ctx)

    def apply(tab):
        _not_parked(tab)
        round_ = t.add_items(tab, copy.deepcopy(priced), actor, now, ready_courses=ready, cooking_courses=cooking)
        return round_["round"] if round_ else None
    return _finish(ctx, location_id, _mutate(location_id, ctx, tab_id, request_id, "add", apply, now), now)


def _send(event, location_id, ctx, tab_id):
    data, request_id, now, existing = _start(event, location_id, ctx, {"courses", "itemIds"}, tab_id, "fire")
    if existing:
        return _replay(ctx, location_id, existing, now)
    courses = t.parse_courses(data.get("courses"))
    item_ids = data.get("itemIds")
    if item_ids is not None and (not isinstance(item_ids, list) or not item_ids
                                 or not all(isinstance(i, str) for i in item_ids)):
        raise t.invalid("itemIds must be a list of item ids")
    actor = _actor(ctx)

    def apply(tab):
        _not_parked(tab)
        round_ = t.fire(tab, actor, now, courses=courses, item_ids=item_ids)
        return round_["round"] if round_ else _NO_CHANGE
    return _finish(ctx, location_id, _mutate(location_id, ctx, tab_id, request_id, "fire", apply, now), now)


def _patch(event, location_id, ctx, tab_id):
    data, request_id, now, existing = _start(event, location_id, ctx,
                                             {"expectedVersion", "covers", "guestName", "note", "items"},
                                             tab_id, "edit")
    if existing:
        return _replay(ctx, location_id, existing, now, send_result=False)
    expected = _expected(data)
    fields = {}
    if "covers" in data:
        fields["covers"] = t.parse_covers(data["covers"])
    if "guestName" in data:
        fields["guestName"] = t.clean_text(data["guestName"], "guestName", t.GUEST_NAME_MAX)
    if "note" in data:
        fields["note"] = t.clean_text(data["note"], "note", t.TAB_NOTE_MAX)
    edits = t.parse_held_edits(data.get("items"))
    actor = _actor(ctx)

    def apply(tab):
        if tab["status"] != t.OPEN:
            raise t.TabError("tab_closed")
        if edits:
            _not_parked(tab)  # an edit may release a held dish to the kitchen
        t.edit_tab_fields(tab, fields, actor, now)
        send_now = t.edit_held(tab, edits, actor, now)
        t._history(tab, "edit", actor, now, items=len(edits) or None, fields=sorted(fields) or None)
        if send_now:
            round_ = t.fire(tab, actor, now, item_ids=send_now)
            return round_["round"]
        t._touch(tab, now)
        return None
    outcome = _mutate(location_id, ctx, tab_id, request_id, "edit", apply, now, expected=expected)
    return _finish(ctx, location_id, outcome, now, send_result=False)


def _void(event, location_id, ctx, tab_id):
    data, request_id, now, existing = _start(event, location_id, ctx,
                                             {"expectedVersion", "items", "reason", "note"},
                                             tab_id, "void")
    if existing:
        return _replay(ctx, location_id, existing, now)
    expected = _expected(data)
    wanted, reason, note = t.parse_void(data.get("items"), data.get("reason"), data.get("note"))
    actor = _actor(ctx)

    def apply(tab):
        return t.void_items(tab, wanted, reason, note, actor, now)["round"]
    outcome = _mutate(location_id, ctx, tab_id, request_id, "void", apply, now, expected=expected)
    return _finish(ctx, location_id, outcome, now)


def _seated_at(location_id, ctx, table, now):
    """The reservationId of the party seated (arrived, not left) at the table
    now, or None. Flytta never puts an order on another party's table."""
    return departure.seated_parties(location_id, ctx.location, now).get(table["tableId"])


def _sits_there(table):
    return t.TabError("table_taken", message=f"Det sitter gäster vid {t.table_title(table['label']).lower()}. "
                                             "Välj ett annat bord.")


def _booked_from(tables, exc):
    which = t.table_title(tables[0]["label"]) if len(tables) == 1 else "Ett av borden"
    return t.TabError("table_taken", message=f"{which} är upptaget från {exc.clock}. Välj ett annat bord.")


def _held_tables(ids, tables):
    """[{tableId, label, seats}] of a booking's tables. One that is no longer
    in the floor plan keeps its id and counts no seats."""
    by_id = {x["tableId"]: x for x in tables}
    return [by_id.get(x) or {"tableId": x, "label": x, "seats": 0} for x in ids]


def _booking_move_ops(location_id, ctx, original, target, tables, now):
    """Flytta takes the seated party's booking along, so the table they left
    can be booked and the one they sit at cannot."""
    item = _booking(location_id, original.get("reservationId"))
    if not item or item.get("status") != reservations.ARRIVED or departure.has_left(item):
        return []
    held = item.get("tableIds") or []
    if target["tableId"] in held:
        return []
    # The order may stand on a table the booking never had (moved before the booking followed along).
    left = original["tableId"] if original["tableId"] in held else held[0] if len(held) == 1 else None
    if any(x.get("reservationId") == item["reservationId"] and x["tabId"] != original["tabId"]
           and x["tableId"] == left for x in t.load_by_locks(location_id, t.open_locks(location_id, now))):
        left = None  # the rest of the party still orders there
    keep = {*held, target["tableId"]} - {left}
    try:
        return departure.move_table(item, [left] if left else [], _held_tables(sorted(keep), tables), ctx.sub, now,
                                    ctx.location)
    except departure.TableBooked as exc:
        raise _booked_from([target], exc) from None


def _move(event, location_id, ctx, tab_id):
    data, request_id, now, existing = _start(event, location_id, ctx, {"expectedVersion", "tableId"}, tab_id,
                                             "move")
    if existing:
        return _replay(ctx, location_id, existing, now)
    expected = _expected(data)
    tables = _tables_or_error(location_id, ctx)
    target = _table(tables, t.table_id_value(data.get("tableId")))
    actor = _actor(ctx)

    def apply(tab):
        if tab.get("status") == t.OPEN and tab["tableId"] == target["tableId"] and not tab.get("parkedAt"):
            raise t.invalid("the tab is already at that table")
        number = t.move(tab, target, actor, now)["round"]
        seated = _seated_at(location_id, ctx, target, now)
        if seated and seated != tab.get("reservationId"):
            # Another order there says more than "guests sit there".
            raise _open_conflict(location_id, target, now) or _sits_there(target)
        return number

    def locks(original, tab):
        booking = _booking_move_ops(location_id, ctx, original, target, tables, now)
        if original.get("parkedAt"):
            return [t.parked_delete_op(location_id, tab["tabId"]), t.lock_put_op(location_id, tab, now), *booking]
        return [t.lock_delete_op(location_id, original["tableId"], tab["tabId"]),
                t.lock_put_op(location_id, tab, now), *booking]
    try:
        outcome = _mutate(location_id, ctx, tab_id, request_id, "move", apply, now, expected=expected,
                          extra_ops=locks)
    except _LockConflict:
        conflict = _open_conflict(location_id, target, now)
        if conflict:
            raise conflict from None
        fresh = t.load(location_id, tab_id)
        raise t.TabError("changed_retry", tab=t.tab_view(fresh)) from None
    return _finish(ctx, location_id, outcome, now)


def _guest_tables(event, location_id, ctx, reservation_id):
    """Bokningar changes a seated party's tables: the booking's hold and the
    party's open orders move in one transaction, as Flytta does from the
    order. An order whose table is kept stays there. Asking for the tables
    they already have changes nothing, so a retry is safe without a requestId."""
    try:
        wanted = reservations.validate_table_ids(http.body(event, allowed={"tableIds"}).get("tableIds"))
    except ValueError as exc:
        raise t.invalid(str(exc)) from None
    tables = _tables_or_error(location_id, ctx)
    actor = _actor(ctx)
    now = t.now_utc()
    for attempt in range(3):
        item = _booking(location_id, reservation_id)
        if not item:
            raise t.TabError("booking_not_found")
        if ctx.super and isinstance(item.get("cardNeeded"), dict):
            super_access.refuse("a booking waiting for a card")
        if item.get("status") != reservations.ARRIVED or departure.has_left(item):
            raise t.TabError("table_not_seated")
        ops, orders = _guest_tables_ops(location_id, ctx, item, wanted, tables, actor, now)
        if not ops:
            break
        try:
            t.transact([*ops, t.state_op(location_id)])
            break
        except t.TransactionFailed as exc:
            # The booking, an order or a table changed at the same moment: read again.
            logger.info(json.dumps({"tableOrder": "guest_tables_retry", "reasons": exc.reasons}))
            if attempt == 2:
                raise t.TabError("booking_changed") from None
    warnings, moved = [], 0
    for tab in orders:
        for round_ in [x for x in tab["rounds"] if x["kind"] == t.MOVE and not x.get("dispatched")]:
            moved += 1
            tab, texts = _dispatch(ctx, location_id, tab, round_["round"], now)
            warnings += [x for x in texts if x not in warnings]
    logger.info(json.dumps({"tableOrder": "guest_tables", "reservationId": reservation_id, "orders": moved}))
    return http.respond(200, {"reservation": reservations.staff_view(_booking(location_id, reservation_id)),
                              "warnings": warnings})


def _guest_tables_ops(location_id, ctx, item, wanted, tables, actor, now):
    """(transaction items, the party's open orders afterwards). No items when
    the party and its orders are at ``wanted`` already."""
    held = item.get("tableIds") or []
    added = [_table(tables, x) for x in wanted if x not in held]
    locks = t.open_locks(location_id, now)
    own = [x for x in t.load_by_locks(location_id, locks)
           if x.get("reservationId") == item["reservationId"] and not x.get("parkedAt")]
    moving = [x for x in own if x["tableId"] not in wanted]
    if not moving and set(wanted) == set(held):
        return [], own
    parties = departure.seated_parties(location_id, ctx.location, now) if added else {}
    own_ids = {x["tabId"] for x in own}
    for table in added:
        if parties.get(table["tableId"], item["reservationId"]) != item["reservationId"]:
            raise _sits_there(table)
        lock = locks.get(table["tableId"])
        if lock and lock["tabId"] not in own_ids and _open_conflict(location_id, table, now):
            # Without that order in the answer: Bokningar may not open orders.
            raise t.TabError("table_has_open_order",
                             message=f"{t.table_title(table['label'])} har redan en öppen beställning.")
    # An order follows to a new table first, else to one they keep, one order per table.
    busy = {x["tableId"] for x in own} | {x for x, lock in locks.items() if x in held and lock["tabId"] not in own_ids}
    free = [x for x in [*added, *(y for y in tables if y["tableId"] in held and y["tableId"] in wanted)]
            if x["tableId"] not in busy]
    if len(free) < len(moving):
        raise t.TabError("guest_has_orders")
    ops = []
    for tab, table in zip(moving, free):
        before, left = int(tab["version"]), tab["tableId"]
        t.move(tab, table, actor, now)
        ops += [t.tab_put_op(location_id, tab, before), t.pointer_put_op(location_id, tab, refresh=True),
                t.lock_delete_op(location_id, left, tab["tabId"]), t.lock_put_op(location_id, tab, now)]
    if set(wanted) == set(held):
        return [*ops, departure.touch(item)], own
    try:
        return [*ops, *departure.move_table(item, [x for x in held if x not in wanted], _held_tables(wanted, tables),
                                            ctx.sub, now, ctx.location)], own
    except departure.TableBooked as exc:
        raise _booked_from(added, exc) from None


# --- paid and gone (shared/departure.py) ------------------------------------------

def _booking(location_id, reservation_id):
    if not reservation_id or not reservations.valid_reservation_id(reservation_id):
        return None
    try:
        return reservations.load(location_id, reservation_id)
    except reservations.NotFound:
        return None


def _seat_ops(location_id, ctx, reservation_id):
    """Opening an order for a seated booking writes the booking too, so the
    guest cannot be marked as gone at the same moment (departure.touch)."""
    item = _booking(location_id, reservation_id)
    if not item or item.get("status") != reservations.ARRIVED:
        return []
    if departure.has_left(item):
        if _needs_arrival(ctx):
            raise t.TabError("table_not_seated")
        return []
    return [departure.touch(item)]


def _departure_ops(location_id, ctx, tab, now):
    """Closing the booking's last open order: the guest has left."""
    item = _booking(location_id, tab.get("reservationId"))
    if not item or item.get("status") != reservations.ARRIVED or departure.has_left(item):
        return []
    # Booking read first, orders second: see departure.touch.
    if t.open_tab_of(location_id, item["reservationId"], now, ignore_tab_id=tab["tabId"]):
        return [departure.touch(item)]
    return departure.leave(item, ctx.sub, now, tab_id=tab["tabId"])[0]


def _return_ops(location_id, ctx, tab, now):
    """Undoing that close brings the guest back. If the table has been booked
    again meanwhile the order still reopens and the booking stays ended."""
    item = _booking(location_id, tab.get("reservationId"))
    # Any order of a party that left by paying brings it back, not only the last closed one.
    if not item or item.get("status") != reservations.ARRIVED or not item.get(departure.LEFT_BY_TAB):
        return []
    try:
        return departure.come_back(item, ctx.sub, now, ctx.location)[0]
    except (reservations.Conflict, reservations.InvalidState,
            availability.AvailabilityConflict, availability.AvailabilityServiceFailure):
        logger.warning(json.dumps({"tableOrder": "reopen_without_guest", "tabId": tab["tabId"]}), exc_info=True)
        return []


def _guest_move(event, location_id, ctx, reservation_id, action):
    """"Har gått" on a table without an open order, and its undo."""
    http.body(event, allowed=set(), required=False)
    item = _booking(location_id, reservation_id)
    if not item:
        raise t.TabError("booking_not_found")
    now = t.now_utc()
    leaving = action == "left"
    if departure.has_left(item) == leaving and item.get("status") == reservations.ARRIVED:
        return http.respond(200, {"reservationId": reservation_id, "left": leaving})
    if leaving and t.open_tab_of(location_id, reservation_id, now):
        raise t.TabError("guest_has_open_order")
    try:
        if leaving:
            ops = departure.leave(item, ctx.sub, now)[0]
        else:
            ops = departure.come_back(item, ctx.sub, now, ctx.location)[0]
        reservations.transact([*ops, t.state_op(location_id)])
    except reservations.InvalidState:
        raise t.TabError("table_not_seated") from None
    except reservations.Conflict as exc:
        # Leaving never "takes" a table: any collision there is just "try again".
        taken = not leaving and exc.code == "table_taken"
        raise t.TabError("table_taken" if taken else "booking_changed") from None
    logger.info(json.dumps({"tableOrder": f"guest_{action}", "reservationId": reservation_id}))
    return http.respond(200, {"reservationId": reservation_id, "left": leaving})


def _close(event, location_id, ctx, tab_id):
    data, request_id, now, existing = _start(event, location_id, ctx, {"expectedVersion", "dropHeld"}, tab_id,
                                             "close")
    if existing:
        return _replay(ctx, location_id, existing, now, send_result=False)
    expected = _expected(data)
    drop = data.get("dropHeld", False)
    if not isinstance(drop, bool):
        raise t.invalid("dropHeld must be true or false")
    actor = _actor(ctx)

    def apply(tab):
        t.close(tab, actor, now, drop_held=drop)
        return None

    def locks(original, tab):
        # Paid: the guests have left, so their booking gives the tables back
        # in the same transaction. A parked order has no table any more.
        if original.get("parkedAt"):
            return [t.parked_delete_op(location_id, tab["tabId"]), *_departure_ops(location_id, ctx, tab, now)]
        return [t.lock_delete_op(location_id, original["tableId"], tab["tabId"]),
                *_departure_ops(location_id, ctx, tab, now)]
    outcome = _mutate(location_id, ctx, tab_id, request_id, "close", apply, now, expected=expected, extra_ops=locks)
    if outcome[0] != "replay":
        logger.info(json.dumps({"tableOrder": "closed", "tabId": tab_id}))
    return _finish(ctx, location_id, outcome, now, send_result=False)


def _reopen(event, location_id, ctx, tab_id):
    data, request_id, now, existing = _start(event, location_id, ctx, set(), tab_id, "reopen")
    if existing:
        return _replay(ctx, location_id, existing, now, send_result=False)
    actor = _actor(ctx)

    def apply(tab):
        return None if t.reopen(tab, actor, now) else _NO_CHANGE

    def locks(original, tab):
        return [t.lock_put_op(location_id, tab, now), *_return_ops(location_id, ctx, tab, now)]
    try:
        outcome = _mutate(location_id, ctx, tab_id, request_id, "reopen", apply, now, extra_ops=locks, attempts=1)
    except _LockConflict as exc:
        table = {"tableId": exc.tab["tableId"], "label": exc.tab["tableLabel"]}
        conflict = _open_conflict(location_id, table, now)
        if conflict:
            raise conflict from None
        raise t.TabError("changed_retry", tab=t.tab_view(t.load(location_id, tab_id))) from None
    return _finish(ctx, location_id, outcome, now, send_result=False)


def _redispatch(event, location_id, ctx, tab_id, number):
    http.body(event, allowed=set(), required=False)
    now = t.now_utc()
    tab = t.load(location_id, tab_id)
    round_ = next((r for r in tab["rounds"] if int(r["round"]) == number), None)
    if round_ is None:
        raise t.TabError("not_found")
    warnings = []
    if not round_.get("dispatched"):
        tab, warnings = _dispatch(ctx, location_id, tab, number, now)
    return _send_result(location_id, tab, number, warnings)


# --- routing -------------------------------------------------------------------------

_ACTIONS = {"items": _add, "send": _send, "void": _void, "move": _move, "close": _close, "reopen": _reopen}


def _not_allowed(allow):
    return http.respond(405, {"error": "method_not_allowed", "message": t.MESSAGES["invalid_request"]},
                        {"Allow": allow})


def _item_route(event, method, location_id, ctx):
    proxy = ((event.get("pathParameters") or {}).get("proxy") or "").strip("/")
    parts = proxy.split("/") if proxy else []
    if parts == ["menu"]:
        return _menu(location_id, ctx) if method == "GET" else _not_allowed("GET")
    if parts == ["closed"]:
        return _closed(event, location_id, ctx) if method == "GET" else _not_allowed("GET")
    if len(parts) == 3 and parts[0] == "guests" and parts[2] in ("left", "returned"):
        if method != "POST":
            return _not_allowed("POST")
        return _guest_move(event, location_id, ctx, parts[1], parts[2])
    if _moves_guest(event):
        return _guest_tables(event, location_id, ctx, parts[1]) if method == "POST" else _not_allowed("POST")
    if not parts or not t.valid_tab_id(parts[0]):
        raise t.TabError("not_found")
    tab_id = parts[0]
    if len(parts) == 1:
        if method == "GET":
            return _get(location_id, tab_id)
        if method == "PATCH":
            return _patch(event, location_id, ctx, tab_id)
        return _not_allowed("GET, PATCH")
    if len(parts) == 2 and parts[1] in _ACTIONS:
        return _ACTIONS[parts[1]](event, location_id, ctx, tab_id) if method == "POST" else _not_allowed("POST")
    if len(parts) == 4 and parts[1] == "rounds" and parts[2].isdigit() and parts[3] == "dispatch" \
            and len(parts[2]) <= 3:
        if method != "POST":
            return _not_allowed("POST")
        return _redispatch(event, location_id, ctx, tab_id, int(parts[2]))
    raise t.TabError("not_found")


def _moves_guest(event):
    parts = ((event.get("pathParameters") or {}).get("proxy") or "").strip("/").split("/")
    return len(parts) == 3 and parts[0] == "guests" and parts[2] == "move"


@super_access.guard
def handler(event, context):
    method, path = http.route(event)
    try:
        if path not in (_COLLECTION, _ITEM):
            raise t.TabError("not_found")
        location_id = http.path_id(event, "locationId")
        # Changing a seated party's tables is Bokningar's own action (the same areas as mark-arrived).
        area = ("bokningar", "layout", "bestallningar") if path == _ITEM and _moves_guest(event) else "bestallningar"
        ctx = tenant.for_jwt(event, location_id=location_id, feature="ordering", area=area)
        if path == _COLLECTION:
            if method == "GET":
                return _list(event, location_id, ctx)
            if method == "POST":
                return _open(event, location_id, ctx)
            return _not_allowed("GET, POST")
        return _item_route(event, method, location_id, ctx)
    except tenant.TenantError as exc:
        return exc.response()
    except t.TabError as exc:
        return http.respond(exc.status, exc.body())
    except _LockConflict as exc:
        # The table's lock went to another tab (this one was idle past the
        # lock's 48 hours): the screen reloads.
        error = t.TabError("changed_retry", tab=t.tab_view(exc.tab))
        return http.respond(error.status, error.body())
    except ValueError as exc:
        return http.respond(400, {"error": "invalid_request", "message": t.MESSAGES["invalid_request"],
                                  "detail": str(exc)[:200]})
    except (BotoCoreError, ClientError, t.TransactionFailed,
            availability.AvailabilityConflict, availability.AvailabilityServiceFailure):
        logger.exception("table order service failed")
        return http.respond(500, {"error": "internal", "message": t.MESSAGES["internal"]})
