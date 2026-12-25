"""What the phone agent tells and sends: a cancellation the caller made, a
text only where one can arrive, and the callback summary to the restaurant."""

import json
from datetime import timedelta

import pytest
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from shared import tenant
from shared.agent_model import Turn
from shared.features import phone_agent as pa
from shared.features.phone_agent import copy
from test_phone_agent_calls import NUMBER, Phone, live  # noqa: F401 (fixture)
from tenant_support import LOCATION_TABLE_DEFAULT as LOCATION_TABLE, TENANT_TABLE
from test_phone_agent_support import CALLER, LOC_A, TENANT_A, env, load
from test_phone_agent_v2 import TOMORROW, _ex

assert env and live
FOREIGN = "+12025550123"


def _bodies(e, fn):
    return [json.loads(event["body"]) for name, _, event in e.invoke.calls if name == fn]


# --- cancel -----------------------------------------------------------------------------------------

def test_a_cancel_is_recorded_as_the_guests_and_confirmed_like_a_receipt(env):
    env.invoke.listed[TOMORROW] = [{"reservationId": "r9", "customerPhone": CALLER, "status": "reserved",
                                    "date": TOMORROW, "startTime": "19:00", "partySize": 2}]
    ex = _ex(env)
    ex.run("find_reservations", {})
    out = ex.run("cancel_reservation", {"reservationId": "r9", "confirmed": True})
    (body,) = _bodies(env, "mark-arrived")
    assert body["cancelledBy"] == "guest" and body["status"] == "cancelled"
    assert out["cancelled"] is True
    assert "Din bokning är avbokad. Hoppas vi ses en annan gång!" in out["say"]
    assert "Never apologise" in out["say"] and "never mention a fee" in out["say"]


# --- confirmation text ------------------------------------------------------------------------------

def _book(e, **kw):
    e.availability.set(TOMORROW, ["19:00"])
    spoken = kw.pop("spoken", None)
    ex = _ex(e, **kw)
    hold = ex.run("hold_table", {"date": TOMORROW, "time": "19:00", "partySize": 2})["holdId"]
    return ex.run("create_reservation", {"holdId": hold, "name": "Anna", "confirmed": True,
                                         **({"phone": spoken} if spoken else {})})


@pytest.mark.parametrize("caller, spoken, by", [
    (CALLER, None, "sms"), (FOREIGN, None, None),
    (None, "070 999 88 77", "sms"), (None, "+44 20 7946 0958", None), (None, None, None)])
def test_a_confirmation_text_is_told_only_to_a_number_it_reaches(env, caller, spoken, by):
    done = _book(env, caller=caller, spoken=spoken)
    assert done["booked"] is True and done["confirmationBy"] == by


@pytest.mark.parametrize("caller, expected", [(CALLER, copy.PHONE_KNOWN), (FOREIGN, copy.PHONE_NO_TEXT),
                                              (None, copy.PHONE_HIDDEN)])
def test_the_prompt_promises_a_text_only_when_one_can_arrive(live, caller, expected):
    live.model.responses = [Turn(text="[sv] Hur många blir ni?")]
    seen = []
    real = live.model.converse
    live.model.converse = lambda system, *a, **kw: seen.append(system) or real(system, *a, **kw)
    Phone(live, caller=caller).say("Hej, jag vill boka ett bord")
    (system,) = seen
    assert expected in system
    assert (copy.PHONE_KNOWN in system) is (caller == CALLER)
    assert "confirmation comes by text" not in copy.PHONE_NO_TEXT + copy.PHONE_HIDDEN


# --- callback summary -------------------------------------------------------------------------------

def _mails(e):
    return [c["notice"] for c in e.lam.calls if c.get("notice", {}).get("kind") == "phone-agent.callback-summary"]


def _location_email(e, email):
    update = ("SET email = :e", {":e": email}) if email else ("REMOVE email", {})
    e.res.Table(LOCATION_TABLE).update_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": f"LOCATION#{LOC_A}"},
                                            UpdateExpression=update[0],
                                            **({"ExpressionAttributeValues": update[1]} if update[1] else {}))
    tenant.reset_caches()


def _callback(e, talk, **request):
    return e.live.add_callback_for(talk.row())(**{"name": "Anna", "phone": CALLER, "topic": "booking sent",
                                                   "preferred": "after 3", **request})


def test_one_mail_per_callback_at_the_end_with_the_corrections(live, monkeypatch):
    monkeypatch.setenv("ADMIN_DASHBOARD_URL", "https://admin.example/")
    _location_email(live, "bistro@example.se")
    phone = Phone(live)
    _callback(live, phone)
    _callback(live, phone, phone="+46702222222", topic="other allergy")
    assert not _mails(live)                                      # not before the call ends
    phone.hang_up()
    phone.event("call_ended")
    (mail,) = _mails(live)
    assert (mail["channel"], mail["to"], mail["subject"]) == ("email", "bistro@example.se", "Ring tillbaka")
    assert mail["tenantId"] == TENANT_A and mail["locationId"] == LOC_A
    for part in ("Anna", "+46702222222", "Bokning", "Övrigt: allergy", "after 3",
                 "https://admin.example/bokningar"):
        assert part in mail["text"], part


def test_a_call_without_a_callback_sends_nothing(live):
    _location_email(live, "bistro@example.se")
    phone = Phone(live)
    phone.hang_up()
    assert not _mails(live)


def test_the_tenants_reply_address_is_used_and_no_address_is_an_error(live, caplog):
    _location_email(live, None)
    live.res.Table(TENANT_TABLE).update_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"},
                                             UpdateExpression="SET replyToEmail = :e",
                                             ExpressionAttributeValues={":e": "hej@example.se"})
    tenant.reset_caches()
    phone = Phone(live)
    _callback(live, phone)
    phone.hang_up()
    assert [m["to"] for m in _mails(live)] == ["hej@example.se"]

    live.res.Table(TENANT_TABLE).update_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"},
                                             UpdateExpression="REMOVE replyToEmail")
    tenant.reset_caches()
    live.lam.calls.clear()
    second = Phone(live, "ref-2")
    _callback(live, second)
    second.hang_up()
    assert not _mails(live) and second.row()["status"] == "processed"
    assert any(r.levelname == "ERROR" and "callback_summary" in r.message for r in caplog.records)


def test_a_failed_mail_invoke_does_not_break_the_call(live, caplog):
    _location_email(live, "bistro@example.se")
    phone = Phone(live)
    _callback(live, phone)

    def down(**kwargs):
        raise ClientError({"Error": {"Code": "ServiceException"}}, "Invoke")

    live.lam.invoke = down
    status, _ = phone.hang_up()
    assert status == 200 and phone.row()["status"] == "processed"
    assert "callback_summary" in caplog.text


def test_the_sweep_mails_a_callback_of_a_call_without_an_end_webhook(live):
    _location_email(live, "bistro@example.se")
    phone = Phone(live)
    _callback(live, phone)
    jobs = load("phone-agent-jobs")
    jobs._clients.update({"voice": live.voice, "lambda": live.lam})
    jobs.sweep(live.clock.value + timedelta(minutes=10))
    assert [m["to"] for m in _mails(live)] == ["bistro@example.se"]


def test_a_callback_noted_after_the_caller_hung_up_is_mailed_once(live):
    """The end webhook can arrive while the turn that notes the callback still runs."""
    _location_email(live, "bistro@example.se")
    phone = Phone(live)
    add = live.live.add_callback_for(phone.row())
    phone.hang_up()
    assert phone.row()["status"] == "processed" and not _mails(live)
    for topic in ("booking sent", "other allergy"):
        add(name="Anna", phone=CALLER, topic=topic)
    assert len(_mails(live)) == 1


def test_a_failed_minutes_check_does_not_lose_the_mail(live, monkeypatch):
    """The provider's retry finds the call processed, so nothing would send it later."""
    _location_email(live, "bistro@example.se")
    phone = Phone(live)
    _callback(live, phone)

    def down(*args, **kwargs):
        raise ClientError({"Error": {"Code": "InternalServerError"}}, "UpdateItem")

    monkeypatch.setattr(live.live.calls, "check_cap", down)
    try:
        phone.hang_up()
    except ClientError:
        pass
    assert len(_mails(live)) == 1


# --- the sweep's index ------------------------------------------------------------------------------

def _open_calls():
    return pa.table().query(IndexName="byNumber", KeyConditionExpression=Key("GSI1PK").eq("OPENCALL"))["Items"]


def _jobs(e):
    jobs = load("phone-agent-jobs")
    jobs._clients.update({"voice": e.voice, "lambda": e.lam})
    return jobs


def _unkey(call):
    """A row as written before the sweep had its index."""
    pa.table().update_item(Key={"PK": call["PK"], "SK": call["SK"]}, UpdateExpression="REMOVE GSI1PK, GSI1SK")


def _minutes():
    return [int(u["minutes"]) for u in pa.query_all(pa.tenant_pk(TENANT_A), "USAGE#")]


def test_an_open_call_is_in_the_index_until_it_is_processed(live):
    phone = Phone(live)
    (row,) = _open_calls()
    assert row["callId"] == phone.call_id and row["GSI1SK"] == row["startedAt"]
    phone.hang_up()
    assert _open_calls() == []
    assert live.live.number_row("OPENCALL") is None
    assert live.live.number_row(NUMBER)["SK"] == f"NUMBER#{NUMBER}"


def test_the_sweep_finds_calls_by_the_index_and_meters_once(live, monkeypatch):
    jobs = _jobs(live)
    phone = Phone(live)
    done = Phone(live, "ref-done")
    done.hang_up()

    def no_scan(expression):
        raise AssertionError("the sweep scanned")

    monkeypatch.setattr(jobs, "_scan", no_scan)
    later = live.clock.value.replace(minute=15)
    assert jobs.sweep(later) == {"ended": 1, "processed": 1}
    assert phone.row()["status"] == "processed" and _open_calls() == []
    total = _minutes()
    assert jobs.sweep(later.replace(minute=20)) == {"ended": 0, "processed": 0} and _minutes() == total


def test_a_stuck_ended_call_is_still_processed(live):
    phone = Phone(live)
    live.live.calls.end(phone.row(), live.clock.value, "hangup")     # no end webhook got further
    assert _open_calls()
    later = live.clock.value + timedelta(minutes=10)
    assert _jobs(live).sweep(later) == {"ended": 0, "processed": 1}
    assert phone.row()["status"] == "processed" and _open_calls() == []


def test_calls_without_the_keys_are_swept_hourly_and_keyed_nightly(live):
    jobs = _jobs(live)
    phone = Phone(live)
    _unkey(phone.row())
    at = live.clock.value
    assert jobs.sweep(at.replace(minute=25)) == {"ended": 0, "processed": 0}
    assert jobs.sweep(at.replace(minute=59) + timedelta(minutes=4)) == {"ended": 1, "processed": 1}

    second = Phone(live, "ref-2")
    _unkey(second.row())
    jobs.nightly(at)
    (row,) = _open_calls()
    assert row["callId"] == second.call_id and row["GSI1SK"] == row["startedAt"]


def test_a_call_removed_during_the_nightly_job_is_not_written_back(live, monkeypatch):
    jobs = _jobs(live)
    phone = Phone(live)
    _unkey(phone.row())
    gone = phone.row()
    pa.table().delete_item(Key={"PK": gone["PK"], "SK": gone["SK"]})
    monkeypatch.setattr(jobs, "_unprocessed_calls", lambda: [gone])
    jobs._index_calls()
    assert _open_calls() == []
