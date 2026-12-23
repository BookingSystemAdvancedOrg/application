"""Retried bookings from a hold, the fees of a held change, and the retention
of a charged fee."""

from datetime import timedelta

from shared import retention, stripe_client
from test_guarantee import START, confirmed_booking, g, staff_status, stored  # noqa: F401
from test_guest_change import _policy, booked, confirm, item_of, pick
from test_reservations import body_of, env  # noqa: F401
from test_table_holds import book_held, hold, later


def test_a_retry_after_a_lost_answer_gets_the_booking_again(env):
    held = body_of(hold(env))
    first = body_of(book_held(env, held))
    history = len(stored(env, held["holdId"])["history"])

    again = book_held(env, held)

    assert again["statusCode"] == 201, again
    assert body_of(again) == first
    assert len(stored(env, held["holdId"])["history"]) == history
    other = book_held(env, held, email="bo@example.se")
    assert other["statusCode"] == 409


def test_a_retry_of_a_card_booking_gets_the_card_step_again(g, monkeypatch):
    held = body_of(hold(g))
    g["stripe"].rid = held["holdId"]
    g["stripe"].setup_status = "requires_payment_method"
    first = body_of(book_held(g, held))
    fake = g["stripe"]

    def with_secret(method, path, params=None, **kw):  # Stripe answers a retrieve with it
        out = fake(method, path, params, **kw)
        return {**out, "client_secret": "seti_1_secret_abc"} if path.startswith("/v1/setup_intents/") else out

    monkeypatch.setattr(stripe_client, "request", with_secret)
    again = book_held(g, held)
    assert again["statusCode"] == 201, again
    body = body_of(again)
    assert body["status"] == "pending" and body["setup"] == first["setup"]
    later(g, 16)
    assert book_held(g, held)["statusCode"] == 409  # ran out: not a booking any more


def _held_change(g):
    _policy(g)
    rid, token = booked(g, party=3)
    _, held = pick(g, rid, token, partySize=4)
    g["stripe"].rid = held["holdId"]
    g["stripe"].setup_status = "requires_payment_method"
    assert confirm(g, rid, token, held["holdId"])[0]["statusCode"] == 202
    g["stripe"].setup_status = "succeeded"
    return rid, token, held


def test_the_fees_shown_at_the_hold_are_the_ones_bound(g):
    rid, token, held = _held_change(g)
    _policy(g, noShowFeePerPerson=999)
    response, _ = confirm(g, rid, token, held["holdId"])
    assert response["statusCode"] == 200, response
    assert item_of(g, rid)["guarantee"]["noShowFee"] == 80000


def test_a_policy_turned_off_after_the_hold_still_confirms(g):
    rid, token, held = _held_change(g)
    _policy(g, enabled=False)
    response, _ = confirm(g, rid, token, held["holdId"])
    assert response["statusCode"] == 200, response


def test_a_charged_fee_keeps_the_booking_for_the_accounting_period(g):
    rid, _ = confirmed_booking(g)
    g["clock"].value = START + timedelta(minutes=30)
    assert body_of(staff_status(g, rid, "no_show"))["status"] == "no_show_charged"
    item = stored(g, rid)
    expected = retention.accounting_ttl(retention.parse_day(item["date"]), 7)
    assert item["ttl"] == expected
    table = g["res"].Table("test-reservation")
    pointer = table.get_item(Key={"PK": item["PK"], "SK": f"RID#{rid}"})["Item"]
    assert pointer["ttl"] == expected
