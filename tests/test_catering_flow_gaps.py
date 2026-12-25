"""Catering flow gaps: owner notices first and alerted when lost, per-step
retries, the owner's
SMS number, revised offers and voided signatures in the guest texts, the
offer version guard on sign/accept, the guest's confirmation after signing
(customer first), the binding owner SMS and the last-day countersign
reminder. Both sign orders."""

import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from error_body import err
from shared import catering as c
from shared import catering_messages as m
from test_catering import (LOC_A, LOCATION_TABLE, SETTINGS, TENANT_A, FakeClient, body_of, create, env, guest,  # noqa: F401
                           load, location_item, sent_offer, staff, stream_record)
from test_catering_v2 import cf, customer_signs, locked  # noqa: F401

NOW = datetime(2026, 10, 1, 10, 0, tzinfo=timezone.utc)
DASHES = (chr(0x2013), chr(0x2014))


@pytest.fixture
def notify(env):  # noqa: F811
    module = load("notification", "cat_notify_gaps")
    ses, sns = FakeClient(), FakeClient()
    module._clients.update(ses=ses, sns=sns)
    module._now = lambda: NOW
    return module, ses, sns


def _throttle(op):
    return ClientError({"Error": {"Code": "Throttling", "Message": "slow down"}}, op)


def _alerts(caplog):
    out = []
    for r in caplog.records:
        try:
            data = json.loads(r.getMessage())
        except (TypeError, ValueError):
            continue
        if isinstance(data, dict) and data.get("alert") == "CATERING_OWNER_NOT_NOTIFIED":
            out.append((r.levelno, data))
    return out


def _set_settings(env, location=None, **changes):  # noqa: F811
    env.res.Table(LOCATION_TABLE).put_item(Item=location_item(
        TENANT_A, LOC_A, cateringSettings={k: v for k, v in {**SETTINGS, **changes}.items() if v is not None},
        **(location or {})))
    from shared import tenant
    tenant.reset_caches()


# --- 1. owner steps first, alert when the owner is not told -------------------------------------

def test_a_transient_owner_failure_retries_before_the_guest_hears(env, notify):  # noqa: F811
    module, ses, sns = notify

    class Failing(FakeClient):
        def send_email(self, **kw):
            if kw["Destination"]["ToAddresses"] == ["agare@roma.se"]:
                raise _throttle("SendEmail")
            super().send_email(**kw)
    failing = Failing()
    module._clients["ses"] = failing
    rid = body_of(create(env))["requestId"]
    item = c.load(LOC_A, rid)
    out = module.handler({"Records": [stream_record(item, old={})]}, None)
    assert out["batchItemFailures"]  # the record is retried
    assert failing.calls == [] and sns.calls == []  # nothing (and no guest e-mail) went out


def test_a_lost_owner_sms_alone_is_no_alert(env, notify, caplog):  # noqa: F811
    module, ses, sns = notify

    class Failing(FakeClient):
        def publish(self, **kw):
            raise _throttle("Publish")
    module._clients["sns"] = Failing()
    rid = body_of(create(env))["requestId"]
    caplog.set_level(logging.INFO)
    out = module.handler({"Records": [stream_record(c.load(LOC_A, rid), old={})]}, None)
    assert out == {"batchItemFailures": []}  # no guard table: the owner e-mail went out, not resent
    assert [x["Destination"]["ToAddresses"] for x in ses.calls] == [["agare@roma.se"], ["anna@example.se"]]
    assert _alerts(caplog) == []  # the owner got the e-mail


def test_an_email_only_owner_is_no_alert(env, notify, caplog):  # noqa: F811
    module, ses, sns = notify
    _set_settings(env, notifyPhone=None)  # and the location's number is a landline
    rid = body_of(create(env))["requestId"]
    caplog.set_level(logging.INFO)
    assert module.handler({"Records": [stream_record(c.load(LOC_A, rid), old={})]}, None) == \
        {"batchItemFailures": []}
    assert sns.calls == [] and len(ses.calls) == 2
    assert _alerts(caplog) == []


def test_no_owner_contact_at_all_is_alerted_once(env, notify, caplog, monkeypatch):  # noqa: F811
    module, ses, sns = notify
    monkeypatch.setattr(module, "_owner_contacts", lambda *_: (None, None))
    rid = body_of(create(env))["requestId"]
    caplog.set_level(logging.INFO)
    assert module.handler({"Records": [stream_record(c.load(LOC_A, rid), old={})]}, None) == \
        {"batchItemFailures": []}
    ((level, alert),) = _alerts(caplog)
    assert level == logging.ERROR and alert["reason"] == "no_contact" and alert["requestId"] == rid
    assert alert["notice"] == "catering_request_received" and alert["tenantId"] == TENANT_A


def test_every_owner_step_failing_is_alerted_once(env, notify, caplog):  # noqa: F811
    module, ses, sns = notify
    rejected = ClientError({"Error": {"Code": "MessageRejected", "Message": "no"}}, "SendEmail")

    class FailingSes(FakeClient):
        def send_email(self, **kw):
            if kw["Destination"]["ToAddresses"] == ["agare@roma.se"]:
                raise rejected
            super().send_email(**kw)

    class FailingSns(FakeClient):
        def publish(self, **kw):
            raise rejected
    module._clients.update(ses=FailingSes(), sns=FailingSns())
    rid = body_of(create(env))["requestId"]
    caplog.set_level(logging.INFO)
    assert module.handler({"Records": [stream_record(c.load(LOC_A, rid), old={})]}, None) == \
        {"batchItemFailures": []}
    ((_, alert),) = _alerts(caplog)
    assert alert["reason"] == "send_failed"
    assert [x["Destination"]["ToAddresses"] for x in module._clients["ses"].calls] == [["anna@example.se"]]


def _allowance_used_up(monkeypatch, module):
    monkeypatch.setattr(module.sms_quota, "claim", lambda tenant_id, limit: (False, "2026-10"))
    monkeypatch.setattr(module.sms_quota, "record_fallback", lambda tenant_id, month=None: True)


def test_owner_sms_over_the_allowance_when_the_owner_email_failed_is_alerted(env, notify, caplog, monkeypatch):  # noqa: F811
    # The owner's SMS is not sent (allowance used up) and the e-mail it would fall back to failed:
    # the owner heard nothing, so the alert must fire (a dropped SMS is not "sent").
    module, ses, sns = notify
    _allowance_used_up(monkeypatch, module)
    rejected = ClientError({"Error": {"Code": "MessageRejected", "Message": "no"}}, "SendEmail")

    class FailingSes(FakeClient):
        def send_email(self, **kw):
            if kw["Destination"]["ToAddresses"] == ["agare@roma.se"]:
                raise rejected
            super().send_email(**kw)
    module._clients["ses"] = FailingSes()
    rid = body_of(create(env))["requestId"]
    caplog.set_level(logging.INFO)
    assert module.handler({"Records": [stream_record(c.load(LOC_A, rid), old={})]}, None) == \
        {"batchItemFailures": []}
    assert sns.calls == []
    ((_, alert),) = _alerts(caplog)
    assert alert["reason"] == "send_failed"


def test_owner_sms_over_the_allowance_is_no_alert_when_the_owner_email_went_out(env, notify, caplog, monkeypatch):  # noqa: F811
    module, ses, sns = notify
    _allowance_used_up(monkeypatch, module)
    rid = body_of(create(env))["requestId"]
    caplog.set_level(logging.INFO)
    assert module.handler({"Records": [stream_record(c.load(LOC_A, rid), old={})]}, None) == \
        {"batchItemFailures": []}
    assert sns.calls == []
    assert [x["Destination"]["ToAddresses"] for x in ses.calls] == [["agare@roma.se"], ["anna@example.se"]]
    assert _alerts(caplog) == []


def test_a_phone_only_owner_over_the_allowance_is_alerted(env, notify, caplog, monkeypatch):  # noqa: F811
    # No owner e-mail, only a textable phone, and the allowance is used up: nothing reaches the owner.
    module, ses, sns = notify
    _allowance_used_up(monkeypatch, module)
    monkeypatch.setattr(module, "_owner_contacts", lambda *_: (None, "+46701234567"))
    rid = body_of(create(env))["requestId"]
    caplog.set_level(logging.INFO)
    assert module.handler({"Records": [stream_record(c.load(LOC_A, rid), old={})]}, None) == \
        {"batchItemFailures": []}
    assert sns.calls == []
    ((_, alert),) = _alerts(caplog)
    assert alert["reason"] == "send_failed"


def test_a_retried_owner_failure_is_no_alert(env, notify, caplog):  # noqa: F811
    module, ses, sns = notify
    tries = []

    class FlakySes(FakeClient):
        def send_email(self, **kw):
            if kw["Destination"]["ToAddresses"] == ["agare@roma.se"] and not tries:
                tries.append(1)
                raise _throttle("SendEmail")
            super().send_email(**kw)
    module._clients["ses"] = flaky = FlakySes()
    rid = body_of(create(env))["requestId"]
    record = stream_record(c.load(LOC_A, rid), old={})
    caplog.set_level(logging.INFO)
    assert module.handler({"Records": [record]}, None)["batchItemFailures"]
    assert module.handler({"Records": [record]}, None) == {"batchItemFailures": []}
    assert [x["Destination"]["ToAddresses"] for x in flaky.calls] == [["agare@roma.se"], ["anna@example.se"]]
    assert _alerts(caplog) == []


@pytest.fixture
def guarded(env, monkeypatch):  # noqa: F811
    import boto3
    from tenant_support import REGION
    boto3.client("dynamodb", region_name=REGION).create_table(
        TableName="gaps-guard", BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"}])
    monkeypatch.setenv("REQUEST_GUARD_TABLE_NAME", "gaps-guard")
    return env


def test_a_transient_guest_failure_after_the_owner_is_retried_without_resending(guarded, notify):
    module, ses, sns = notify
    tries = []

    class FlakySes(FakeClient):
        def send_email(self, **kw):
            if kw["Destination"]["ToAddresses"] == ["anna@example.se"] and not tries:
                tries.append(1)
                raise _throttle("SendEmail")
            super().send_email(**kw)
    module._clients["ses"] = flaky = FlakySes()
    rid = body_of(create(guarded))["requestId"]
    record = stream_record(c.load(LOC_A, rid), old={})
    assert module.handler({"Records": [record]}, None)["batchItemFailures"]  # retried
    assert module.handler({"Records": [record]}, None) == {"batchItemFailures": []}
    # each message exactly once: the retry skipped the owner e-mail and SMS
    assert [x["Destination"]["ToAddresses"] for x in flaky.calls] == [["agare@roma.se"], ["anna@example.se"]]
    assert len(sns.calls) == 1
    # a later replay of the whole record sends nothing
    assert module.handler({"Records": [record]}, None) == {"batchItemFailures": []}
    assert len(flaky.calls) == 2 and len(sns.calls) == 1


def test_a_run_killed_in_a_step_is_taken_over_when_its_lease_ends(guarded, notify, monkeypatch):
    class Killed(BaseException):
        pass

    def killed(**_kw):
        raise Killed
    module, ses, sns = notify
    rid = body_of(create(guarded))["requestId"]
    record = stream_record(c.load(LOC_A, rid), old={})
    with monkeypatch.context() as m, pytest.raises(Killed):
        m.setattr(sns, "publish", killed)
        module.handler({"Records": [record]}, None)
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    assert module.handler({"Records": [record]}, None)["batchItemFailures"]  # the lease still runs
    module._now = lambda: NOW + timedelta(seconds=40)
    assert module.handler({"Records": [record]}, None) == {"batchItemFailures": []}
    # the owner's e-mail was done, the owner's SMS and the guest's e-mail were not
    assert [x["Destination"]["ToAddresses"] for x in ses.calls] == [["agare@roma.se"], ["anna@example.se"]]
    assert len(sns.calls) == 1


def test_every_owner_contact_sent_raises_no_alert(env, notify, caplog):  # noqa: F811
    module, ses, sns = notify
    rid = body_of(create(env))["requestId"]
    caplog.set_level(logging.INFO)
    module.handler({"Records": [stream_record(c.load(LOC_A, rid), old={})]}, None)
    assert _alerts(caplog) == []


# --- 2. the owner's SMS number -----------------------------------------------------------------

@pytest.mark.parametrize("notify_phone, location_phone, expected", [
    ("+46709999999", "+46701111111", "+46709999999"),
    ("+447700900123", "+46701111111", "+46701111111"),  # foreign: falls through
    ("+46812345678", "+46701111111", "+46701111111"),  # landline: falls through
    (None, "+46701111111", "+46701111111"),
    (None, "+46812345678", None),
    ("+447700900123", "+46812345678", None),
])
def test_owner_sms_goes_to_the_first_textable_number(env, notify, notify_phone, location_phone, expected):  # noqa: F811
    module, _, _ = notify
    location = {"phoneNumber": location_phone, "cateringSettings": {"notifyPhone": notify_phone}}
    assert module._owner_contacts({}, location)[1] == expected


# --- 3. revised offers and voided signatures ---------------------------------------------------

BASE = {"customerName": "Anna Svensson", "customerEmail": "anna@example.se", "deliveryDate": "2026-10-20",
        "deliveryTime": "12:00", "guests": 40, "validUntil": "2026-10-08", "countersignBy": "2026-10-19",
        "offer": {"totals": {"total": 1000000}, "validUntil": "2026-10-08"}}
TENANT, LOCATION = {"name": "Roma"}, {"name": "Södermalm"}
CF = {"signing": {"signOrder": "customer_first"}}


@pytest.mark.parametrize("order", [CF, {"signing": {}}])
def test_first_version_texts_are_unchanged(order):
    item = {**BASE, **order, "notice": {"type": "catering_offer_sent", "version": 1}}
    subject, text, _ = m.guest_email("catering_offer_sent", item, TENANT, LOCATION, "L")
    assert subject.startswith("Din cateringoffert från") and "har ändrat offerten" not in text
    assert "är klar" in m.guest_sms("catering_offer_sent", item, TENANT, LOCATION, "L")


@pytest.mark.parametrize("order", [CF, {"signing": {}}])
def test_a_later_version_the_guest_never_saw_reads_as_the_first(order):
    item = {**BASE, **order, "currentOfferVersion": 2, "notice": {"type": "catering_offer_sent", "version": 2}}
    subject, text, _ = m.guest_email("catering_offer_sent", item, TENANT, LOCATION, "L")
    assert subject.startswith("Din cateringoffert från") and "har ändrat offerten" not in text
    assert "är klar" in m.guest_sms("catering_offer_sent", item, TENANT, LOCATION, "L")


@pytest.mark.parametrize("order", [CF, {"signing": {}}])
def test_a_revised_offer_says_so(order):
    item = {**BASE, **order, "currentOfferVersion": 2,
            "notice": {"type": "catering_offer_sent", "version": 2, "revised": True}}
    subject, text, html = m.guest_email("catering_offer_sent", item, TENANT, LOCATION, "L")
    name = subject.removeprefix("Uppdaterad cateringoffert från ")
    assert subject != name
    assert f"{name} har ändrat offerten (version 2)." in text and "Din tidigare signatur" not in text
    sms = m.guest_sms("catering_offer_sent", item, TENANT, LOCATION, "L")
    assert "uppdaterad (version 2)" in sms and sms.endswith("L")
    for t in (subject, text, html, sms):
        assert not any(d in t for d in DASHES)


def test_a_voided_signature_asks_to_sign_again():
    item = {**BASE, **CF, "notice": {"type": "catering_offer_sent", "version": 3, "revised": True, "resign": True}}
    _, text, _ = m.guest_email("catering_offer_sent", item, TENANT, LOCATION, "L")
    assert "(version 3). Din tidigare signatur gäller inte längre, signera den nya versionen." in text
    assert "Din tidigare signatur gäller inte längre" in m.guest_sms("catering_offer_sent", item, TENANT, LOCATION, "L")


def test_revising_a_signed_offer_marks_the_notice_resign(cf):  # noqa: F811
    from test_catering import OFFER
    rid, token = locked(cf)
    assert not {"resign", "revised"} & set(c.load(LOC_A, rid)["notice"])  # the guest's first offer
    assert body_of(staff(cf, "POST", "/offer/version", body=OFFER, request_id=rid))["currentOfferVersion"] == 2
    notice = c.load(LOC_A, rid)["notice"]
    assert notice["version"] == 2 and notice["revised"] is True  # v1 reached the guest
    assert "resign" not in notice  # not signed yet: nothing voided
    customer_signs(cf, rid, token)
    staff(cf, "POST", "/offer/version", body=OFFER, request_id=rid)
    notice = c.load(LOC_A, rid)["notice"]
    assert notice["type"] == "catering_offer_sent" and notice["version"] == 3 and notice["resign"] is True


def _guest_texts(item):
    from shared import tenant
    tenant_row = tenant.get_tenant(TENANT_A)
    location = tenant.get_location(TENANT_A, LOC_A)
    return (m.guest_email("catering_offer_sent", item, tenant_row, location, "L")[:2],
            m.guest_sms("catering_offer_sent", item, tenant_row, location, "L"))


def test_restaurant_first_unsent_versions_are_not_a_revision(env):  # noqa: F811
    from test_catering import OFFER, restaurant_signs
    rid = body_of(create(env))["requestId"]
    staff(env, "POST", "/offer/version", body=OFFER, request_id=rid)  # v1 locked, never sent
    staff(env, "POST", "/offer/version", body=OFFER, request_id=rid)  # v2 locked
    restaurant_signs(env, rid)  # v2 signed and sent
    item = c.load(LOC_A, rid)
    assert item["notice"]["type"] == "catering_offer_sent" and item["notice"]["version"] == 2
    assert "revised" not in item["notice"] and item["guestOfferSent"] is True
    (subject, text), sms = _guest_texts(item)
    assert subject.startswith("Din cateringoffert från") and "har ändrat offerten" not in text
    assert "är klar" in sms and "uppdaterad" not in sms


def test_restaurant_first_revision_after_a_change_request_says_so(env):  # noqa: F811
    from test_catering import OFFER, restaurant_signs
    rid, token = sent_offer(env)
    assert guest(env, "POST", "/change", rid, token, {"message": "Fler gäster"})["statusCode"] == 200
    staff(env, "POST", "/offer/version", body=OFFER, request_id=rid)  # v2
    restaurant_signs(env, rid)
    item = c.load(LOC_A, rid)
    assert item["notice"]["version"] == 2 and item["notice"]["revised"] is True
    (subject, text), sms = _guest_texts(item)
    assert subject.startswith("Uppdaterad cateringoffert från") and "(version 2)" in text
    assert "uppdaterad (version 2)" in sms


# --- 4. the offer version guard ---------------------------------------------------------------

@pytest.mark.parametrize("order", ["cf", "legacy"])
def test_sign_refuses_a_version_the_guest_has_not_seen(env, monkeypatch, order):  # noqa: F811
    from shared import catering_signing as sign
    from test_catering import OFFER
    if order == "cf":
        monkeypatch.setattr(sign, "NEW_SIGN_ORDER", c.CUSTOMER_FIRST)
        rid, token = locked(env)
        staff(env, "POST", "/offer/version", body=OFFER, request_id=rid)
    else:
        rid, token = sent_offer(env)
    current = int(c.load(LOC_A, rid)["currentOfferVersion"])
    stale = guest(env, "POST", "/sign", rid, token, {"offerVersion": current - 1 or 99})
    assert stale["statusCode"] == 409 and body_of(stale) == err("offer_changed")
    bad = guest(env, "POST", "/sign", rid, token, {"offerVersion": "1"})
    assert bad["statusCode"] == 400
    assert guest(env, "POST", "/sign", rid, token, {"offerVersion": current})["statusCode"] == 200


def test_sign_without_a_version_still_works(cf):  # noqa: F811
    rid, token = locked(cf)
    assert guest(cf, "POST", "/sign", rid, token)["statusCode"] == 200


def test_accept_is_refused_whatever_version_the_guest_sends(cf):  # noqa: F811
    rid, token = locked(cf)
    for body in ({"name": "Anna Svensson", "acceptTerms": True, "offerVersion": 1},
                 {"name": "Anna Svensson", "acceptTerms": True}):
        refused = guest(cf, "POST", "/accept", rid, token, body)
        assert refused["statusCode"] == 409 and body_of(refused) == err("acceptance_not_allowed")
    assert c.load(LOC_A, rid)["status"] == "offer_sent"


# --- 5. the guest's confirmation after signing (customer first) -------------------------------

def test_guest_gets_a_confirmation_after_signing_first():
    assert m.ROUTING["catering_customer_signed"] == (True, False, True, True)
    subject, text, html = m.guest_email("catering_customer_signed", {**BASE, **CF}, TENANT, LOCATION, "L")
    assert subject.startswith("Du har signerat offerten, ")
    assert "senast 19 oktober 2026" in text and "bindande när båda har signerat" in text
    assert "Du får ett mejl när det är klart" in text and "Visa offerten" in text and 'href="L"' in html
    for t in (subject, text, html):
        assert not any(d in t for d in DASHES)


def test_guest_who_accepted_reads_accepted_not_signed():
    item = {**BASE, "signing": {"signOrder": "customer_first",
                                "signatures": {"customer": {"method": "simple_acceptance"}}}}
    subject, text, _ = m.guest_email("catering_customer_signed", item, TENANT, LOCATION, "L")
    assert subject.startswith("Du har godkänt offerten, ") and "Du har godkänt offerten för" in text
    assert "har signerat offerten" not in text
    assert "har godkänt cateringofferten" in m.owner_sms("catering_customer_signed", item, TENANT, LOCATION, "A")
    assert "har godkänt offerten" in m.owner_email("catering_customer_signed", item, TENANT, LOCATION, "A")[1]


def test_bankid_customer_first_sends_the_signed_mail(cf, notify):  # noqa: F811
    module, ses, _ = notify
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    guest(cf, "POST", "/sign/status", rid, token)
    assert body_of(guest(cf, "POST", "/sign/status", rid, token))["status"] == "complete"
    item = c.load(LOC_A, rid)
    assert item["notice"]["type"] == "catering_customer_signed"
    module.handler({"Records": [stream_record(item, old={**item, "notice": {"id": "old"}})]}, None)
    guest_mail = next(x for x in ses.calls if x["Destination"] == {"ToAddresses": ["anna@example.se"]})
    assert guest_mail["Message"]["Subject"]["Data"].startswith("Du har signerat offerten, ")


def test_customer_signed_notice_mails_the_guest_and_the_owner(cf, notify):  # noqa: F811
    module, ses, sns = notify
    rid, token = locked(cf)
    customer_signs(cf, rid, token)
    item = c.load(LOC_A, rid)
    assert item["notice"]["type"] == "catering_customer_signed"
    assert module.handler({"Records": [stream_record(item, old={**item, "notice": {"id": "old"}})]}, None) == \
        {"batchItemFailures": []}
    owner, guest_mail = ses.calls
    assert owner["Destination"] == {"ToAddresses": ["agare@roma.se"]}
    assert guest_mail["Destination"] == {"ToAddresses": ["anna@example.se"]}
    assert guest_mail["Message"]["Subject"]["Data"].startswith("Du har signerat offerten, ")
    assert f"/catering/{LOC_A}/{rid}" in guest_mail["Message"]["Body"]["Text"]["Data"]
    (sms,) = sns.calls
    assert sms["PhoneNumber"] == "+46709999999"


# --- 6. owner SMS when the contract is binding --------------------------------------------------

def test_owner_sms_on_signed_says_binding_for_customer_first():
    text = m.owner_sms("catering_signed", {**BASE, **CF}, TENANT, LOCATION, "A")
    assert "signerat av båda och bindande" in text and text.endswith(": A")
    legacy = m.owner_sms("catering_signed", {**BASE, "signing": {}}, TENANT, LOCATION, "A")
    assert "har signerat cateringofferten" in legacy and "har signerad" not in legacy
    accepted = m.owner_sms("catering_signed", {**BASE, "signature": {"method": "simple_acceptance"}}, TENANT,
                           LOCATION, "A")
    assert "har godkänt cateringofferten" in accepted
    for t in (text, legacy, accepted):
        assert not any(d in t for d in DASHES)


# --- 7. the last-day countersign reminder ----------------------------------------------------

def _lifecycle(env, item, old):  # noqa: F811
    return env.m["lifecycle"].handler({"Records": [stream_record(item, old=old)]},
                                      SimpleNamespace(invoked_function_arn="arn:fn"))


def _created(env):  # noqa: F811
    return {x[1]["Name"]: x[1] for x in env.sched.calls if x[0] == "create"}


def test_last_day_countersign_reminder(cf):  # noqa: F811
    rid, token = locked(cf)
    sent = c.load(LOC_A, rid)
    customer_signs(cf, rid, token)
    signed_by_customer = c.load(LOC_A, rid)
    assert _lifecycle(cf, signed_by_customer, sent) == {"batchItemFailures": []}
    # 10:00 Stockholm on countersignBy 2026-10-19
    created = _created(cf)
    assert created[f"countersign-lastday-{rid}"]["ScheduleExpression"] == "at(2026-10-19T08:00:00)"
    assert f"countersign-reminder-{rid}" in created
    # a stream retry replaces the schedule (one per request)
    _lifecycle(cf, signed_by_customer, sent)
    assert ("delete", {"Name": f"countersign-lastday-{rid}", "GroupName": "dev-catering"}) in cf.sched.calls
    remind = {"action": "remind", "kind": "countersign_last", "locationId": LOC_A, "requestId": rid}
    assert cf.m["lifecycle"].handler(remind, None) == {"result": "reminded"}
    notice = c.load(LOC_A, rid)["notice"]
    assert notice["type"] == "catering_countersign_reminder" and notice["lastDay"] is True
    item = c.load(LOC_A, rid)
    assert "sista dagen" in m.owner_sms("catering_countersign_reminder", item, TENANT, LOCATION, "A")
    assert m.owner_email("catering_countersign_reminder", item, TENANT, LOCATION, "A")[0].startswith("Sista dagen")
    from test_catering_v2 import restaurant_countersigns
    restaurant_countersigns(cf, rid)
    signed = c.load(LOC_A, rid)
    _lifecycle(cf, signed, signed_by_customer)
    assert ("delete", {"Name": f"countersign-lastday-{rid}", "GroupName": "dev-catering"}) in cf.sched.calls
    assert cf.m["lifecycle"].handler(remind, None) == {"result": "moved_on"}


def test_no_regular_countersign_reminder_on_or_after_the_last_day(cf):  # noqa: F811
    rid, token = locked(cf)
    sent = c.load(LOC_A, rid)
    customer_signs(cf, rid, token)
    item = {**c.load(LOC_A, rid), "countersignBy": "2026-10-02"}  # 10:00 local = 08:00 UTC, before NOW + 24 h
    _lifecycle(cf, item, sent)
    created = _created(cf)
    assert created[f"countersign-lastday-{rid}"]["ScheduleExpression"] == "at(2026-10-02T08:00:00)"
    assert f"countersign-reminder-{rid}" not in created


def test_ordinary_countersign_reminder_text_is_unchanged():
    assert m.owner_sms("catering_countersign_reminder", {**BASE, **CF}, TENANT, LOCATION, "A").startswith(
        "Booqy: påminnelse")
