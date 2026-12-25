"""Short links for SMS: https://restaurang.<domain>/api/k/<code>.

A long URL in an SMS breaks: phones stop the link at characters like # or %
(a Stripe Checkout URL has a long #fragment full of %2F), so the guest
lands on a broken page. Every link the phone flow texts is therefore a
short one on Booqy's own domain: only letters, digits, "/", "." and "-",
about 45 characters.

    code   10 random base62 characters (secrets, about 59 bits): unguessable
    item   reservation table, PK "LINK#<code>", SK "LINK":
           target (https only), doneUrl (optional), tenantId, locationId,
           reservationId, expiresAt, ttl
    read   GET /k/{code} (get-reservation): redirects only to the stored
           target, never to anything in the request (no open redirect)

The item is written in the same transaction as the booking it points to.
It leads to the card page only until expiresAt (the booking's hold; the
reader checks it itself), but is kept until the booked visit has ended
(ttl): a guest who taps the SMS again after adding the card reaches the
booking, not a page telling them to call and book again.

The manage link of a booking SMS (purpose "manage", put_manage) is one too, so
the SMS fits one part: written by notification when it texts, the code derived
from the booking (manage_link.short_code: sending again reuses it). The target
is the manage page WITHOUT its token; get-reservation adds the token when the
row's linkVersion still is the booking's. Kept until a day after the visit.

ENV_VARS:
    SHORT_LINK_BASE   writers: e.g. https://restaurang.booqy.se/api/k (unset:
                      no short link, the long URL is used as before)
    RESERVATION_TABLE_NAME
"""

import os
import re
import secrets
import string
from datetime import datetime, timedelta, timezone

from shared import dynamo

CODE_LENGTH = 10
_ALPHABET = string.ascii_letters + string.digits
_CODE = re.compile(rf"[A-Za-z0-9]{{{CODE_LENGTH}}}")
# What an SMS app links in full: scheme, host, path of letters, digits, "/", "." and "-".
PLAIN_URL = re.compile(r"https://[A-Za-z0-9.-]+(?:/[A-Za-z0-9/.-]*)?")
SK = "LINK"
MANAGE = "manage"
MANAGE_KEEP = timedelta(days=1)  # after the visit's end


def base():
    """SHORT_LINK_BASE without a trailing slash, or None when unset or not plain."""
    value = (os.environ.get("SHORT_LINK_BASE") or "").strip().rstrip("/")
    return value if value and PLAIN_URL.fullmatch(value) else None


def new_code():
    return "".join(secrets.choice(_ALPHABET) for _ in range(CODE_LENGTH))


def code_from(digest):
    """A code derived from a digest (bytes) instead of a random one."""
    number, out = int.from_bytes(digest, "big"), []
    for _ in range(CODE_LENGTH):
        number, index = divmod(number, len(_ALPHABET))
        out.append(_ALPHABET[index])
    return "".join(out)


def valid_code(code):
    return isinstance(code, str) and bool(_CODE.fullmatch(code))


def key(code):
    return {"PK": f"LINK#{code}", "SK": SK}


def url(code, link_base=None):
    return f"{link_base or base()}/{code}"


def _https(value):
    return isinstance(value, str) and value.startswith("https://") and len(value) <= 4096


def _row(code, target, item, expires, keep_until=None):
    if not valid_code(code):
        raise ValueError("invalid short link code")
    if not _https(target):
        raise ValueError("short link target must be https")
    return {
        **key(code),
        "target": target,
        "tenantId": item["tenantId"],
        "locationId": item["locationId"],
        "reservationId": item["reservationId"],
        "expiresAt": expires.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ttl": int(max(expires, keep_until or expires).timestamp()),
    }


def put_manage(code, *, table, target, item, link_version, ends_at):
    """Stores the short manage link of booking `item` (again: the target and
    the end may have changed). Never takes over another booking's code."""
    dynamo.table(table).put_item(
        Item={**_row(code, target, item, ends_at + MANAGE_KEEP), "purpose": MANAGE, "linkVersion": link_version},
        ConditionExpression="attribute_not_exists(PK) OR reservationId = :id",
        ExpressionAttributeValues={":id": item["reservationId"]})


def put_op(code, *, table, target, item, expires, serialize, done_url=None, keep_until=None, purpose=None):
    """TransactWriteItems Put of the link to `target` for booking `item`
    (tenantId, locationId, reservationId), valid until `expires`; the row
    itself is kept until `keep_until` (the visit's end) when that is later.
    `purpose` "card_needed": the card link of a booking that already holds
    its table (shared/card_link.py); unset: a pending booking's card page."""
    row = _row(code, target, item, expires, keep_until)
    if _https(done_url):
        row["doneUrl"] = done_url
    if purpose:
        row["purpose"] = purpose
    return {"Put": {"TableName": table, "Item": serialize(row),
                    "ConditionExpression": "attribute_not_exists(PK)"}}


def load(code, table):
    """The stored link or None (unknown code, or not a link item)."""
    if not valid_code(code):
        return None
    row = dynamo.table(table).get_item(Key=key(code), ConsistentRead=True).get("Item")
    if not row or not _https(row.get("target")):
        return None
    for name in ("tenantId", "locationId", "reservationId", "expiresAt"):
        if not isinstance(row.get(name), str) or not row[name]:
            return None
    return row


def open_at(row, now):
    """True while the link may still redirect to its target."""
    try:
        expires = datetime.strptime(row["expiresAt"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (KeyError, TypeError, ValueError):
        return False
    return now < expires
