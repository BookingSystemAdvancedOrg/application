"""Per-client limits on public writes (online bookings).

Each limit counts one client's attempts - an IP address (IPv6: its /64
network), a phone number or an e-mail address - in a fixed time window, in
a small DynamoDB table of counters. Past the limit the request is refused (429) until the window
ends. The identifiers are stored only as hashes, and the counters expire
with their window (TTL).

An attempt that doesn't end in a booking can be given back (``refund``):
the phone and e-mail limits count bookings, so a guest who loses a table to
someone else a few times isn't locked out for the day.

Fail open: if the table can't be reached the request goes through - the
bot check (shared/bot_check.py) stays the main defence - and the error is logged.

ENV_VARS:
    REQUEST_GUARD_TABLE_NAME -- the counters table. Unset: no limits.
"""

import hashlib
import ipaddress
import json
import logging
import os

from botocore.exceptions import BotoCoreError, ClientError

from shared import dynamo
from shared.dynamo import table

logger = logging.getLogger(__name__)


class Limited(Exception):
    """Too many attempts; ``retry_after`` seconds until the window ends."""

    def __init__(self, kind, retry_after):
        super().__init__(f"too many attempts ({kind})")
        self.kind = kind
        self.retry_after = max(1, int(retry_after))


def client(value):
    """What counts as one client: an IPv6 caller owns a whole /64, so its
    address becomes that network; IPv4 written as IPv6 is the IPv4 address.
    Anything that is not an IP address stays as it is."""
    try:
        address = ipaddress.ip_address(str(value))
        if address.version == 4:
            return value
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    except ValueError:
        return value


def _key(kind, value, window, bucket):
    digest = hashlib.sha256(f"{kind}:{client(value)}".encode("utf-8")).hexdigest()[:40]
    return f"{kind}#{digest}#{window}#{bucket}"


def check(limits, now):
    """``limits``: [(kind, value, max_attempts, window_seconds)]. Counts one
    attempt for each (an empty value is skipped) and raises Limited at the
    first one already at its maximum - the attempts this call counted before
    it are given back then. Returns the counters it counted (for
    ``refund``)."""
    name = os.environ.get("REQUEST_GUARD_TABLE_NAME")
    if not name:
        return []
    seconds = int(now.timestamp())
    counted = []
    for kind, value, max_attempts, window in limits:
        if not value:
            continue
        bucket = seconds // window
        window_end = (bucket + 1) * window
        key = _key(kind, value, window, bucket)
        try:
            table(name).update_item(
                Key={"PK": key},
                UpdateExpression="ADD attempts :one SET #ttl = if_not_exists(#ttl, :ttl)",
                ConditionExpression="attribute_not_exists(attempts) OR attempts < :max",
                ExpressionAttributeNames={"#ttl": "ttl"},
                ExpressionAttributeValues={
                    ":one": 1,
                    ":max": max_attempts,
                    # Kept an hour past the window: TTL deletion isn't instant
                    # and the window end is what matters, not the row.
                    ":ttl": window_end + 3600,
                },
            )
            counted.append(key)
        except ClientError as exc:
            if dynamo.conditional_failed(exc):
                logger.warning(json.dumps({"limited": kind}))
                refund(counted)
                raise Limited(kind, window_end - seconds) from None
            logger.error(json.dumps({"guard": "unavailable", "kind": kind,
                                     "code": exc.response.get("Error", {}).get("Code")}))
        except BotoCoreError:
            logger.error(json.dumps({"guard": "unavailable", "kind": kind}))
    return counted


def refund(counted):
    """Gives back one attempt on each counter ``check`` returned (best
    effort; a counter that has expired is left alone)."""
    name = os.environ.get("REQUEST_GUARD_TABLE_NAME")
    if not name:
        return
    for key in counted:
        try:
            table(name).update_item(
                Key={"PK": key},
                UpdateExpression="ADD attempts :minus",
                ConditionExpression="attempts > :zero",
                ExpressionAttributeValues={":minus": -1, ":zero": 0},
            )
        except ClientError as exc:
            if not dynamo.conditional_failed(exc):
                logger.error(json.dumps({"guard": "refund_failed",
                                         "code": exc.response.get("Error", {}).get("Code")}))
        except BotoCoreError:
            logger.error(json.dumps({"guard": "refund_failed"}))


def _budget_key(kind, value, window, now):
    seconds = int(now.timestamp())
    bucket = seconds // window
    return _key(kind, value, window, bucket), (bucket + 1) * window


def consume(kind, value, amount, max_amount, window, now):
    """Takes ``amount`` from a budget of ``max_amount`` per fixed window of
    ``window`` seconds (e.g. characters sent to a paid service). True when
    it fit and was counted, False when the budget can't cover it (nothing
    is counted then). Fail open like ``check``: True when the table is
    unset or unavailable."""
    name = os.environ.get("REQUEST_GUARD_TABLE_NAME")
    if not name or amount <= 0:
        return True
    if amount > max_amount:
        return False
    key, window_end = _budget_key(kind, value, window, now)
    try:
        table(name).update_item(
            Key={"PK": key},
            UpdateExpression="ADD used :n SET #ttl = if_not_exists(#ttl, :ttl)",
            ConditionExpression="attribute_not_exists(used) OR used <= :room",
            ExpressionAttributeNames={"#ttl": "ttl"},
            ExpressionAttributeValues={":n": amount, ":room": max_amount - amount,
                                       ":ttl": window_end + 3600},
        )
        return True
    except ClientError as exc:
        if dynamo.conditional_failed(exc):
            logger.warning(json.dumps({"budget": "exhausted", "kind": kind}))
            return False
        logger.error(json.dumps({"guard": "unavailable", "kind": kind,
                                 "code": exc.response.get("Error", {}).get("Code")}))
    except BotoCoreError:
        logger.error(json.dumps({"guard": "unavailable", "kind": kind}))
    return True


def give_back(kind, value, amount, window, now):
    """Returns ``amount`` that ``consume`` took in the same window (best
    effort; never below zero)."""
    name = os.environ.get("REQUEST_GUARD_TABLE_NAME")
    if not name or amount <= 0:
        return
    key, _ = _budget_key(kind, value, window, now)
    try:
        table(name).update_item(
            Key={"PK": key},
            UpdateExpression="ADD used :minus",
            ConditionExpression="used >= :n",
            ExpressionAttributeValues={":minus": -amount, ":n": amount},
        )
    except ClientError as exc:
        if not dynamo.conditional_failed(exc):
            logger.error(json.dumps({"guard": "refund_failed",
                                     "code": exc.response.get("Error", {}).get("Code")}))
    except BotoCoreError:
        logger.error(json.dumps({"guard": "refund_failed"}))
