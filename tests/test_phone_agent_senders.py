"""What the phone agent tells and sends: a cancellation the caller made, a
text only where one can arrive, and the callback summary to the restaurant."""

import json

from shared.features.phone_agent import agent
from test_phone_agent_support import CALLER, TENANT_A, TODAY, env
from test_phone_agent_v2 import TOMORROW, _ex

assert env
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
