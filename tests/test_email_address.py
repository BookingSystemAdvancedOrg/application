"""One strict check for the addresses guests type in (shared/email_address.py)."""

import pytest

from shared import email_address, reservations
from shared.features import events_tickets, gift_cards, waitlist

BAD = ["a@b.se.", "a..b@c.se", ".a@c.se", "a.@c.se", "åsa@c.se", "a@företag.se", "a@x..se",
       "a@-x.se", "a@x-.se", "a:b@x.se", "(a@x.se", "a b@x.se", "a@x", "a@@x.se", "a@x_y.se",
       "a" * 65 + "@x.se", "a@" + "b" * 64 + ".se", "a@" + "b." * 126 + "se", "", None, 1]

GOOD = ["a.b+c@d-e.co.uk", "anna@example.se", " Anna.Berg@Mail.Example.SE ", "o'brien@x.ie",
        "a_b-c%d@sub.x.se", "1@2.se", "a@xn--fretag-wxa.se", "a@x.xn--p1ai", "a" * 64 + "@x.se"]


@pytest.mark.parametrize("value", BAD)
def test_refused(value):
    assert not email_address.is_valid(value)


@pytest.mark.parametrize("value", GOOD)
def test_accepted(value):
    assert email_address.is_valid(value)


@pytest.mark.parametrize("module", [events_tickets, gift_cards, waitlist])
def test_guest_features_use_it(module):
    assert not module.valid_email("a@b.se.")
    assert module.valid_email("a.b+c@d-e.co.uk")


def test_booking_guest_email():
    def guest(email, **kw):
        return reservations.validate_guest({"name": "Anna", "email": email}, require_contact=False, **kw)

    for bad in ("a@b.se.", "a..b@c.se", ".a@c.se", "åsa@c.se"):
        with pytest.raises(ValueError, match="email must be a valid email address"):
            guest(bad)
    assert guest("A.b+c@D-e.co.uk")["customerEmail"] == "a.b+c@d-e.co.uk"
    # editing a booking keeps its stored address, but a new bad one is refused
    assert guest("a..b@c.se", stored_email="a..b@c.se")["customerEmail"] == "a..b@c.se"
    with pytest.raises(ValueError):
        guest("a@b.se.", stored_email="a..b@c.se")
