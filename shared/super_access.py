"""The gate for Booqy super users (docs/SUPER-ACCESS.md).

A super user is a Booqy operator inside one restaurant for a few hours: what
an owner can do, minus money, accounts and the law. Enforcement is default
deny at three layers:

1. tenant.for_jwt refuses a super token unless this gate is running it, so a
   Lambda without the gate answers 403.
2. `guard`, around a Lambda's handler: the session must be live, the route
   (shared/super_policy.py) and the request body allowed; the request is
   written to the access log before the handler runs; the response loses
   every money field.
3. shared/super_context.refuse_money, in the Stripe client and the other
   writers that cost or move money.

Requests that are not a super user's pass through untouched.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import secrets
import time
from datetime import datetime, timezone

from botocore.exceptions import BotoCoreError, ClientError

from shared import dynamo, super_context, super_policy
from shared.responses import json_response

ROLE = "super_user"
LOG_RETENTION_SECONDS = 730 * 24 * 3600
_MAX_PATH = 300

# A response or request key holding one of these words is about money.
MONEY_WORDS = frozenset((
    "amount", "balance", "billing", "budget", "card", "charge", "charged", "chargeable", "checkout", "cost",
    "cpc", "cpm", "credit", "deposit", "discount", "fee", "gift", "giftcard", "guarantee", "invoice", "liability",
    "kronor", "margin", "moms", "ore", "paid", "pay", "payable", "payment", "payout", "payroll", "price", "refund",
    "prepaid", "prepayment", "receipt", "refundable", "refunded", "revenue", "sale", "sek", "spend", "spent",
    "stripe", "subtotal", "swish", "tip", "total",
    "turnover", "vat",
))
MONEY_KEYS = frozenset(("avgorder", "avgcatering"))
_WORDS = re.compile(r"[A-Z]+(?=[A-Z][a-z]|[^A-Za-z]|$)|[A-Z]?[a-z]+|[A-Z]+")

log = logging.getLogger(__name__)


class _Refused(Exception):
    def __init__(self, status: int, error: str, why: str = ""):
        super().__init__(error)
        self.status, self.error, self.why = status, error, why


def words(key: str) -> list:
    out = []
    for word in _WORDS.findall(key):
        word = word.lower()
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        out.append(word)
    return out


def is_money_key(key, keep=frozenset()) -> bool:
    if not isinstance(key, str):
        return False
    if key.lower() in MONEY_KEYS:
        return True
    return any(w in MONEY_WORDS and w not in keep for w in words(key))


# --- who -------------------------------------------------------------------------

def _claims(event) -> dict:
    try:
        claims = event["requestContext"]["authorizer"]["jwt"]["claims"]
    except (KeyError, TypeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def is_super(claims: dict) -> bool:
    """By role or by group: either one makes the caller a super user."""
    if claims.get("role") == ROLE:
        return True
    raw = claims.get("cognito:groups") or []
    if isinstance(raw, str):
        raw = raw.strip("[]").replace(",", " ").replace('"', " ").replace("'", " ").split()
    return isinstance(raw, (list, tuple)) and ROLE in raw


def live_session(row: dict, sub: str, now: datetime):
    block = row.get("booqyAccess") if isinstance(row.get("booqyAccess"), dict) else {}
    session = (block.get("sessions") or {}).get(sub)
    if not isinstance(session, dict) or session.get("operator") not in (block.get("grants") or {}):
        return None
    try:
        expires = datetime.fromisoformat(str(session.get("expiresAt")).replace("Z", "+00:00"))
        return session if expires > now else None
    except (ValueError, TypeError):
        return None


def _session(claims: dict) -> dict:
    from shared import tenant                      # tenant imports this module's siblings
    tenant_id, sub = claims.get("tenant_id"), claims.get("sub")
    if not (isinstance(tenant_id, str) and tenant_id and isinstance(sub, str) and sub):
        raise _Refused(403, "super_session_ended")
    # Strongly consistent every time: removing access works on the next request.
    row = tenant.get_tenant(tenant_id, fresh=True)
    if not row or row.get("status") != "active":
        raise _Refused(403, "tenant_inactive")
    session = live_session(row, sub, datetime.now(timezone.utc))
    if not session:
        raise _Refused(403, "super_session_ended")
    return {"tenantId": tenant_id, "sub": sub, "operator": session["operator"], "name": session.get("name"),
            "reason": session.get("reason"), "expiresAt": session.get("expiresAt")}


# --- what ------------------------------------------------------------------------

def _segments(event) -> list:
    """The proxy sub-path exactly as the handlers split it."""
    proxy = (event.get("pathParameters") or {}).get("proxy")
    if not isinstance(proxy, str):
        raise _Refused(403, "super_forbidden", "path")
    parts = proxy.strip("/").split("/")
    if any(p in ("", ".", "..") or "%" in p or "\\" in p for p in parts):
        raise _Refused(403, "super_forbidden", "path")
    return parts


def _matches(pattern: str, parts: list) -> bool:
    if pattern == "**":
        return True
    want = pattern.split("/")
    return len(want) == len(parts) and all(w == "{}" or w == p for w, p in zip(want, parts))


def _body(event) -> dict:
    raw = event.get("body")
    if raw in (None, ""):
        return {}
    if event.get("isBase64Encoded"):
        raise _Refused(403, "super_forbidden", "encoded body")
    try:
        body = json.loads(raw)
    except (TypeError, ValueError):
        raise _Refused(400, "invalid_json") from None
    if not isinstance(body, dict):
        raise _Refused(403, "super_forbidden", "body")
    return body


def _money_in(value, rule, prefix="") -> str | None:
    """The first key of a request body that would set money."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in rule.echo or item in (None, "", [], {}):
                continue
            if is_money_key(key, rule.keep):
                return prefix + str(key)
            found = _money_in(item, rule, f"{prefix}{key}.")
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _money_in(item, rule, prefix)
            if found:
                return found
    return None


def _has(body: dict, dotted: str) -> bool:
    node = body
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return True


def check(event) -> tuple:
    """(rule, body) when the route and the request are open to a super user;
    raises otherwise. No session or log here."""
    route = event.get("routeKey") or ""
    rule = super_policy.RULES.get(route)
    if rule is None:
        raise _Refused(403, "super_forbidden", "route")
    parts = []
    if rule.sub is not None:
        parts = _segments(event)
        if not any(_matches(p, parts) for p in rule.sub):
            raise _Refused(403, "super_forbidden", "path")
    for name, value in (event.get("queryStringParameters") or {}).items():
        if is_money_key(name, rule.keep) or (name in ("sort", "orderBy", "export", "format")
                                             and is_money_key(str(value), rule.keep)):
            raise _Refused(403, "super_forbidden", f"query {name}")
    method = route.split(" ", 1)[0]
    if method == "GET":
        return rule, {}
    body = _body(event)
    if rule.only is not None and set(body) - rule.only:
        raise _Refused(403, "super_forbidden", "field " + sorted(set(body) - rule.only)[0])
    for dotted in rule.deny:
        if _has(body, dotted):
            raise _Refused(403, "super_forbidden", "field " + dotted)
    money = _money_in(body, rule)
    if money:
        raise _Refused(403, "super_forbidden", "field " + money)
    if rule.check is not None and rule.check(body, parts):
        raise _Refused(403, "super_forbidden", "value")
    return rule, body


# --- the access log ------------------------------------------------------------

def log_table_name() -> str:
    return os.environ["TENANT_TABLE_NAME"] + "-access-log"


def _record(event, claims: dict, session: dict | None, outcome: str, why: str = "") -> None:
    tenant_id = claims.get("tenant_id")
    if not isinstance(tenant_id, str) or not tenant_id:
        return
    now = datetime.now(timezone.utc)
    at = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    request = (event.get("requestContext") or {}).get("http") or {}
    try:
        raw = json.loads(event.get("body") or "{}")
        fields = sorted(str(k)[:40] for k in raw)[:30] if isinstance(raw, dict) else []
    except (TypeError, ValueError):
        fields = []
    session = session or {}
    item = {
        "PK": f"TENANT#{tenant_id}", "SK": f"{at}#{secrets.token_hex(6)}", "at": at,
        "sub": str(claims.get("sub") or ""), "operator": session.get("operator"), "name": session.get("name"),
        "reason": session.get("reason"), "method": str(request.get("method") or "")[:8],
        "routeKey": str(event.get("routeKey") or "")[:_MAX_PATH],
        "path": str(event.get("rawPath") or request.get("path") or "")[:_MAX_PATH],
        "locationId": (event.get("pathParameters") or {}).get("locationId"),
        "outcome": outcome, "why": why or None, "fields": fields or None,
        "ttl": int(time.time()) + LOG_RETENTION_SECONDS,
    }
    dynamo.table(log_table_name()).put_item(
        Item={k: v for k, v in item.items() if v is not None},
        ConditionExpression="attribute_not_exists(PK)")


# --- responses -------------------------------------------------------------------

def redact(value, rule, parent: str = ""):
    """`value` without money keys and the rule's own drops ("a" or "parent.a")."""
    if isinstance(value, dict):
        return {k: redact(v, rule, k) for k, v in value.items()
                if not (is_money_key(k, rule.keep) or k in rule.drop or f"{parent}.{k}" in rule.drop)}
    if isinstance(value, list):
        return [redact(v, rule, parent) for v in value]
    return value


def _clean(response, rule) -> dict:
    if not isinstance(response, dict):
        raise _Refused(403, "super_forbidden", "response")
    body = response.get("body")
    if body in (None, ""):
        return response
    status = int(response.get("statusCode") or 200)
    try:
        if response.get("isBase64Encoded"):
            raise ValueError("binary")
        data = json.loads(body)
    except (TypeError, ValueError):
        if status >= 400:
            return {**response, "body": json.dumps({"error": "super_forbidden"})}
        raise _Refused(403, "super_forbidden", "not json") from None
    if status >= 400 and isinstance(data, dict):
        return {**response, "body": json.dumps({k: data[k] for k in ("error", "code", "field") if k in data})}
    return {**response, "body": json.dumps(redact(data, rule))}


def _answer(status: int, error: str) -> dict:
    return json_response(status, {"error": error}, headers={"Cache-Control": "no-store"})


# --- the gate --------------------------------------------------------------------

def guard(handler):
    """Around a Lambda's handler. Everything but a super user's request passes
    straight through; the super flag never survives an invocation."""

    @functools.wraps(handler)
    def wrapped(event, context=None):
        super_context.clear()
        claims = _claims(event) if isinstance(event, dict) else {}
        if not claims or not is_super(claims):
            return handler(event, context)
        session = None
        try:
            try:
                session = _session(claims)
                rule, _body_ = check(event)
            except _Refused as exc:
                _record(event, claims, session, "refused", exc.why or exc.error)
                return _answer(exc.status, exc.error)
            _record(event, claims, session, "allowed")
        except (BotoCoreError, ClientError, KeyError):
            # No log row, no super request.
            log.exception("super request refused: session or access log unavailable")
            return _answer(503, "super_unavailable")
        super_context.set_active(session)
        try:
            return _clean(handler(event, context), rule)
        except super_context.Forbidden as exc:
            log.warning("super request stopped: %s", exc)
            try:
                _record(event, claims, session, "refused", "handler")
            except (BotoCoreError, ClientError):
                log.exception("second access log row not written")
            return _answer(403, "super_forbidden")
        except _Refused as exc:
            return _answer(exc.status, exc.error)
        finally:
            super_context.clear()

    return wrapped


# --- for handlers ------------------------------------------------------------------

def refuse(what: str = "this") -> None:
    """A handler's own check, for rules that need the stored row."""
    super_context.refuse_money(what)


def has_money(value) -> bool:
    """Does a stored object carry a money key anywhere (a rule, a setting)?"""
    if isinstance(value, dict):
        return any(is_money_key(k) or has_money(v) for k, v in value.items())
    if isinstance(value, list):
        return any(has_money(v) for v in value)
    return False


def keep_hidden(stored, sent):
    """`sent` with every money key a super user cannot see taken from
    `stored`: saving a whole object never erases or changes stored money.
    Does nothing outside a super request."""
    if super_context.active() is None:
        return sent
    return _merge(stored, sent)


def _merge(stored, sent):
    if not isinstance(sent, dict):
        return sent
    stored = stored if isinstance(stored, dict) else {}
    out = {k: _merge(stored.get(k), v) for k, v in sent.items() if not is_money_key(k)}
    out.update({k: v for k, v in stored.items() if is_money_key(k)})
    return out
