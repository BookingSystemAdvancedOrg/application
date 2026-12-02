"""Personalliggare, the electronic staff ledger (feature H, ADR-H,
CONTRACTS.md 4 and 6.H): shared logic for the personalliggare Lambda.

NEEDS LEGAL REVIEW. Nothing here may be described as compliant, approved or
certified; the admin page says "Personalliggare (under granskning)".

Two tables, an append-only ledger and its state (a justified exception to
one table per feature):

    <prefix>personalliggare (STATE_TABLE_NAME), mutable state
        TENANT#<t>   / PERSON#<personId>     name, personalIdentity, userSub?, locationIds[], active, version
        TENANT#<t>   / USER#<sub>            -> personId (one person per login)
        LOCATION#<l> / HEAD                  seq, lastHash (the chain head)
        LOCATION#<l> / PRESENT#<personId>    open shift: checkInSeq, since
        LOCATION#<l> / REQ#<recordId>        idempotency marker -> seq, ttl 7 days
        TENANT#<t>   / CODE#<hmac>           personal code lookup row -> personId (the code itself is never stored)
        TENANT#<t>   / PCODE#<personId>      the reverse row: codeKey, setAt, rotatedAt?, setBy, via
        TENANT#<t>   / CODEAUDIT#<ts>#<rand> set/rotated/removed, by whom; never a code or a hash; ttl 2 years
        LOCATION#<l> / CODELOCK#<id>[#<n>]   lockout counters and locks of the code lookup, ttl

    <prefix>personalliggare-ledger (LEDGER_TABLE_NAME), append only
        LOCATION#<l> / SEQ#<12-digit seq>    one record; GSI byDay
                                             (GSI1PK = DAY#<l>#<local day of eventTime>, GSI1SK = SK)

The ledger table has a Deny resource policy on Update/Delete/BatchWrite
(infrastructure/personalliggare), and this module only ever Puts, Gets and
Queries it. Every record is one transaction: REQ marker + HEAD (condition on
the previous seq) + ledger Put + the presence pointer. The hash is
`shared/hash_chain.entry_hash` (sha256 of the sorted JSON without `hash`).

Time is server time: `recordedAt` is always the clock here. A late or offline
registration is a correction with `eventTime` and a reason, never a
backdated check-in.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import unicodedata
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional
from zoneinfo import ZoneInfo

from boto3.dynamodb.conditions import Key
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

from botocore.exceptions import BotoCoreError

from shared import dynamo, safe_compare
from shared.hash_chain import entry_hash

FEATURE_ID = "personalliggare"
FEATURE_KEY = "personalliggare"

KINDS = ("check_in", "check_out", "correction", "system_note")
CORRECTABLE = ("check_in", "check_out")
TZ = ZoneInfo("Europe/Stockholm")
REASON_MIN, REASON_MAX = 5, 300
NAME_MAX = 80
REQ_TTL_DAYS = 7
MAX_RETRIES = 3
MAX_EXPORT_DAYS = 366
FUTURE_SKEW = timedelta(minutes=2)
SEQ_WIDTH = 12
METHOD_LOGIN, METHOD_CODE = "login", "code"

_ID = re.compile(r"[0-9A-Za-z]{10,40}")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_PNR = re.compile(r"(\d{2})?(\d{2})(\d{2})(\d{2})[-+]?(\d{4})")
_ser, _deser = TypeSerializer(), TypeDeserializer()


class LedgerError(Exception):
    def __init__(self, status: int, code: str, field: Optional[str] = None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.field = field


def state_table():
    return dynamo.table(os.environ["STATE_TABLE_NAME"])


def ledger_table():
    return dynamo.table(os.environ["LEDGER_TABLE_NAME"])


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(at: datetime) -> str:
    return at.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso(value) -> Optional[datetime]:
    if not isinstance(value, str) or "T" not in value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def conditional_failed(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def plain(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else str(value)
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    return value


def _typed(item: dict) -> dict:
    return {k: _ser.serialize(v) for k, v in item.items()}


def _untyped(item: dict) -> dict:
    return {k: _deser.deserialize(v) for k, v in item.items()}


# --- keys --------------------------------------------------------------------------------

def tenant_pk(tenant_id) -> str:
    return f"TENANT#{tenant_id}"


def location_pk(location_id) -> str:
    return f"LOCATION#{location_id}"


def person_key(tenant_id, person_id) -> dict:
    return {"PK": tenant_pk(tenant_id), "SK": f"PERSON#{person_id}"}


def user_key(tenant_id, sub) -> dict:
    return {"PK": tenant_pk(tenant_id), "SK": f"USER#{sub}"}


def head_key(location_id) -> dict:
    return {"PK": location_pk(location_id), "SK": "HEAD"}


def present_key(location_id, person_id) -> dict:
    return {"PK": location_pk(location_id), "SK": f"PRESENT#{person_id}"}


def req_key(location_id, record_id) -> dict:
    return {"PK": location_pk(location_id), "SK": f"REQ#{record_id}"}


def seq_sk(seq: int) -> str:
    return f"SEQ#{int(seq):0{SEQ_WIDTH}d}"


def day_pk(location_id, day: str) -> str:
    return f"DAY#{location_id}#{day}"


# --- validation --------------------------------------------------------------------------

def valid_id(value) -> bool:
    return isinstance(value, str) and bool(_ID.fullmatch(value))


def require_id(value, field):
    if not valid_id(value):
        raise LedgerError(400, f"{field} must be 10-40 letters or digits", field)
    return value


def valid_day(value) -> bool:
    if not isinstance(value, str) or not _DAY.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def local_day(at: datetime) -> str:
    return at.astimezone(TZ).date().isoformat()


def local_time(at: datetime) -> str:
    return at.astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S")


def today() -> str:
    return local_day(now())


def _luhn_ok(ten: str) -> bool:
    total = 0
    for i, ch in enumerate(ten):
        n = int(ch) * (2 if i % 2 == 0 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def normalize_personal_identity(value, at: Optional[datetime] = None) -> str:
    """Personnummer or samordningsnummer (day + 60) -> "YYYYMMDD-XXXX".
    Accepts 10 or 12 digits with an optional "-" or "+" (100 years or older);
    checks the date and the Luhn digit. Raises LedgerError 400."""
    raw = "".join(str(value or "").split()) if isinstance(value, str) else ""
    match = _PNR.fullmatch(raw)
    if not match:
        raise LedgerError(400, "invalid_personal_identity", "personalIdentity")
    century, yy, mm, dd, tail = match.groups()
    now_at = at or now()
    if century is None:
        year = 2000 + int(yy)
        if year > now_at.year:
            year -= 100
        if "+" in raw:
            year -= 100
    else:
        year = int(century + yy)
    day = int(dd) - 60 if int(dd) > 60 else int(dd)
    try:
        born = date(year, int(mm), day)
    except ValueError:
        raise LedgerError(400, "invalid_personal_identity", "personalIdentity") from None
    if born > now_at.date() or not _luhn_ok(yy + mm + dd + tail):
        raise LedgerError(400, "invalid_personal_identity", "personalIdentity")
    return f"{year:04d}{mm}{dd}-{tail}"


def validate_name(value) -> str:
    text = " ".join(value.split()) if isinstance(value, str) else ""
    if not text or len(text) > NAME_MAX:
        raise LedgerError(400, f"name must be 1-{NAME_MAX} characters", "name")
    return text


def validate_reason(value) -> str:
    text = " ".join(value.split()) if isinstance(value, str) else ""
    if not REASON_MIN <= len(text) <= REASON_MAX:
        raise LedgerError(400, "reason_required", "reason")
    return text


def retention_start(at: datetime) -> datetime:
    """Oldest event time still inside the retention window: 1 January of the
    second calendar year before now (ADR-H 7, legal to confirm)."""
    return datetime(at.astimezone(TZ).year - 2, 1, 1, tzinfo=TZ).astimezone(timezone.utc)


def validate_event_time(value, at: datetime) -> datetime:
    parsed = parse_iso(value)
    if parsed is None or parsed > at + FUTURE_SKEW or parsed < retention_start(at):
        raise LedgerError(400, "invalid_event_time", "eventTime")
    return parsed


def ttl_for(event_time: datetime) -> int:
    """End of the 2nd calendar year after the record's year (ADR-H 7).
    append() passes the later of eventTime and recordedAt."""
    year = event_time.astimezone(TZ).year
    return int(datetime(year + 3, 1, 1, tzinfo=TZ).timestamp())


# --- persons -----------------------------------------------------------------------------

def get_person(tenant_id, person_id) -> Optional[dict]:
    if not valid_id(person_id):
        return None
    item = state_table().get_item(Key=person_key(tenant_id, person_id), ConsistentRead=True).get("Item")
    return item if item and item.get("tenantId") == tenant_id else None


def person_for_user(tenant_id, sub) -> Optional[dict]:
    if not isinstance(sub, str) or not sub:
        return None
    pointer = state_table().get_item(Key=user_key(tenant_id, sub), ConsistentRead=True).get("Item")
    if not pointer or pointer.get("tenantId") != tenant_id:
        return None
    return get_person(tenant_id, pointer.get("personId"))


def list_persons(tenant_id) -> list:
    return query_all(state_table(), tenant_pk(tenant_id), "PERSON#", ConsistentRead=True)


def works_at(person: dict, location_id: str) -> bool:
    """An active person assigned to the location (no list = every location)."""
    if not person or not person.get("active", True):
        return False
    ids = person.get("locationIds") or []
    return not ids or location_id in ids


def person_view(person: dict, *, with_identity: bool, code_row: Optional[dict] = None) -> dict:
    out = {"personId": person["personId"], "name": person.get("name") or "",
           "userSub": person.get("userSub"), "locationIds": list(person.get("locationIds") or []),
           "active": bool(person.get("active", True)), "version": int(person.get("version") or 0),
           "createdAt": person.get("createdAt"), "hasCode": bool(code_row),
           "codeSetAt": (code_row or {}).get("setAt"), "codeRotatedAt": (code_row or {}).get("rotatedAt")}
    if with_identity:
        out["personalIdentity"] = person.get("personalIdentity")
    return out


# --- reads -------------------------------------------------------------------------------

def query_all(tbl, pk, prefix, **kwargs) -> list:
    cond = Key("PK").eq(pk) & Key("SK").begins_with(prefix) if prefix else Key("PK").eq(pk)
    items, args = [], {"KeyConditionExpression": cond, **kwargs}
    while True:
        page = tbl.query(**args)
        items.extend(page.get("Items") or [])
        if "LastEvaluatedKey" not in page:
            return items
        args["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def get_head(location_id) -> dict:
    return state_table().get_item(Key=head_key(location_id), ConsistentRead=True).get("Item") or {}


def get_record(location_id, seq) -> Optional[dict]:
    return ledger_table().get_item(Key={"PK": location_pk(location_id), "SK": seq_sk(seq)},
                                   ConsistentRead=True).get("Item")


def day_records(location_id, day) -> list:
    tbl, items = ledger_table(), []
    args = {"IndexName": "byDay", "KeyConditionExpression": Key("GSI1PK").eq(day_pk(location_id, day))}
    while True:
        page = tbl.query(**args)
        items.extend(page.get("Items") or [])
        if "LastEvaluatedKey" not in page:
            return sorted(items, key=lambda r: int(r["seq"]))
        args["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def chain(location_id) -> list:
    """The whole chain of a location in seq order (strongly consistent)."""
    return sorted(query_all(ledger_table(), location_pk(location_id), "SEQ#", ConsistentRead=True),
                  key=lambda r: int(r["seq"]))


def after(location_id, seq: int) -> list:
    """Every record after `seq` in seq order (strongly consistent)."""
    tbl, items = ledger_table(), []
    args = {"KeyConditionExpression": Key("PK").eq(location_pk(location_id)) & Key("SK").gt(seq_sk(seq)),
            "ConsistentRead": True}
    while True:
        page = tbl.query(**args)
        items.extend(page.get("Items") or [])
        if "LastEvaluatedKey" not in page:
            return sorted(items, key=lambda r: int(r["seq"]))
        args["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def present(location_id) -> list:
    return query_all(state_table(), location_pk(location_id), "PRESENT#", ConsistentRead=True)


def get_present(location_id, person_id) -> Optional[dict]:
    return state_table().get_item(Key=present_key(location_id, person_id), ConsistentRead=True).get("Item")


def is_late(record: dict) -> bool:
    """A late registration: a correction that stands in for a check-in/out."""
    return record.get("kind") == "correction" and not record.get("correctsSeq")


def correctable(record: dict) -> bool:
    """A check-in, a check-out or a late registration (not a fix of one)."""
    return record.get("kind") in CORRECTABLE or is_late(record)


def registered_kind(record: dict) -> Optional[str]:
    """check_in/check_out a registration stands for, before any fix."""
    if record.get("kind") in CORRECTABLE:
        return record["kind"]
    return (record.get("corrected") or {}).get("kind") if is_late(record) else None


# HEADs written before ttlStarts was kept: their seq 1 can be a late
# registration backdated to the start of the retention window of the
# feature's launch (November 2026), so nothing can have expired before
# ttl_for(this).
_OLDEST_POSSIBLE_RECORD = datetime(2024, 1, 1, tzinfo=TZ)


def expiry_possible(head: Optional[dict], at: datetime) -> bool:
    """Whether the oldest rows of a HEAD without ttlStarts can have expired."""
    return at.timestamp() >= ttl_for(_OLDEST_POSSIBLE_RECORD)


def unexpired(records: list, at: datetime) -> list:
    """The records whose ttl has not passed. DynamoDB deletes expired rows
    lazily and in no set order, so rows past their ttl count as gone."""
    cutoff = at.timestamp()
    return [r for r in records if not r.get("ttl") or int(r["ttl"]) > cutoff]


def _ttl_starts(head: dict) -> list:
    """[(firstSeq, ttl)] of each ttl the chain has used, in seq order."""
    return sorted((int(seq), int(ttl)) for ttl, seq in head.get("ttlStarts") or [])


def _expired_before(head: dict, anchor: Optional[int], at: datetime) -> Optional[int]:
    """None when every record before `anchor` (None: every record) can have
    expired by TTL at `at`, else the first seq that cannot have. The HEAD
    keeps where each ttl starts (append): rows before the start of an
    unexpired ttl share an expired one, and a row inside a ttl run has a
    predecessor with the same, unexpired, ttl."""
    cutoff, starts = at.timestamp(), _ttl_starts(head)
    if anchor is None:
        last_ttl = head.get("lastTtl")
        if last_ttl is not None:
            return None if int(last_ttl) <= cutoff else (starts[-1][0] if starts else 1)
        return None if expiry_possible(head, at) else 1
    before = [(seq, ttl) for seq, ttl in starts if seq <= anchor]
    if not before:  # older than what this HEAD knows
        return None if expiry_possible(head, at) else 1
    seq, _ = before[-1]
    if seq != anchor:
        return seq
    if len(before) > 1:
        return None if before[-2][1] <= cutoff else before[-2][0]
    return None if expiry_possible(head, at) else 1


def verify(records: list, head: Optional[dict] = None, *, expired_prefix: bool = False,
           at: Optional[datetime] = None) -> Optional[int]:
    """The first seq whose hash, link or position is wrong, else None.
    `records` must be the whole chain from seq 1; a gap (a missing record),
    a broken link, a changed record or a chain shorter than the HEAD all
    count. With `expired_prefix` (pass unexpired() records), the chain may
    start later or be empty: the oldest rows expire by TTL (ttl_for), so the
    first record still present is the anchor and its prevHash is taken as
    given (the caller reports the expired prefix). That is accepted only
    when the missing rows can have expired by `at` (_expired_before);
    otherwise they were deleted."""
    previous, expected = "", 1
    if expired_prefix and head and int(head.get("seq") or 0) > 0:
        if not records:
            return _expired_before(head, None, at or now())
        anchor = int(records[0].get("seq") or 0)
        if anchor > 1 and records[0].get("prevHash"):
            bad = _expired_before(head, anchor, at or now())
            if bad is not None:
                return bad
            expected, previous = anchor, records[0]["prevHash"]
    for record in records:
        seq = int(record.get("seq") or 0)
        if seq != expected or (record.get("prevHash") or "") != previous or entry_hash(record) != record.get("hash"):
            return expected
        previous, expected = record["hash"], expected + 1
    if head and int(head.get("seq") or 0) >= expected:
        return expected
    if head and records and head.get("lastHash") != previous:
        return expected - 1
    return None


# --- the corrected view ------------------------------------------------------------------

def _effective(records: list) -> dict:
    """seq -> the latest correction of it (corrections are applied in seq order)."""
    latest = {}
    for record in records:
        if record.get("kind") == "correction" and record.get("correctsSeq"):
            latest[int(record["correctsSeq"])] = record
    return latest


def _row(record, *, with_identity: bool) -> dict:
    out = {"seq": int(record["seq"]), "recordId": record.get("recordId"), "kind": record["kind"],
           "personId": record.get("personId"), "name": record.get("name") or "",
           "eventTime": record["eventTime"], "localTime": record.get("localTime"),
           "recordedAt": record["recordedAt"], "recordedBy": {"role": (record.get("recordedBy") or {}).get("role")},
           }
    if record["kind"] in CORRECTABLE:
        out["method"] = record.get("method") or METHOD_LOGIN
    elif record.get("method"):
        out["method"] = record["method"]
    if with_identity:
        out["personalIdentity"] = record.get("personalIdentity")
        out["recordedBy"]["sub"] = (record.get("recordedBy") or {}).get("sub")
        if record.get("deviceUserId"):
            out["deviceUserId"] = record["deviceUserId"]
    return out


def corrected_view(records: list, day: str, *, with_identity: bool = False) -> list:
    """Check-ins and check-outs of `day` with corrections applied and the
    original beside them. `records` may span neighbouring days (a correction
    can move a record across midnight); the shown day is the effective
    one. A correction without `correctsSeq` is a late registration and is
    shown as its own row with `late: true`."""
    corrections = _effective(records)
    out = []
    for record in records:
        kind = record.get("kind")
        if kind in CORRECTABLE:
            fix = corrections.get(int(record["seq"]))
            if fix:
                row = _row(fix, with_identity=with_identity)
                row.update({"seq": int(record["seq"]), "kind": fix["corrected"]["kind"],
                            "eventTime": fix["corrected"]["eventTime"],
                            "localTime": local_time(parse_iso(fix["corrected"]["eventTime"])),
                            "correctedBySeq": int(fix["seq"]), "reason": fix.get("reason"),
                            "original": _row(record, with_identity=with_identity)})
            else:
                row = _row(record, with_identity=with_identity)
        elif is_late(record):
            fix = corrections.get(int(record["seq"]))
            row = _row(fix or record, with_identity=with_identity)
            row.update({"seq": int(record["seq"]), "kind": (fix or record)["corrected"]["kind"], "late": True,
                        "reason": (fix or record).get("reason")})
            if fix:
                row.update({"eventTime": fix["corrected"]["eventTime"],
                            "localTime": local_time(parse_iso(fix["corrected"]["eventTime"])),
                            "correctedBySeq": int(fix["seq"]), "original": _row(record, with_identity=with_identity)})
        else:
            continue
        effective = parse_iso(row["eventTime"])
        if effective and local_day(effective) == day:
            out.append(row)
    return sorted(out, key=lambda r: (r["eventTime"], r["seq"]))


def around(location_id, day: str) -> list:
    """Records of the day and its neighbours (for the corrected view)."""
    d = date.fromisoformat(day)
    seen, out = set(), []
    for offset in (-1, 0, 1):
        for record in day_records(location_id, (d + timedelta(days=offset)).isoformat()):
            if int(record["seq"]) not in seen:
                seen.add(int(record["seq"]))
                out.append(record)
    corrections = _effective(out)
    for target in list(corrections):  # an original on a day further away
        if target not in seen:
            original = get_record(location_id, target)
            if original:
                seen.add(target)
                out.append(original)
    return sorted(out, key=lambda r: int(r["seq"]))


# --- writes ------------------------------------------------------------------------------

def employer(tenant_row: dict) -> dict:
    return {"legalName": str(tenant_row.get("legalName") or tenant_row.get("name") or ""),
            "orgNumber": str(tenant_row.get("orgNumber") or "")}


def premises(location: dict) -> dict:
    return {"name": str((location or {}).get("name") or ""), "address": str((location or {}).get("address") or "")}


def _transact(items):
    dynamo.client().transact_write_items(TransactItems=items)


def _reasons(exc: ClientError) -> list:
    return [(r or {}).get("Code") for r in exc.response.get("CancellationReasons") or []]


def stored_for(location_id, record_id) -> Optional[dict]:
    """The record an earlier call with this recordId wrote, or None."""
    marker = state_table().get_item(Key=req_key(location_id, record_id), ConsistentRead=True).get("Item")
    if not marker:
        return None
    return get_record(location_id, int(marker["seq"]))


def append(*, tenant_id: str, location_id: str, record_id: str, kind: str, person: Optional[dict],
           tenant_row: dict, location: dict, recorded_by: dict, event_time: Optional[datetime] = None,
           presence: Optional[str] = None, extra: Optional[dict] = None, close_seq: Optional[int] = None):
    """Appends one record. Returns (record, created). `presence` is "open"
    (the person must not be present: 409 already_checked_in), "close" (must
    be present: 409 not_checked_in; with `close_seq`, present by that
    check-in, so a shift opened since the caller read it stays open) or None. A retry with the same recordId
    returns the stored record with created=False."""
    stored = stored_for(location_id, record_id)
    if stored:
        return stored, False
    for _ in range(MAX_RETRIES):
        at = now()
        when = event_time or at
        head = get_head(location_id)
        if head and head.get("tenantId") != tenant_id:
            raise LedgerError(404, "not found")
        prev_seq = int(head.get("seq") or 0)
        seq = prev_seq + 1
        last_ttl = int(head.get("lastTtl") or 0)
        record = {
            "PK": location_pk(location_id), "SK": seq_sk(seq),
            "GSI1PK": day_pk(location_id, local_day(when)), "GSI1SK": seq_sk(seq),
            "tenantId": tenant_id, "locationId": location_id, "seq": seq, "recordId": record_id, "kind": kind,
            "personId": (person or {}).get("personId"), "name": (person or {}).get("name") or "",
            "personalIdentity": (person or {}).get("personalIdentity") or "",
            "employer": employer(tenant_row), "premises": premises(location),
            "eventTime": iso(when), "recordedAt": iso(at), "localTime": local_time(when),
            "recordedBy": recorded_by, "prevHash": head.get("lastHash") or "",
            # By the later of event and record time, never below the previous record's: rows
            # then expire in seq order, so TTL only ever removes a prefix of the chain
            # (verify(expired_prefix=True)), never a hole.
            "ttl": max(ttl_for(max(when, at)), last_ttl),
            **(extra or {}),
        }
        record["hash"] = entry_hash(record)
        if prev_seq == 0:
            head_op = {"Put": {"TableName": os.environ["STATE_TABLE_NAME"], "Item": _typed({
                **head_key(location_id), "tenantId": tenant_id, "seq": seq, "lastHash": record["hash"],
                "lastTtl": record["ttl"], "ttlStarts": [[record["ttl"], seq]], "updatedAt": iso(at)}),
                "ConditionExpression": "attribute_not_exists(PK)"}}
        else:
            update, values = "SET seq = :s, lastHash = :h, updatedAt = :u", {
                ":s": seq, ":h": record["hash"], ":u": iso(at), ":p": prev_seq, ":t": tenant_id}
            if record["ttl"] > last_ttl:  # where each ttl starts, for verify(expired_prefix=True)
                update += ", lastTtl = :lt, ttlStarts = list_append(if_not_exists(ttlStarts, :none), :start)"
                values.update({":lt": record["ttl"], ":none": [], ":start": [[record["ttl"], seq]]})
            head_op = {"Update": {"TableName": os.environ["STATE_TABLE_NAME"], "Key": _typed(head_key(location_id)),
                                  "UpdateExpression": update,
                                  "ConditionExpression": "seq = :p AND tenantId = :t",
                                  "ExpressionAttributeValues": _typed(values)}}
        items = [
            {"Put": {"TableName": os.environ["STATE_TABLE_NAME"], "Item": _typed({
                **req_key(location_id, record_id), "tenantId": tenant_id, "seq": seq,
                "ttl": int((at + timedelta(days=REQ_TTL_DAYS)).timestamp())}),
                "ConditionExpression": "attribute_not_exists(PK)"}},
            head_op,
            {"Put": {"TableName": os.environ["LEDGER_TABLE_NAME"], "Item": _typed(record),
                     "ConditionExpression": "attribute_not_exists(SK)"}},
        ]
        if presence == "open":
            items.append({"Put": {"TableName": os.environ["STATE_TABLE_NAME"], "Item": _typed({
                **present_key(location_id, person["personId"]), "tenantId": tenant_id, "personId": person["personId"],
                "checkInSeq": seq, "since": iso(when)}), "ConditionExpression": "attribute_not_exists(PK)"}})
        elif presence == "close":
            condition, values = "attribute_exists(PK) AND tenantId = :t", {":t": tenant_id}
            if close_seq is not None:
                condition, values = condition + " AND checkInSeq = :c", {**values, ":c": int(close_seq)}
            items.append({"Delete": {"TableName": os.environ["STATE_TABLE_NAME"],
                                     "Key": _typed(present_key(location_id, person["personId"])),
                                     "ConditionExpression": condition,
                                     "ExpressionAttributeValues": _typed(values)}})
        try:
            _transact(items)
            return plain(record), True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
                raise
            reasons = _reasons(exc)
            if reasons and reasons[0] == "ConditionalCheckFailed":
                stored = stored_for(location_id, record_id)
                if stored:
                    return stored, False
            if len(reasons) > 3 and reasons[3] == "ConditionalCheckFailed":
                raise LedgerError(409, "already_checked_in" if presence == "open" else "not_checked_in")
            continue  # the head moved (another record won the race): read it again
    raise LedgerError(409, "changed_retry")


# --- export ------------------------------------------------------------------------------

# The CSV is the simple file for people (owner, accountant, Skatteverket on request).
# The employer, the premises, the chain hashes, seq, recordedAt, role, method
# and device user stay in the JSON (the full control file) and in the
# Skatteverket view; the company and premises are in the file name.
CSV_COLUMNS = ("Datum", "Tid", "Händelse", "Namn", "Personnummer", "Anmärkning")
CSV_BOM = "\ufeff"
_KIND_LABEL = {"check_in": "Incheckning", "check_out": "Utcheckning"}
_NOTE_LABEL = {"inspection_view": "Skatteverkets vy öppnades"}


def export_rows(records: list, first: str, last: str) -> list:
    """Every record (corrections and system notes too) whose local eventTime
    day is in [first, last], in seq order."""
    out = []
    for record in records:
        when = parse_iso(record.get("eventTime"))
        if when and first <= local_day(when) <= last:
            out.append(plain(record))
    return out


def export_record(record: dict) -> dict:
    keep = ("seq", "recordId", "kind", "personId", "name", "personalIdentity", "employer", "premises",
            "eventTime", "recordedAt", "localTime", "recordedBy", "correctsSeq", "reason", "corrected",
            "note", "prevHash", "hash", "method", "deviceUserId")
    out = {k: record[k] for k in keep if k in record}
    if "method" not in out and record.get("kind") in CORRECTABLE:
        out["method"] = METHOD_LOGIN  # rows from before the code method carry none
    return out


def method_label(row: dict) -> str:
    """How the registration was made, as the Skatteverket view prints it."""
    if row.get("method") == METHOD_CODE:
        return "Kod"
    return "Egen inloggning" if row.get("kind") in CORRECTABLE else ""


def _safe_cell(value) -> str:
    """Text for a spreadsheet cell: a leading = + - @ (or tab/CR) would run as a formula."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _when_parts(event_time) -> tuple:
    when = parse_iso(event_time)
    if not when:
        return "", ""
    local = when.astimezone(TZ)
    return local.date().isoformat(), local.strftime("%H:%M")


def _csv_row(record: dict, by_seq: dict) -> list:
    kind = record.get("kind")
    day, clock = _when_parts(record.get("eventTime"))
    reason = str(record.get("reason") or "").strip()
    if kind in _KIND_LABEL:
        # A registration made with the personal code says so; a normal one has no remark.
        event, remark = _KIND_LABEL[kind], ("Registrerad med kod" if record.get("method") == METHOD_CODE else "")
    elif kind == "correction":
        event = _KIND_LABEL.get((record.get("corrected") or {}).get("kind"), "Rättelse")
        if record.get("correctsSeq"):
            original = by_seq.get(int(record["correctsSeq"]))
            if original:
                o_day, o_clock = _when_parts(original.get("eventTime"))
                label = _KIND_LABEL.get(registered_kind(original) or (original.get("corrected") or {}).get("kind") or "", "registrering")
                remark = f"Rättelse av {o_day} {o_clock} {label}"
            else:
                remark = f"Rättelse av rad {int(record['correctsSeq'])}"
        else:
            remark = "Efterregistrering"
        if reason:
            remark += f": {reason}"
    else:  # system_note and anything added later: never dropped
        event = "Anteckning"
        note = str(record.get("note") or kind or "")
        remark = _NOTE_LABEL.get(note, note)
        if record.get("viewedDay"):
            remark += f" för {record['viewedDay']}"
    return [day, clock, event, record.get("name") or "", record.get("personalIdentity") or "", remark]


def to_csv(records: list, all_records: Optional[list] = None) -> str:
    """The simple CSV: `records` are raw ledger records (export_rows), written
    in time order; `all_records` is the whole chain, to name what a correction
    corrects. Semicolon, UTF-8 BOM, CRLF: opens right in Swedish Excel."""
    by_seq = {int(r["seq"]): r for r in (all_records if all_records is not None else records)}
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    for record in sorted(records, key=lambda r: (parse_iso(r.get("eventTime")) or datetime.min.replace(tzinfo=timezone.utc), int(r["seq"]))):
        writer.writerow([_safe_cell(c) for c in _csv_row(record, by_seq)])
    return CSV_BOM + buf.getvalue()


def export_filename(name: str, first: str, last: str, fmt: str) -> str:
    """Personalliggare_<Restaurant>_<from>_<to>.<csv|json>, safe in any file system."""
    plain_name = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode("ascii")
    part = re.sub(r"[^A-Za-z0-9]+", "-", plain_name).strip("-")[:40].strip("-") or "Restaurang"
    return f"Personalliggare_{part}_{first}_{last}.{fmt}"


def validate_range(first, last) -> tuple:
    if not valid_day(first) or not valid_day(last):
        raise LedgerError(400, "invalid_range", "from")
    if first > last or (date.fromisoformat(last) - date.fromisoformat(first)).days >= MAX_EXPORT_DAYS:
        raise LedgerError(400, "invalid_range", "from")
    return first, last


# --- personal code (ADR-H amendment: code check-in on a shared device) -------------------------
#
# A six-digit code belongs to a PERSON (not to a login). It is stored only as
# HMAC-SHA256(pepper, "plcode|v1|<tenant>|<code>"): the lookup row CODE#<hmac>
# (unique per tenant) and the reverse row PCODE#<personId>. The plain code
# leaves the server once, in the response that set it. No log, audit row,
# export or error ever holds a code.

CODE_LEN = 6
CODE_RE = re.compile(r"\d{6}")
CODE_RETRIES = 20
CODE_AUDIT_TTL = timedelta(days=730)
TICKET_TTL_SECONDS = 60
SELF_LOGIN_MAX_AGE = 900
LOCK_WINDOW_SECONDS = 600
LOCK_SECONDS = 300
LOCK_LIMITS = {"sub": 5, "ip": 5, "loc": 30}
_PEPPER: dict = {}


class CodeLocked(LedgerError):
    """Too many wrong codes: 429 code_locked, `retry_after` seconds."""

    def __init__(self, retry_after: int):
        super().__init__(429, "code_locked")
        self.retry_after = max(1, int(retry_after))


def _unavailable() -> LedgerError:
    return LedgerError(503, "service_unavailable")


def _pepper() -> bytes:
    if "p" not in _PEPPER:
        arn = os.environ.get("PERSONALLIGGARE_PEPPER_SECRET_ARN")
        if not arn:
            raise _unavailable()
        import boto3  # lazy: only the code routes need Secrets Manager
        raw = boto3.client("secretsmanager").get_secret_value(SecretId=arn)
        value = raw.get("SecretString") or ""
        if len(value) < 32:
            raise _unavailable()
        _PEPPER["p"] = value.encode("utf-8")
    return _PEPPER["p"]


def reset_pepper() -> None:
    _PEPPER.clear()


def code_hmac(tenant_id: str, code: str) -> str:
    return hmac.new(_pepper(), f"plcode|v1|{tenant_id}|{code}".encode("ascii"), hashlib.sha256).hexdigest()


def is_trivial_code(code: str) -> bool:
    """Codes nobody should have: one repeated digit, ascending/descending runs
    (123456, 654321, 789012), abcabc, ababab, aabbcc, palindromes, or fewer
    than three different digits."""
    digits = [int(c) for c in code]
    steps = {(digits[i + 1] - digits[i]) % 10 for i in range(CODE_LEN - 1)}
    return (len(set(code)) < 3 or steps in ({1}, {9}) or code[:3] == code[3:] or code == code[::-1]
            or (code[0] == code[1] and code[2] == code[3] and code[4] == code[5]))


def generate_code() -> str:
    while True:
        code = f"{secrets.randbelow(10 ** CODE_LEN):0{CODE_LEN}d}"
        if not is_trivial_code(code):
            return code


def code_key(tenant_id, hashed) -> dict:
    return {"PK": tenant_pk(tenant_id), "SK": f"CODE#{hashed}"}


def pcode_key(tenant_id, person_id) -> dict:
    return {"PK": tenant_pk(tenant_id), "SK": f"PCODE#{person_id}"}


def get_code_row(tenant_id, person_id) -> Optional[dict]:
    item = state_table().get_item(Key=pcode_key(tenant_id, person_id), ConsistentRead=True).get("Item")
    return plain(item) if item and item.get("tenantId") == tenant_id else None


def list_code_rows(tenant_id) -> dict:
    return {r["personId"]: plain(r) for r in query_all(state_table(), tenant_pk(tenant_id), "PCODE#",
                                                      ConsistentRead=True) if r.get("tenantId") == tenant_id}


def _audit_item(tenant_id, person_id, action, by, via, at) -> dict:
    """Who did what to whose code and when; never a code or a hash."""
    stamp = iso(at)
    return {"Put": {"TableName": os.environ["STATE_TABLE_NAME"], "Item": _typed({
        "PK": tenant_pk(tenant_id), "SK": f"CODEAUDIT#{stamp}#{secrets.token_hex(4)}", "tenantId": tenant_id,
        "personId": person_id, "action": action, "by": by, "via": via, "at": stamp,
        "ttl": int((at + CODE_AUDIT_TTL).timestamp())})}}


def deactivation_items(tenant_id, person_id, by) -> list:
    """Transaction items that drop a person's code (used when the person is
    set inactive: a returning person gets a new one). Conditioned on the row
    that was read, so a code set meanwhile makes the whole write retry."""
    row = get_code_row(tenant_id, person_id)
    state = os.environ["STATE_TABLE_NAME"]
    if not row:
        return [{"ConditionCheck": {"TableName": state, "Key": _typed(pcode_key(tenant_id, person_id)),
                                    "ConditionExpression": "attribute_not_exists(PK)"}}]
    return [
        {"Delete": {"TableName": state, "Key": _typed(pcode_key(tenant_id, person_id)),
                    "ConditionExpression": "codeKey = :k", "ExpressionAttributeValues": _typed({":k": row["codeKey"]})}},
        {"Delete": {"TableName": state, "Key": _typed(code_key(tenant_id, row["codeKey"]))}},
        _audit_item(tenant_id, person_id, "removed", by, "deactivated", now()),
    ]


def set_code(tenant_id: str, person: dict, by: dict, via: str) -> tuple:
    """Creates or rotates the person's code. Returns (plain code, row). One
    transaction: the new lookup row (must not exist: unique per tenant), the
    reverse row (replaced; it must still hold the old key we read), the old
    lookup row deleted, the audit row, and the person still active."""
    state = os.environ["STATE_TABLE_NAME"]
    person_id = person["personId"]
    for _ in range(CODE_RETRIES):
        code = generate_code()
        hashed = code_hmac(tenant_id, code)
        old = get_code_row(tenant_id, person_id)
        if old and old["codeKey"] == hashed:
            continue  # same key in the Put and the Delete of one transaction is invalid
        at = now()
        row = {**pcode_key(tenant_id, person_id), "tenantId": tenant_id, "personId": person_id,
               "codeKey": hashed, "setAt": (old or {}).get("setAt") or iso(at), "setBy": by, "via": via}
        if old:
            row["rotatedAt"] = iso(at)
        old_cond = ({"ConditionExpression": "codeKey = :k", "ExpressionAttributeValues": _typed({":k": old["codeKey"]})}
                    if old else {"ConditionExpression": "attribute_not_exists(PK)"})
        items = [
            {"Put": {"TableName": state, "Item": _typed({**code_key(tenant_id, hashed), "tenantId": tenant_id,
                                                         "personId": person_id, "createdAt": iso(at)}),
                     "ConditionExpression": "attribute_not_exists(PK)"}},
            {"Put": {"TableName": state, "Item": _typed(row), **old_cond}},
            _audit_item(tenant_id, person_id, "rotated" if old else "set", by, via, at),
            {"ConditionCheck": {"TableName": state, "Key": _typed(person_key(tenant_id, person_id)),
                                "ConditionExpression": "attribute_exists(PK) AND active = :t",
                                "ExpressionAttributeValues": _typed({":t": True})}},
        ]
        if old:
            items.append({"Delete": {"TableName": state, "Key": _typed(code_key(tenant_id, old["codeKey"]))}})
        try:
            _transact(items)
            return code, plain(row)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
                raise
            reasons = _reasons(exc)
            if len(reasons) > 3 and reasons[3] == "ConditionalCheckFailed":
                raise LedgerError(400, "person_inactive")
            continue  # a taken code (collision) or a concurrent change: new code, read again
    raise LedgerError(409, "changed_retry")


def remove_code(tenant_id: str, person_id: str, by: dict, via: str) -> bool:
    """Deletes the person's code. False when there was none."""
    for _ in range(MAX_RETRIES):
        row = get_code_row(tenant_id, person_id)
        if not row:
            return False
        state = os.environ["STATE_TABLE_NAME"]
        items = [
            {"Delete": {"TableName": state, "Key": _typed(pcode_key(tenant_id, person_id)),
                        "ConditionExpression": "codeKey = :k",
                        "ExpressionAttributeValues": _typed({":k": row["codeKey"]})}},
            {"Delete": {"TableName": state, "Key": _typed(code_key(tenant_id, row["codeKey"]))}},
            _audit_item(tenant_id, person_id, "removed", by, via, now()),
        ]
        try:
            _transact(items)
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
                raise
    raise LedgerError(409, "changed_retry")


def find_person_by_code(tenant_id: str, location_id: str, code) -> Optional[dict]:
    """The active person of this location who holds `code`, else None. Unknown,
    malformed, other-location and inactive all look the same to the caller."""
    if not isinstance(code, str) or not CODE_RE.fullmatch(code):
        return None
    ref = state_table().get_item(Key=code_key(tenant_id, code_hmac(tenant_id, code)), ConsistentRead=True).get("Item")
    if not ref or ref.get("tenantId") != tenant_id:
        return None
    person = get_person(tenant_id, ref.get("personId"))
    return person if person and works_at(person, location_id) else None


# --- lockout (fails closed) --------------------------------------------------------------------

def _lock_id(kind, value) -> str:
    return hashlib.sha256(f"{kind}:{value}".encode("utf-8")).hexdigest()[:32]


def _lock_key(location_id, kind, value, bucket=None) -> dict:
    suffix = "" if bucket is None else f"#{bucket}"
    return {"PK": location_pk(location_id), "SK": f"CODELOCK#{_lock_id(kind, value)}{suffix}"}


def guard_attempt(tenant_id: str, location_id: str, sub, ip) -> list:
    """Counts one lookup attempt against the device user (sub), the caller's IP
    and the whole location, BEFORE the code is looked at. Over a limit (5 per
    10 minutes for sub and IP, 30 for the location) the key locks for 5
    minutes and every request answers 429 without evaluating the code. A
    refused request counts nothing extra. Returns the counters to give back
    on success. Any store failure raises 503: we refuse, never allow."""
    keys = [(kind, value) for kind, value in (("sub", sub), ("ip", ip), ("loc", location_id)) if value]
    device = [(k, v) for k, v in keys if k in ("sub", "ip")]
    at = int(now().timestamp())
    tbl, counted = state_table(), []
    try:
        wait = 0
        for kind, value in keys:
            row = tbl.get_item(Key=_lock_key(location_id, kind, value), ConsistentRead=True).get("Item")
            if row and int(row.get("lockedUntil") or 0) > at:
                wait = max(wait, int(row["lockedUntil"]) - at)
        if wait:
            raise CodeLocked(wait)
        bucket = at // LOCK_WINDOW_SECONDS
        for kind, value in keys:
            key = _lock_key(location_id, kind, value, bucket)
            try:
                tbl.update_item(
                    Key=key, UpdateExpression="ADD attempts :one SET tenantId = :t, #ttl = :ttl",
                    ConditionExpression="attribute_not_exists(attempts) OR attempts < :max",
                    ExpressionAttributeNames={"#ttl": "ttl"},
                    ExpressionAttributeValues={":one": 1, ":max": LOCK_LIMITS[kind], ":t": tenant_id,
                                               ":ttl": (bucket + 1) * LOCK_WINDOW_SECONDS + 3600})
                counted.append(key)
            except ClientError as exc:
                if not conditional_failed(exc):
                    raise
                # A device (user session or IP) that trips locks both: a new session on the same
                # IP is no way round it. Counts start again once the lock ends.
                until = at + LOCK_SECONDS
                for lock_kind, lock_value in (device if kind in ("sub", "ip") else [(kind, value)]):
                    tbl.put_item(Item={**_lock_key(location_id, lock_kind, lock_value), "tenantId": tenant_id,
                                       "lockedUntil": until, "ttl": until + 3600})
                    tbl.delete_item(Key=_lock_key(location_id, lock_kind, lock_value, bucket))
                guard_refund(counted)  # what this request had counted on other keys
                raise CodeLocked(LOCK_SECONDS)
    except (ClientError, BotoCoreError):
        try:
            guard_refund(counted)
        except Exception:  # best effort while failing closed
            pass
        raise _unavailable() from None
    return counted


def guard_refund(counted: list) -> None:
    """Gives the attempt back (a right code does not count against the limits)."""
    for key in counted:
        try:
            state_table().update_item(Key=key, UpdateExpression="ADD attempts :m",
                                      ConditionExpression="attribute_exists(attempts)",
                                      ExpressionAttributeValues={":m": -1})
        except ClientError as exc:
            if not conditional_failed(exc):
                raise


# --- tickets (a short-lived proof that a lookup found this person) -----------------------------

def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(payload: str) -> str:
    return hmac.new(_pepper(), f"plticket|v1|{payload}".encode("ascii"), hashlib.sha256).hexdigest()


def sign_ticket(tenant_id, location_id, device_sub, person_id) -> str:
    exp = int(now().timestamp()) + TICKET_TTL_SECONDS
    payload = _b64(json.dumps({"t": tenant_id, "l": location_id, "d": device_sub, "p": person_id, "e": exp},
                              separators=(",", ":"), sort_keys=True).encode("utf-8"))
    return f"{payload}.{_sign(payload)}"


def verify_ticket(ticket, tenant_id, location_id, device_sub) -> str:
    """The personId a ticket stands for. 400 invalid_ticket (tampered, other
    location, other device) or ticket_expired."""
    if not isinstance(ticket, str) or ticket.count(".") != 1 or len(ticket) > 600 or not ticket.isascii():
        raise LedgerError(400, "invalid_ticket")
    payload, signature = ticket.split(".")
    if not safe_compare.equal(_sign(payload), signature):
        raise LedgerError(400, "invalid_ticket")
    try:
        data = json.loads(_unb64(payload))
    except (ValueError, TypeError):
        raise LedgerError(400, "invalid_ticket") from None
    if not isinstance(data, dict) or data.get("t") != tenant_id or data.get("l") != location_id \
            or data.get("d") != device_sub or not isinstance(data.get("e"), int):
        raise LedgerError(400, "invalid_ticket")
    if data["e"] <= int(now().timestamp()):
        raise LedgerError(400, "ticket_expired")
    return str(data.get("p") or "")


def recent_login(claims: dict) -> bool:
    """The JWT's auth_time (the sign-in, kept across refreshes) is within 15
    minutes. Missing or unreadable counts as not recent."""
    try:
        at = int((claims or {}).get("auth_time"))
    except (TypeError, ValueError):
        return False
    age = now().timestamp() - at
    return -120 <= age <= SELF_LOGIN_MAX_AGE
