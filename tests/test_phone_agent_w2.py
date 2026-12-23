"""Phone agent findings 116 to 121: a transfer is not answered before the
provider did it, no callback without a number, a second callback request
updates the first, a move or cancellation is read back, one turn of a call at
a time, and a held sentence never outlives the call."""

import time
from datetime import timedelta

import pytest

from shared.features import phone_agent as pa
from shared.features.phone_agent import calls, copy
from shared.features.phone_agent.tools import Executor
from test_phone_agent_calls import NUMBER, Phone, live  # noqa: F401 (fixture)
from test_phone_agent_live import INIT_TOKEN, TOOLS, eleven, fn_url, signed, turn
from test_phone_agent_support import CALLER, LOC_A, TENANT_A, TODAY, env  # noqa: F401 (fixture)

assert live and env
TOMORROW = "2026-11-03"
HOOK = "/public/phone-agent/voice/webhook"
PERSON = "Hi, can I speak to a person please"


# --- 116: the provider's transfer is only asked for -------------------------------------------------

def _eleven_call(e, monkeypatch, ref):
    eleven(e, monkeypatch)
    _, init = fn_url(e, HOOK, {"caller_id": CALLER, "called_number": NUMBER, "conversation_id": ref},
                     {"x-booqy-webhook-token": INIT_TOKEN})
    return init["dynamic_variables"], [{"role": "assistant", "content": "Hej"}]


def _say(e, ids, history, text, tools=TOOLS):
    history.append({"role": "user", "content": text})
    status, reply, used = turn(e, {"booqy": ids, "tools": tools, "messages": list(history)})
    assert status == 200
    history.append({"role": "assistant", "content": reply})
    return reply, [t["name"] for t in used]


def _end(e, ids, ref, seconds=200):
    start = int(pa.now().timestamp())
    raw, headers = signed({"type": "post_call_transcription", "data": {
        "conversation_id": ref, "transcript": [], "metadata": {"start_time_unix_secs": start,
                                                               "call_duration_secs": seconds},
        "conversation_initiation_client_data": {"dynamic_variables": ids}}})
    assert fn_url(e, HOOK, raw, headers)[0] == 200
    return e.live.calls.get_call(TENANT_A, ids["callId"])


def test_a_failed_transfer_offers_a_callback_instead_of_hanging_up(live, monkeypatch):
    ids, history = _eleven_call(live, monkeypatch, "conv-t1")
    _, used = _say(live, ids, history, PERSON)
    assert "transfer_to_number" in used
    row = live.live.calls.get_call(TENANT_A, ids["callId"])
    assert row["status"] == "transferring" and row["transfer"]["answered"] is False
    reply, used = _say(live, ids, history, "Hello? Nobody picked up")
    assert copy.TRANSFER_UNANSWERED["en"] in reply and "end_call" not in used
    row = live.live.calls.get_call(TENANT_A, ids["callId"])
    assert row["status"] == "talking" and "pending" not in row["transfer"]
    row = _end(live, ids, "conv-t1")
    assert row["status"] == "processed" and row["outcome"] != "transferred" and row["transfer"]["answered"] is False


def test_a_transfer_the_provider_does_not_offer_is_unanswered_at_once(live, monkeypatch):
    ids, history = _eleven_call(live, monkeypatch, "conv-t2")
    tools = [t for t in TOOLS if t["function"]["name"] != "transfer_to_number"]
    reply, used = _say(live, ids, history, PERSON, tools)
    assert reply.endswith(copy.TRANSFER_UNANSWERED["en"]) and "transfer_to_number" not in used
    row = live.live.calls.get_call(TENANT_A, ids["callId"])
    assert row["status"] == "talking" and row.get("outcome") is None


def test_an_undisproved_transfer_ends_as_transferred_and_is_billed_up_to_it(live, monkeypatch):
    ids, history = _eleven_call(live, monkeypatch, "conv-t3")
    _say(live, ids, history, PERSON)
    row = _end(live, ids, "conv-t3", seconds=600)
    assert (row["status"], row["outcome"]) == ("processed", "transferred")
    assert row["transfer"]["answered"] is True and "pending" not in row["transfer"] and row["billedMinutes"] <= 1     # not the 10 minutes the provider kept the call


# --- 117: no callback without a number to dial ------------------------------------------------------

def _ex(e, *, caller=CALLER, state=None, saved=None):
    def save(**kw):
        saved.append(kw)
        return "cb-1"
    return Executor(tenant_id=TENANT_A, tenant_row={"tenantId": TENANT_A}, location={"locationId": LOC_A},
                    loc_config={}, invoke=e.invoke, state={} if state is None else state, caller_phone=caller,
                    today=TODAY, callbacks=None if saved is None else save)


@pytest.mark.parametrize("caller", [None, "anonymous"])
def test_a_hidden_caller_is_asked_for_a_number(env, caller):
    saved = []
    ex = _ex(env, caller=caller, saved=saved)
    out = ex.run("request_callback", {"topic": "other"})
    assert out["ok"] is False and out["code"] == "phoneInvalid" and "without a number" not in out["say"]
    assert not saved and "callbackId" not in ex.state
    assert ex.run("request_callback", {"topic": "other", "phone": "070-123 45 67"})["requested"] is True
    assert saved[0]["phone"] == "+46701234567" and saved[0]["explicit"] is True
    assert ex.run("request_callback", {"topic": "allergy"})["requested"] is True      # the number is on the row
    assert saved[1]["phone"] == "" and saved[1]["explicit"] is False


@pytest.mark.parametrize("caller", [None, "anonymous"])
def test_an_unsupported_language_promises_no_callback_to_a_hidden_number(env, caller):
    from shared.features.phone_agent import session
    saved = []
    ex = _ex(env, caller=caller, saved=saved)
    state = ex.state
    state.update({"unsupported": "so"})
    reply = session._unsupported_reply(ex, state, "so", [])
    assert reply == copy.UNSUPPORTED_NO_CALLBACK["en"] and not state.get("providerActions") and not saved
    state.update({"unsupported": "so", "unsupportedStep": "english"})
    reply, lang = session._unsupported_answer(ex, state, "no", [])
    assert (reply, lang) == (copy.UNSUPPORTED_NO_CALLBACK["en"], "en") and not state.get("providerActions")


# --- 118: one callback per call, corrected and added to ---------------------------------------------

def test_a_second_callback_request_updates_the_open_row(live):
    phone = Phone(live)
    add = live.live.add_callback_for(phone.row())
    key = pa.callback_key(TENANT_A, phone.call_id + "-cb")

    def row(k=key):
        return pa.table().get_item(Key=k)["Item"]

    assert add(name="Anna", phone="+46701111111", topic="largeParty") == phone.call_id + "-cb"
    assert add(name="", phone="+46702222222", topic="other allergy", preferred="after 3") == phone.call_id + "-cb"
    got = row()
    assert (got["name"], got["phone"], got["preferredTime"]) == ("Anna", "+46702222222", "after 3")
    assert got["topic"] == "largeParty; other allergy" and got["version"] == 2
    assert got["phoneHash"] == pa.phone_hash(TENANT_A, "+46702222222")
    add(name="", phone=CALLER, topic="largeParty", explicit=False)     # the caller ID never replaces a said one
    assert row()["phone"] == "+46702222222"
    assert len([t for t, _ in live.published if t == "PhoneCallback.Requested"]) == 1
    pa.table().update_item(Key=key, UpdateExpression="SET #s = :c", ExpressionAttributeNames={"#s": "status"},
                           ExpressionAttributeValues={":c": "closed"})
    assert add(name="", phone="", topic="other", explicit=False) == phone.call_id + "-cb2"
    assert row(pa.callback_key(TENANT_A, phone.call_id + "-cb2"))["phone"] == "+46702222222"
    assert row()["topic"] == "largeParty; other allergy"


def test_a_new_callback_keeps_the_number_the_caller_said_not_the_caller_id(live):
    phone = Phone(live)
    add = live.live.add_callback_for(phone.row())

    def close(suffix):
        pa.table().update_item(Key=pa.callback_key(TENANT_A, phone.call_id + suffix), UpdateExpression="SET #s = :c",
                               ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":c": "closed"})

    def number(suffix):
        row = pa.table().get_item(Key=pa.callback_key(TENANT_A, phone.call_id + suffix))["Item"]
        assert row["phoneHash"] == pa.phone_hash(TENANT_A, row["phone"])
        return row["phone"]

    add(name="Anna", phone="+46702222222", topic="largeParty")
    close("-cb")
    assert add(name="", phone=CALLER, topic="other", explicit=False) == phone.call_id + "-cb2"
    assert number("-cb2") == "+46702222222"
    close("-cb2")
    assert add(name="", phone="+46703333333", topic="other") == phone.call_id + "-cb3"
    assert number("-cb3") == "+46703333333"     # a number said now still wins


# --- 119: a move or cancellation is read back first -------------------------------------------------

def _found(env):
    env.invoke.listed[TOMORROW] = [{"reservationId": "r9", "customerPhone": CALLER, "status": "reserved",
                                    "date": TOMORROW, "startTime": "19:00", "partySize": 4}]
    env.availability.set("2026-11-07", ["18:00", "20:30"])
    ex = _ex(env, state={"turn": 1})
    ex.run("find_reservations", {})
    ex.heard("Jag hittade din bokning tisdagen den tredje november klockan sju. Vad vill du ändra?", "sv")
    ex.turn = ex.state["turn"] = 2
    return ex


def _next(ex, reply, lang="sv"):
    ex.heard(reply, lang)
    ex.turn = ex.state["turn"] = ex.turn + 1


MOVE = {"reservationId": "r9", "date": "2026-11-07", "time": "20:30", "confirmed": True}
CANCEL = {"reservationId": "r9", "confirmed": True}


def test_a_move_needs_the_new_day_and_time_read_back(env):
    ex = _found(env)
    assert ex.run("move_reservation", MOVE)["code"] == "readBackFirst"
    _next(ex, "På lördag finns klockan sex eller halv nio. Vilken tid?")           # an offer, not a read-back
    assert ex.run("move_reservation", MOVE)["code"] == "readBackFirst"
    _next(ex, "Ska jag flytta från tisdag klockan sju till fredag klockan halv nio?")    # another day
    assert ex.run("move_reservation", MOVE)["code"] == "readBackFirst"
    assert not [c for c in env.invoke.calls if c[0] == "mark-arrived"]
    _next(ex, "Ska jag flytta från tisdag klockan sju till lördag klockan halv nio?")
    assert ex.run("move_reservation", MOVE)["moved"] is True


def test_a_cancel_needs_that_booking_read_back(env):
    ex = _found(env)
    _next(ex, "Vi har öppet till tio. Något mer?")
    assert ex.run("cancel_reservation", CANCEL)["code"] == "readBackFirst"
    _next(ex, "Ska jag avboka tisdagen den tredje november klockan sju?")
    assert ex.run("cancel_reservation", CANCEL)["cancelled"] is True


def test_a_cut_reply_is_no_read_back(env):
    ex = _found(env)
    ex.heard("Ska jag avboka tisdagen den tredje november klockan sju?", "sv")
    ex.not_heard()
    ex.turn = ex.state["turn"] = 3
    assert ex.run("cancel_reservation", CANCEL)["code"] == "readBackFirst"


def test_an_unread_language_counts_a_question(env):
    ex = _found(env)
    _next(ex, "هل ألغي الحجز؟", "ar")
    assert ex.run("cancel_reservation", CANCEL)["cancelled"] is True


# --- 120: one turn of a call at a time --------------------------------------------------------------

def test_a_turn_during_a_running_turn_runs_nothing(live, monkeypatch):
    phone = Phone(live)
    real, overlapped, ran = live.live.run_call_turn, [], []
    monkeypatch.setattr(live.live, "TURN_WAIT_S", 0.0)

    def slow(call, text, at, **kw):
        ran.append(text)
        if text == "Ja":
            overlapped.append(phone.say("Hallå?"))
        return real(call, text, at, **kw)

    monkeypatch.setattr(live.live, "run_call_turn", slow)
    phone.say("Ja")
    assert ran == ["Ja"] and overlapped == [copy.STILL_CHECKING["sv"]]
    assert "turnOwner" not in phone.row() and "turnLockedUntil" not in phone.row()
    phone.say("Hallå?")
    assert ran == ["Ja", "Hallå?"]


def test_an_expired_lease_is_taken_over(live):
    phone = Phone(live)
    row = phone.row()
    pa.table().update_item(Key={"PK": row["PK"], "SK": row["SK"]},
                           UpdateExpression="SET turnLockedUntil = :t, turnOwner = :o",
                           ExpressionAttributeValues={":t": int(time.time()) - 1, ":o": "dead"})
    phone.say("Hej")
    assert "turnOwner" not in phone.row()


# --- 121: a held sentence never outlives the call ---------------------------------------------------

def test_a_held_sentence_is_gone_at_the_end_of_the_call_and_at_erasure(live):
    phone = Phone(live)
    phone.say("Jag heter Anna och mitt nummer är, eh")
    assert phone.row()["heldFragment"]["text"]
    erased = live.api.handler({"hook": "privacy.erase", "tenantId": TENANT_A, "phone": CALLER})
    assert erased["erased"]["calls"] == 1 and "heldFragment" not in phone.row()
    other = Phone(live, ref="ref-2")
    other.say("Jag heter Anna och mitt nummer är, eh")
    assert other.row()["heldFragment"]["text"]
    live.live.finish(other.row(), pa.now() + timedelta(seconds=5))
    assert other.row()["status"] == "processed" and "heldFragment" not in other.row()
