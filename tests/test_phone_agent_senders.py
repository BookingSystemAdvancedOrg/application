"""What the phone agent tells and sends: a cancellation the caller made, a
text only where one can arrive, and the callback summary to the restaurant."""

import json

import pytest

from shared.agent_model import Turn
from shared.features.phone_agent import copy
from test_phone_agent_calls import Phone, live  # noqa: F401 (fixture)
from test_phone_agent_support import CALLER, env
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
