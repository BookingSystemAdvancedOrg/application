"""The queue SMS counts as sent only when notification says so."""

import pytest
from botocore.exceptions import ReadTimeoutError

from test_waitlist import E1, entry_row, env, offer, walk_in  # noqa: F401 (fixture)


def offered(env):
    return [n for n in env.sms.calls if n["notice"]["kind"] == "waitlist.offered"]


@pytest.mark.parametrize("answer,function_error", [({"status": "dropped", "reason": "sms_limit"}, False),
                                                   ({"errorMessage": "boom"}, True)])
def test_a_dropped_or_failed_sms_is_not_marked_sent(env, answer, function_error):
    env.sms.answer, env.sms.function_error = answer, function_error
    walk_in(env)
    status, body = offer(env)
    assert status == 200 and "sentAt" not in entry_row(env)["notice"]
    env.sms.answer, env.sms.function_error = {"status": "sent"}, False
    offer(env, version=body["version"])  # staff press again: now it goes out
    assert entry_row(env)["notice"]["sentAt"]


def test_an_sms_that_went_as_e_mail_counts_as_sent(env):
    env.sms.answer = {"status": "sent", "via": "email"}
    walk_in(env)
    assert entry_row(env)["notice"]["sentAt"]


def test_no_answer_is_unconfirmed_and_never_sent_twice(env):
    env.sms.error = ReadTimeoutError(endpoint_url="https://lambda")
    walk_in(env)
    status, body = offer(env)
    notice = entry_row(env)["notice"]
    assert status == 200 and notice["unconfirmed"] is True and "sentAt" not in notice
    offer(env, version=body["version"])
    assert len(offered(env)) == 1
