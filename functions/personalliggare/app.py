"""personalliggare

TRIGGER:
    API Gateway -- Auth: JWT (tenant pool), feature `personalliggare`; staff are
    held to their own location (CONTRACTS.md 6.H)
    GET  /locations/{locationId}/personalliggare?day=                  H1 present + the day (corrected view)
    POST /locations/{locationId}/personalliggare/check-in              H2 {recordId, personId?}
    POST /locations/{locationId}/personalliggare/check-out             H3 {recordId, personId?}
    POST /locations/{locationId}/personalliggare/corrections           H4 owner {recordId, correctsSeq?, personId,
                                                                          kind, eventTime, reason}
    GET  /locations/{locationId}/personalliggare/inspection?day=       H5 full view, appends inspection_view
    GET  /locations/{locationId}/personalliggare/export?from&to&format H6 owner; works with the feature off
                                                                          while records exist (ADR-H)
    GET  /tenant/personalliggare/persons                               H7 owner
    PUT  /tenant/personalliggare/persons/{personId}                    H8 owner
    POST /locations/{locationId}/personalliggare/code/lookup           C1 {code} -> {ticket, name, present, since?}
    POST /locations/{locationId}/personalliggare/code/register         C2 {ticket, kind, recordId}
    PUT  /tenant/personalliggare/persons/{personId}/code               C3 owner: new code, shown once
    DELETE /tenant/personalliggare/persons/{personId}/code             C4 owner
    PUT  /locations/{locationId}/personalliggare/me/code               C5 own code, needs a recent login
    DELETE /locations/{locationId}/personalliggare/me/code             C6 same

    Lambda invoke (no requestContext): {"hook": "platform", op personalliggare.export} (H9, from Booqy
    Console) and {"hook": "tenant.purge"} (state table only; the ledger is never purged).

PURPOSE:
    Electronic staff ledger (ADR-H). NEEDS LEGAL REVIEW: never described as
    compliant. Append only: every check-in, check-out, correction and
    inspection view is a new hash-chained ledger record; nothing is edited.
    Identity numbers appear only in H5, H6, H7/H8 and H9, never in logs,
    events or error bodies. A personal code appears only in the C3/C5
    response that sets it (never stored in plain, never logged or exported).

ENV_VARS:
    ENVIRONMENT, STATE_TABLE_NAME, LEDGER_TABLE_NAME, TENANT_TABLE_NAME,
    LOCATION_TABLE_NAME, LOCATION_ID_INDEX_NAME, USER_TABLE_NAME, EVENT_BUS_NAME,
    PERSONALLIGGARE_PEPPER_SECRET_ARN (personal code HMAC and tickets; missing: the code routes answer 503)
"""

import json
import logging
import os
from decimal import Decimal

import boto3
import botocore.session
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from shared import dynamo, events, http, tenant
from shared.features import personalliggare as pl
from shared import super_access

logger = logging.getLogger()
logger.setLevel(logging.INFO)


# boto3 waits 60 s for an answer by default, longer than this function may run
# (28 s): one stalled connection ended as a killed function and a bare 500.
# Now the call is tried again, and if AWS stays silent the caller gets a 503:
# 4 tries of 4 s and up to 7 s of waits between them leave time to answer.
_session = botocore.session.get_session()
_session.set_default_client_config(Config(connect_timeout=2, read_timeout=4,
                                          retries={"mode": "standard", "total_max_attempts": 4}))
boto3.setup_default_session(botocore_session=_session)


# The synchronous Lambda response (API Gateway and the console's invoke) is
# capped at 6 MB, and the export body is JSON-escaped once more by whoever
# wraps it. Measured on the double-encoded body, with headroom.
EXPORT_MAX_BYTES = 5_000_000


def _err(status, code, field=None):
    body = {"error": code, "code": code}
    if field:
        body["field"] = field
    return http.respond(status, body)


def _publish(detail_type, record, **extra):
    detail = {"tenantId": record["tenantId"], "locationId": record["locationId"], "seq": int(record["seq"]),
              "personId": record.get("personId"), **extra}
    try:
        events.publish(pl.FEATURE_ID, detail_type, detail)
    except Exception as exc:  # best effort (CONTRACTS.md 5), never fails the request
        logger.warning(json.dumps({"event": detail_type, "publish": "failed", "type": type(exc).__name__}))


def _role(ctx):
    return "owner" if ctx.is_owner else "staff"


def _recorded_by(ctx):
    return {"sub": ctx.sub, "role": _role(ctx)}


def _day(event):
    day = http.query(event).get("day") or pl.today()
    if not pl.valid_day(day):
        raise pl.LedgerError(400, "invalid_day", "day")
    return day


def _whole(value, field):
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)) or value != int(value) or value < 0:
        raise pl.LedgerError(400, f"{field} must be a whole number", field)
    return int(value)


def _record_view(record, *, with_identity=False):
    out = {"seq": int(record["seq"]), "recordId": record.get("recordId"), "kind": record["kind"],
           "personId": record.get("personId"), "name": record.get("name") or "",
           "eventTime": record["eventTime"], "localTime": record.get("localTime"),
           "recordedAt": record["recordedAt"], "recordedBy": {"role": (record.get("recordedBy") or {}).get("role")},
           }
    if record["kind"] in pl.CORRECTABLE:
        out["method"] = record.get("method") or pl.METHOD_LOGIN
    elif record.get("method"):
        out["method"] = record["method"]
    for key in ("correctsSeq", "reason", "corrected", "note"):
        if record.get(key) is not None:
            out[key] = pl.plain(record[key])
    if with_identity:
        out["personalIdentity"] = record.get("personalIdentity")
        if record.get("deviceUserId"):
            out["deviceUserId"] = record["deviceUserId"]
    return out


def _present_view(ctx, location_id, *, with_identity):
    persons = {p["personId"]: p for p in pl.list_persons(ctx.tenant_id)}
    out = []
    for row in pl.present(location_id):
        if row.get("tenantId") != ctx.tenant_id:
            continue
        person = persons.get(row.get("personId")) or {}
        item = {"personId": row.get("personId"), "name": person.get("name") or "", "since": row.get("since"),
                "checkInSeq": int(row.get("checkInSeq") or 0)}
        if with_identity:
            item["personalIdentity"] = person.get("personalIdentity")
        out.append(item)
    return sorted(out, key=lambda p: (p["since"] or "", p["name"]))


def _me(ctx, location_id, present):
    person = pl.person_for_user(ctx.tenant_id, ctx.sub)
    if not person:
        return None
    return {"personId": person["personId"], "name": person.get("name") or "",
            "present": any(p["personId"] == person["personId"] for p in present),
            "worksHere": pl.works_at(person, location_id),
            "hasCode": bool(pl.get_code_row(ctx.tenant_id, person["personId"]))}


# --- H1 ------------------------------------------------------------------------------------

def get_day(event, ctx):
    day = _day(event)
    location_id = ctx.location_id
    present = _present_view(ctx, location_id, with_identity=False)
    records = pl.corrected_view(pl.around(location_id, day), day, with_identity=False)
    return http.respond(200, {"day": day, "present": present, "records": records,
                              "me": _me(ctx, location_id, present)})


# --- H2, H3 --------------------------------------------------------------------------------

def _subject(ctx, body):
    """The person a check-in/out is for: staff only themselves, the owner anyone."""
    person_id = body.get("personId")
    own = pl.person_for_user(ctx.tenant_id, ctx.sub)
    if person_id is None:
        if not own:
            raise pl.LedgerError(409, "no_person_for_user")
        person = own
    else:
        pl.require_id(person_id, "personId")
        if not ctx.is_owner and (not own or own["personId"] != person_id):
            if not own:
                raise pl.LedgerError(409, "no_person_for_user")
            raise pl.LedgerError(403, "owner_only")
        person = own if own and own["personId"] == person_id else pl.get_person(ctx.tenant_id, person_id)
    if not person or not pl.works_at(person, ctx.location_id):
        raise pl.LedgerError(404, "not found")
    return person


def _check(event, ctx, kind):
    body = http.body(event, allowed=("recordId", "personId"))
    record_id = pl.require_id(body.get("recordId"), "recordId")
    stored = pl.stored_for(ctx.location_id, record_id)
    if stored:
        if stored.get("tenantId") != ctx.tenant_id:
            raise pl.LedgerError(404, "not found")
        return http.respond(200, _record_view(stored))
    person = _subject(ctx, body)
    record, created = pl.append(
        tenant_id=ctx.tenant_id, location_id=ctx.location_id, record_id=record_id, kind=kind, person=person,
        tenant_row=ctx.tenant, location=ctx.location, recorded_by=_recorded_by(ctx),
        presence="open" if kind == "check_in" else "close")
    if created:
        _publish("Personalliggare.CheckedIn" if kind == "check_in" else "Personalliggare.CheckedOut", record,
                 eventTime=record["eventTime"])
    return http.respond(201 if created else 200, _record_view(record))


def check_in(event, ctx):
    return _check(event, ctx, "check_in")


def check_out(event, ctx):
    return _check(event, ctx, "check_out")


# --- H4 ------------------------------------------------------------------------------------

def correct(event, ctx):
    if not ctx.is_owner:
        raise pl.LedgerError(403, "owner_only")
    body = http.body(event, allowed=("recordId", "correctsSeq", "personId", "kind", "eventTime", "reason"))
    record_id = pl.require_id(body.get("recordId"), "recordId")
    stored = pl.stored_for(ctx.location_id, record_id)
    if stored:
        if stored.get("tenantId") != ctx.tenant_id:
            raise pl.LedgerError(404, "not found")
        return http.respond(200, _record_view(stored))
    kind = body.get("kind")
    if kind not in pl.CORRECTABLE:
        raise pl.LedgerError(400, "kind must be check_in or check_out", "kind")
    reason = pl.validate_reason(body.get("reason"))
    event_time = pl.validate_event_time(body.get("eventTime"), pl.now())
    person = pl.get_person(ctx.tenant_id, pl.require_id(body.get("personId"), "personId"))
    if not person:
        raise pl.LedgerError(404, "not found")
    corrects = body.get("correctsSeq")
    presence, close_seq = None, None
    if corrects is not None:
        corrects = _whole(corrects, "correctsSeq")
        target = pl.get_record(ctx.location_id, corrects) if corrects > 0 else None
        # A check-in, a check-out or a late registration; never a fix of a fix.
        if not target or target.get("tenantId") != ctx.tenant_id or not pl.correctable(target):
            raise pl.LedgerError(404, "not found")
        # A correction stands beside the record it corrects: same person.
        if target.get("personId") != person.get("personId"):
            raise pl.LedgerError(400, "wrong_person", "correctsSeq")
        presence, close_seq = _presence_after_fix(ctx, target, person["personId"], kind)
    else:
        # A late registration (the app was down, someone forgot): it moves the
        # presence like the registration it stands in for would have, unless
        # it is older than the shift that is open now.
        if not pl.works_at(person, ctx.location_id):
            raise pl.LedgerError(404, "not found")
        row = pl.get_present(ctx.location_id, person["personId"])
        if row and row.get("tenantId") != ctx.tenant_id:
            row = None
        if not row or event_time >= pl.parse_iso(row["since"]):
            presence = "open" if kind == "check_in" else "close"
            if row and presence == "close":
                close_seq = int(row["checkInSeq"])  # a shift opened after this read stays open
    extra = {"reason": reason, "corrected": {"kind": kind, "eventTime": pl.iso(event_time)}}
    if corrects is not None:
        extra["correctsSeq"] = corrects
    record, created = pl.append(
        tenant_id=ctx.tenant_id, location_id=ctx.location_id, record_id=record_id, kind="correction",
        person=person, tenant_row=ctx.tenant, location=ctx.location, recorded_by=_recorded_by(ctx),
        event_time=event_time, presence=presence, extra=extra, close_seq=close_seq)
    if created:
        # correctsSeq 0 = a late registration (the contract field is a required int).
        _publish("Personalliggare.Corrected", record, correctsSeq=int(corrects or 0), kind=kind)
    return http.respond(201 if created else 200, _record_view(record))


def _presence_after_fix(ctx, target, person_id, kind):
    """A fix that changes the kind of a registration moves presence like the
    registration would have: a check-in turned into a check-out closes the
    shift it opened, a check-out turned into a check-in opens one again when
    nothing later of the person's has moved presence since. Returns
    (presence, close_seq): a close only deletes the PRESENT row of that very
    check-in, so a shift opened after this read stays open."""
    seq = int(target["seq"])
    later = [r for r in pl.after(ctx.location_id, seq) if r.get("tenantId") == ctx.tenant_id]
    fixes = [r for r in later if r.get("kind") == "correction" and int(r.get("correctsSeq") or 0) == seq]
    current = fixes[-1]["corrected"]["kind"] if fixes else pl.registered_kind(target)
    if current == kind:
        return None, None
    row = pl.get_present(ctx.location_id, person_id)
    if row and row.get("tenantId") != ctx.tenant_id:
        row = None
    if kind == "check_out":
        opened_by = {seq} | {int(f["seq"]) for f in fixes}
        if row and int(row.get("checkInSeq") or 0) in opened_by:
            return "close", int(row["checkInSeq"])
        return None, None
    if row or any(r.get("personId") == person_id and pl.registered_kind(r) for r in later):
        return None, None
    return "open", None


# --- H5 ------------------------------------------------------------------------------------

def inspection(event, ctx):
    day = _day(event)
    location_id = ctx.location_id
    viewer = pl.person_for_user(ctx.tenant_id, ctx.sub)
    note, _ = pl.append(
        tenant_id=ctx.tenant_id, location_id=location_id, record_id=_note_id(), kind="system_note",
        person=viewer, tenant_row=ctx.tenant, location=ctx.location, recorded_by=_recorded_by(ctx),
        extra={"note": "inspection_view", "viewedDay": day})
    present = _present_view(ctx, location_id, with_identity=True)
    records = pl.corrected_view(pl.around(location_id, day), day, with_identity=True)
    return http.respond(200, {"day": day, "employer": pl.employer(ctx.tenant), "premises": pl.premises(ctx.location),
                              "present": present, "records": records, "noteSeq": int(note["seq"]),
                              "generatedAt": note["recordedAt"]})


def _note_id():
    return os.urandom(13).hex().upper()


# --- H6 ------------------------------------------------------------------------------------

def _export(location_id, tenant_id, first, last, fmt, location_name=None):
    at, head = pl.now(), pl.get_head(location_id)
    records = pl.chain(location_id)
    if any(r.get("tenantId") != tenant_id for r in records) or (head and head.get("tenantId") != tenant_id):
        raise pl.LedgerError(404, "not found")
    # The oldest rows expire by TTL (ADR-H 7), a whole year at once, and
    # DynamoDB deletes them lazily in no set order: rows past their ttl
    # count as gone, the chain is checked from the first record still kept,
    # and the expired prefix is reported.
    records = pl.unexpired(records, at)
    bad = pl.verify(records, head, expired_prefix=True, at=at)
    raw = pl.export_rows(records, first, last)
    rows = [pl.export_record(r) for r in raw]
    name = location_name or next((r["premises"]["name"] for r in reversed(records)
                                  if (r.get("premises") or {}).get("name")), "")
    out = {"locationId": location_id, "from": first, "to": last, "format": fmt, "chainOk": bad is None,
           "filename": pl.export_filename(name, first, last, fmt), "count": len(rows)}
    if bad is not None:
        out["firstBadSeq"] = bad
    else:
        expired = int(records[0]["seq"]) - 1 if records else int((head or {}).get("seq") or 0)
        if expired > 0:
            out["expiredThroughSeq"] = expired
    if fmt == "csv":
        out["content"] = pl.to_csv(raw, records)
    else:
        out["records"] = rows
    if len(json.dumps(json.dumps(out)).encode("utf-8")) > EXPORT_MAX_BYTES:
        raise pl.LedgerError(400, "export_too_large", "from")
    return out


def export(event, ctx):
    if not ctx.is_owner:
        raise pl.LedgerError(403, "owner_only")
    query = http.query(event)
    first, last = pl.validate_range(query.get("from"), query.get("to"))
    fmt = query.get("format") or "csv"
    if fmt not in ("csv", "json"):
        raise pl.LedgerError(400, "format must be csv or json", "format")
    on = bool(((ctx.tenant.get("entitlements") or {}).get("features") or {}).get(pl.FEATURE_KEY))
    head = pl.get_head(ctx.location_id)
    if not on and not (head and head.get("tenantId") == ctx.tenant_id and int(head.get("seq") or 0) > 0):
        raise pl.LedgerError(403, "feature_not_in_plan")
    return http.respond(200, _export(ctx.location_id, ctx.tenant_id, first, last, fmt,
                                      (ctx.location or {}).get("name")))


# --- H7, H8 --------------------------------------------------------------------------------

def list_persons(event, ctx):
    persons = sorted(pl.list_persons(ctx.tenant_id), key=lambda p: (p.get("name") or "").lower())
    codes = pl.list_code_rows(ctx.tenant_id)
    return http.respond(200, {"persons": [pl.person_view(p, with_identity=True, code_row=codes.get(p["personId"]))
                                          for p in persons]})


def _user_of_tenant(tenant_id, sub):
    table_name = os.environ.get("USER_TABLE_NAME")
    if not table_name or not isinstance(sub, str) or not sub or "#" in sub or len(sub) > 128:
        return False
    item = dynamo.table(table_name).get_item(Key={"PK": f"USER#{sub}", "SK": "PROFILE"}).get("Item") or {}
    return item.get("tenantId") == tenant_id


def put_person(event, ctx):
    person_id = pl.require_id(http.path_id(event, "personId"), "personId")
    body = http.body(event, allowed=("name", "personalIdentity", "userSub", "locationIds", "active", "version"))
    name = pl.validate_name(body.get("name"))
    identity = pl.normalize_personal_identity(body.get("personalIdentity"))
    user_sub = body.get("userSub") or None
    location_ids = body.get("locationIds")
    if location_ids is None:
        location_ids = []
    if not isinstance(location_ids, list) or not all(isinstance(x, str) and x for x in location_ids):
        raise pl.LedgerError(400, "locationIds must be a list of ids", "locationIds")
    location_ids = sorted(set(location_ids))
    owned = {loc.get("locationId") for loc in tenant.list_locations(ctx.tenant_id)}
    if any(lid not in owned for lid in location_ids):
        raise pl.LedgerError(404, "not found")
    active = body.get("active", True)
    if not isinstance(active, bool):
        raise pl.LedgerError(400, "active must be true or false", "active")
    version = body.get("version")
    version = 0 if version is None else _whole(version, "version")
    if user_sub is not None and not _user_of_tenant(ctx.tenant_id, user_sub):
        raise pl.LedgerError(404, "not found")

    key = pl.person_key(ctx.tenant_id, person_id)
    current = pl.state_table().get_item(Key=key, ConsistentRead=True).get("Item")
    if current and current.get("tenantId") != ctx.tenant_id:
        raise pl.LedgerError(404, "not found")
    wanted = {"name": name, "personalIdentity": identity, "userSub": user_sub, "locationIds": location_ids,
              "active": active}
    if current and all(pl.plain(current.get(k)) == v for k, v in wanted.items()):
        return http.respond(200, pl.person_view(pl.plain(current), with_identity=True,
                                                code_row=pl.get_code_row(ctx.tenant_id, person_id)))  # same body
    if int((current or {}).get("version") or 0) != version:
        raise pl.LedgerError(409, "changed_retry")
    at = pl.iso(pl.now())
    item = {**key, "tenantId": ctx.tenant_id, "personId": person_id, **{k: v for k, v in wanted.items()
                                                                       if v is not None},
            "version": version + 1, "createdAt": (current or {}).get("createdAt") or at, "updatedAt": at}
    state = os.environ["STATE_TABLE_NAME"]
    cond = ({"ConditionExpression": "attribute_not_exists(PK)"} if not current else
            {"ConditionExpression": "version = :v", "ExpressionAttributeValues": pl._typed({":v": version})})
    items = [{"Put": {"TableName": state, "Item": pl._typed(item), **cond}}]
    old_sub = (current or {}).get("userSub")
    if user_sub and user_sub != old_sub:
        items.append({"Put": {"TableName": state, "Item": pl._typed({
            **pl.user_key(ctx.tenant_id, user_sub), "tenantId": ctx.tenant_id, "personId": person_id}),
            "ConditionExpression": "attribute_not_exists(PK) OR personId = :p",
            "ExpressionAttributeValues": pl._typed({":p": person_id})}})
    if old_sub and old_sub != user_sub:
        items.append({"Delete": {"TableName": state, "Key": pl._typed(pl.user_key(ctx.tenant_id, old_sub)),
                                 "ConditionExpression": "personId = :p",
                                 "ExpressionAttributeValues": pl._typed({":p": person_id})}})
    if current and not active:  # a returning person gets a new code
        items += pl.deactivation_items(ctx.tenant_id, person_id, _recorded_by(ctx))
    try:
        dynamo.client().transact_write_items(TransactItems=items)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
            raise
        reasons = pl._reasons(exc)
        if len(reasons) > 1 and reasons[1] == "ConditionalCheckFailed" and user_sub and user_sub != old_sub:
            raise pl.LedgerError(409, "user_already_linked", "userSub")
        raise pl.LedgerError(409, "changed_retry")
    return http.respond(200 if current else 201, pl.person_view(
        pl.plain(item), with_identity=True, code_row=pl.get_code_row(ctx.tenant_id, person_id) if active else None))


# --- C1 to C6: the personal code ------------------------------------------------------------
# The logged-in user is only the DEVICE (a shared tablet). Who is registered
# is whoever holds the code; the ledger row names the person, the method and
# the device user.

def _log_code(route, outcome):
    logger.info(json.dumps({"route": route, "outcome": outcome}))  # never a code, a name or an id


def code_lookup(event, ctx):
    body = http.body(event, allowed=("code",))
    code = body.get("code")
    try:
        counted = pl.guard_attempt(ctx.tenant_id, ctx.location_id, ctx.sub, http.source_ip(event))
    except pl.CodeLocked as exc:
        _log_code("code_lookup", "locked")
        return http.respond(429, {"error": "code_locked", "code": "code_locked", "retryAfterSeconds": exc.retry_after},
                            headers={"Retry-After": str(exc.retry_after)})
    try:
        person = pl.find_person_by_code(ctx.tenant_id, ctx.location_id, code)
        if not person:
            _log_code("code_lookup", "invalid")
            raise pl.LedgerError(422, "invalid_code")  # the attempt stays counted
        present = pl.get_present(ctx.location_id, person["personId"])
        ticket = pl.sign_ticket(ctx.tenant_id, ctx.location_id, ctx.sub, person["personId"])
    except (pl.LedgerError, BotoCoreError, ClientError) as exc:
        if not (isinstance(exc, pl.LedgerError) and exc.status == 422):
            pl.guard_refund(counted)  # our failure, not a wrong code
        raise
    pl.guard_refund(counted)
    _log_code("code_lookup", "ok")
    present = present if present and present.get("tenantId") == ctx.tenant_id else None
    out = {"ticket": ticket, "name": person.get("name") or "", "present": bool(present)}
    if present:
        out["since"] = present.get("since")
        out["sinceLocal"] = pl.local_time(pl.parse_iso(present["since"])) if pl.parse_iso(present.get("since")) else None
    return http.respond(200, out)


def _code_view(record):
    return {"name": record.get("name") or "", "kind": record["kind"], "eventTime": record["eventTime"],
            "localTime": record.get("localTime")}


def code_register(event, ctx):
    body = http.body(event, allowed=("ticket", "kind", "recordId"))
    kind = body.get("kind")
    if kind not in ("check_in", "check_out"):
        raise pl.LedgerError(400, "kind must be check_in or check_out", "kind")
    record_id = pl.require_id(body.get("recordId"), "recordId")
    person_id = pl.verify_ticket(body.get("ticket"), ctx.tenant_id, ctx.location_id, ctx.sub)
    person = pl.get_person(ctx.tenant_id, person_id)
    if not person or not pl.works_at(person, ctx.location_id):
        raise pl.LedgerError(400, "invalid_ticket")

    def same(record):
        if record.get("tenantId") != ctx.tenant_id or record.get("personId") != person_id \
                or record.get("kind") != kind or record.get("method") != pl.METHOD_CODE:
            raise pl.LedgerError(409, "record_id_reused")
        return http.respond(200, _code_view(record))

    stored = pl.stored_for(ctx.location_id, record_id)
    if stored:
        return same(stored)
    record, created = pl.append(
        tenant_id=ctx.tenant_id, location_id=ctx.location_id, record_id=record_id, kind=kind, person=person,
        tenant_row=ctx.tenant, location=ctx.location, recorded_by=_recorded_by(ctx),
        presence="open" if kind == "check_in" else "close",
        extra={"method": pl.METHOD_CODE, "deviceUserId": ctx.sub})
    if not created:
        return same(record)
    _publish("Personalliggare.CheckedIn" if kind == "check_in" else "Personalliggare.CheckedOut", record,
             eventTime=record["eventTime"])
    _log_code("code_register", "ok")
    return http.respond(201, _code_view(record))


def _set_code(ctx, person_id, via):
    person = pl.get_person(ctx.tenant_id, person_id)
    if not person:
        raise pl.LedgerError(404, "not found")
    if not person.get("active", True):
        raise pl.LedgerError(400, "person_inactive")
    code, row = pl.set_code(ctx.tenant_id, person, _recorded_by(ctx), via)
    return http.respond(200, {"code": code, "setAt": row.get("rotatedAt") or row["setAt"]})


def set_person_code(event, ctx):
    return _set_code(ctx, pl.require_id(http.path_id(event, "personId"), "personId"), "owner")


def delete_person_code(event, ctx):
    person_id = pl.require_id(http.path_id(event, "personId"), "personId")
    if not pl.get_person(ctx.tenant_id, person_id):
        raise pl.LedgerError(404, "not found")
    pl.remove_code(ctx.tenant_id, person_id, _recorded_by(ctx), "owner")
    return http.respond(204, {})


def _own_person(ctx):
    if not pl.recent_login(ctx.claims):
        raise pl.LedgerError(403, "recent_login_required")
    person = pl.person_for_user(ctx.tenant_id, ctx.sub)
    if not person:
        raise pl.LedgerError(409, "no_person_for_user")
    if not pl.works_at(person, ctx.location_id):
        raise pl.LedgerError(404, "not found")
    return person


def set_my_code(event, ctx):
    return _set_code(ctx, _own_person(ctx)["personId"], "self")


def delete_my_code(event, ctx):
    pl.remove_code(ctx.tenant_id, _own_person(ctx)["personId"], _recorded_by(ctx), "self")
    return http.respond(204, {})


# --- hooks ---------------------------------------------------------------------------------

def _platform(event):
    op, tenant_id = event.get("op"), event.get("tenantId")
    if op != "personalliggare.export":
        return {"ok": False, "status": 400, "code": "unknown_op"}
    query = event.get("query") or {}
    location_id = query.get("locationId")
    if not isinstance(tenant_id, str) or not tenant_id or not isinstance(location_id, str) or not location_id \
            or "#" in location_id:
        return {"ok": False, "status": 404, "code": "not_found"}
    try:
        first, last = pl.validate_range(query.get("from"), query.get("to"))
    except pl.LedgerError as exc:
        return {"ok": False, "status": exc.status, "code": exc.code, "field": exc.field}
    # Works for offboarded tenants: the HEAD (kept by purge) and the ledger
    # rows carry their own tenantId; the chain itself may have expired.
    head = pl.get_head(location_id)
    if not head or head.get("tenantId") != tenant_id:
        return {"ok": False, "status": 404, "code": "not_found"}
    try:
        body = _export(location_id, tenant_id, first, last, "csv")
    except pl.LedgerError as exc:
        out = {"ok": False, "status": exc.status, "code": exc.code.replace(" ", "_")}
        if exc.field:
            out["field"] = exc.field
        return out
    return {"ok": True, "status": 200, "body": body}


def purge(tenant_id, location_ids):
    """Offboarding: the STATE table only (persons, user pointers, presence,
    idempotency markers). The ledger is deliberately untouched: the duty to
    keep it outlives the subscription (ADR-H 7), its rows carry their own
    name and identity snapshot and expire by TTL. The location's HEAD
    (seq + last hash, no personal data) stays with the ledger it points at:
    without it a re-onboarded tenant could never append again (seq 1 exists)
    and the chain would restart with an empty prevHash."""
    tbl, deleted = pl.state_table(), 0
    rows = pl.query_all(tbl, pl.tenant_pk(tenant_id), "", ConsistentRead=True)
    for location_id in [x for x in location_ids if isinstance(x, str) and x and "#" not in x]:
        rows += [r for r in pl.query_all(tbl, pl.location_pk(location_id), "", ConsistentRead=True)
                 if r.get("tenantId") == tenant_id and r.get("SK") != pl.head_key(location_id)["SK"]]
    with tbl.batch_writer() as batch:
        for row in rows:
            batch.delete_item(Key={"PK": row["PK"], "SK": row["SK"]})
            deleted += 1
    return {"done": True, "counts": {"stateItems": deleted}}


def _hook(event):
    hook, tenant_id = event.get("hook"), event.get("tenantId")
    if hook == "platform":
        return _platform(event)
    if not isinstance(tenant_id, str) or not tenant_id:
        return {"ok": False, "status": 400, "code": "tenant_required"}
    if hook == "tenant.purge":
        return {"ok": True, **purge(tenant_id, event.get("locationIds") or [])}
    return {"ok": False, "status": 400, "code": "unknown_hook"}


# --- dispatch ------------------------------------------------------------------------------

ROUTES = {
    "GET /locations/{locationId}/personalliggare": get_day,
    "POST /locations/{locationId}/personalliggare/check-in": check_in,
    "POST /locations/{locationId}/personalliggare/check-out": check_out,
    "POST /locations/{locationId}/personalliggare/corrections": correct,
    "GET /locations/{locationId}/personalliggare/inspection": inspection,
    "GET /locations/{locationId}/personalliggare/export": export,
    "GET /tenant/personalliggare/persons": list_persons,
    "PUT /tenant/personalliggare/persons/{personId}": put_person,
    "POST /locations/{locationId}/personalliggare/code/lookup": code_lookup,
    "POST /locations/{locationId}/personalliggare/code/register": code_register,
    "PUT /tenant/personalliggare/persons/{personId}/code": set_person_code,
    "DELETE /tenant/personalliggare/persons/{personId}/code": delete_person_code,
    "PUT /locations/{locationId}/personalliggare/me/code": set_my_code,
    "DELETE /locations/{locationId}/personalliggare/me/code": delete_my_code,
}

# H6 checks the entitlement itself (the one exception: records stay readable).
_NO_FEATURE_GATE = {"GET /locations/{locationId}/personalliggare/export"}


@super_access.guard
def handler(event, context=None):
    if isinstance(event, dict) and "requestContext" not in event:
        if "hook" in event:
            try:
                return _hook(event)
            except (BotoCoreError, ClientError) as exc:
                logger.error(json.dumps({"hook": event.get("hook"), "aws": type(exc).__name__}))
                raise
        return {"ok": False, "status": 400, "code": "unknown_event"}
    method, path = http.route(event)
    route = f"{method} {path}"
    fn = ROUTES.get(route)
    if fn is None:
        return _err(404, "not found")
    try:
        feature = None if route in _NO_FEATURE_GATE else pl.FEATURE_KEY
        if path.startswith("/tenant/"):
            ctx = tenant.for_jwt(event, feature=feature, owner_only=True)
        else:
            try:
                location_id = http.path_id(event, "locationId")
            except ValueError:
                return _err(404, "not found")
            ctx = tenant.for_jwt(event, location_id=location_id, feature=feature, area="personalliggare")
        return fn(event, ctx)
    except tenant.TenantError as exc:
        return exc.response()
    except pl.LedgerError as exc:
        if " " in exc.code:
            return http.respond(exc.status, {"error": exc.code, **({"field": exc.field} if exc.field else {})})
        return _err(exc.status, exc.code, exc.field)
    except ValueError as exc:
        return http.respond(400, {"error": str(exc)})
    except (BotoCoreError, ClientError) as exc:
        logger.error(json.dumps({"route": route, "aws": type(exc).__name__}))
        return _err(503, "service_unavailable")
