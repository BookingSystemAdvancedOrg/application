"""Dev only: which email recipients still get a REAL send while the dev mail
outbox holds everything else (DEV_MAIL_ALLOWLIST, mirrors DEV_SMS_ALLOWLIST).

DEV_MAIL_ALLOWLIST is comma-separated: a full address (tester@example.se) or
a whole domain written @example.se. Matching is case-insensitive. Dev twins
hold copies of real guests' addresses, so nothing outside the list is ever
mailed in dev; testers put their own address (or company domain) in it to
receive their own test mails. The outbox copy is always kept.

ENVIRONMENT=prod ignores the setting: prod never has an outbox, every email
is sent.
"""

import os


def entries():
    raw = os.environ.get("DEV_MAIL_ALLOWLIST") or ""
    return {p.strip().lower() for p in raw.split(",") if p.strip()}


def allows(address):
    """True when `address` is on the dev allowlist (never in prod)."""
    if os.environ.get("ENVIRONMENT") == "prod" or not isinstance(address, str):
        return False
    address = address.strip().lower()
    if "@" not in address:
        return False
    listed = entries()
    return address in listed or "@" + address.rsplit("@", 1)[1] in listed
