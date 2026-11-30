"""Which Stripe mode this environment may use: prod live only, every other
environment (dev) the sandbox only. A key of the wrong mode is refused, so a
dev Lambda can never move real money and prod never takes test payments.

ENVIRONMENT exactly "prod" = live (sk_live_/rk_live_/pk_live_). Any other
value, or none, = test (sk_test_/rk_test_/pk_test_): without a known
environment a Lambda never gets to charge a real card.

Only the key's prefix is looked at; the key itself is never logged or put in
an error message.
"""

import os

_SECRET = {"live": ("sk_live_", "rk_live_"), "test": ("sk_test_", "rk_test_")}
_PUBLISHABLE = {"live": ("pk_live_",), "test": ("pk_test_",)}


class WrongStripeMode(Exception):
    """A Stripe key of the other mode (live in dev, test in prod)."""


def expected_mode(environment=None):
    environment = os.environ.get("ENVIRONMENT") if environment is None else environment
    return "live" if environment == "prod" else "test"


def secret_key_allowed(key, environment=None):
    return isinstance(key, str) and key.startswith(_SECRET[expected_mode(environment)])


def check_secret_key(key, environment=None):
    """The key unchanged, or WrongStripeMode (no key in the message)."""
    if not secret_key_allowed(key, environment):
        mode = expected_mode(environment)
        raise WrongStripeMode(f"the platform Stripe key is not a {mode}-mode key; "
                              f"{'prod' if mode == 'live' else 'dev'} only uses {mode} mode")
    return key


def publishable_key(environment=None):
    """STRIPE_PUBLISHABLE_KEY when it matches this environment's mode, else
    None (the sites then offer no card payment instead of the wrong mode)."""
    key = os.environ.get("STRIPE_PUBLISHABLE_KEY") or ""
    return key if key.startswith(_PUBLISHABLE[expected_mode(environment)]) else None
