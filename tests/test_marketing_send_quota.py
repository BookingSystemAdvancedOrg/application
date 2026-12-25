"""Campaigns leave part of the account's 24 h SES quota for transactional mail."""

import json

import pytest
from botocore.exceptions import ClientError

from shared import marketing_mail
from tenant_support import TENANT_A
from test_audit_marketing_send import schedule_rows, stored
from test_marketing import admin, draft, env, load, make_subscribers, outbox  # noqa: F401 (env: fixture)
from test_marketing_segment import CTX

assert env


class Quota:
    """SES get_send_quota: the given answers in order, the last one repeated."""

    def __init__(self, *sent, limit=200.0):
        self.sent, self.limit, self.asked = list(sent), limit, 0

    def get_send_quota(self):
        self.asked += 1
        value = self.sent.pop(0) if len(self.sent) > 1 else self.sent[0]
        if isinstance(value, Exception):
            raise value
        return {"Max24HourSend": self.limit, "SentLast24Hours": value, "MaxSendRate": 14.0}


def queue(env, n=5, page=2):
    fn, sender = load("marketing"), load("marketing-send")
    sender.PAGE = page
    make_subscribers(env, n)
    _, cmp = draft(env, fn)
    admin(fn, "POST", f"/marketing/campaigns/{cmp['campaignId']}/send", {})
    return sender, cmp["campaignId"]


def ses(env, quota):
    env.mp.setitem(marketing_mail._clients, "ses", quota)
    return quota


def markers(caplog):
    return [r for r in caplog.records if "MARKETING_QUOTA_HELD" in r.getMessage()]


@pytest.mark.parametrize("sent, held", [(90.0, False), (91.0, True)])
def test_held_when_a_page_would_pass_70_percent(env, sent, held):
    sender, campaign_id = queue(env, n=3, page=50)
    ses(env, Quota(sent))
    sender.handler({"source": "schedule"}, CTX)
    assert (stored(env, campaign_id)["status"], len(outbox(env))) == (("sending", 0) if held else ("sent", 3))


def test_held_mid_campaign_resumes_from_the_cursor_without_duplicates(env, caplog):
    sender, campaign_id = queue(env)
    ses(env, Quota(0.0, 500.0))
    sender.handler({"source": "schedule"}, CTX)
    item = stored(env, campaign_id)
    assert item["status"] == "sending" and item["cursor"] and "leaseUntil" not in item
    assert len(outbox(env)) == 2 and len(schedule_rows(env)) == 1 and len(markers(caplog)) == 1

    quota = ses(env, Quota(0.0))
    sender.handler({"source": "schedule"}, CTX)
    assert stored(env, campaign_id)["status"] == "sent" and schedule_rows(env) == []
    assert sorted(x["to"] for x in outbox(env)) == [f"guest{i}@example.se" for i in range(5)]
    assert quota.asked == 2                                          # before each of the two pages left


def test_one_marker_per_run_however_many_campaigns_wait(env, caplog):
    sender, _ = queue(env)
    fn = load("marketing")
    _, second = draft(env, fn)
    admin(fn, "POST", f"/marketing/campaigns/{second['campaignId']}/send", {})
    ses(env, Quota(500.0))
    sender.handler({"source": "schedule"}, CTX)
    assert len(schedule_rows(env)) == 2 and outbox(env) == [] and len(markers(caplog)) == 1


@pytest.mark.parametrize("quota", [
    Quota(10_000.0, limit=-1.0),
    Quota(ClientError({"Error": {"Code": "AccessDenied"}}, "GetSendQuota"))])
def test_no_cap_or_a_failed_quota_call_goes_on_sending(env, quota):
    sender, campaign_id = queue(env)
    ses(env, quota)
    sender.handler({"source": "schedule"}, CTX)
    assert stored(env, campaign_id)["status"] == "sent" and len(outbox(env)) == 5
