"""Is a Booqy super user request being handled right now?

A tiny module with no imports of its own, so the money writers (the Stripe
client above all) can refuse without importing the gate (shared/super_access).

A plain module global, not a context variable: a Lambda container handles one
event at a time, and a handler that fans out to worker threads must see the
same answer in every thread. shared/super_access.guard sets and clears it
around each invocation.
"""

_active = None


class Forbidden(Exception):
    """Something a super user must never do was reached."""


def set_active(session) -> None:
    global _active
    _active = session


def clear() -> None:
    set_active(None)


def active():
    """The running super session (a dict), or None."""
    return _active


def refuse_money(what: str) -> None:
    """Call before anything that reads or moves money."""
    if _active is not None:
        raise Forbidden(f"super users may not use {what}")
