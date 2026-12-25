"""notification: the restaurant's SMS allowance (smsPerMonth, shared/sms_quota.py).
Over it the SMS is not sent and the guest gets the message by e-mail."""

import json

import boto3
import pytest

from tenant_support import LOC_A, REGION, TENANT_A
from test_notification import FakeClient, _outbox, _saved, booking, env, record, run  # env: fixture
from shared import sms_quota

FIN = "test-finance"
MONTH = sms_quota.month_key()
ROW = {"PK": f"TENANT#{TENANT_A}", "SK": f"SMSMONTH#{MONTH}"}
SMS = {"version": 1, "kind": "waitlist.offered", "tenantId": TENANT_A, "locationId": LOC_A, "channel": "sms",
       "to": "+46701234567", "text": "Ditt bord är klart.", "replyTo": "location"}


@pytest.fixture
def fin(env, monkeypatch):
    monkeypatch.setenv("FINANCE_TABLE_NAME", FIN)
    boto3.client("dynamodb", region_name=REGION).create_table(
        TableName=FIN, BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"}, {"AttributeName": "SK", "AttributeType": "S"}])
    return boto3.resource("dynamodb", region_name=REGION).Table(FIN)


def _used(fin, used):
    fin.put_item(Item={**ROW, "used": used})


def _row(fin):
    return fin.get_item(Key=ROW).get("Item") or {}


def test_a_booking_sms_is_counted(env, fin):
    module, ses, sns = env
    run(module, record(booking()))
    assert len(sns.calls) == 1 and _row(fin)["used"] == 1


def test_the_last_sms_goes_and_the_next_booking_only_gets_the_email(env, fin):
    module, ses, sns = env
    _used(fin, 299)
    run(module, record(booking()))
    assert len(sns.calls) == 1 and _row(fin)["used"] == 300
    guest_mails = len(ses.calls)
    run(module, record(booking(notice={"id": "m" * 32, "type": "confirmed", "at": booking()["notice"]["at"]})))
    assert len(sns.calls) == 1  # no more SMS
    assert len(ses.calls) > guest_mails  # the guest e-mail (and the restaurant's) still went
    assert _row(fin)["used"] == 300 and _row(fin)["fellBack"] == 1


def test_over_the_limit_the_guest_email_carries_the_message_and_no_second_email_is_sent(env, fin):
    module, ses, sns = env
    _used(fin, 300)
    assert run(module, record(booking())) == {"batchItemFailures": []}
    assert sns.calls == []
    to_guest = [c for c in ses.calls if c["Destination"]["ToAddresses"] == ["anna@example.se"]]
    assert len(to_guest) == 1
    assert _row(fin)["fellBack"] == 1


def test_over_the_limit_without_an_email_nothing_is_sent_to_the_guest(env, fin, caplog):
    module, ses, sns = env
    caplog.set_level("INFO")
    _used(fin, 300)
    run(module, record(booking(customerEmail=None)))
    assert sns.calls == []
    assert [c for c in ses.calls if c["Destination"]["ToAddresses"] == ["anna@example.se"]] == []
    assert _row(fin)["fellBack"] == 1
    assert "used_up" in caplog.text and "+46701234567" not in caplog.text


def test_a_failed_publish_gives_the_slot_back(env, fin):
    module, ses, sns = env
    sns.fail = ["ThrottlingException"]
    result = run(module, record(booking(customerEmail=None)))
    assert result["batchItemFailures"]  # retried
    assert _row(fin).get("used", 0) == 0


def test_a_message_held_in_the_dev_outbox_uses_none_of_the_allowance(env, fin, monkeypatch):
    module, _, sns = env
    _outbox(monkeypatch)
    _used(fin, 300)  # used up, but a fiction number is texted to nobody
    assert module.handler({"notice": {**SMS, "to": "+46701740610"}}, None) == {"status": "sent"}
    assert sns.calls == [] and _row(fin)["used"] == 300


def test_direct_notice_counts_and_over_the_limit_goes_by_email_when_it_has_an_address(env, fin):
    module, ses, sns = env
    assert module.handler({"notice": SMS}, None) == {"status": "sent"}
    assert len(sns.calls) == 1 and _row(fin)["used"] == 1
    _used(fin, 300)
    out = module.handler({"notice": {**SMS, "fallbackEmail": "anna@gmail.com"}}, None)
    assert out == {"status": "sent", "via": "email"}
    assert len(sns.calls) == 1
    (mail,) = ses.calls
    assert mail["Destination"]["ToAddresses"] == ["anna@gmail.com"] and mail["Message"]["Subject"]["Data"] == \
        "Meddelande från Roma Södermalm"
    assert mail["Message"]["Body"]["Text"]["Data"] == "Ditt bord är klart." and mail["ReplyToAddresses"] == ["soder@roma.se"]
    assert _row(fin)["fellBack"] == 1


def test_direct_notice_over_the_limit_without_an_address_is_dropped(env, fin):
    module, ses, sns = env
    _used(fin, 300)
    assert module.handler({"notice": SMS}, None) == {"status": "dropped", "reason": "sms_limit"}
    assert sns.calls == [] and ses.calls == []
    # a bad fallback address never stops the SMS from being counted and refused cleanly
    assert module.handler({"notice": {**SMS, "fallbackEmail": "not-an-address"}}, None)["status"] == "dropped"


def test_a_limit_of_zero_sends_no_sms_at_all(env, fin):
    from shared import tenant as shared_tenant
    module, ses, sns = env
    boto3.resource("dynamodb", region_name=REGION).Table("test-tenant").update_item(
        Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"},
        UpdateExpression="SET entitlements.limits = :l", ExpressionAttributeValues={":l": {"smsPerMonth": 0}})
    shared_tenant.reset_caches()
    assert module.handler({"notice": SMS}, None) == {"status": "dropped", "reason": "sms_limit"}
    assert sns.calls == []


# --- the platform cap (SMS_PLATFORM_PARTS_PER_MONTH) ---

def _platform(fin):
    from datetime import datetime, timezone
    key = {"PK": "PLATFORM", "SK": f"SMSMONTH#{datetime.now(timezone.utc):%Y-%m}"}
    return (fin.get_item(Key=key).get("Item") or {}).get("used", 0)


def test_a_refused_platform_claim_sends_the_email_and_frees_the_slot(env, fin, monkeypatch, caplog):
    module, ses, sns = env
    caplog.set_level("INFO")
    monkeypatch.setenv("SMS_PLATFORM_PARTS_PER_MONTH", "0")
    out = module.handler({"notice": {**SMS, "fallbackEmail": "anna@gmail.com"}}, None)
    assert out == {"status": "sent", "via": "email"}
    assert sns.calls == [] and [c["Destination"]["ToAddresses"] for c in ses.calls] == [["anna@gmail.com"]]
    assert _row(fin)["used"] == 0 and _row(fin)["fellBack"] == 1 and _platform(fin) == 0
    assert '"smsAllowance": "platform_limit"' in caplog.text


def test_a_sent_sms_counts_its_parts_on_the_platform(env, fin, monkeypatch):
    module, _, sns = env
    monkeypatch.setenv("SMS_PLATFORM_PARTS_PER_MONTH", "10")
    module.handler({"notice": {**SMS, "text": "a" * 200}}, None)
    assert len(sns.calls) == 1 and _platform(fin) == 2 and _row(fin)["used"] == 1


def test_a_failed_publish_gives_back_the_slot_and_the_platform_parts(env, fin, monkeypatch):
    module, _, sns = env
    monkeypatch.setenv("SMS_PLATFORM_PARTS_PER_MONTH", "10")
    sns.fail = ["ThrottlingException"]
    assert run(module, record(booking(customerEmail=None)))["batchItemFailures"]
    assert _row(fin)["used"] == 0 and _platform(fin) == 0


def test_an_unreachable_finance_table_still_sends_with_a_platform_cap(env, monkeypatch):
    module, _, sns = env
    monkeypatch.setenv("SMS_PLATFORM_PARTS_PER_MONTH", "10")
    monkeypatch.setenv("FINANCE_TABLE_NAME", "no-such-table")
    assert module.handler({"notice": SMS}, None) == {"status": "sent"}
    assert len(sns.calls) == 1
