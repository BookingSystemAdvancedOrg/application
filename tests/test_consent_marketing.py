"""Marketing and the consent log: every send checks the latest consent; the
withdrawal page, the unsubscribe link and spam complaints write withdrawal
records; transactional mail is never touched."""

from types import SimpleNamespace

import boto3
import pytest

from shared import consent
from tenant_support import REGION, TENANT_A
from test_consent import consent_table
from test_marketing import (LOC_A, ORDER_TABLE, admin, booking, code_in, draft, env, load, make_subscribers,  # noqa: F401
                            outbox, save_offer, signup, stream, subscriber)

CTX = SimpleNamespace(get_remaining_time_in_millis=lambda: 120000)


@pytest.fixture
def log(env, monkeypatch):  # noqa: F811 - env is the marketing fixture
    monkeypatch.setenv("CONSENT_TABLE_NAME", "test-consent")
    return consent_table(boto3.resource("dynamodb", region_name=REGION))


def granted(log, *emails):
    for email in emails:
        consent.grant(log, tenant_id=TENANT_A, restaurant="Bistro Linnea", version=consent.CURRENT,
                      channels=["email"], email=email, source="booking")


def run_campaign(env):  # noqa: F811
    fn, sender = load("marketing"), load("marketing-send")
    _, cmp = draft(env, fn)
    admin(fn, "POST", f"/marketing/campaigns/{cmp['campaignId']}/send", {})
    sender.handler({"source": "schedule"}, CTX)
    return sorted(mail["to"] for mail in outbox(env))


def test_send_needs_a_current_grant_in_the_log(env, log):  # noqa: F811
    make_subscribers(env, 3)
    granted(log, "guest0@example.se", "guest1@example.se")
    consent.withdraw(log, tenant_id=TENANT_A, channel="email", identifier="guest1@example.se", source="admin")
    # guest2 is subscribed in the list but has no consent record: not sent
    assert run_campaign(env) == ["guest0@example.se"]


def withdraw_page(method, token):
    public = load("marketing-public")
    return public.handler({"routeKey": f"{method} /m/w/{{token}}", "pathParameters": {"token": token}}, None)


def test_withdrawal_page_shows_a_button_and_withdraws_on_post(env, log):  # noqa: F811
    make_subscribers(env, 1)
    consent.grant(log, tenant_id=TENANT_A, restaurant="Bistro Linnea", version=consent.CURRENT,
                  channels=["email", "sms"], email="guest0@example.se", phone="+46701234567", source="booking")
    url = consent.withdraw_link("https://x/api", TENANT_A, email="guest0@example.se", phone="+46701234567")
    token = url.rsplit("/", 1)[1]
    page = withdraw_page("GET", token)
    assert page["statusCode"] == 200 and "<form method='post'>" in page["body"]
    assert "e-post och sms" in page["body"] and "Bistro Linnea" in page["body"]
    assert consent.may_send(log, TENANT_A, "email", "guest0@example.se")  # GET alone changes nothing
    done = withdraw_page("POST", token)
    assert done["statusCode"] == 200 and "återkallat" in done["body"]
    assert not consent.may_send(log, TENANT_A, "email", "guest0@example.se")
    assert not consent.may_send(log, TENANT_A, "sms", "+46701234567")
    sid = consent.subject(TENANT_A, "email", "guest0@example.se")
    assert [r["action"] for r in consent.history(log, TENANT_A, sid)] == ["withdraw", "grant"]
    assert subscriber(env, "guest0@example.se")["status"] == "unsubscribed"
    again = withdraw_page("GET", token)
    assert "Du får inga erbjudanden" in again["body"]


def test_withdrawal_page_rejects_bad_links(env, log):  # noqa: F811
    assert withdraw_page("GET", "nonsense")["statusCode"] == 404


def test_unsubscribe_link_is_logged_as_a_withdrawal(env, log):  # noqa: F811
    make_subscribers(env, 1)
    granted(log, "guest0@example.se")
    from shared import marketing as m
    token = m.sign({"k": "u", "t": TENANT_A, "s": m.subscriber_id(TENANT_A, "guest0@example.se"), "c": "x"})
    load("marketing-public").handler({"routeKey": "POST /m/u/{token}", "pathParameters": {"token": token}}, None)
    assert not consent.may_send(log, TENANT_A, "email", "guest0@example.se")
    (latest,) = consent.history(log, TENANT_A, consent.subject(TENANT_A, "email", "guest0@example.se"), limit=1)
    assert latest["source"] == "unsubscribe_link"


def test_spam_complaint_is_a_withdrawal(env, log):  # noqa: F811
    make_subscribers(env, 1)
    granted(log, "guest0@example.se")
    from shared import marketing as m
    sid = m.subscriber_id(TENANT_A, "guest0@example.se")
    env.table.put_item(Item={"PK": "MSG#abc", "SK": "MSG", "tenantId": TENANT_A, "campaignId": "c1",
                             "subscriberId": sid})
    load("marketing-sync").handler({"source": "aws.ses", "detail": {"eventType": "Complaint",
                                                                    "mail": {"messageId": "abc"}}}, None)
    assert not consent.may_send(log, TENANT_A, "email", "guest0@example.se")


def test_failed_withdrawal_keeps_the_subscriber_and_answers_503(env, log, monkeypatch):  # noqa: F811
    """A withdrawal that cannot be logged must not leave the row unsubscribed
    while the log still says granted: the guest presses the link again."""
    from botocore.exceptions import ClientError
    from shared import marketing as m
    make_subscribers(env, 1)
    granted(log, "guest0@example.se")
    public = load("marketing-public")

    def boom(*args, **kwargs):
        raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "PutItem")

    monkeypatch.setattr(public.consent, "withdraw", boom)
    token = m.sign({"k": "u", "t": TENANT_A, "s": m.subscriber_id(TENANT_A, "guest0@example.se"), "c": "x"})
    out = public.handler({"routeKey": "POST /m/u/{token}", "pathParameters": {"token": token}}, None)
    assert out["statusCode"] == 503
    assert subscriber(env, "guest0@example.se")["status"] == "subscribed"
    assert consent.may_send(log, TENANT_A, "email", "guest0@example.se")


def test_failed_unsubscribe_withdrawal_shows_a_swedish_page_with_a_step(env, log, monkeypatch):  # noqa: F811
    from botocore.exceptions import ClientError
    from shared import marketing as m
    make_subscribers(env, 1)
    granted(log, "guest0@example.se")
    public = load("marketing-public")

    def boom(*args, **kwargs):
        raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "PutItem")

    monkeypatch.setattr(public.consent, "withdraw", boom)
    token = m.sign({"k": "u", "t": TENANT_A, "s": m.subscriber_id(TENANT_A, "guest0@example.se"), "c": "x"})
    out = public.handler({"routeKey": "POST /m/u/{token}", "pathParameters": {"token": token}}, None)
    assert out["statusCode"] == 503 and out["headers"]["Content-Type"].startswith("text/html")
    assert "<h1>Något gick fel</h1>" in out["body"]
    assert "Tryck på länken i mejlet igen om en stund." in out["body"]
    assert "error" not in out["body"].lower().replace("<", "")


def test_redelivered_order_record_writes_a_grant_the_first_attempt_lost(env, log, monkeypatch):  # noqa: F811
    """The row flips to subscribed on the first attempt, so the grant must not
    depend on that update's result: the redelivered record writes it."""
    from botocore.exceptions import ClientError
    fn, public, sync = load("marketing"), load("marketing-public"), load("marketing-sync")
    save_offer(env, fn)
    signup(public)
    code = code_in(outbox(env)[-1])
    paid = {"tenantId": TENANT_A, "locationId": LOC_A, "orderId": "o1", "paymentStatus": "paid",
            "totalAmount": 25500, "createdAt": "2026-10-19T10:00:00Z", "timezone": "Europe/Stockholm",
            "date": "2026-10-19", "customerEmail": "ny@example.se", "customerName": "Nils Ny",
            "discount": {"code": code, "percent": 15, "amount": 4500, "subtotal": 30000}}
    record = stream(ORDER_TABLE, paid, {**paid, "paymentStatus": "processing"})
    real = consent.grant
    calls = []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "PutItem")
        return real(*args, **kwargs)

    monkeypatch.setattr(consent, "grant", flaky)
    assert sync.handler(record, None) == {"batchItemFailures": [{"itemIdentifier": "1"}]}
    assert subscriber(env, "ny@example.se")["status"] == "subscribed"
    assert not consent.may_send(log, TENANT_A, "email", "ny@example.se")
    assert sync.handler(record, None) == {"batchItemFailures": []}
    assert consent.may_send(log, TENANT_A, "email", "ny@example.se")
