"""A late registration older than the open shift only adds to the ledger: it
neither blocks on nor ends today's presence."""

from test_personalliggare import BASE, DAY, P_HELPER, call, check, correction, env  # noqa: F401


def present(env):
    return [p["personId"] for p in call(env, "GET", BASE, query={"day": DAY})[1]["present"]]


def test_yesterdays_shift_can_be_added_while_checked_in_today(env):
    check(env, "check-in", person=P_HELPER)
    assert correction(env, eventTime="2026-11-04T16:00:00Z")[0] == 201
    assert correction(env, kind="check_out", eventTime="2026-11-04T20:00:00Z")[0] == 201
    assert present(env) == [P_HELPER]
    assert check(env, "check-out", person=P_HELPER)[0] == 201
