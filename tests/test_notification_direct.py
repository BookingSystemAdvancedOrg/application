"""notification: the feature notice entry (CONTRACTS.md 9.4, AP9)."""

import pytest
from botocore.exceptions import ClientError

from tenant_support import LOC_A, LOC_B, TENANT_A, TENANT_B
from test_notification import _outbox, _saved, booking, env, record, run  # env: fixture

EMAIL = {"version": 1, "kind": "gift-cards.code", "tenantId": TENANT_A, "locationId": LOC_A, "channel": "email",
         "to": "buyer@example.se", "subject": "Ditt presentkort", "text": "Koden: ABCD-1234", "html": "<p>Koden</p>",
         "replyTo": "location"}
SMS = {"version": 1, "kind": "waitlist.offered", "tenantId": TENANT_A, "locationId": LOC_A, "channel": "sms",
       "to": "+46701234567", "text": "Ditt bord är klart.", "replyTo": None}


def test_email_to_a_normal_address_is_sent_in_dev_and_copied(env, monkeypatch, caplog):
    module, ses, sns = env
    s3 = _outbox(monkeypatch)
    caplog.set_level("INFO")
    notice = {**EMAIL, "to": "buyer@gmail.com"}
    assert module.handler({"notice": notice}, None) == {"status": "sent"}
    (call,) = ses.calls
    assert call["Destination"]["ToAddresses"] == ["buyer@gmail.com"]
    (mail,) = _saved(s3)
    assert mail["to"] == "buyer@gmail.com" and mail["subject"] == "Ditt presentkort"
    assert "Roma" in mail["from"] and "no-reply@mail.example.se" in mail["from"]
    assert mail["replyTo"] == ["soder@roma.se"] and mail["html"] == "<p>Koden</p>"
    assert "buyer@gmail.com" not in caplog.text and "ABCD-1234" not in caplog.text


def test_email_to_a_fiction_address_is_only_in_the_outbox_in_dev(env, monkeypatch, caplog):
    module, ses, sns = env
    s3 = _outbox(monkeypatch)
    caplog.set_level("INFO")
    assert module.handler({"notice": EMAIL}, None) == {"status": "sent"}  # buyer@example.se
    (mail,) = _saved(s3)
    assert mail["to"] == "buyer@example.se" and mail["subject"] == "Ditt presentkort"
    assert ses.calls == []
    assert "buyer@example.se" not in caplog.text and "ABCD-1234" not in caplog.text


def test_reply_to_tenant_or_none(env):
    module, ses, _ = env
    module.handler({"notice": {**EMAIL, "replyTo": "tenant"}}, None)
    module.handler({"notice": {**EMAIL, "replyTo": None, "html": None}}, None)
    assert [c["ReplyToAddresses"] for c in ses.calls] == [["hej@roma.se"], []]


def test_sms_to_a_fiction_number_is_held_in_the_outbox_in_dev(env, monkeypatch):
    module, _, sns = env
    s3 = _outbox(monkeypatch)
    assert module.handler({"notice": {**SMS, "to": "+46701740610"}}, None) == {"status": "sent"}
    assert sns.calls == []
    assert [m["to"] for m in _saved(s3)] == ["+46701740610"]


def test_sms_to_a_normal_number_is_sent_in_dev_with_sender_name_and_outbox_copy(env, monkeypatch, caplog):
    module, _, sns = env
    s3 = _outbox(monkeypatch)
    caplog.set_level("INFO")
    assert module.handler({"notice": SMS}, None) == {"status": "sent"}
    (sent,) = sns.calls
    assert sent["PhoneNumber"] == "+46701234567" and sent["MessageAttributes"]["AWS.SNS.SMS.SenderID"][
        "StringValue"] == "Roma"
    assert [m["channel"] for m in _saved(s3)] == ["sms"]
    assert "+46701234567" not in caplog.text and "bord" not in caplog.text


@pytest.mark.parametrize("bad", [
    {**EMAIL, "version": 2}, {**EMAIL, "kind": "giftcards.code"}, {**EMAIL, "kind": "gift-cards"},
    {**EMAIL, "kind": "nope.code"}, {**EMAIL, "channel": "fax"}, {**EMAIL, "to": "not-an-address"},
    {**EMAIL, "subject": None}, {**EMAIL, "text": " "}, {**EMAIL, "replyTo": "guest"}, {**EMAIL, "extra": 1},
    {**SMS, "to": "+15551234567"}, {**SMS, "tenantId": None}, "notice",
])
def test_bad_payload_is_logged_and_dropped(env, bad, caplog):
    module, ses, sns = env
    result = module.handler({"notice": bad}, None)
    assert result["status"] == "dropped"
    assert ses.calls == [] and sns.calls == []
    assert "buyer@example.se" not in caplog.text and "+46701234567" not in caplog.text


@pytest.mark.parametrize("tenant_id, location_id", [(TENANT_A, LOC_B), (TENANT_B, LOC_A), ("nope", None)])
def test_foreign_location_or_unknown_tenant_is_dropped(env, tenant_id, location_id):
    module, ses, _ = env
    notice = {**EMAIL, "tenantId": tenant_id, "locationId": location_id}
    assert module.handler({"notice": notice}, None) == {"status": "dropped", "reason": "inactive"}
    assert ses.calls == []


def test_stream_path_unchanged(env):
    module, ses, _ = env
    assert run(module, record(booking(), event_name="INSERT")) == {"batchItemFailures": []}
    assert {c["Destination"]["ToAddresses"][0] for c in ses.calls} == {"anna@example.se", "soder@roma.se"}


def test_reservations_guarantee_link_kind_is_sent_and_answers_status(env, monkeypatch, caplog):
    """create-pending-reservation's card link SMS (RequestResponse): the
    answer says whether it went out; counted as a booking SMS; never logged."""
    module, ses, sns = env
    counted = []
    monkeypatch.setattr(module.finance, "count", lambda *a, **kw: counted.append(kw))
    caplog.set_level("INFO")
    link = {**SMS, "kind": "reservations.guarantee-link",
            "text": "Roma: Lägg till ditt kort https://x.se/api/k/Ab3dE5fG7h"}

    assert module.handler({"notice": link}, None) == {"status": "sent"}

    (sent,) = sns.calls
    assert sent["PhoneNumber"] == "+46701234567" and sent["Message"] == link["text"]
    assert counted[-1]["sms"] == 1 and counted[-1]["smsBooking"] == 1
    assert "+46701234567" not in caplog.text and "Ab3dE5fG7h" not in caplog.text
    assert module.handler({"notice": {**link, "to": "+15551234567"}}, None) == {"status": "dropped",
                                                                                "reason": "bad_phone"}
    assert module.handler({"notice": {**link, "tenantId": TENANT_B}}, None) == {"status": "dropped",
                                                                                "reason": "inactive"}
    sns.fail = ["Throttling"]
    with pytest.raises(ClientError):                                   # a FunctionError for the caller
        module.handler({"notice": link}, None)
    assert len(sns.calls) == 1


def test_prod_sends_to_fiction_addresses_and_numbers_and_keeps_no_outbox(env, monkeypatch):
    module, ses, sns = env
    s3 = _outbox(monkeypatch)
    monkeypatch.setenv("ENVIRONMENT", "prod")
    module.handler({"notice": EMAIL}, None)
    module.handler({"notice": {**SMS, "to": "+46701740610"}}, None)
    assert len(ses.calls) == 1 and len(sns.calls) == 1 and _saved(s3) == []


def test_dev_sandbox_refusal_is_not_an_error_for_a_direct_email(env, monkeypatch):
    module, ses, _ = env
    s3 = _outbox(monkeypatch)
    ses.fail = [("MessageRejected", "Email address is not verified. The following identities failed the check "
                                    "in region EU-NORTH-1: buyer@gmail.com")]
    assert module.handler({"notice": {**EMAIL, "to": "buyer@gmail.com"}}, None) == {"status": "sent"}
    assert ses.calls == [] and len(_saved(s3)) == 1


def test_dev_throttling_is_still_an_error_for_a_direct_email(env, monkeypatch):
    module, ses, _ = env
    _outbox(monkeypatch)
    ses.fail = ["Throttling"]
    with pytest.raises(ClientError):
        module.handler({"notice": {**EMAIL, "to": "buyer@gmail.com"}}, None)


def test_prod_sandbox_refusal_is_an_error_for_a_direct_email(env, monkeypatch):
    module, ses, _ = env
    _outbox(monkeypatch)
    monkeypatch.setenv("ENVIRONMENT", "prod")
    ses.fail = [("MessageRejected", "Email address is not verified.")]
    with pytest.raises(ClientError):
        module.handler({"notice": {**EMAIL, "to": "buyer@gmail.com"}}, None)


def test_dev_email_with_attachment_goes_through_sesv2(env, monkeypatch):
    module, ses, _ = env
    s3 = _outbox(monkeypatch)
    sent = []

    class V2:
        def send_email(self, **kw):
            sent.append(kw)

    monkeypatch.setitem(module._clients, "sesv2", V2())
    module._send_email("buyer@gmail.com", "S", "t", None, source="a@b.se", reply_to=[],
                       attachments=[("x.ics", "text/calendar", "BEGIN:VCALENDAR\r\n")])
    assert len(sent) == 1 and ses.calls == [] and len(_saved(s3)) == 1


def test_a_notice_without_a_location_is_sent(env):
    module, ses, _ = env
    notice = {k: v for k, v in EMAIL.items() if k != "locationId"} | {"replyTo": "tenant"}
    assert module.handler({"notice": notice}, None) == {"status": "sent"}
    assert len(ses.calls) >= 1


def test_a_retryable_lookup_error_on_a_direct_notice_is_not_swallowed(env, monkeypatch):
    module, ses, _ = env

    def throttled(*args, **kwargs):
        raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "x"}}, "GetItem")
    monkeypatch.setattr(module.tenant, "get_tenant", throttled)
    with pytest.raises(module.Retry):
        module.handler({"notice": EMAIL}, None)
    assert ses.calls == []
