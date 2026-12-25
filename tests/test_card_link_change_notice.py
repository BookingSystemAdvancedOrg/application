"""An edit that leaves the change SMS to the card link text puts the SMS back
when the card link does not go out."""

from datetime import date, timedelta

import pytest

from shared import guarantee as shared_guarantee
from shared import marketing, sms_quota
from shared import tenant as shared_tenant
from test_card_link import cl, edit, env, g, grown, no_card_booking  # noqa: F401
from test_guarantee import stored
from test_reservations import TENANT_A, body_of
from tenant_support import LOC_A, TENANT_TABLE


def set_sms(cl, on):
    cl["res"].Table(TENANT_TABLE).update_item(
        Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"}, UpdateExpression="SET notifications = :n",
        ExpressionAttributeValues={":n": {"sms": on}})
    shared_tenant.reset_caches()


@pytest.mark.parametrize("mode, rewritten", [("function_error", True), ("timeout", False)])
def test_a_phone_only_guest_when_the_card_link_sms_fails(cl, mode, rewritten):
    cl["lambda"].mode = mode
    rid = no_card_booking(cl, party=3, minPartySize=4)
    cl["res"].Table("test-reservation").update_item(
        Key={k: stored(cl, rid)[k] for k in ("PK", "SK")}, UpdateExpression="REMOVE customerEmail")
    body = body_of(edit(cl, rid, {"partySize": 4}))
    notice = stored(cl, rid)["notice"]
    assert notice["type"] == "changed"
    assert ("smsBy" not in notice) is rewritten
    assert body["partyChange"]["notified"] is rewritten


def test_stripe_down_sends_the_change_sms(cl, monkeypatch):
    rid = no_card_booking(cl, party=3, minPartySize=4)
    cl["res"].Table("test-reservation").update_item(
        Key={k: stored(cl, rid)[k] for k in ("PK", "SK")}, UpdateExpression="REMOVE customerEmail")

    def down(*args, **kwargs):
        raise shared_guarantee.stripe.StripeUnavailable("down")

    monkeypatch.setattr(shared_guarantee.stripe, "request", down)
    body = body_of(edit(cl, rid, {"partySize": 4}))
    assert body["partyChange"]["cardLinkSkipped"] == "payment_unavailable"
    assert body["partyChange"]["notified"] is True and "smsBy" not in stored(cl, rid)["notice"]


def test_with_an_email_the_first_notice_stands(cl):
    cl["lambda"].mode = "function_error"
    rid, body = grown(cl)
    assert stored(cl, rid)["notice"]["smsBy"] == "card_link"  # no second notice, no second e-mail
    assert body["partyChange"]["notified"] is True


@pytest.mark.parametrize("sms, email, told", [(False, False, False), (True, False, True), (False, True, True)])
def test_without_a_card_link_the_guest_is_told_only_by_email_or_sms(cl, monkeypatch, sms, email, told):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    set_sms(cl, sms)
    rid = no_card_booking(cl, party=2, minPartySize=9)
    if not email:
        cl["res"].Table("test-reservation").update_item(
            Key={k: stored(cl, rid)[k] for k in ("PK", "SK")}, UpdateExpression="REMOVE customerEmail")
    body = body_of(edit(cl, rid, {"partySize": 3, "startTime": "20:00"}))
    assert body["partyChange"]["notified"] is told and cl["lambda"].calls == []


def test_a_card_link_text_tells_the_guest_with_sms_off(cl, monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    set_sms(cl, False)
    rid = no_card_booking(cl, party=3, minPartySize=4)
    cl["res"].Table("test-reservation").update_item(
        Key={k: stored(cl, rid)[k] for k in ("PK", "SK")}, UpdateExpression="REMOVE customerEmail")
    body = body_of(edit(cl, rid, {"partySize": 4}))
    assert body["partyChange"]["cardLinkSent"] is True and body["partyChange"]["notified"] is True


def test_a_card_link_text_sent_again_tells_the_guest_with_sms_off(cl, monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    set_sms(cl, False)
    rid = no_card_booking(cl, party=2, minPartySize=3)
    cl["res"].Table("test-reservation").update_item(
        Key={k: stored(cl, rid)[k] for k in ("PK", "SK")}, UpdateExpression="REMOVE customerEmail")
    edit(cl, rid, {"partySize": 3})
    body = body_of(edit(cl, rid, {"partySize": 4, "sendCardLink": True}))
    assert body["partyChange"]["cardLinkSent"] is True and body["partyChange"]["notified"] is True


@pytest.mark.parametrize("sms, told", [(False, False), (True, True)])
def test_outside_dev_the_guest_is_told_only_when_sms_is_on(cl, monkeypatch, sms, told):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    set_sms(cl, sms)
    cl["lambda"].mode = "function_error"
    rid = no_card_booking(cl, party=3, minPartySize=4)
    cl["res"].Table("test-reservation").update_item(
        Key={k: stored(cl, rid)[k] for k in ("PK", "SK")}, UpdateExpression="REMOVE customerEmail")
    body = body_of(edit(cl, rid, {"partySize": 4}))
    assert body["partyChange"]["notified"] is told
    assert ("smsBy" not in stored(cl, rid)["notice"]) is told


@pytest.mark.parametrize("phone, room, told", [
    ("+46701234567", True, True), ("+46812345678", True, False), ("+491701234567", True, False),
    ("+46700000000", True, False), ("+46701234567", False, False)])
def test_told_by_sms_only_when_one_can_really_be_sent(cl, monkeypatch, phone, room, told):
    set_sms(cl, True)
    monkeypatch.setattr(sms_quota, "has_room", lambda tenant_row: room)
    rid = no_card_booking(cl, party=2, minPartySize=9)
    cl["res"].Table("test-reservation").update_item(
        Key={k: stored(cl, rid)[k] for k in ("PK", "SK")}, UpdateExpression="SET customerPhone = :p REMOVE customerEmail",
        ExpressionAttributeValues={":p": phone})
    assert body_of(edit(cl, rid, {"partySize": 3}))["partyChange"]["notified"] is told


def test_a_new_date_and_address_names_the_old_subscriber_by_hash(cl):
    rid = no_card_booking(cl, party=2, minPartySize=9)
    old = stored(cl, rid)["customerEmail"]
    day = (date.fromisoformat(stored(cl, rid)["date"]) + timedelta(days=1)).isoformat()
    assert edit(cl, rid, {"date": day, "email": "ny@example.se"})["statusCode"] == 200
    def moved():
        return cl["res"].Table("test-reservation").get_item(
            Key={"PK": f"LOCATION#{LOC_A}", "SK": f"RESERVATION#{day}#{rid}"})["Item"]

    item = moved()
    assert item[marketing.MOVED_FROM] == marketing.subscriber_id(TENANT_A, old) and old not in str(item)
    assert edit(cl, rid, {"notes": "Fönster"})["statusCode"] == 200
    assert marketing.MOVED_FROM not in moved()
