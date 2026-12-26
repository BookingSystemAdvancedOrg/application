"""The guest SMS allowance of a restaurant: `smsPerMonth` (plan limit, per
tenant overridable in Booqy Console), counted per calendar month in
Europe/Stockholm with an atomic DynamoDB counter.

    from shared import sms_quota
    allowed, month = sms_quota.claim(tenant_id, sms_quota.limit_of(tenant_row))
    if not allowed:
        ...send the same message by e-mail instead...
        sms_quota.record_fallback(tenant_id, "email")
    sms_quota.usage(tenant_id, limit)   # {"month", "used", "limit", "fellBack", "resetsOn"}

The counter lives in the finance table (the notification Lambda already has
UpdateItem there, tenant-account reads it with GetItem) as one row per
restaurant and month:

    TENANT#<t> / SMSMONTH#<yyyy-mm>   used, fellBack, countedAt

`used` is SMS messages (one per SMS, not per part). claim() is one
UpdateItem ADD conditioned on `used` being below the limit, so two SMS sent
at the same moment can never both take the last slot. A send that then fails
gives its slot back (release()). Only SMS to guests (and the restaurant's own
staff notices) are counted; Booqy's own operator alerts never pass through
here.

The platform counter guards AWS's own monthly SMS spend limit, shared by every
restaurant (past it SNS drops messages without an error):

    PLATFORM / SMSMONTH#<yyyy-mm>   used, countedAt

`used` is parts (what AWS bills), the month is UTC like the AWS bill.
claim_platform(parts) refuses when the parts would pass
SMS_PLATFORM_PARTS_PER_MONTH; release_platform() gives them back.

Counting is best effort like shared/finance.py: without FINANCE_TABLE_NAME or
when DynamoDB cannot be reached the SMS is allowed (a booking confirmation
must not be lost because a statistic could not be written), and logged.

ENV_VARS:
    FINANCE_TABLE_NAME -- the finance table. Unset: no limit is enforced.
    SMS_PLATFORM_PARTS_PER_MONTH -- parts all restaurants may send per month.
        Unset or empty: no platform cap (and nothing counted).
"""

import logging
import os
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from botocore.exceptions import BotoCoreError, ClientError

from shared import dynamo, finance, tenant

logger = logging.getLogger(__name__)

LIMIT_KEY = "smsPerMonth"
SORT_PREFIX = "SMSMONTH#"
ZONE = ZoneInfo("Europe/Stockholm")
PLATFORM_PK = "PLATFORM"


def month_key(when=None):
    """The Swedish calendar month, yyyy-mm."""
    return (when or datetime.now(timezone.utc)).astimezone(ZONE).strftime("%Y-%m")


def resets_on(month):
    """The first day of the month after `month` (yyyy-mm-dd)."""
    year, mon = int(month[:4]), int(month[5:7])
    return f"{year + 1}-01-01" if mon == 12 else f"{year}-{mon + 1:02d}-01"


def key(tenant_id, month):
    return {"PK": finance.tenant_pk(tenant_id), "SK": f"{SORT_PREFIX}{month}"}


def limit_of(tenant_row):
    """The restaurant's SMS allowance per month: its own limit, else its plan row's
    (until the console has copied the catalogue to it), else the contract default."""
    return tenant.limit(tenant_row, LIMIT_KEY)


def _table_name():
    return os.environ.get("FINANCE_TABLE_NAME")


def _now_iso():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def claim(tenant_id, limit, when=None):
    """Takes one SMS of this month's allowance. Returns (allowed, month): allowed
    is False only when the allowance is used up (nothing was counted). Not
    counted and allowed when the table is unset or unreachable."""
    month = month_key(when)
    name = _table_name()
    if not name or not tenant_id:
        return True, month
    if limit <= 0:
        return False, month
    try:
        dynamo.table(name).update_item(
            Key=key(tenant_id, month),
            UpdateExpression="ADD #used :one SET countedAt = :now",
            ConditionExpression="attribute_not_exists(#used) OR #used < :limit",
            ExpressionAttributeNames={"#used": "used"},
            ExpressionAttributeValues={":one": Decimal(1), ":limit": Decimal(int(limit)), ":now": _now_iso()})
        return True, month
    except ClientError as exc:
        if dynamo.conditional_failed(exc):
            return False, month
        logger.warning("sms allowance not checked for %s", tenant_id, exc_info=True)
    except BotoCoreError:
        logger.warning("sms allowance not checked for %s", tenant_id, exc_info=True)
    return True, month


def has_room(tenant_row, when=None):
    """Whether an SMS to a guest would go out now, by the restaurant's
    allowance and Booqy's own at AWS. Reads only, claims nothing: another
    SMS can still take the last one. True when it cannot be read (claim()
    then lets the SMS through too)."""
    name, tenant_id = _table_name(), (tenant_row or {}).get("tenantId")
    if not name or not tenant_id:
        return True
    limit = limit_of(tenant_row)
    if limit <= 0 or usage(tenant_id, limit, when)["used"] >= limit:
        return False
    cap = _platform_cap()
    if cap is None:
        return True
    month = (when or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m")
    try:
        row = dynamo.table(name).get_item(Key={"PK": PLATFORM_PK, "SK": f"{SORT_PREFIX}{month}"}).get("Item") or {}
        return int(row.get("used") or 0) < cap
    except (BotoCoreError, ClientError):
        logger.warning("platform sms cap not read", exc_info=True)
        return True


def release(tenant_id, month):
    """Gives a claimed slot back (the SMS could not be sent). Best effort."""
    name = _table_name()
    if not name or not tenant_id:
        return
    try:
        dynamo.table(name).update_item(
            Key=key(tenant_id, month), UpdateExpression="ADD #used :minus",
            ExpressionAttributeNames={"#used": "used"}, ExpressionAttributeValues={":minus": Decimal(-1)})
    except (BotoCoreError, ClientError):
        logger.warning("sms allowance slot not released for %s", tenant_id, exc_info=True)


def _platform_cap():
    raw = (os.environ.get("SMS_PLATFORM_PARTS_PER_MONTH") or "").strip()
    if raw and not raw.isdigit():
        logger.error("SMS_PLATFORM_PARTS_PER_MONTH is not a number: no platform cap")
        return None
    return int(raw) if raw else None


def claim_platform(parts, when=None):
    """Takes `parts` of the platform's month. Returns (allowed, month): month is
    None when nothing was counted (no cap, no table, or DynamoDB unreachable:
    then the SMS is allowed)."""
    cap, name = _platform_cap(), _table_name()
    if cap is None or not name:
        return True, None
    if parts > cap:
        return False, None
    month = (when or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m")
    try:
        dynamo.table(name).update_item(
            Key={"PK": PLATFORM_PK, "SK": f"{SORT_PREFIX}{month}"},
            UpdateExpression="ADD #used :parts SET countedAt = :now",
            ConditionExpression="attribute_not_exists(#used) OR #used <= :room",
            ExpressionAttributeNames={"#used": "used"},
            ExpressionAttributeValues={":parts": Decimal(parts), ":room": Decimal(cap - parts), ":now": _now_iso()})
        return True, month
    except ClientError as exc:
        if dynamo.conditional_failed(exc):
            return False, None
        logger.warning("platform sms cap not checked", exc_info=True)
    except BotoCoreError:
        logger.warning("platform sms cap not checked", exc_info=True)
    return True, None


def release_platform(parts, month):
    """Gives claimed parts back (the SMS could not be sent). Best effort."""
    if not month:
        return
    try:
        dynamo.table(_table_name()).update_item(
            Key={"PK": PLATFORM_PK, "SK": f"{SORT_PREFIX}{month}"}, UpdateExpression="ADD #used :minus",
            ExpressionAttributeNames={"#used": "used"}, ExpressionAttributeValues={":minus": Decimal(-parts)})
    except (BotoCoreError, ClientError):
        logger.warning("platform sms parts not released", exc_info=True)


def record_fallback(tenant_id, month=None):
    """One guest message that went by e-mail (or not at all) because the allowance was used up."""
    name = _table_name()
    if not name or not tenant_id:
        return False
    try:
        dynamo.table(name).update_item(
            Key=key(tenant_id, month or month_key()),
            UpdateExpression="ADD #fell :one SET countedAt = :now",
            ExpressionAttributeNames={"#fell": "fellBack"},
            ExpressionAttributeValues={":one": Decimal(1), ":now": _now_iso()})
        return True
    except (BotoCoreError, ClientError):
        logger.warning("sms fallback not recorded for %s", tenant_id, exc_info=True)
        return False


def usage(tenant_id, limit, when=None):
    """This month's {"month", "used", "limit", "fellBack", "resetsOn"}; zeros
    when nothing was sent or the table is unset or unreachable."""
    month = month_key(when)
    used = fell = 0
    name = _table_name()
    if name and tenant_id:
        try:
            item = dynamo.table(name).get_item(Key=key(tenant_id, month), ConsistentRead=True).get("Item") or {}
            used, fell = max(0, int(item.get("used") or 0)), int(item.get("fellBack") or 0)
        except (BotoCoreError, ClientError):
            logger.warning("sms usage not read for %s", tenant_id, exc_info=True)
    return {"month": month, "used": used, "limit": int(limit), "fellBack": fell, "resetsOn": resets_on(month)}
