"""notification: Reservation stream records with a notice -> guest email /
SMS and restaurant email. SES/SNS are fakes; DynamoDB and Secrets Manager
are moto, so tenant/location/domain lookups and the manage link are real."""

import email
import json
import importlib.util
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError
from icalendar import Calendar
from moto import mock_aws

from shared import dynamo as shared_dynamo
from shared import manage_link
from shared import tenant as shared_tenant
from tenant_support import LOC_A, REGION, TENANT_A, TENANT_TABLE, location_row, seed_tenancy, tenant_row

APP = Path(__file__).parents[1] / "functions" / "notification" / "app.py"
RES_TABLE = "test-reservation"
STREAM = f"arn:aws:dynamodb:{REGION}:123456789012:table/{RES_TABLE}/stream/2026-01-01T00:00:00.000"
NOW = datetime(2026, 9, 18, 10, 0, tzinfo=timezone.utc)
_ser = TypeSerializer()


class FakeClient:
    def __init__(self, fail=None):
        self.calls = []
        self.fail = list(fail or [])

    def _record(self, kind, kwargs):
        if self.fail:
            code = self.fail.pop(0)
            if isinstance(code, tuple):  # (code, message)
                code, message = code
            else:
                message = code
            if code:
                raise ClientError({"Error": {"Code": code, "Message": message}}, kind)
        self.calls.append(kwargs)
        return {"MessageId": "m"}

    def send_email(self, **kwargs):
        if "Content" in kwargs:  # SES v2 raw (the confirmation with its .ics)
            kwargs = _from_raw(kwargs)
        return self._record("SendEmail", kwargs)

    def publish(self, **kwargs):
        return self._record("Publish", kwargs)


def _from_raw(kwargs):
    """An SES v2 raw send in the shape of a v1 simple one, plus the
    parsed attachments, so the same assertions read both."""
    msg = email.message_from_bytes(kwargs["Content"]["Raw"]["Data"], policy=email.policy.default)
    body = {"Text": {"Data": msg.get_body(("plain",)).get_content().replace("\r\n", "\n")}}
    if msg.get_body(("html",)) is not None:
        body["Html"] = {"Data": msg.get_body(("html",)).get_content()}
    reply = msg.get("Reply-To")
    return {
        "Source": kwargs["FromEmailAddress"], "Destination": kwargs["Destination"],
        "Message": {"Subject": {"Data": str(msg["Subject"])}, "Body": body},
        "ReplyToAddresses": [a.strip() for a in str(reply).split(",")] if reply else [],
        "Attachments": [{"filename": part.get_filename(), "type": part.get_content_type(),
                         "method": part.get_param("method"), "data": part.get_payload(decode=True)}
                        for part in msg.iter_attachments()],
        **({"ConfigurationSetName": kwargs["ConfigurationSetName"]} if "ConfigurationSetName" in kwargs else {}),
    }


@pytest.fixture
def env(monkeypatch):
    for key, value in {
        "ENVIRONMENT": "dev", "AWS_ACCESS_KEY_ID": "t", "AWS_SECRET_ACCESS_KEY": "t",
        "AWS_SESSION_TOKEN": "t", "AWS_DEFAULT_REGION": REGION, "RESERVATION_TABLE_NAME": RES_TABLE,
        "NO_REPLY_EMAIL_ADDRESS": "no-reply@mail.example.se",
        "ADMIN_DASHBOARD_URL": "https://admin.example.se",
        "CUSTOMER_SITE_URL": "https://dev123.cloudfront.net",
    }.items():
        monkeypatch.setenv(key, value)
    with mock_aws():
        shared_dynamo._resource = None
        shared_dynamo._client = None
        manage_link.reset_cache()
        secret = boto3.client("secretsmanager", region_name=REGION).create_secret(
            Name="link-key", SecretString="s" * 64)
        monkeypatch.setenv("RESERVATION_LINK_KEY_SECRET_ARN", secret["ARN"])
        seed_tenancy(
            monkeypatch,
            tenant_a=tenant_row(TENANT_A, name="Roma", slug="roma", senderName="Roma",
                                notifications={"sms": True}, replyToEmail="hej@roma.se"),
            locations_a=[location_row(TENANT_A, LOC_A, name="Södermalm", email="soder@roma.se",
                                      phoneNumber="+46812345678", address="Götgatan 1, Stockholm")],
        )
        spec = importlib.util.spec_from_file_location("notification_app", APP)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        ses, sns = FakeClient(), FakeClient()
        module._clients.update(ses=ses, sesv2=ses, sns=sns)
        monkeypatch.setattr(module, "_now", lambda: NOW)
        yield module, ses, sns
        shared_dynamo._resource = None
        shared_dynamo._client = None
        shared_tenant.reset_caches()
        manage_link.reset_cache()


def booking(**extra):
    item = {
        "PK": f"LOCATION#{LOC_A}", "SK": "RESERVATION#2026-09-20#" + "a" * 32,
        "reservationId": "a" * 32, "tenantId": TENANT_A, "locationId": LOC_A,
        "date": "2026-09-20", "startTime": "18:00", "endTime": "20:00", "partySize": 3,
        "tableIds": ["t1"], "customerName": "Anna Svensson", "customerEmail": "anna@example.se",
        "customerPhone": "+46701234567", "language": "sv", "source": "online",
        "status": "reserved", "linkVersion": 1,
        "notice": {"id": "n" * 32, "type": "confirmed", "at": (NOW - timedelta(seconds=5)).isoformat()},
    }
    item.update(extra)
    return {k: v for k, v in item.items() if v is not None}


def record(new, old=None, event_name="MODIFY", seq="1", arn=STREAM):
    data = {"NewImage": {k: _ser.serialize(v) for k, v in new.items()}, "SequenceNumber": seq}
    if old is not None:
        data["OldImage"] = {k: _ser.serialize(v) for k, v in old.items()}
    return {"eventName": event_name, "eventSourceARN": arn, "dynamodb": data}


def run(module, *records):
    return module.handler({"Records": list(records)}, None)


def test_online_booking_confirms_to_guest_and_tells_the_restaurant(env):
    module, ses, sns = env
    item = booking()

    result = run(module, record(item, event_name="INSERT"))

    assert result == {"batchItemFailures": []}
    guest, staff = ses.calls
    assert guest["Destination"] == {"ToAddresses": ["anna@example.se"]}
    assert guest["Message"]["Subject"]["Data"] == "Bokningsbekräftelse - Roma Södermalm"
    assert "no-reply@mail.example.se" in guest["Source"] and guest["ReplyToAddresses"] == ["soder@roma.se"]
    text = guest["Message"]["Body"]["Text"]["Data"]
    link = f"https://dev123.cloudfront.net/bokning/{LOC_A}/{'a' * 32}?restaurang=roma#{manage_link.token_for(item)}"
    assert "Söndag 20 september 2026" in text and "18:00-20:00" in text and link in text
    assert "3 personer" in text and "Götgatan 1" in text
    assert staff["Destination"] == {"ToAddresses": ["soder@roma.se"]}
    assert staff["Message"]["Subject"]["Data"].startswith("Ny bokning 2026-09-20 18:00")
    assert staff["ReplyToAddresses"] == []
    staff_text = staff["Message"]["Body"]["Text"]["Data"]
    assert "Se bokningarna den dagen: https://admin.example.se/bokningar?datum=2026-09-20" in staff_text
    assert "bokning=" not in staff_text  # the number of locations is unknown here (locationCount 0)
    # Data minimisation: no guest contact details or free text in the shared inbox.
    assert "anna@example.se" not in staff_text and "+46701234567" not in staff_text
    (sms,) = sns.calls
    assert sms["PhoneNumber"] == "+46701234567" and "söndag 20 september kl 18:00" in sms["Message"]
    assert sms["Message"].startswith("Roma Södermalm: Hej Anna! Ditt bord är bokat")
    assert "/bokning/" in sms["Message"]
    assert sms["MessageAttributes"]["AWS.SNS.SMS.SenderID"]["StringValue"] == "Roma"


@pytest.mark.parametrize("count, expected", [
    (1, "Öppna bokningen: https://admin.example.se/bokningar?datum=2026-09-20&bokning=" + "a" * 32),
    # Admin would look the booking up in whichever location is picked there: open the day only.
    (2, "Se bokningarna den dagen (välj Södermalm i admin): https://admin.example.se/bokningar?datum=2026-09-20"),
])
def test_staff_email_links_to_what_admin_can_open(env, count, expected):
    module, ses, _ = env
    boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE).update_item(
        Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"},
        UpdateExpression="SET locationCount = :n", ExpressionAttributeValues={":n": count})
    shared_tenant.reset_caches()
    run(module, record(booking(), event_name="INSERT"))
    (staff,) = [c for c in ses.calls if c["Destination"]["ToAddresses"] == ["soder@roma.se"]]
    assert staff["Message"]["Body"]["Text"]["Data"].splitlines()[-1] == expected


def test_staff_email_flags_a_guest_message_without_quoting_it(env):
    module, ses, _ = env
    run(module, record(booking(notes="Nötallergi, rullstol"), event_name="INSERT"))
    staff = [c for c in ses.calls if c["Destination"]["ToAddresses"] == ["soder@roma.se"]]
    text = staff[0]["Message"]["Body"]["Text"]["Data"]
    assert "Nötallergi" not in text and "Gästen har lämnat ett meddelande" in text


def test_the_tenants_own_domain_is_used_for_the_link(env):
    module, ses, _ = env
    tenants = boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE)
    tenants.put_item(Item={"PK": f"TENANT#{TENANT_A}", "SK": "DOMAIN#www.roma.se",
                           "domain": "www.roma.se", "status": "active"})
    tenants.put_item(Item={"PK": f"TENANT#{TENANT_A}", "SK": "DOMAIN#new.roma.se",
                           "domain": "new.roma.se", "status": "pending_dns"})
    tenants.put_item(Item={"PK": f"TENANT#{TENANT_A}", "SK": "DOMAIN#roma.example.app",
                           "domain": "roma.example.app", "status": "active"})
    tenants.update_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"},
                        UpdateExpression="SET primaryDomain = :d", ExpressionAttributeValues={":d": "www.roma.se"})
    shared_tenant.reset_caches()
    run(module, record(booking(), event_name="INSERT"))
    text = ses.calls[0]["Message"]["Body"]["Text"]["Data"]
    assert f"https://www.roma.se/bokning/{LOC_A}/" in text and "restaurang=" not in text


def test_prod_without_a_domain_sends_no_link(env, monkeypatch):
    module, ses, _ = env
    monkeypatch.setenv("ENVIRONMENT", "prod")
    run(module, record(booking(), event_name="INSERT"))
    assert "/bokning/" not in ses.calls[0]["Message"]["Body"]["Text"]["Data"]


def test_prod_without_a_domain_links_to_the_slug_address(env, monkeypatch):
    module, ses, _ = env
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("SITE_DOMAIN", "booqy.se")
    tenants = boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE)
    # The row onboarding writes with the slug's distribution tenant.
    tenants.put_item(Item={"PK": f"TENANT#{TENANT_A}", "SK": "DOMAIN#roma.booqy.se",
                           "domain": "roma.booqy.se", "kind": "platform", "status": "active"})
    shared_tenant.reset_caches()
    run(module, record(booking(), event_name="INSERT"))
    text = ses.calls[0]["Message"]["Body"]["Text"]["Data"]
    assert f"https://roma.booqy.se/bokning/{LOC_A}/" in text and "restaurang=" not in text


# The guest site's route for the manage link (customer-front-end src/App.tsx:
# <Route path="bokning/:locationId/:reservationId">), the token in the fragment.
_GUEST_ROUTE = re.compile(r"/bokning/(?P<location>[^/?#]+)/(?P<reservation>[^/?#]+)")


def _sms_link(text):
    return next(word for word in text.split() if word.startswith("https://"))


def test_sms_link_without_a_slug_site_goes_to_the_shared_dev_site(env, monkeypatch):
    """A tenant onboarded before <slug>.dev.booqy.se sites (no kind-platform
    row, so no distribution tenant: the host fails TLS) - as the tester's
    test-restaurang-2. The SMS link must open the guest site's manage page,
    not the dead slug host."""
    module, _, sns = env
    monkeypatch.setenv("SITE_DOMAIN", "dev.booqy.se")
    item = booking()
    run(module, record(item, event_name="INSERT"))
    link = urlsplit(_sms_link(sns.calls[0]["Message"]))
    assert link.scheme == "https" and link.netloc == "dev123.cloudfront.net"
    route = _GUEST_ROUTE.fullmatch(link.path)
    assert route and route["location"] == LOC_A and route["reservation"] == "a" * 32
    assert parse_qs(link.query) == {"restaurang": ["roma"], "steg": ["avboka"]}
    assert manage_link.matches(item, link.fragment)


def test_sms_link_with_a_slug_site_resolves_to_the_guest_route(env, monkeypatch):
    module, _, sns = env
    monkeypatch.setenv("SITE_DOMAIN", "dev.booqy.se")
    boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE).put_item(Item={
        "PK": f"TENANT#{TENANT_A}", "SK": "DOMAIN#roma.dev.booqy.se",
        "domain": "roma.dev.booqy.se", "kind": "platform", "status": "active"})
    item = booking()
    run(module, record(item, event_name="INSERT"))
    link = urlsplit(_sms_link(sns.calls[0]["Message"]))
    assert link.netloc == "roma.dev.booqy.se" and parse_qs(link.query) == {"steg": ["avboka"]}
    route = _GUEST_ROUTE.fullmatch(link.path)
    assert route and route["location"] == LOC_A and route["reservation"] == "a" * 32
    assert manage_link.matches(item, link.fragment)


def test_sms_carries_one_cancel_link_the_email_keeps_the_plain_manage_link(env):
    module, ses, sns = env
    item = booking()
    run(module, record(item, event_name="INSERT"))
    message = sns.calls[0]["Message"]
    assert "Avboka: https://" in message and "Se/avboka" not in message
    assert message.count("https://") == 1 and message.count("steg=avboka") == 1
    email = next(c for c in ses.calls if c["Destination"]["ToAddresses"] == ["anna@example.se"])
    assert "steg=avboka" not in email["Message"]["Body"]["Text"]["Data"]


def test_the_email_says_change_or_cancel_and_the_sms_stays_as_short(env):
    module, ses, sns = env
    run(module, record(booking(), event_name="INSERT"))
    email = next(c for c in ses.calls if c["Destination"]["ToAddresses"] == ["anna@example.se"])
    assert "Ändra eller avboka din bokning:\nhttps://" in email["Message"]["Body"]["Text"]["Data"]
    assert "Ändra eller avboka din bokning</a>" in email["Message"]["Body"]["Html"]["Data"]
    # The SMS link opens the cancel step: its wording and length are unchanged.
    assert " Avboka: https://" in sns.calls[0]["Message"] and "Ändra" not in sns.calls[0]["Message"]


def test_english_sms_says_cancel_with_the_same_link(env):
    module, ses, sns = env
    run(module, record(booking(language="en"), event_name="INSERT"))
    message = sns.calls[0]["Message"]
    assert "Cancel: https://" in message and "Avboka" not in message
    assert message.count("https://") == 1 and message.count("steg=avboka") == 1


def test_same_notice_id_is_never_sent_twice(env):
    module, ses, sns = env
    item = booking()
    run(module, record({**item, "status": "arrived"}, old=item))
    assert ses.calls == [] and sns.calls == []


def test_stale_notice_is_dropped(env):
    module, ses, _ = env
    old = booking(notice={"id": "o" * 32, "type": "confirmed", "at": "2026-09-01T00:00:00Z"})
    new = booking(notice={"id": "x" * 32, "type": "reminder", "at": "2026-09-16T00:00:00Z"})
    assert run(module, record(new, old=old)) == {"batchItemFailures": []}
    assert ses.calls == []


@pytest.mark.parametrize("kind, subject, has_link", [
    ("changed", "Din bokning är ändrad - Roma Södermalm", True),
    ("cancelled_by_guest", "Avbokning bekräftad - Roma Södermalm", False),
    ("cancelled_by_restaurant", "Din bokning är avbokad - Roma Södermalm", False),
    ("reminder", "Påminnelse: bord söndag 20 september kl 18:00 - Roma Södermalm", True),
])
def test_each_notice_type(env, kind, subject, has_link):
    module, ses, _ = env
    new = booking(notice={"id": "y" * 32, "type": kind, "at": NOW.isoformat()})
    run(module, record(new, old=booking()))
    guest = ses.calls[0]
    assert guest["Message"]["Subject"]["Data"] == subject
    assert ("/bokning/" in guest["Message"]["Body"]["Text"]["Data"]) is has_link
    staff = [c for c in ses.calls if c["Destination"]["ToAddresses"] == ["soder@roma.se"]]
    assert bool(staff) is (kind == "cancelled_by_guest")


def test_english_guest_gets_english(env):
    module, ses, sns = env
    run(module, record(booking(language="en"), event_name="INSERT"))
    assert ses.calls[0]["Message"]["Subject"]["Data"] == "Booking confirmation - Roma Södermalm"
    assert "Sunday 20 September at 18:00" in sns.calls[0]["Message"]


def test_sms_only_when_the_tenant_turned_it_on(env, caplog, monkeypatch):
    module, _, sns = env
    monkeypatch.setenv("ENVIRONMENT", "stage")      # dev always texts booking notices
    boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE).update_item(
        Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"},
        UpdateExpression="REMOVE notifications")
    shared_tenant.reset_caches()
    with caplog.at_level("INFO"):
        run(module, record(booking(), event_name="INSERT"))
    assert sns.calls == []
    assert '"reason": "sms_off"' in caplog.text


def test_staff_booking_does_not_email_the_restaurant(env):
    module, ses, _ = env
    run(module, record(booking(source="phone"), event_name="INSERT"))
    assert [c["Destination"]["ToAddresses"] for c in ses.calls] == [["anna@example.se"]]


def test_guest_html_escapes_what_the_guest_typed(env):
    module, ses, _ = env
    run(module, record(booking(customerName="<script>x</script> Bo"), event_name="INSERT"))
    html_body = ses.calls[0]["Message"]["Body"]["Html"]["Data"]
    assert "<script>" not in html_body and "&lt;script&gt;" in html_body


def test_transient_email_failure_retries_only_that_record_and_sends_nothing(env):
    module, ses, sns = env
    ses.fail = ["Throttling"]
    first = record(booking(), event_name="INSERT", seq="11")
    second = record(booking(reservationId="b" * 32), event_name="INSERT", seq="12")

    result = run(module, first, second)

    assert result == {"batchItemFailures": [{"itemIdentifier": "11"}]}
    # Lambda redelivers from the failed record on, so the second one waits too.
    assert sns.calls == []


def test_sms_failure_after_the_email_is_not_retried(env):
    module, ses, sns = env
    sns.fail = ["Throttling"]
    assert run(module, record(booking(), event_name="INSERT")) == {"batchItemFailures": []}
    assert len(ses.calls) == 2


def test_permanent_email_rejection_is_logged_not_retried(env, caplog):
    module, ses, sns = env
    ses.fail = ["MessageRejected"]
    with caplog.at_level("ERROR"):
        assert run(module, record(booking(), event_name="INSERT")) == {"batchItemFailures": []}
    assert len(sns.calls) == 1
    assert '"code": "MessageRejected"' in caplog.text and '"failed": "guest_email"' in caplog.text


def test_inactive_tenant_gets_nothing(env, caplog):
    module, ses, sns = env
    boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE).update_item(
        Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"},
        UpdateExpression="SET #s = :s", ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":s": "suspended"})
    shared_tenant.reset_caches()
    with caplog.at_level("WARNING"):
        run(module, record(booking(), event_name="INSERT"))
    assert ses.calls == [] and sns.calls == []
    assert '"reason": "inactive"' in caplog.text


def test_other_streams_are_acknowledged_untouched(env):
    module, ses, _ = env
    other = STREAM.replace(RES_TABLE, "test-order")
    assert run(module, record(booking(), event_name="INSERT", arn=other)) == {"batchItemFailures": []}
    assert ses.calls == []


def test_phone_only_booking_without_sms_sends_nothing_and_succeeds(env, monkeypatch):
    module, ses, sns = env
    monkeypatch.setenv("ENVIRONMENT", "stage")
    boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE).update_item(
        Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"},
        UpdateExpression="SET notifications = :n", ExpressionAttributeValues={":n": {"sms": False}})
    shared_tenant.reset_caches()
    item = booking(customerEmail=None, source="phone")
    assert run(module, record(item, event_name="INSERT")) == {"batchItemFailures": []}
    assert ses.calls == [] and sns.calls == []


def _sms_off():
    boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE).update_item(
        Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"},
        UpdateExpression="SET notifications = :n", ExpressionAttributeValues={":n": {"sms": False}})
    shared_tenant.reset_caches()


def test_restaurant_cancellation_is_texted_with_sms_off_and_names_the_guest(env):
    module, _, sns = env
    _sms_off()
    new = booking(customerName="Anna Svensson",
                  notice={"id": "z" * 32, "type": "cancelled_by_restaurant", "at": NOW.isoformat()})
    run(module, record(new, old=booking(customerName="Anna Svensson")))
    (sent,) = sns.calls
    assert sent["PhoneNumber"] == "+46701234567"
    assert "Hej Anna!" in sent["Message"] and "ledsna" in sent["Message"] and "debiteras ingenting" in sent["Message"]
    sns.calls.clear()
    nameless = booking(customerName="", notice={"id": "w" * 32, "type": "cancelled_by_restaurant", "at": NOW.isoformat()})
    run(module, record(nameless, old=booking(customerName="")))
    assert "Hej" not in sns.calls[0]["Message"]


def test_dev_texts_booking_notices_with_sms_off_but_not_reminders(env, monkeypatch):
    module, _, sns = env
    _sms_off()
    monkeypatch.setenv("ENVIRONMENT", "dev")
    run(module, record(booking(), event_name="INSERT"))
    assert len(sns.calls) == 1
    sns.calls.clear()
    item = booking(notice={"id": "d" * 32, "type": "reminder", "at": NOW.isoformat()})
    run(module, record(item, old=booking()))
    assert sns.calls == []


CARD_LINK = {"url": "https://restaurang.booqy.se/api/k/Ab3dE5fG7h", "page": "stripe", "by": "booqy", "sends": 1}


@pytest.mark.parametrize("by", ["booqy", "caller"])
def test_card_link_confirmation_is_texted_with_sms_off(env, by, monkeypatch):
    """The card link SMS told the guest the confirmation comes by SMS once
    the card is saved (staff or AI agent booking): it does, whatever the
    tenant's SMS setting. Other notices of that booking follow the setting."""
    module, ses, sns = env
    monkeypatch.setenv("ENVIRONMENT", "stage")
    _sms_off()
    item = booking(source="phone", customerEmail=None, guaranteeLink={**CARD_LINK, "by": by},
                   stripePaymentMethodId="pm_phone")

    assert run(module, record(item, old={**item, "status": "pending", "notice": None})) == {"batchItemFailures": []}

    (sent,) = sns.calls
    assert sent["PhoneNumber"] == "+46701234567" and "Roma" in sent["Message"]
    assert CARD_LINK["url"] not in sent["Message"] and ses.calls == []
    sns.calls.clear()
    reminder = {**item, "notice": {"id": "r" * 32, "type": "reminder", "at": NOW.isoformat()}}
    run(module, record(reminder, old=item))
    assert sns.calls == []                                                # the setting again
    plain = booking(source="phone", customerEmail=None)
    run(module, record(plain, event_name="INSERT"))
    assert sns.calls == []


@pytest.mark.parametrize("phone, sent", [("+46701234567", True), ("+4741234567", True),
                                         ("+447700900123", False), ("+15551234567", False)])
def test_card_link_confirmation_keeps_the_nordic_rule(env, phone, sent):
    module, ses, sns = env
    _sms_off()
    item = booking(customerPhone=phone, source="phone", guaranteeLink=CARD_LINK)
    run(module, record(item, event_name="INSERT"))
    assert bool(sns.calls) is sent
    assert [c["Destination"]["ToAddresses"] for c in ses.calls] == [["anna@example.se"]]   # the email too


def test_fee_receipt_goes_to_the_guest_and_a_failed_fee_to_the_restaurant(env):
    module, ses, sns = env
    paid = booking(status="no_show_charged", payment={"kind": "no_show", "amount": 60000, "attempt": 1},
                   notice={"id": "f" * 32, "type": "fee_charged", "at": NOW.isoformat()})
    run(module, record(paid, old=booking()))
    receipt = ses.calls[0]
    assert receipt["Destination"] == {"ToAddresses": ["anna@example.se"]}
    assert receipt["Message"]["Subject"]["Data"] == "Kvitto: Avgift för utebliven gäst - Roma Södermalm"
    assert "600 kr" in receipt["Message"]["Body"]["Text"]["Data"]
    assert "600 kr" in sns.calls[0]["Message"]
    ses.calls.clear()
    sns.calls.clear()

    failed = booking(status="no_show_charge_failed", source="phone",
                     payment={"kind": "no_show", "amount": 60000, "attempt": 1, "error": "insufficient_funds"},
                     notice={"id": "e" * 32, "type": "fee_failed", "at": NOW.isoformat()})
    run(module, record(failed, old=paid))
    (staff,) = ses.calls
    assert staff["Destination"] == {"ToAddresses": ["soder@roma.se"]} and sns.calls == []
    assert "insufficient_funds" in staff["Message"]["Body"]["Text"]["Data"]


def test_a_fee_refund_that_came_back_goes_to_the_restaurant_only(env, caplog):
    module, ses, sns = env
    paid = booking(status="no_show_charged", source="phone")
    failed = {**paid, "refundFailed": [{"refundId": "re_1", "amount": 60000, "at": NOW.isoformat()}],
              "notice": {"id": "d" * 32, "type": "fee_refund_failed", "at": NOW.isoformat()}}
    run(module, record(failed, old=paid))
    (staff,) = ses.calls
    assert staff["Destination"] == {"ToAddresses": ["soder@roma.se"]} and sns.calls == []
    assert "600 kr" in staff["Message"]["Body"]["Text"]["Data"] and "Swish" in staff["Message"]["Body"]["Text"]["Data"]


@pytest.mark.parametrize("phone, sent", [
    ("+46701234567", True), ("+4520123456", True), ("+4791234567", True),
    ("+358401234567", True), ("+3545512345", True),
    ("+447700900123", False), ("+12025550123", False), ("+8823456789", False),
])
def test_sms_only_to_nordic_numbers(env, phone, sent):
    module, ses, sns = env
    run(module, record(booking(customerPhone=phone), event_name="INSERT"))
    assert bool(sns.calls) is sent
    assert ses.calls  # the guest always gets the email


def test_sms_countries_can_be_configured(env, monkeypatch):
    module, _, sns = env
    monkeypatch.setenv("SMS_ALLOWED_PREFIXES", "+44")
    run(module, record(booking(customerPhone="+447700900123"), event_name="INSERT"))
    assert len(sns.calls) == 1


# --- dev mail outbox ---------------------------------------------------------------------

def _outbox(monkeypatch):
    s3 = boto3.client("s3", region_name=REGION)
    s3.create_bucket(Bucket="dev-outbox", CreateBucketConfiguration={"LocationConstraint": REGION})
    monkeypatch.setenv("MAIL_OUTBOX_BUCKET_NAME", "dev-outbox")
    return s3


def _saved(s3):
    import json
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket="dev-outbox", Prefix="outbox/").get("Contents", [])]
    return [json.loads(s3.get_object(Bucket="dev-outbox", Key=k)["Body"].read()) for k in keys]


SANDBOX = ("MessageRejected", "Email address is not verified. The following identities failed the check "
                              "in region EU-NORTH-1: guest@gmail.com")


def _counted(module, monkeypatch):
    counted = []
    monkeypatch.setattr(module.finance, "count", lambda *a, **kw: counted.append(kw))
    return counted


def test_dev_sends_for_real_to_normal_contacts_and_keeps_an_outbox_copy(env, monkeypatch):
    """Dev is like prod for a tester's own address and mobile number; the outbox only keeps a copy."""
    module, ses, sns = env
    s3 = _outbox(monkeypatch)
    counted = _counted(module, monkeypatch)

    item = booking(customerEmail="anna@gmail.com")
    assert run(module, record(item, event_name="INSERT")) == {"batchItemFailures": []}

    guest, staff = ses.calls
    assert guest["Destination"] == {"ToAddresses": ["anna@gmail.com"]}
    assert guest["Message"]["Subject"]["Data"] == "Bokningsbekräftelse - Roma Södermalm"
    assert staff["Destination"] == {"ToAddresses": ["soder@roma.se"]}
    (sms_call,) = sns.calls
    assert sms_call["PhoneNumber"] == "+46701234567"
    saved = _saved(s3)
    emails = [m for m in saved if m["channel"] == "email"]
    (sms,) = [m for m in saved if m["channel"] == "sms"]
    assert {m["to"] for m in emails} == {"anna@gmail.com", "soder@roma.se"}
    guest_copy = next(m for m in emails if m["to"] == "anna@gmail.com")
    assert guest_copy["subject"] == "Bokningsbekräftelse - Roma Södermalm"
    assert "no-reply@mail.example.se" in guest_copy["from"] and guest_copy["replyTo"] == ["soder@roma.se"]
    assert "/bokning/" in guest_copy["text"] and guest_copy["html"]
    assert sms["to"] == "+46701234567" and sms["text"].startswith("Roma Södermalm: Hej Anna!")
    [ics] = guest_copy["attachments"]
    assert ics["filename"] == "bokning.ics" and ics["content"].startswith("BEGIN:VCALENDAR\r\n")
    assert all(m["id"] and m["at"].endswith("Z") for m in saved)
    assert sum(c.get("emails", 0) for c in counted) == 2 and sum(c.get("sms", 0) for c in counted) == 1


@pytest.mark.parametrize("address", ["anna@example.se", "anna@mail.example.se", "Anna@Example.COM",
                                     "anna@restaurang.test", "anna@x.invalid", "anna@site.localhost"])
@pytest.mark.parametrize("phone", ["+46701740610", "+46701740699"])
def test_dev_fiction_recipients_only_land_in_the_outbox(env, monkeypatch, address, phone):
    module, ses, sns = env
    s3 = _outbox(monkeypatch)
    counted = _counted(module, monkeypatch)

    run(module, record(booking(customerEmail=address, customerPhone=phone), event_name="INSERT"))

    assert [c["Destination"]["ToAddresses"] for c in ses.calls] == [["soder@roma.se"]]  # the restaurant is real
    assert sns.calls == []
    saved = _saved(s3)
    assert {m["to"] for m in saved if m["channel"] == "email"} == {address, "soder@roma.se"}
    assert [m["channel"] for m in saved].count("sms") == 1
    assert sum(c.get("emails", 0) for c in counted) == 2 and sum(c.get("sms", 0) for c in counted) == 1


def test_dev_sandbox_refusal_is_swallowed_and_the_copy_and_count_stay(env, monkeypatch, caplog):
    module, ses, sns = env
    s3 = _outbox(monkeypatch)
    counted = _counted(module, monkeypatch)
    ses.fail = [SANDBOX, (SANDBOX[0], SANDBOX[1].replace("guest@gmail.com", "soder@roma.se"))]
    caplog.set_level("INFO")

    result = run(module, record(booking(customerEmail="guest@gmail.com"), event_name="INSERT"))

    assert result == {"batchItemFailures": []}
    assert ses.calls == []                                   # SES refused both
    assert len(sns.calls) == 1                               # the SMS still went out
    assert {m["to"] for m in _saved(s3) if m["channel"] == "email"} == {"guest@gmail.com", "soder@roma.se"}
    assert sum(c.get("emails", 0) for c in counted) == 0     # SES sent nothing, so nothing is counted
    assert "guest@gmail.com" not in caplog.text


@pytest.mark.parametrize("message", [
    "Email address is not verified. The following identities failed the check in region EU-NORTH-1: a@b.se",
    "Email address is not verified. The following identities failed the check in region EU-NORTH-1: "
    "guest@gmail.com, A@B.se",
    "Email address is not verified. The following identities failed the check in region EU-NORTH-1: b.se",
    "Email address is not verified.",
])
def test_dev_sender_unverified_is_not_swallowed(env, monkeypatch, message):
    module, ses, _ = env
    s3 = _outbox(monkeypatch)
    counted = _counted(module, monkeypatch)
    ses.fail = [("MessageRejected", message)]
    with pytest.raises(ClientError):
        module._send_email("guest@gmail.com", "S", "t", None, source="Roma <a@b.se>", reply_to=[], tenant_id=TENANT_A)
    assert counted == [] and _saved(s3) == []


def test_dev_recipient_only_refusal_is_swallowed(env, monkeypatch):
    module, ses, _ = env
    s3 = _outbox(monkeypatch)
    ses.fail = [("MessageRejected", "Email address is not verified. The following identities failed the check "
                                    "in region EU-NORTH-1: Guest@Gmail.com")]
    module._send_email("guest@gmail.com", "S", "t", None, source="Roma <a@b.se>", reply_to=[])
    assert ses.calls == [] and len(_saved(s3)) == 1


def test_dev_other_ses_errors_still_retry(env, monkeypatch):
    module, ses, sns = env
    s3 = _outbox(monkeypatch)
    ses.fail = ["Throttling"]
    result = run(module, record(booking(customerEmail="guest@gmail.com"), event_name="INSERT", seq="7"))
    assert result == {"batchItemFailures": [{"itemIdentifier": "7"}]}
    assert sns.calls == [] and _saved(s3) == []              # nothing copied, the retry sends it all


def test_dev_message_rejected_for_another_reason_is_not_swallowed(env, monkeypatch):
    module, ses, _ = env
    _outbox(monkeypatch)
    ses.fail = [("MessageRejected", "Email address is on the suppression list")]
    with pytest.raises(ClientError):
        module._send_email("guest@gmail.com", "S", "t", None, source="a@b.se", reply_to=[])


def test_prod_does_not_swallow_a_sandbox_refusal(env, monkeypatch):
    module, ses, _ = env
    s3 = _outbox(monkeypatch)
    counted = _counted(module, monkeypatch)
    monkeypatch.setenv("ENVIRONMENT", "prod")
    ses.fail = [SANDBOX]
    with pytest.raises(ClientError):
        module._send_email("guest@gmail.com", "S", "t", None, source="a@b.se", reply_to=[], tenant_id=TENANT_A)
    assert counted == [] and _saved(s3) == []


def test_dev_attachment_to_a_normal_address_goes_through_sesv2_with_a_copy(env, monkeypatch):
    module, ses, _ = env
    s3 = _outbox(monkeypatch)
    module._send_email("guest@gmail.com", "S", "t", None, source="a@b.se", reply_to=[],
                       attachments=[("x.ics", "text/calendar", "BEGIN:VCALENDAR\r\n")])
    (call,) = ses.calls
    assert call["Destination"] == {"ToAddresses": ["guest@gmail.com"]}
    assert [a["filename"] for a in call["Attachments"]] == ["x.ics"]
    (copy,) = _saved(s3)
    assert copy["attachments"][0]["filename"] == "x.ics"


def test_dev_sandbox_refusal_on_the_sesv2_path_is_swallowed_too(env, monkeypatch):
    module, ses, _ = env
    s3 = _outbox(monkeypatch)
    ses.fail = [SANDBOX]
    module._send_email("guest@gmail.com", "S", "t", None, source="a@b.se", reply_to=[],
                       attachments=[("x.ics", "text/calendar", "BEGIN:VCALENDAR\r\n")])
    assert ses.calls == [] and len(_saved(s3)) == 1


def test_dev_attachment_to_a_fiction_address_is_not_sent(env, monkeypatch):
    module, ses, _ = env
    s3 = _outbox(monkeypatch)
    module._send_email("guest@example.se", "S", "t", None, source="a@b.se", reply_to=[],
                       attachments=[("x.ics", "text/calendar", "BEGIN:VCALENDAR\r\n")])
    assert ses.calls == [] and len(_saved(s3)) == 1


def test_an_outbox_copy_failure_never_fails_a_real_dev_send(env, monkeypatch):
    module, ses, sns = env
    _outbox(monkeypatch)
    monkeypatch.setattr(module, "_to_outbox", lambda *a, **kw: (_ for _ in ()).throw(
        ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "PutObject")))
    assert run(module, record(booking(customerEmail="guest@gmail.com"), event_name="INSERT")) == {
        "batchItemFailures": []}
    assert len(ses.calls) == 2 and len(sns.calls) == 1


def test_a_fiction_guest_outbox_failure_still_retries(env, monkeypatch):
    module, _, _ = env
    _outbox(monkeypatch)
    monkeypatch.setattr(module, "_to_outbox", lambda *a, **kw: (_ for _ in ()).throw(
        ClientError({"Error": {"Code": "Throttling", "Message": "x"}}, "PutObject")))
    with pytest.raises(ClientError):
        module._send_email("guest@example.se", "S", "t", None, source="a@b.se", reply_to=[])


def test_dev_without_an_outbox_sends_like_prod(env):
    module, ses, sns = env
    run(module, record(booking(), event_name="INSERT"))
    assert len(ses.calls) == 2 and len(sns.calls) == 1       # even the fiction address: no outbox, no hold


def test_prod_ignores_the_outbox_and_fiction_and_always_sends(env, monkeypatch):
    module, ses, sns = env
    s3 = _outbox(monkeypatch)
    monkeypatch.setenv("ENVIRONMENT", "prod")

    run(module, record(booking(customerPhone="+46701740610"), event_name="INSERT"))  # fiction address and number

    assert [c["Destination"]["ToAddresses"][0] for c in ses.calls] == ["anna@example.se", "soder@roma.se"]
    assert [c["PhoneNumber"] for c in sns.calls] == ["+46701740610"]
    assert _saved(s3) == []


def test_outbox_keys_list_newest_first(env, monkeypatch):
    module, _, _ = env
    s3 = _outbox(monkeypatch)
    module._to_outbox("dev-outbox", {"channel": "email", "subject": "first"})
    monkeypatch.setattr(module, "_now", lambda: NOW + timedelta(seconds=1))
    module._to_outbox("dev-outbox", {"channel": "email", "subject": "second"})

    assert [m["subject"] for m in _saved(s3)] == ["second", "first"]


def test_outbox_is_ignored_in_prod(env, monkeypatch):
    module, ses, _ = env
    s3 = _outbox(monkeypatch)
    monkeypatch.setenv("ENVIRONMENT", "prod")

    run(module, record(booking(), event_name="INSERT"))

    assert len(ses.calls) == 2
    assert _saved(s3) == []


def test_transactional_email_uses_its_own_configuration_set(env, monkeypatch):
    module, ses, _ = env
    run(module, record(booking(), event_name="INSERT"))
    assert all("ConfigurationSetName" not in c for c in ses.calls)
    ses.calls.clear()
    monkeypatch.setenv("SES_CONFIGURATION_SET", "dev-transactional")
    run(module, record(booking(reservationId="b" * 32), event_name="INSERT", seq="2"))
    assert ses.calls and all(c["ConfigurationSetName"] == "dev-transactional" for c in ses.calls)


def test_confirmation_carries_the_booking_as_ics(env):
    module, ses, _ = env
    item = booking(bookedFor="2026-09-20T16:00:00Z", endsAt="2026-09-20T18:30:00Z")
    run(module, record(item, event_name="INSERT"))

    guest = next(c for c in ses.calls if c["Destination"]["ToAddresses"] == ["anna@example.se"])
    [attachment] = guest["Attachments"]
    assert (attachment["filename"], attachment["type"], attachment["method"]) == (
        "bokning.ics", "text/calendar", "PUBLISH")
    assert b"\r\nEND:VCALENDAR\r\n" in attachment["data"]  # CRLF survives the transfer encoding
    [vevent] = Calendar.from_ical(attachment["data"]).walk("VEVENT")
    assert str(vevent["UID"]) == "a" * 32 + "@booqy.se"
    assert str(vevent["SUMMARY"]) == "Bord hos Roma Södermalm"
    assert str(vevent["LOCATION"]) == "Götgatan 1, Stockholm"
    assert vevent.decoded("DTSTART") == datetime(2026, 9, 20, 16, 0, tzinfo=timezone.utc)
    assert vevent.decoded("DTEND") == datetime(2026, 9, 20, 18, 30, tzinfo=timezone.utc)
    assert "/bokning/" in str(vevent["DESCRIPTION"])
    # The rest of the mail is unchanged: subject, both bodies, Reply-To.
    assert guest["Message"]["Subject"]["Data"] == "Bokningsbekräftelse - Roma Södermalm"
    assert "/bokning/" in guest["Message"]["Body"]["Text"]["Data"] and guest["Message"]["Body"]["Html"]["Data"]
    assert guest["ReplyToAddresses"] == ["soder@roma.se"]
    # The restaurant's notice has no attachment (simple SES path).
    staff = next(c for c in ses.calls if c["Destination"]["ToAddresses"] == ["soder@roma.se"])
    assert "Attachments" not in staff


def test_other_notices_have_no_ics(env):
    module, ses, _ = env
    run(module, record(booking(notice={"id": "r" * 32, "type": "reminder",
                                       "at": (NOW - timedelta(seconds=5)).isoformat()})))
    assert ses.calls and all("Attachments" not in c for c in ses.calls)


def test_an_ics_bug_never_blocks_the_confirmation(env, monkeypatch):
    module, ses, _ = env

    def boom(*_args, **_kwargs):
        raise ValueError("bad booking")

    monkeypatch.setattr(module.calendar_invite, "booking_ics", boom)
    run(module, record(booking(), event_name="INSERT"))
    guest = next(c for c in ses.calls if c["Destination"]["ToAddresses"] == ["anna@example.se"])
    assert guest["Message"]["Subject"]["Data"] == "Bokningsbekräftelse - Roma Södermalm"
    assert "Attachments" not in guest


# --- table names: the staff email never shows a table id (docs/RESERVATIONS.md "Table names") ---

UUID_A = "8ed5290e-8b84-49cc-ac46-dc5438db5181"
UUID_B = "1c3f9a2b-0d4e-4f5a-9b6c-7d8e9f0a1b2c"


def _staff_mails(ses):
    return [c for c in ses.calls if c["Destination"]["ToAddresses"] == ["soder@roma.se"]]


def test_staff_email_names_the_tables_by_their_labels(env):
    module, ses, _ = env
    run(module, record(booking(tableIds=[UUID_A, UUID_B], tableLabels=["3", "Bar"]), event_name="INSERT"))
    (staff,) = _staff_mails(ses)
    text = staff["Message"]["Body"]["Text"]["Data"]
    assert "Bord: 3, Bar" in text
    assert UUID_A not in text and UUID_B not in text


def _confirmed():
    return booking(tableIds=[UUID_A]), None, "INSERT"


def _cancelled_by_guest():
    return (booking(tableIds=[UUID_A], status="cancelled",
                    notice={"id": "c" * 32, "type": "cancelled_by_guest", "at": NOW.isoformat()}),
            booking(tableIds=[UUID_A]), "MODIFY")


def _fee_failed():
    return (booking(tableIds=[UUID_A], status="no_show_charge_failed", source="phone",
                    payment={"kind": "no_show", "amount": 60000, "attempt": 1, "error": "card_declined"},
                    notice={"id": "e" * 32, "type": "fee_failed", "at": NOW.isoformat()}),
            booking(tableIds=[UUID_A]), "MODIFY")


@pytest.mark.parametrize("make", [_confirmed, _cancelled_by_guest, _fee_failed])
def test_staff_email_of_an_old_booking_never_shows_the_table_id(env, make):
    module, ses, _ = env
    new, old, event_name = make()
    run(module, record(new, old=old, event_name=event_name))
    (staff,) = _staff_mails(ses)
    subject, text = staff["Message"]["Subject"]["Data"], staff["Message"]["Body"]["Text"]["Data"]
    assert "Bord: se bokningen i admin" in text
    assert UUID_A not in subject and UUID_A not in text


@pytest.mark.parametrize("kind", ["confirmed", "cancelled_by_guest", "fee_failed"])
def test_messages_staff_email_uses_labels_or_a_neutral_line(kind):
    from shared import messages
    extra = {"payment": {"kind": "no_show", "amount": 60000, "error": "card_declined"}} if kind == "fee_failed" else {}
    labelled = booking(tableIds=[UUID_A, UUID_B], tableLabels=["3", "4"], **extra)
    old = booking(tableIds=[UUID_A], **extra)
    loc = {"name": "Södermalm"}
    tenant = {"name": "Roma"}
    subject, text = messages.staff_email(kind, labelled, tenant, loc, "https://admin.example.se")
    assert "Bord: 3, 4" in text and UUID_A not in subject + text and UUID_B not in subject + text
    subject, text = messages.staff_email(kind, old, tenant, loc, "https://admin.example.se")
    assert "Bord: se bokningen i admin" in text and UUID_A not in subject + text


def test_a_change_texted_with_the_card_link_sends_only_the_email(env):
    """mark-arrived texts the card link (it says the time and the party):
    the change notice of the same edit sends its email, not a second SMS."""
    module, ses, sns = env
    item = booking(notice={"id": "c" * 32, "type": "changed", "at": (NOW - timedelta(seconds=5)).isoformat(),
                           "smsBy": "card_link"})
    assert run(module, record(item)) == {"batchItemFailures": []}
    assert sns.calls == []
    assert [c["Destination"]["ToAddresses"] for c in ses.calls] == [["anna@example.se"]]


def test_stale_reservation_notice_logs_type_id_and_tenant(env, caplog):
    module, ses, _ = env
    new = booking(notice={"id": "x" * 32, "type": "reminder", "at": "2026-09-16T00:00:00Z"})
    with caplog.at_level("WARNING"):
        run(module, record(new, old=booking(notice={"id": "o" * 32, "type": "confirmed", "at": "2026-09-01T00:00:00Z"})))
    assert ses.calls == []
    line = next(m for m in caplog.messages if "stale_notice" in m)
    assert json.loads(line) == {"skip": "stale_notice", "notice": "reminder", "id": "x" * 32, "tenantId": TENANT_A}


def test_an_aws_error_that_stops_a_record_logs_only_its_code(env, caplog, monkeypatch):
    module, _, _ = env
    refused = ClientError({"Error": {"Code": "MessageRejected",
                                     "Message": "Email address failed the check: anna@example.se"}}, "SendEmail")

    def boom(record):
        raise refused
    monkeypatch.setattr(module, "_reservation", boom)
    with caplog.at_level("ERROR"):
        result = run(module, record(booking(), event_name="INSERT", seq="7"))
    assert result == {"batchItemFailures": [{"itemIdentifier": "7"}]}
    assert "anna@example.se" not in caplog.text and "Traceback" not in caplog.text
    assert json.loads(next(m for m in caplog.messages if '"failed": "record"' in m)) == {
        "failed": "record", "sequence": "7", "code": "MessageRejected"}


def test_a_plain_bug_that_stops_a_record_keeps_its_traceback(env, caplog, monkeypatch):
    module, _, _ = env

    def boom(record):
        raise KeyError("oops")
    monkeypatch.setattr(module, "_reservation", boom)
    with caplog.at_level("ERROR"):
        result = run(module, record(booking(), event_name="INSERT", seq="8"))
    assert result == {"batchItemFailures": [{"itemIdentifier": "8"}]}
    assert "Traceback" in caplog.text and "KeyError" in caplog.text


def test_an_odd_letter_in_the_name_is_texted_in_gsm_and_mailed_as_typed(env):
    module, ses, sns = env
    run(module, record(booking(customerName="Zoë Łuk"), event_name="INSERT"))
    assert "Hej Zoe!" in sns.calls[0]["Message"]
    assert module.sms.is_gsm(sns.calls[0]["Message"])
    assert "Zoë" in ses.calls[0]["Message"]["Body"]["Text"]["Data"]


# --- the restaurant's own e-mail ---

def _failed_fee():
    return record(booking(status="no_show_charge_failed", payment={"kind": "no_show", "amount": 60000, "attempt": 1},
                          notice={"id": "e" * 32, "type": "fee_failed", "at": NOW.isoformat()}), old=booking(), seq="9")


def test_a_throttled_restaurant_email_is_retried_when_nothing_else_went_out(env):
    module, ses, _ = env
    ses.fail = ["Throttling"]
    assert run(module, _failed_fee()) == {"batchItemFailures": [{"itemIdentifier": "9"}]}
    assert run(module, _failed_fee()) == {"batchItemFailures": []}
    assert [c["Destination"]["ToAddresses"] for c in ses.calls] == [["soder@roma.se"]]


def test_a_refused_restaurant_email_is_logged_not_retried(env, caplog):
    module, ses, _ = env
    ses.fail = ["MessageRejected"]
    assert run(module, _failed_fee()) == {"batchItemFailures": []}
    assert '"failed": "staff_email"' in caplog.text


def test_a_throttled_restaurant_email_after_the_guests_is_only_logged(env, caplog):
    module, ses, sns = env
    ses.fail = [None, "Throttling"]
    assert run(module, record(booking(), event_name="INSERT")) == {"batchItemFailures": []}
    assert [c["Destination"]["ToAddresses"] for c in ses.calls] == [["anna@example.se"]]
    assert '"failed": "staff_email"' in caplog.text


# --- bookings by the phone assistant ---

def _prod_sms_off(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    _sms_off()


@pytest.mark.parametrize("kind", ["confirmed", "changed", "cancelled_by_guest"])
def test_an_assistant_booking_without_email_is_texted_with_sms_off(env, monkeypatch, kind):
    """The guest only has the call: without the SMS nothing in writing ever reaches them."""
    module, _, sns = env
    _prod_sms_off(monkeypatch)
    item = booking(customerEmail=None, source="phone", createdBy=f"agent:{LOC_A}",
                   notice={"id": "p" * 32, "type": kind, "at": NOW.isoformat()})
    run(module, record(item, event_name="INSERT"))
    assert len(sns.calls) == 1


@pytest.mark.parametrize("extra", [
    {"createdBy": "staff-sub", "customerEmail": None},                       # staff: the restaurant's setting
    {"createdBy": f"agent:{LOC_A}"},                                         # has an e-mail
    {"createdBy": f"agent:{LOC_A}", "customerEmail": None, "kind": "reminder"},
])
def test_other_phone_bookings_follow_the_sms_setting(env, monkeypatch, extra):
    module, _, sns = env
    _prod_sms_off(monkeypatch)
    kind = extra.get("kind", "confirmed")
    item = booking(source="phone", notice={"id": "p" * 32, "type": kind, "at": NOW.isoformat()},
                   **{"customerEmail": "anna@example.se", **{k: v for k, v in extra.items() if k != "kind"}})
    run(module, record(item, event_name="INSERT"))
    assert sns.calls == []
