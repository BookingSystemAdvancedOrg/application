"""POST .../reservations/manual with requestId: the same post again (a lost
answer, a double click) gives the booking the first one made."""


import pytest

from shared import reservations as shared_r
from test_guarantee import g  # noqa: F401
from test_phone_guarantee_link import gc  # noqa: F401
from test_reservations import RESERVATION_TABLE, body_of, env, set_status, staff_booking, stored_item  # noqa: F401
from test_staff_guarantee_sms import checkout_rid, gs, sms_book  # noqa: F401

REQUEST = "a1" * 16


def rows(env, prefix):
    return [x for x in env["res"].Table(RESERVATION_TABLE).scan()["Items"] if x["SK"].startswith(prefix)]


def test_the_same_post_again_is_the_same_booking_and_one_notice(env):
    first = staff_booking(env, requestId=REQUEST)
    assert first["statusCode"] == 201, first
    rid = body_of(first)["reservationId"]
    stored = stored_item(env, rid)
    again = staff_booking(env, requestId=REQUEST)
    assert again["statusCode"] == 201 and body_of(again)["reservationId"] == rid
    assert len(rows(env, "RESERVATION#")) == 1 and stored_item(env, rid) == stored  # the same one notice
    row = rows(env, "REQUEST#")[0]
    assert row["SK"] == f"REQUEST#{REQUEST}" and row["reservationId"] == rid and "Per" not in str(row)
    assert int(row["ttl"]) == int((shared_r.now_utc() + env["m"]["create"].REQUEST_TTL).timestamp())


def test_a_replay_shows_the_booking_as_it_is_now(env):
    rid = body_of(staff_booking(env, requestId=REQUEST))["reservationId"]
    set_status(env, rid, "cancelled")
    assert body_of(staff_booking(env, requestId=REQUEST))["status"] == "cancelled_by_restaurant"


def test_another_body_with_the_same_id_is_refused(env):
    staff_booking(env, requestId=REQUEST)
    other = staff_booking(env, requestId=REQUEST, tableIds=["table-c"])
    assert other["statusCode"] == 409 and body_of(other)["error"] == "request_reused"
    assert len(rows(env, "RESERVATION#")) == 1


def test_without_or_with_a_new_id_it_is_a_new_booking(env):
    staff_booking(env, requestId=REQUEST)
    assert body_of(staff_booking(env))["error"] == "table_taken"
    assert body_of(staff_booking(env, requestId="b2" * 16))["error"] == "table_taken"
    assert staff_booking(env, requestId="b2" * 16, tableIds=["table-c"])["statusCode"] == 201


@pytest.mark.parametrize("value", ["", "x" * 32, "A1" * 16, "a1" * 15, 7])
def test_the_id_is_32_hex(env, value):
    assert staff_booking(env, requestId=value)["statusCode"] == 400


def test_two_posts_at_once_make_one_booking(env, monkeypatch):
    """The second post is past the lookup when the first one commits."""
    create = env["m"]["create"]
    real, answers = create._checked_slot, []

    def other_first(*args, **kwargs):
        if not answers:
            answers.append(None)
            answers[0] = staff_booking(env, requestId=REQUEST)
        return real(*args, **kwargs)

    monkeypatch.setattr(create, "_checked_slot", other_first)
    second = staff_booking(env, requestId=REQUEST)
    assert answers[0]["statusCode"] == second["statusCode"] == 201
    assert body_of(answers[0])["reservationId"] == body_of(second)["reservationId"]
    assert len(rows(env, "RESERVATION#")) == 1


def test_two_posts_racing_into_the_transaction_make_one_booking(env, monkeypatch):
    real, answers = shared_r.transact, []

    def other_first(items):
        if not answers:
            answers.append(None)
            answers[0] = staff_booking(env, requestId=REQUEST)
        return real(items)

    monkeypatch.setattr(shared_r, "transact", other_first)
    second = staff_booking(env, requestId=REQUEST)
    assert body_of(answers[0])["reservationId"] == body_of(second)["reservationId"]
    assert len(rows(env, "RESERVATION#")) == 1


def test_the_first_post_still_being_written_is_waited_for(env, monkeypatch):
    """DynamoDB refuses the second transaction while the first is in flight:
    its booking is there a moment later, never a table_taken for staff's own booking."""
    create, answers = env["m"]["create"], []
    real = create._book

    def refused(*args, **kwargs):
        raise shared_r.Conflict("table_taken")

    def commits_now(seconds):
        monkeypatch.setattr(create, "_book", real)
        answers.append(staff_booking(env, requestId=REQUEST))

    monkeypatch.setattr(create, "_book", refused)
    monkeypatch.setattr(create.time, "sleep", commits_now)
    second = staff_booking(env, requestId=REQUEST)
    assert second["statusCode"] == 201
    assert body_of(second)["reservationId"] == body_of(answers[0])["reservationId"]


def test_a_replay_sends_no_second_card_link(gs):
    first = sms_book(gs, requestId=REQUEST)[1]
    assert first["status"] == "pending"
    again = sms_book(gs, requestId=REQUEST)[1]
    assert again["reservationId"] == first["reservationId"] and again["guaranteeLink"]["sends"] == 1
    assert "url" not in again["guaranteeLink"]
    assert len(gs["lambda"].calls) == 1 and checkout_rid(gs) == first["reservationId"]


def test_the_id_is_free_again_when_the_card_link_did_not_go_out(gs):
    gs["lambda"].mode = "dropped"
    assert sms_book(gs, requestId=REQUEST)[0]["statusCode"] == 502
    assert rows(gs, "REQUEST#") == []
    gs["lambda"].mode = "sent"
    response, body = sms_book(gs, requestId=REQUEST)
    assert response["statusCode"] == 201 and body["status"] == "pending"
