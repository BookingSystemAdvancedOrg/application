"""Privacy track, wave 2: pending
sign-ups can be turned down, account errors do not burn a campaign, future and
cancelled bookings are not visits, a dry run still protects charged bookings,
guest messages leave the history, phone-only erasure covers tickets, and a
deleted location's guest data stays reachable."""

import re
from datetime import date, datetime, timedelta, timezone

import pytest
from botocore.exceptions import ClientError

from shared import retention as r
from shared import marketing as m
from shared.features import events_tickets as et
from tenant_support import LOC_A, TENANT_A
from test_data_retention import NOW, PK as DR_PK, T, Context, env as dr_env, keys  # noqa: F401 - fixture
from test_events_tickets import env as tickets_env, sold  # noqa: F401 - fixture
from test_guest_privacy import call, env, guest  # noqa: F401 - fixtures
from test_marketing import (ORDER_TABLE, RES_TABLE, admin, body_of, booking, code_in, draft, env as mkt_env, load,
                            make_subscribers, outbox, save_offer, signup, stream, subscriber)  # noqa: F401
from test_tenant_purge import GONE, LOC_GONE, count, env as purge_env, seed_tenant, NOW as PURGE_NOW  # noqa: F401


# --- 102, 103, 105: welcome-offer links ------------------------------------------------------


def _link(public, method, kind, token):
    return public.handler({"routeKey": f"{method} /m/{kind}/{{token}}", "pathParameters": {"token": token},
                           "requestContext": {"http": {"method": method}}}, None)


def _signed_up(env):  # noqa: F811
    fn, public, sync = load("marketing"), load("marketing-public"), load("marketing-sync")
    save_offer(env, fn)
    signup(public)
    (mail,) = outbox(env)
    tokens = {kind: re.search(rf"/m/{kind}/([^\"<\s>]+)", mail["html"] + mail["listUnsubscribe"]).group(1)
              for kind in ("s", "u")}
    return public, sync, mail, tokens


def test_unsubscribing_a_pending_sign_up_sticks_when_the_code_is_used(mkt_env):  # noqa: F811
    public, sync, mail, tokens = _signed_up(mkt_env)
    assert "<form" in _link(public, "GET", "u", tokens["u"])["body"]
    assert _link(public, "POST", "u", tokens["u"])["statusCode"] == 200
    row = subscriber(mkt_env, "ny@example.se")
    assert row["status"] == "unsubscribed" and "pendingConsent" not in row
    paid = {"tenantId": TENANT_A, "locationId": LOC_A, "orderId": "o1", "paymentStatus": "paid",
            "totalAmount": 25500, "createdAt": "2026-10-19T10:00:00Z", "date": "2026-10-19",
            "customerEmail": "ny@example.se", "discount": {"code": code_in(mail), "amount": 4500}}
    sync.handler(stream(ORDER_TABLE, paid, {**paid, "paymentStatus": "processing"}), None)
    assert subscriber(mkt_env, "ny@example.se")["status"] == "unsubscribed"


def test_an_old_confirm_link_does_not_claim_success(mkt_env):  # noqa: F811
    public, _, _, tokens = _signed_up(mkt_env)
    _link(public, "POST", "s", tokens["s"])
    _link(public, "POST", "u", tokens["u"])
    for method in ("GET", "POST"):
        page = _link(public, method, "s", tokens["s"])["body"]
        assert "fungerar inte längre" in page and "<form" not in page and "Tack" not in page
    assert subscriber(mkt_env, "ny@example.se")["status"] == "unsubscribed"


def test_the_code_mail_refers_to_the_sign_up_already_made(mkt_env):  # noqa: F811
    _, _, mail, _ = _signed_up(mkt_env)
    assert "Du har anmält dig" in mail["text"] and "så bekräftas anmälan" in mail["text"]
    assert "Vill du också" not in mail["text"]


# --- 106: SES refusing everything -------------------------------------------------------------


@pytest.mark.parametrize("code", ["AccountSendingPausedException", "ConfigurationSetSendingPausedException",
                                  "ConfigurationSetDoesNotExist", "AccessDeniedException"])
def test_an_account_level_error_keeps_the_campaign(mkt_env, monkeypatch, code):  # noqa: F811
    from types import SimpleNamespace
    fn, sender = load("marketing"), load("marketing-send")
    make_subscribers(mkt_env, 2)
    _, cmp = draft(mkt_env, fn)
    admin(fn, "POST", f"/marketing/campaigns/{cmp['campaignId']}/send", {})

    def refused(**kwargs):
        raise ClientError({"Error": {"Code": code}}, "SendEmail")

    monkeypatch.setattr(sender.marketing_mail, "send", refused)
    sender.handler({"source": "schedule"}, SimpleNamespace(get_remaining_time_in_millis=lambda: 120000))
    item = mkt_env.table.get_item(Key={"PK": m.cmp_pk(TENANT_A), "SK": f"CMP#{cmp['campaignId']}"})["Item"]
    assert item["status"] == "sending"
    usage = mkt_env.table.get_item(Key={"PK": m.usage_pk(TENANT_A), "SK": f"MONTH#{m.month_key()}"}).get("Item")
    assert int((usage or {}).get("sent") or 0) == 0
    assert mkt_env.table.query(KeyConditionExpression="PK = :p", ExpressionAttributeValues={
        ":p": m.recipients_pk(TENANT_A, cmp["campaignId"])})["Items"] == []


# --- 107: a booking is not a visit until its day ----------------------------------------------


def _day(offset):
    return (datetime.now(timezone.utc).date() + timedelta(days=offset)).isoformat()


def test_a_cancelled_future_booking_leaves_the_last_visit_alone(mkt_env):  # noqa: F811
    sync = load("marketing-sync")
    old_visit = booking(reservationId="r0", date=_day(-400), status="arrived")
    sync.handler(stream(RES_TABLE, old_visit), None)
    ahead = booking(reservationId="r1", date=_day(60))
    sync.handler(stream(RES_TABLE, ahead), None)
    row = subscriber(mkt_env)
    assert row["lastVisit"] == _day(-400) and row["upcomingVisits"] == {f"{_day(60)}#r1"}
    today = date.fromisoformat(_day(0))
    lapsed, recent = {"type": "lapsed", "days": 90}, {"type": "recent", "days": 90}
    assert not m.in_audience(row, lapsed, today) and not m.in_audience(row, recent, today)
    # Once the day is here the booking counts.
    assert m.in_audience(row, recent, today + timedelta(days=61))
    moved = {**ahead, "date": _day(70)}
    sync.handler(stream(RES_TABLE, moved, old=ahead), None)
    assert subscriber(mkt_env)["upcomingVisits"] == {f"{_day(70)}#r1"}
    sync.handler(stream(RES_TABLE, {**moved, "status": "cancelled_no_charge"}, old=moved), None)
    row = subscriber(mkt_env)
    assert "upcomingVisits" not in row and row["lastVisit"] == _day(-400)
    assert m.in_audience(row, lapsed, today) and not m.in_audience(row, recent, today)


def test_a_booking_moved_to_another_date_leaves_no_visit_behind(mkt_env):  # noqa: F811
    sync = load("marketing-sync")
    sync.handler(stream(RES_TABLE, booking(date=_day(10), version=1)), None)
    sync.handler(stream(RES_TABLE, booking(reservationId="r2", date=_day(12), version=1)), None)
    # A new date is a new key: the stream has an INSERT without an old image.
    moved = booking(date=_day(20), version=2)
    sync.handler(stream(RES_TABLE, moved), None)
    assert subscriber(mkt_env)["upcomingVisits"] == {f"{_day(20)}#r1", f"{_day(12)}#r2"}
    sync.handler(stream(RES_TABLE, {**moved, "status": "cancelled_no_charge", "version": 3}, old=moved), None)
    row = subscriber(mkt_env)
    assert row["upcomingVisits"] == {f"{_day(12)}#r2"}  # the guest's other booking stays
    assert m.last_visit(row, _day(11)) is None


def test_a_visit_follows_the_guest_when_the_date_and_the_address_change_together(mkt_env):  # noqa: F811
    sync = load("marketing-sync")
    sync.handler(stream(RES_TABLE, booking(date=_day(10), version=1)), None)
    was = subscriber(mkt_env)
    assert was["upcomingVisits"] == {f"{_day(10)}#r1"}
    m.upsert_subscriber(mkt_env.table, tenant_id=TENANT_A, restaurant="A", email="ny@example.se", name="Ny",
                        source="booking")
    # As mark-arrived writes it: a new row, which names the old subscriber by its hash only.
    moved = booking(date=_day(20), version=2, customerEmail="ny@example.se",
                    **{m.MOVED_FROM: m.subscriber_id(TENANT_A, was["email"])})
    sync.handler(stream(RES_TABLE, moved), None)
    assert "upcomingVisits" not in subscriber(mkt_env)
    assert subscriber(mkt_env, "ny@example.se")["upcomingVisits"] == {f"{_day(20)}#r1"}


def test_anonymising_a_past_booking_keeps_the_visit(mkt_env):  # noqa: F811
    sync = load("marketing-sync")
    today = booking(date=_day(0))
    sync.handler(stream(RES_TABLE, today), None)
    anonymised = {k: v for k, v in today.items() if k != "customerEmail"}
    sync.handler(stream(RES_TABLE, anonymised, old=today), None)
    assert subscriber(mkt_env)["upcomingVisits"] == {f"{_day(0)}#r1"}


def test_an_old_future_last_visit_is_not_recent():
    row = {"status": "subscribed", "lastVisit": "2027-06-01"}
    today = date(2027, 1, 1)
    assert not m.in_audience(row, {"type": "recent", "days": 30}, today)
    assert not m.in_audience(row, {"type": "lapsed", "days": 30}, today)


# --- 108: a dry run still protects charged bookings -------------------------------------------


def test_dry_run_extends_a_charged_booking_that_is_due_to_be_anonymised(dr_env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("DRY_RUN", "true")
    t = dr_env["t"]["reservation"]
    key = {"PK": DR_PK, "SK": "RESERVATION#2025-01-10#fee-old"}
    t.update_item(Key=key, UpdateExpression="SET #t = :t", ExpressionAttributeNames={"#t": "ttl"},
                  ExpressionAttributeValues={":t": 1})
    dr_env["app"].handler({}, Context())
    row = t.get_item(Key=key)["Item"]
    assert int(row["ttl"]) == r.accounting_ttl(date(2025, 1, 10), 7) and row["customerEmail"] == "anna@example.se"
    assert t.get_item(Key={"PK": DR_PK, "SK": "RID#fee-old"})["Item"]["ttl"] == row["ttl"]


# --- 110: the guest's own messages ------------------------------------------------------------


def _messages(catering, history, pk, rid):
    catering.update_item(Key={"PK": pk, "SK": f"REQUEST#{rid}"},
                         UpdateExpression="SET changeMessage = :m, rejectReason = :m",
                         ExpressionAttributeValues={":m": "Ring Anna 070-123"})
    for i, (action, by, field) in enumerate((("change_requested", "guest", "message"),
                                             ("rejected", "guest", "reason"), ("signed", "guest", "ip"))):
        history.put_item(Item={"PK": f"REQUEST#{rid}", "SK": f"AUDIT#2025-01-0{i + 1}", "action": action, "by": by,
                               field: "Ring Anna 070-123" if field != "ip" else "1.2.3.4"})


def _assert_stripped(catering, history, pk, rid):
    row = catering.get_item(Key={"PK": pk, "SK": f"REQUEST#{rid}"})["Item"]
    assert "changeMessage" not in row and "rejectReason" not in row and row["guestTextAnonymisedAt"]
    events = history.query(KeyConditionExpression="PK = :p",
                           ExpressionAttributeValues={":p": f"REQUEST#{rid}"})["Items"]
    assert "Anna" not in str(events) and any(e.get("ip") == "1.2.3.4" for e in events)


def test_retention_strips_messages_from_rows_already_marked(dr_env):  # noqa: F811
    t = dr_env["t"]
    t["catering"].put_item(Item={"PK": DR_PK, "SK": "REQUEST#erased", "requestId": "erased", "status": "closed",
                                 "deliveryDate": "2026-09-01", "anonymisedAt": "x", "offersAnonymisedAt": "x"})
    _messages(t["catering"], t["history"], DR_PK, "erased")
    dr_env["app"].handler({}, Context())
    _assert_stripped(t["catering"], t["history"], DR_PK, "erased")


def test_erasure_strips_the_guests_messages(env, guest):  # noqa: F811
    from test_guest_privacy_signature_evidence import PK, signed_with_bankid
    signed_with_bankid(guest)
    _messages(guest["catering"], guest["history"], PK, "q1")
    assert call(env, "POST", "/privacy/guests/erase", {"email": "anna@example.se"})[0] == 200
    _assert_stripped(guest["catering"], guest["history"], PK, "q1")


# --- 112: phone only --------------------------------------------------------------------------


def test_ticket_orders_are_found_by_phone_alone(tickets_env):  # noqa: F811
    sold(tickets_env)
    key = et.order_key(TENANT_A, "01ORDERAAAAAAAAAAAAAAAAAAA")
    tickets_env.table.update_item(Key=key, UpdateExpression="SET buyerPhone = :p",
                                  ExpressionAttributeValues={":p": "070-123 45 67"})
    hook = {"tenantId": TENANT_A, "phone": "+46701234567"}
    export = tickets_env.api.handler({"hook": "privacy.export", **hook})
    assert [i["kind"] for i in export["items"]] == ["ticket_order"]
    tickets_env.clock.value += timedelta(days=60)  # the event is over
    erased = tickets_env.api.handler({"hook": "privacy.erase", **hook})
    assert erased["erased"]["ticketOrders"] == 1
    order = tickets_env.table.get_item(Key=key)["Item"]
    assert not {"buyerName", "buyerEmail", "buyerPhone"} & set(order)


# --- 132: a deleted location ------------------------------------------------------------------


def _delete_location_row(table, tenant_id, location_id):
    table.delete_item(Key={"PK": f"TENANT#{tenant_id}", "SK": f"LOCATION#{location_id}"})
    table.put_item(Item={"PK": f"TENANT#{tenant_id}", "SK": f"DELETEDLOCATION#{location_id}", "deletedAt": "x"})


def test_retention_reaches_a_deleted_location(dr_env):  # noqa: F811
    _delete_location_row(dr_env["t"]["location"], T, "loc-1")
    dr_env["app"].handler({}, Context())
    assert "ORDER#2025-06-01#failed-old" not in keys(dr_env["t"]["order"])


def test_erasure_reaches_a_deleted_location(env, guest):  # noqa: F811
    from test_guest_privacy_signature_evidence import PK, signed_with_bankid
    signed_with_bankid(guest)
    import boto3
    table = boto3.resource("dynamodb", region_name="eu-north-1").Table("test-location")
    _delete_location_row(table, TENANT_A, LOC_A)
    status, body = call(env, "POST", "/privacy/guests/erase", {"email": "anna@example.se"})
    assert status == 200 and body["anonymised"] >= 1
    assert guest["catering"].get_item(Key={"PK": PK, "SK": "REQUEST#q1"})["Item"]["customerName"] == "Anonymiserad"


def test_purge_reaches_a_deleted_location(purge_env):  # noqa: F811
    seed_tenant(purge_env, GONE, LOC_GONE, status="offboarded", purge_at=PURGE_NOW - timedelta(minutes=1),
                slug="gone")
    t = purge_env["t"]
    _delete_location_row(t["location"], GONE, LOC_GONE)
    assert purge_env["app"].handler({}, Context())["purged"] == [GONE]
    assert count(t["test-order"], f"LOCATION#{LOC_GONE}") == 0
    assert count(t["test-reservation"], f"LOCATION#{LOC_GONE}") == 0
    assert count(t["location"], f"TENANT#{GONE}") == 0
