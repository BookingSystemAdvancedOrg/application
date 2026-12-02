"""Dev only: who gets a REAL email or SMS while the dev mail outbox keeps a copy.

Dev twins carry fake data only (fiction phone numbers, test addresses), and testers
type their own contacts when they book, order or buy in dev. So dev sends for real
to everyone, like prod, except to recipients that are clearly fiction: a number in
the PTS range reserved for fiction, or an address at a reserved test domain
(example.*, .test, .invalid, .localhost). Those only land in the outbox.

The outbox copy of every message is always kept (best effort) so the Booqy
Console "Mail outbox" shows what dev sent. ENVIRONMENT=prod never uses any of
this: prod has no outbox and sends everything.
"""

import os

# PTS numbers reserved for fiction (E.164, inclusive); the same ranges as the dev twin seeder.
FICTION_PHONES = (("+46701740605", "+46701740699"), ("+46313900600", "+46313900699"),
                  ("+46846500400", "+46846500499"), ("+46406280400", "+46406280499"),
                  ("+46980319200", "+46980319299"))
RESERVED_TLDS = ("test", "invalid", "localhost", "example")


def _is_prod():
    return os.environ.get("ENVIRONMENT") == "prod"


def fiction_phone(phone):
    if not isinstance(phone, str):
        return False
    number = "".join(ch for ch in phone if ch.isdigit() or ch == "+")
    if number.startswith("00"):
        number = "+" + number[2:]
    elif number.startswith("0"):
        number = "+46" + number[1:]
    return any(len(number) == len(low) and low <= number <= high for low, high in FICTION_PHONES)


def fiction_address(address):
    if not isinstance(address, str) or "@" not in address:
        return False
    labels = address.strip().lower().rsplit("@", 1)[1].split(".")
    return "example" in labels or labels[-1] in RESERVED_TLDS


def deliver_email(address):
    """True when dev should really send `address` (never called in prod)."""
    return not _is_prod() and isinstance(address, str) and "@" in address and not fiction_address(address)


def deliver_sms(phone):
    """True when dev should really send an SMS to `phone` (never called in prod)."""
    return not _is_prod() and isinstance(phone, str) and not fiction_phone(phone)
