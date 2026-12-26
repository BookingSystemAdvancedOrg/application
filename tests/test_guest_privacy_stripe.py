"""Erasure deletes the Stripe Customer a card guarantee made, before the
booking is anonymised; a fee that is open keeps the booking, and a Stripe that
fails is reported and finished by erasing again."""

from datetime import datetime, timedelta, timezone

import pytest

from hooks_fake import entitle, install_hook
from shared import guarantee
from shared import reservations as r
from shared import stripe_client
from tenant_support import LOC_A, TENANT_A
from test_guest_privacy import ANNA, call, env, guest  # noqa: F401 (fixtures used by name)

ACCOUNT = "acct_a"
KEY = {"PK": f"LOCATION#{LOC_A}", "SK": "RESERVATION#2025-01-10#card"}
CARD = {"stripeAccountId": ACCOUNT, "stripeCustomerId": "cus_1", "stripePaymentMethodId": "pm_1",
        "setupIntentId": "seti_1", "guaranteeCard": {"brand": "visa", "last4": "4242"},
        "guarantee": {"noShowFee": 20000}}


class Stripe:
    def __init__(self):
        self.calls, self.fail, self.disputes = [], None, []

    def __call__(self, method, path, params=None, *, account=None, idempotency_key=None, timeout=None):
        self.calls.append((method, path, account))
        if self.fail:
            raise self.fail
        return {"data": self.disputes} if path == "/v1/disputes" else {"deleted": True}


@pytest.fixture
def stripe(monkeypatch):
    fake = Stripe()
    monkeypatch.setattr(stripe_client, "request", fake)
    return fake


@pytest.fixture
def booking(guest):  # noqa: F811
    def put(**fields):
        guest["reservation"].put_item(Item={**KEY, "reservationId": "card", "tenantId": TENANT_A, "locationId": LOC_A,
                                            "date": "2025-01-10", "status": "arrived", **ANNA, **CARD, **fields})
    put()
    return put


def row(guest):  # noqa: F811
    return guest["reservation"].get_item(Key=KEY)["Item"]


def erase(env):  # noqa: F811
    status, body = call(env, "POST", "/privacy/guests/erase", {"email": "anna@example.se"})
    assert status == 200
    return body, next((k for k in body["kept"] if k["id"] == "card"), None)


def test_the_customer_goes_with_the_booking(env, guest, booking, stripe):  # noqa: F811
    body, kept = erase(env)
    assert stripe.calls == [("DELETE", "/v1/customers/cus_1", ACCOUNT)]
    assert kept is None and body["stripeCustomersDeleted"] == 1
    item = row(guest)
    assert item["customerName"] == "Anonymiserad" and not set(guarantee.CARD_FIELDS) & set(item)
    assert item["stripeAccountId"] == ACCOUNT  # a charged fee can still be refunded
    assert erase(env)[0]["stripeCustomersDeleted"] == 0 and len(stripe.calls) == 1


@pytest.mark.parametrize("error, reason", [
    (stripe_client.StripeUnavailable("down"), "stripe_unavailable"),
    (stripe_client.StripeError(403, {"code": "account_invalid"}), "stripe_refused")])
def test_a_stripe_failure_is_listed_and_finished_by_a_repeat(env, guest, booking, stripe, error, reason):  # noqa: F811
    stripe.fail = error
    body, kept = erase(env)
    assert kept == {"kind": "booking", "locationId": LOC_A, "status": "arrived", "date": "2025-01-10", "id": "card",
                    "reason": reason}
    assert row(guest)["customerEmail"] == ANNA["customerEmail"] and row(guest)["stripeCustomerId"] == "cus_1"
    assert body["anonymised"] == 3 and body["stripeCustomersDeleted"] == 0  # the rest is done
    stripe.fail = None
    assert erase(env)[1] is None and row(guest)["customerName"] == "Anonymiserad"


def test_a_customer_that_is_already_gone_counts_as_deleted(env, guest, booking, stripe):  # noqa: F811
    stripe.fail = stripe_client.StripeError(404, {"code": "resource_missing"})
    assert erase(env)[1] is None and row(guest)["customerName"] == "Anonymiserad"


def test_stripe_is_not_asked_again_after_no_answer(env, guest, booking, stripe):  # noqa: F811
    guest["reservation"].put_item(Item={**row(guest), "SK": "RESERVATION#2025-01-11#card2", "reservationId": "card2",
                                        "stripeCustomerId": "cus_2"})
    stripe.fail = stripe_client.StripeUnavailable("down")
    assert [k["id"] for k in erase(env)[0]["kept"] if k.get("reason")] == ["card", "card2"]
    assert len(stripe.calls) == 1


FEE = {"kind": "no_show", "amount": 20000, "attempt": 1, "paymentIntentId": "pi_1"}


@pytest.mark.parametrize("status, payment", [
    (r.NO_SHOW, {**FEE, "status": "pending"}), (r.NO_SHOW, {**FEE, "status": "processing"}),
    (r.NO_SHOW_CHARGE_FAILED, {**FEE, "status": "failed"}),
    (r.NO_SHOW_CHARGED, {**FEE, "status": "succeeded", "refundPending": {"amount": 100}})])
def test_an_open_fee_keeps_the_card_and_the_booking(env, guest, booking, stripe, status, payment):  # noqa: F811
    booking(status=status, payment=payment)
    assert erase(env)[1]["reason"] == "fee_open"
    assert stripe.calls == [] and row(guest)["customerEmail"] == ANNA["customerEmail"]


@pytest.mark.parametrize("dispute, reason", [("needs_response", "fee_open"), ("under_review", "fee_open"),
                                             ("won", None), ("lost", None)])
def test_a_disputed_fee_keeps_the_booking_until_it_is_settled(env, guest, booking, stripe, dispute,  # noqa: F811
                                                              reason):
    booking(status=r.NO_SHOW_CHARGED, payment={**FEE, "status": "succeeded"})
    stripe.disputes = [{"id": "dp_1", "status": dispute}]
    kept = erase(env)[1]
    assert (kept or {}).get("reason") == reason
    assert ("DELETE", "/v1/customers/cus_1", ACCOUNT) in stripe.calls or reason
    assert row(guest)["payment"]["amount"] == 20000  # the receipt stays


def test_a_coming_booking_and_a_guest_at_the_table_keep_their_card(env, guest, booking, stripe):  # noqa: F811
    now = datetime.now(timezone.utc)
    booking(status="reserved", date="2999-01-10")
    assert "reason" not in erase(env)[1]
    booking(date=now.date().isoformat(), endsAt=r.iso(now + timedelta(hours=1)))
    assert "reason" not in erase(env)[1]
    assert stripe.calls == []
    booking(date=now.date().isoformat(), endsAt=r.iso(now + timedelta(hours=1)), leftAt=r.iso(now))
    assert erase(env)[1] is None


def test_a_fee_started_during_the_erasure_keeps_the_booking(env, guest, booking, stripe, monkeypatch):  # noqa: F811
    booking(status=r.NO_SHOW)

    def charged_meanwhile(method, path, params=None, **_):
        booking(status=r.NO_SHOW, payment={**FEE, "status": "pending"})
        return {"deleted": True}
    monkeypatch.setattr(stripe_client, "request", charged_meanwhile)
    assert erase(env)[1]["reason"] == "fee_open"
    assert row(guest)["customerEmail"] == ANNA["customerEmail"] and row(guest)["stripeCustomerId"] == "cus_1"


def test_too_little_time_left_is_reported(env, guest, booking, stripe):  # noqa: F811
    class Short:
        def get_remaining_time_in_millis(self):
            return 3000
    cards = env["fn"]._Cards(Short())
    assert cards.forget(row(guest)) == "stripe_unavailable" and stripe.calls == []


def test_the_hooks_get_the_bookings_and_run_before_they_are_anonymised(env, guest, monkeypatch):  # noqa: F811
    entitle(TENANT_A, "waitlist", "giftCards")
    seen = []

    def erase_hook(req):
        seen.append((sorted(req["reservationIds"]), "customerEmail" in guest["reservation"].get_item(
            Key={**KEY, "SK": "RESERVATION#2025-01-10#old"})["Item"]))
        return {"ok": True, "erased": {}, "kept": {}, "keptItems": [
            {"kind": "giftCard", "locationId": LOC_A, "status": "active", "date": "2027-01-01", "id": "c1", "x": 1}]}
    install_hook(monkeypatch, "gift-cards", "privacy.erase", erase_hook)
    body = call(env, "POST", "/privacy/guests/erase", {"email": "anna@example.se"})[1]
    assert seen == [(["next", "old"], True)]
    assert body["kept"][-1] == {"kind": "giftCard", "locationId": LOC_A, "status": "active", "date": "2027-01-01",
                                "id": "c1"}
