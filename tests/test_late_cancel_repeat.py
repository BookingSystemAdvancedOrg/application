"""Cancelling again after a late-cancel fee answers the booking and charges
nothing more."""

from datetime import timedelta

import pytest

from test_guarantee import START, body_of, cancel, confirmed_booking, env, g  # noqa: F401


@pytest.mark.parametrize("charge, status", [("succeeded", "cancelled_charged"),
                                            ("decline", "cancelled_charge_failed")])
def test_a_repeated_late_cancel_is_idempotent(g, charge, status):
    rid, token = confirmed_booking(g)
    g["clock"].value = START - timedelta(hours=2)
    g["stripe"].charge = charge
    assert body_of(cancel(g, rid, token, acceptFee=True))["status"] == status
    calls = len(g["stripe"].calls)

    again = cancel(g, rid, token, acceptFee=True)

    assert again["statusCode"] == 200 and body_of(again)["status"] == status
    assert len(g["stripe"].calls) == calls
