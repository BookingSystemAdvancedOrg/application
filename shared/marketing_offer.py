"""The welcome offer: a small card on the restaurant's website ("10 % på din
nästa beställning") where a guest leaves their email, gives consent to
marketing and gets a single-use discount code by email.

Shared by marketing (the owner's settings), marketing-public (the card,
sign-up and code check), payment-intent (the code at checkout) and
marketing-sync (redeemed when the order is paid).

Data (marketing table):

    TENANT#<t>#OFFER   SIGNUP                 settings + counters (views, signups, redeemed, ...)
    TENANT#<t>#CODE    CODE#<code>            one code: percent, minimum, expiry, status, order
    TENANT#<t>#CODE    EMAIL#<subscriber id>  which code an address got (one per address, ever)
    TENANT#<t>#CODE    CMP#<campaign>#<sid>   which code a campaign sent to a subscriber (one per campaign)

A code is "issued" until an order reserves it ("reserved" for the length of
the Stripe checkout, so an abandoned checkout frees it again) and "redeemed"
when that order is paid. The terms (percent, minimum, expiry) are copied
onto the code, so changing the offer later never changes a code already
sent.

A campaign can also carry a personal code per recipient (issue_campaign_code).
It is the same kind of CODE item, bound to the recipient's address, with a
campaignId: when it is redeemed the campaign's counters are bumped instead of
the welcome offer's.
"""

import json
import logging
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo
from shared import dynamo, marketing as m

logger = logging.getLogger()

OFFER_SK = "SIGNUP"
# No 0/O, 1/I/L: codes are read off a phone and typed in.
_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_RE = re.compile(r"[A-Z2-9]{4}-[A-Z2-9]{4}")
PAGES = ("all", "menu")
FREQUENCIES = ("visit", "page")
COUNTERS = ("views", "signups", "redeemed", "revenueOre", "discountOre")

DEFAULTS = {
    "enabled": False,
    "percent": 10,
    "minOrderOre": 0,
    "validDays": 30,
    "headline": "{procent} % på din nästa beställning",
    "text": "Lämna din e-post så skickar vi rabattkoden direkt. Du får våra erbjudanden och kan avsluta när du vill.",
    "buttonLabel": "Skicka min rabattkod",
    "imageUrl": None,
    "dishName": None,
    "imageMenuItemId": None,
    "imageLocationId": None,
    "delaySeconds": 20,
    "scrollPercent": 40,
    "pages": "all",
    "frequency": "visit",
    "showOnMobile": True,
    "activeFrom": None,
    "activeTo": None,
}

PUBLIC_FIELDS = ("percent", "minOrderOre", "validDays", "headline", "text", "buttonLabel", "imageUrl",
                 "dishName", "delaySeconds", "scrollPercent", "pages", "frequency", "showOnMobile")


def offer_key(tenant_id):
    return {"PK": f"TENANT#{tenant_id}#OFFER", "SK": OFFER_SK}


def code_pk(tenant_id):
    return f"TENANT#{tenant_id}#CODE"


def code_key(tenant_id, code):
    return {"PK": code_pk(tenant_id), "SK": f"CODE#{code}"}


def email_key(tenant_id, sid):
    return {"PK": code_pk(tenant_id), "SK": f"EMAIL#{sid}"}


def new_code():
    raw = "".join(secrets.choice(_ALPHABET) for _ in range(8))
    return f"{raw[:4]}-{raw[4:]}"


def campaign_code_key(tenant_id, campaign_id, sid):
    return {"PK": code_pk(tenant_id), "SK": f"CMP#{campaign_id}#{sid}"}


def normalize_code(value):
    """What a guest typed -> 'ABCD-EFGH', or None."""
    if not isinstance(value, str):
        return None
    raw = re.sub(r"[\s\-]", "", value).upper()
    if len(raw) != 8:
        return None
    code = f"{raw[:4]}-{raw[4:]}"
    return code if CODE_RE.fullmatch(code) else None


def _int(body, field, low, high):
    value = body.get(field, DEFAULTS[field])
    if isinstance(value, Decimal):
        value = int(value)
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise ValueError(f"{field} must be a whole number between {low} and {high}")
    return value


def _text(body, field, max_length):
    value = body.get(field, DEFAULTS[field])
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} is required")
    value = " ".join(value.split())
    if len(value) > max_length:
        raise ValueError(f"{field} must be at most {max_length} characters")
    return value


def _day(body, field):
    value = body.get(field)
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a date (YYYY-MM-DD)")
    try:
        date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{field} must be a date (YYYY-MM-DD)") from None
    return value


def validate_settings(body):
    """The owner's settings (the image is resolved from the menu by the caller)."""
    if not isinstance(body, dict):
        raise ValueError("settings must be an object")
    enabled = body.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be true or false")
    mobile = body.get("showOnMobile", True)
    if not isinstance(mobile, bool):
        raise ValueError("showOnMobile must be true or false")
    pages = body.get("pages", "all")
    if pages not in PAGES:
        raise ValueError(f"pages must be one of {', '.join(PAGES)}")
    frequency = body.get("frequency", "visit")
    if frequency not in FREQUENCIES:
        raise ValueError(f"frequency must be one of {', '.join(FREQUENCIES)}")
    out = {
        "enabled": enabled,
        "percent": _int(body, "percent", 5, 50),
        "minOrderOre": _int(body, "minOrderOre", 0, 500000),
        "validDays": _int(body, "validDays", 7, 90),
        "headline": _text(body, "headline", 60),
        "text": _text(body, "text", 180),
        "buttonLabel": _text(body, "buttonLabel", 30),
        "delaySeconds": _int(body, "delaySeconds", 0, 120),
        "scrollPercent": _int(body, "scrollPercent", 0, 90),
        "pages": pages,
        "frequency": frequency,
        "showOnMobile": mobile,
        "activeFrom": _day(body, "activeFrom"),
        "activeTo": _day(body, "activeTo"),
    }
    if out["activeFrom"] and out["activeTo"] and out["activeFrom"] > out["activeTo"]:
        raise ValueError("activeFrom must be on or before activeTo")
    check_percent_claims(out)
    item_id, location_id = body.get("imageMenuItemId"), body.get("imageLocationId")
    if item_id not in (None, ""):
        for value, field in ((item_id, "imageMenuItemId"), (location_id, "imageLocationId")):
            if not isinstance(value, str) or not value.strip() or len(value) > 128 or "#" in value:
                raise ValueError(f"{field} is invalid")
        out["imageMenuItemId"], out["imageLocationId"] = item_id.strip(), location_id.strip()
    else:
        out["imageMenuItemId"] = out["imageLocationId"] = None
    return out


def validate_campaign_discount(raw):
    """A campaign's optional discount code: {percent, minOrderOre, validDays}
    in the welcome offer's ranges. Empty or missing means no code (None)."""
    if raw in (None, {}):
        return None
    if not isinstance(raw, dict):
        raise ValueError("discount must be an object")
    unknown = set(raw) - {"percent", "minOrderOre", "validDays"}
    if unknown:
        raise ValueError(f"discount has unknown fields: {', '.join(sorted(unknown))}")
    return {"percent": _int(raw, "percent", 5, 50), "minOrderOre": _int(raw, "minOrderOre", 0, 500000),
            "validDays": _int(raw, "validDays", 7, 90)}


class DiscountClaimMismatch(ValueError):
    """The mail names another percent than its code gives (API: discount_claim_mismatch)."""


def check_campaign_claims(template, subject, percent):
    """A campaign text that names another percent than its code gives would be
    misleading advertising."""
    texts = [subject or "", template.get("preheader") or ""]
    texts += [b.get(k) or "" for b in template["blocks"] for k in ("text", "label", "alt")]
    for text in texts:
        for number in _PERCENT_IN_TEXT.findall(text):
            if int(number) != percent:
                raise DiscountClaimMismatch(f"the campaign says {number} % but its discount code gives {percent} %")


def code_note(terms, expires):
    """The line under a code in an email: terms and last day."""
    parts = [f"{int(terms['percent'])} % på din nästa beställning"]
    if int(terms.get("minOrderOre") or 0):
        parts.append(f"minst {kronor(terms['minOrderOre'])}")
    parts.append(f"gäller till och med {last_day(expires)}")
    return ", ".join(parts) + "."


def settings_view(item):
    """Settings with defaults for anything never saved, plus the counters."""
    item = item or {}
    view = {k: item.get(k, v) for k, v in DEFAULTS.items()}
    view["stats"] = {k: int(item.get(k) or 0) for k in COUNTERS}
    view["updatedAt"] = item.get("updatedAt")
    return view


def is_live(item, today):
    """Switched on and inside its optional date window (`today`: local ISO date)."""
    if not item or item.get("enabled") is not True:
        return False
    if item.get("activeFrom") and today < item["activeFrom"]:
        return False
    if item.get("activeTo") and today > item["activeTo"]:
        return False
    return True


def fill_percent(text, percent):
    return (text or "").replace("{procent}", str(int(percent)))


_PERCENT_IN_TEXT = re.compile(r"(\d{1,3})\s?%")


def check_percent_claims(settings):
    """A headline or text that names another percent than the code gives
    would be misleading advertising: use {procent} or the same number."""
    for field in ("headline", "text", "buttonLabel"):
        for number in _PERCENT_IN_TEXT.findall(settings[field]):
            if int(number) != settings["percent"]:
                raise ValueError(f"{field} says {number} % but the discount is {settings['percent']} % "
                                 "(write {procent} to always show the right number)")


def public_view(item):
    view = {k: item.get(k, DEFAULTS[k]) for k in PUBLIC_FIELDS}
    for field in ("headline", "text", "buttonLabel"):
        view[field] = fill_percent(view[field], view["percent"])
    return view


_LOCAL = ZoneInfo("Europe/Stockholm")


def expires_at(valid_days, now=None):
    """The code works through the whole last day, Swedish time: 23:59:59 on
    the local date `valid_days` ahead, stored as UTC."""
    now = now or datetime.now(timezone.utc)
    last_day = (now.astimezone(_LOCAL) + timedelta(days=int(valid_days))).date()
    end = datetime(last_day.year, last_day.month, last_day.day, 23, 59, 59, tzinfo=_LOCAL)
    return end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def last_day(expires):
    """The Swedish date a stored expiry falls on (what an email prints)."""
    stamp = datetime.strptime(expires, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return stamp.astimezone(_LOCAL).date().isoformat()


def apply_discount(lines, percent):
    """Each line's unit price lowered by `percent` (rounded per unit, so VAT
    stays correct per rate). The original unit price is kept as listPrice.
    Returns (lines, total, saved)."""
    factor = Decimal(100 - int(percent)) / Decimal(100)
    out, total, saved = [], 0, 0
    for line in lines:
        unit = int(line["unitPrice"])
        cut = int((Decimal(unit) * factor).quantize(Decimal(1), rounding=ROUND_HALF_UP))
        new = {**line, "listPrice": unit, "unitPrice": cut, "total": cut * int(line["quantity"])}
        out.append(new)
        total += new["total"]
        saved += (unit - cut) * int(line["quantity"])
    return out, total, saved


def kronor(ore):
    kr = Decimal(int(ore)) / 100
    return f"{kr:.0f} kr" if kr == kr.to_integral_value() else f"{kr:.2f} kr".replace(".", ",")


def _code_item(tenant_id, code, terms, owner, expires, **extra):
    return {**code_key(tenant_id, code), "code": code, "tenantId": tenant_id, "ownerKey": owner,
            "percent": int(terms["percent"]), "minOrderOre": int(terms.get("minOrderOre") or 0),
            "expiresAt": expires, "status": "issued", "createdAt": m.now_iso(), **extra}


def _collision():
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": "CodeCollision", "Message": "no free code"}}, "PutItem")


def issue_code(table, tenant_id, terms, owner, expires, **extra):
    """A new single-use code with `terms` (percent, minOrderOre) for `owner`;
    `extra` fields go on the code item. Retries on the (unlikely) collision."""
    from botocore.exceptions import ClientError
    for _ in range(5):
        code = new_code()
        try:
            table.put_item(Item=_code_item(tenant_id, code, terms, owner, expires, **extra),
                           ConditionExpression="attribute_not_exists(PK)")
            return code
        except ClientError as exc:
            if not dynamo.conditional_failed(exc):
                raise
    raise _collision()


def issue_campaign_code(table, tenant_id, campaign_id, sid, email, terms, now):
    """The code a campaign mails to one subscriber, bound to their address.
    One per (campaign, subscriber): a retried or resumed run gets the same
    code back, so nobody is ever mailed two. The code and the row that
    remembers it are written in one transaction. Returns (code, expiresAt)."""
    from botocore.exceptions import ClientError
    pointer = campaign_code_key(tenant_id, campaign_id, sid)
    owner = owner_key(tenant_id, email)
    expires = expires_at(terms["validDays"], now)
    for _ in range(5):
        have = table.get_item(Key=pointer, ConsistentRead=True).get("Item")
        if have:
            return have["code"], have["expiresAt"]
        code = new_code()
        item = _code_item(tenant_id, code, terms, owner, expires, campaignId=campaign_id)
        try:
            table.meta.client.transact_write_items(TransactItems=[
                {"Put": {"TableName": table.name, "Item": item, "ConditionExpression": "attribute_not_exists(PK)"}},
                {"Put": {"TableName": table.name, "ConditionExpression": "attribute_not_exists(PK)",
                         "Item": {**pointer, "code": code, "expiresAt": expires, "createdAt": item["createdAt"]}}},
            ])
            return code, expires
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
                raise
            # Lost a race for the pointer, or the code collided: read again.
    raise _collision()


# --- at checkout (payment-intent) and when paid (marketing-sync) ------------------------

class CodeRefused(Exception):
    """The code can't be used: discount_invalid / _expired / _used / _min_order / _other_email."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class CodeHeld(Exception):
    """Another order holds the code. The caller decides from that order's
    state (shared/orders) whether the hold may be taken over."""

    def __init__(self, item):
        super().__init__("discount_held")
        self.item = item


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_email(email):
    """One person, one code: name+tag@x.se is name@x.se, and Gmail ignores dots."""
    local, _, domain = (email or "").strip().lower().partition("@")
    local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        local, domain = local.replace(".", ""), "gmail.com"
    return f"{local}@{domain}"


def owner_key(tenant_id, email):
    """Who a code belongs to: a hash of the canonical address (never the address)."""
    import hashlib
    return hashlib.sha256(f"{tenant_id}|{canonical_email(email)}".encode("utf-8")).hexdigest()[:24]


def reserve_code(table, tenant_id, raw_code, order_id, location_id, email, subtotal_ore, now, takeover_from=None):
    """Holds a code for one order while the guest pays. The code is personal:
    the order's email must be the one it was sent to. If another order holds
    it, CodeHeld is raised (unless `takeover_from` names that order, which the
    caller has made sure can never be paid). Returns the code item (terms)."""
    from botocore.exceptions import ClientError
    code = normalize_code(raw_code)
    item = table.get_item(Key=code_key(tenant_id, code), ConsistentRead=True).get("Item") if code else None
    if not item:
        raise CodeRefused("discount_invalid")
    stamp = _iso(now)
    if item.get("status") == "redeemed":
        raise CodeRefused("discount_used")
    if item.get("expiresAt", "") < stamp:
        raise CodeRefused("discount_expired")
    if item.get("ownerKey") and item["ownerKey"] != owner_key(tenant_id, email):
        raise CodeRefused("discount_other_email")
    if subtotal_ore < int(item.get("minOrderOre") or 0):
        raise CodeRefused("discount_min_order")
    holder = item.get("orderId") if item.get("status") == "reserved" else None
    if holder and holder != order_id and holder != takeover_from:
        raise CodeHeld(item)
    condition = "expiresAt >= :now AND (#st = :issued OR (#st = :reserved AND orderId = :prev))"
    try:
        table.update_item(
            Key=code_key(tenant_id, code),
            UpdateExpression="SET #st = :reserved, orderId = :o, holdLocationId = :loc, reservedAt = :now",
            ConditionExpression=condition,
            ExpressionAttributeNames={"#st": "status"},
            ExpressionAttributeValues={":reserved": "reserved", ":issued": "issued", ":o": order_id,
                                       ":prev": holder or "-", ":loc": location_id, ":now": stamp})
    except ClientError as exc:
        if dynamo.conditional_failed(exc):
            raise CodeRefused("discount_used") from None
        raise
    return item


def release_code(table, tenant_id, code, order_id):
    """The order can never be paid: the code is free again."""
    from botocore.exceptions import ClientError
    try:
        table.update_item(Key=code_key(tenant_id, code),
                          UpdateExpression="SET #st = :issued REMOVE orderId, holdLocationId, reservedAt",
                          ConditionExpression="#st = :reserved AND orderId = :o",
                          ExpressionAttributeNames={"#st": "status"},
                          ExpressionAttributeValues={":issued": "issued", ":reserved": "reserved", ":o": order_id})
    except ClientError as exc:
        if not dynamo.conditional_failed(exc):
            raise


def redeem_code(table, tenant_id, code, order_id, revenue_ore, discount_ore, campaign_id=None):
    """The order was paid: the code is used up and counted on the offer (or,
    for a campaign's code, on that campaign), in one transaction (a retried stream record can't count it twice or lose
    the counters). Returns "redeemed", "already" (this order, a retry) or
    "other" (another order already used it - should never happen; logged)."""
    from botocore.exceptions import ClientError

    def av(values):
        return values  # the table's own client serializes plain values

    name = table.name
    if campaign_id:
        counted = {"Key": av({"PK": m.cmp_pk(tenant_id), "SK": f"CMP#{campaign_id}"}),
                   "UpdateExpression": "ADD #s.codesRedeemed :one, #s.codeRevenueOre :rev, #s.codeDiscountOre :disc",
                   "ConditionExpression": "attribute_exists(#s)",
                   "ExpressionAttributeNames": {"#s": "stats"}}
    else:
        counted = {"Key": av(offer_key(tenant_id)),
                   "UpdateExpression": "ADD redeemed :one, revenueOre :rev, discountOre :disc"}
    spend = {"Update": {"TableName": name, "Key": av(code_key(tenant_id, code)),
                        "UpdateExpression": "SET #st = :redeemed, orderId = :o, redeemedAt = :now "
                                            "REMOVE holdLocationId, reservedAt",
                        "ConditionExpression": "attribute_exists(PK) AND #st <> :redeemed",
                        "ExpressionAttributeNames": {"#st": "status"},
                        "ExpressionAttributeValues": av({":redeemed": "redeemed", ":o": order_id,
                                                         ":now": _iso(datetime.now(timezone.utc))})}}
    count = {"Update": {"TableName": name, **counted,
                        "ExpressionAttributeValues": av({":one": 1, ":rev": int(revenue_ore),
                                                         ":disc": int(discount_ore)})}}
    try:
        table.meta.client.transact_write_items(TransactItems=[spend, count])
        return "redeemed"
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
            raise
        reasons = exc.response.get("CancellationReasons") or []
    code_ok = not reasons or (reasons[0] or {}).get("Code") in (None, "None")
    count_failed = len(reasons) > 1 and (reasons[1] or {}).get("Code") not in (None, "None")
    if campaign_id and code_ok and count_failed:
        # The campaign row or its stats map is gone: the code must still be spent.
        logger.warning(json.dumps({"marketing": "campaign_missing_on_redeem", "campaignId": campaign_id}))
        try:
            table.meta.client.transact_write_items(TransactItems=[spend])
            return "redeemed"
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
                raise
    item = table.get_item(Key=code_key(tenant_id, code), ConsistentRead=True).get("Item") or {}
    return "already" if item.get("orderId") == order_id else "other"
