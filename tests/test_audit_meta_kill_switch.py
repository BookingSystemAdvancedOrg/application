"""Audit #39: one tenant (or one campaign) whose Meta pause fails must not
stop the kill-switch sweep from pausing the rest. Then: which failures are
counted for the alarms, and which are a normal refusal."""

import json
from datetime import timedelta

import pytest
from botocore.exceptions import ClientError

from shared.features import meta_ads as ads
from shared.meta_graph import MetaGraphError
from test_meta_ads import CAMP, CAMP2, TENANT_A, _active, _stranded, connect, env, new_campaign  # noqa: F401 (env is a fixture)


def _kill_switch_on(env):
    assert env.api.handler({"hook": "platform", "op": "meta-ads.settings.put", "tenantId": None,
                            "body": {"killSwitch": True, "maxMonthlyCapSek": 20000}})["ok"]


def test_a_tenant_whose_pause_fails_does_not_stop_the_kill_switch_for_the_rest(env, monkeypatch):
    connect(env)
    _active(env)
    _kill_switch_on(env)
    broken = "tenant-broken"
    monkeypatch.setattr(env.jobs, "connected_tenants", lambda: [broken, TENANT_A])
    monkeypatch.setattr(ads, "blocked_by", lambda tenant_id: True)
    real_pause = ads.pause_all

    def pause_all(tenant_id, by):
        if tenant_id == broken:
            raise MetaGraphError("token_revoked")
        return real_pause(tenant_id, by)
    monkeypatch.setattr(ads, "pause_all", pause_all)
    result = env.jobs.handler({"job": "sweep"})
    assert result["paused"] == 1 and result["failed"] == 1  # the failed kill-switch pause is not hidden
    assert ads.get_campaign(TENANT_A, CAMP)["status"] == "paused"


def test_a_tenant_whose_blocked_check_fails_does_not_stop_the_rest(env, monkeypatch):
    connect(env)
    _active(env)
    _kill_switch_on(env)
    broken = "tenant-broken"
    monkeypatch.setattr(env.jobs, "connected_tenants", lambda: [broken, TENANT_A])

    def blocked_by(tenant_id):
        if tenant_id == broken:
            raise RuntimeError("read failed")
        return True
    monkeypatch.setattr(ads, "blocked_by", blocked_by)
    result = env.jobs.handler({"job": "sweep"})
    assert result["paused"] == 1 and result["failed"] == 1
    assert ads.get_campaign(TENANT_A, CAMP)["status"] == "paused"


@pytest.mark.parametrize("bad", [CAMP, CAMP2])
def test_one_campaign_whose_pause_fails_does_not_stop_the_tenants_other_pauses(env, monkeypatch, bad):
    connect(env)
    rows = {CAMP: _active(env, CAMP), CAMP2: _active(env, CAMP2)}
    good = CAMP2 if bad == CAMP else CAMP
    bad_ids = set(ads.meta_ids(rows[bad]))
    real_set_status = env.graph.set_status

    def set_status(token, object_id, status):
        if object_id in bad_ids:
            raise MetaGraphError("rate_limited")
        return real_set_status(token, object_id, status)
    monkeypatch.setattr(env.graph, "set_status", set_status)
    with pytest.raises(MetaGraphError):
        ads.pause_all(TENANT_A, "kill_switch")
    assert ads.get_campaign(TENANT_A, bad)["status"] == "active"
    assert ads.get_campaign(TENANT_A, good)["status"] == "paused"  # whichever order campaigns() returns


# --- alarms: what is counted, what is refused, what is retried ---------------------------

def _counts(capsys):
    """The Booqy/MetaAds counters logged since the last call, summed."""
    total = {}
    for line in capsys.readouterr().out.splitlines():
        if not line.startswith('{"_aws"'):
            continue
        row = json.loads(line)
        spec = row["_aws"]["CloudWatchMetrics"][0]
        assert spec["Namespace"] == "Booqy/MetaAds" and spec["Dimensions"] == [[]]
        for metric in spec["Metrics"]:
            total[metric["Name"]] = total.get(metric["Name"], 0) + row[metric["Name"]]
    return total


def _lambda_error(name, message):
    """What a Step Functions Catch hands MarkFailed for a raised Python error."""
    return {"Error": name, "Cause": json.dumps({"errorMessage": message, "errorType": name,
                                                "stackTrace": ['raise GuardFailed("kill_switch")']})}


@pytest.mark.parametrize("error,code,expected", [
    (_lambda_error("GuardFailed", "kill_switch"), "kill_switch", True),
    (_lambda_error("GuardFailed", "not_connected"), "not_connected", True),
    (_lambda_error("GuardFailed", "feature_not_in_plan"), "feature_not_in_plan", True),
    (_lambda_error("GuardFailed", "assets_missing"), "assets_missing", False),
    (_lambda_error("GuardFailed", "invalid_status"), "invalid_status", False),
    (_lambda_error("GuardFailed", "unknown_task"), "meta_unavailable", False),
    (_lambda_error("MetaGraphError", "not_connected"), "meta_unavailable", False),
    ({"Error": "States.Timeout"}, "meta_unavailable", False),
    (None, "meta_unavailable", False),
])
def test_only_a_normal_refusal_is_expected(env, error, code, expected):
    connect(env)
    new_campaign(env)
    answer = env.jobs.handler({"task": "MarkFailed", "tenantId": TENANT_A, "campaignId": CAMP, "error": error})
    assert answer == {"status": "failed", "expected": expected}
    assert ads.get_campaign(TENANT_A, CAMP)["error"] == {"code": code}


def test_a_revoked_token_in_a_publish_asks_the_owner_to_connect_again(env, monkeypatch):
    connect(env)
    new_campaign(env)

    def revoked(*args):
        raise MetaGraphError("token_revoked")
    monkeypatch.setattr(env.graph, "upload_image", revoked)
    with pytest.raises(env.jobs.GuardFailed, match="not_connected"):
        env.jobs.handler({"task": "UploadImage", "tenantId": TENANT_A, "campaignId": CAMP})
    assert ads.get_connection(TENANT_A)["status"] == "needs_reauth"


def test_sweep_counts_a_kill_switch_that_did_not_hold_and_zero_when_it_did(env, monkeypatch, capsys):
    connect(env)
    _active(env)
    _kill_switch_on(env)
    env.graph._fail["set_status"] = 1
    capsys.readouterr()
    assert env.jobs.handler({"job": "sweep"})["failed"] == 1
    assert _counts(capsys) == {"KillSwitchPauseFailed": 1, "CapPauseFailed": 0, "PublishRestartFailed": 0}
    assert env.jobs.handler({"job": "sweep"})["paused"] == 1
    assert _counts(capsys) == {"KillSwitchPauseFailed": 0, "CapPauseFailed": 0, "PublishRestartFailed": 0}


def _over_cap(env, monkeypatch):
    """A campaign that has spent more than the cap and whose pause fails once."""
    connect(env, cap=1000)
    item = _active(env)
    monkeypatch.setattr(env.graph, "insights", lambda token, acct, ids, d: [
        {"campaign_id": ids[0], "day": d, "impressions": 1, "clicks": 1, "spend_ore": 120000}])
    env.graph._fail["set_status"] = 1
    return item


def test_a_failed_cap_pause_is_counted_and_finished_by_the_sweep(env, monkeypatch, capsys):
    item = _over_cap(env, monkeypatch)
    result = env.jobs.handler({"job": "insights", "day": item["startDate"]})
    assert result["spendSek"] == 1200 and result["failed"] == []  # the spend still reaches the platform alarm
    assert _counts(capsys) == {"CapPauseFailed": 1, "InsightsFailed": 0}
    assert ads.get_campaign(TENANT_A, CAMP)["status"] == "active"
    assert env.jobs.handler({"job": "sweep"}) == {"paused": 1, "started": 0, "failed": 0}
    assert ads.get_campaign(TENANT_A, CAMP)["pausedBy"] == "cap"
    assert "capPausePending" not in ads.get_connection(TENANT_A)


def test_the_sweep_counts_a_cap_pause_that_keeps_failing(env, monkeypatch, capsys):
    item = _over_cap(env, monkeypatch)
    env.graph._fail["set_status"] = 2
    env.jobs.handler({"job": "insights", "day": item["startDate"]})
    capsys.readouterr()
    assert env.jobs.handler({"job": "sweep"})["failed"] == 1
    assert _counts(capsys)["CapPauseFailed"] == 1
    assert ads.get_connection(TENANT_A)["capPausePending"]["month"] == item["startDate"][:7]


def test_the_sweep_leaves_ads_running_when_the_owner_raised_the_cap(env, monkeypatch):
    item = _over_cap(env, monkeypatch)
    env.jobs.handler({"job": "insights", "day": item["startDate"]})
    ads.table().update_item(Key=ads.connection_key(TENANT_A), UpdateExpression="SET monthlyCapSek = :c",
                            ExpressionAttributeValues={":c": 5000})
    assert env.jobs.handler({"job": "sweep"})["paused"] == 0
    assert ads.get_campaign(TENANT_A, CAMP)["status"] == "active"
    assert "capPausePending" not in ads.get_connection(TENANT_A)


@pytest.mark.parametrize("month_over", [True, False])
def test_an_old_cap_pause_leaves_campaigns_activated_in_a_later_month_running(env, monkeypatch, month_over):
    connect(env, cap=1000)
    old, new = _active(env, CAMP), _active(env, CAMP2)
    at = ads.now()
    month = "2020-01" if month_over else ads.month_of(at.date())
    for item, activated in ((old, at - timedelta(hours=1)), (new, at + timedelta(hours=1))):
        ads.table().update_item(Key=ads.campaign_key(TENANT_A, item["campaignId"]),
                                UpdateExpression="SET activatedAt = :a",
                                ExpressionAttributeValues={":a": ads.iso(activated)})
    ads.table().put_item(Item={**ads.spend_key(TENANT_A, month), "spendOre": 120000})
    pending = {"month": month, "at": ads.iso(at)}
    ads.table().update_item(Key=ads.connection_key(TENANT_A), UpdateExpression="SET capPausePending = :p",
                            ExpressionAttributeValues={":p": pending})
    gone, real_set_status = set(ads.meta_ids(old)), env.graph.set_status

    def set_status(token, object_id, status):
        if object_id in gone:
            raise MetaGraphError("not_found")
        return real_set_status(token, object_id, status)
    monkeypatch.setattr(env.graph, "set_status", set_status)
    assert env.jobs.handler({"job": "sweep"})["failed"] == 1  # the old one is still tried and counted
    assert ads.get_connection(TENANT_A)["capPausePending"] == pending
    assert ads.get_campaign(TENANT_A, CAMP2)["status"] == ("active" if month_over else "paused")
    gone.clear()
    env.jobs.handler({"job": "sweep"})
    assert ads.get_campaign(TENANT_A, CAMP)["status"] == "paused"
    assert "capPausePending" not in ads.get_connection(TENANT_A)


@pytest.mark.parametrize("failures", [1, 2])
def test_a_failed_cap_warning_is_sent_again_or_counted(env, monkeypatch, capsys, failures):
    connect(env, cap=1000)
    item = _active(env)
    monkeypatch.setattr(env.jobs.time, "sleep", lambda s: None)
    monkeypatch.setattr(env.graph, "insights", lambda token, acct, ids, d: [
        {"campaign_id": ids[0], "day": d, "impressions": 1, "clicks": 1, "spend_ore": 85000}])
    left, real_notify = [failures], env.jobs._notify

    def notify(notice):
        if left[0]:
            left[0] -= 1
            raise ClientError({"Error": {"Code": "TooManyRequestsException"}}, "Invoke")
        real_notify(notice)
    monkeypatch.setattr(env.jobs, "_notify", notify)
    capsys.readouterr()
    env.jobs.handler({"job": "insights", "day": item["startDate"]})
    assert _counts(capsys) == {"InsightsFailed": failures - 1}
    assert len(env.notices) == 2 - failures
    env.jobs.handler({"job": "insights", "day": item["startDate"]})
    assert len(env.notices) == 1  # sent the next night at the latest, and only once


def test_insights_try_again_before_they_count_a_failure(env, monkeypatch, capsys):
    connect(env)
    item = _active(env)
    waits = []
    monkeypatch.setattr(env.jobs.time, "sleep", waits.append)
    env.graph._fail["insights"] = 1
    result = env.jobs.handler({"job": "insights", "day": item["startDate"]})
    assert result["failed"] == [] and result["spendSek"] > 0 and len(waits) == 1
    assert _counts(capsys) == {"InsightsFailed": 0}
    env.graph._fail["insights"] = 2
    assert env.jobs.handler({"job": "insights", "day": item["startDate"]})["failed"] == [TENANT_A]
    assert _counts(capsys) == {"InsightsFailed": 1}


def test_a_revoked_token_is_the_owners_to_fix_not_an_insights_failure(env, monkeypatch, capsys):
    connect(env)
    item = _active(env)

    def revoked(*args):
        raise MetaGraphError("token_revoked")
    monkeypatch.setattr(env.graph, "insights", revoked)
    result = env.jobs.handler({"job": "insights", "day": item["startDate"]})
    assert result["failed"] == [] and result["needsReauth"] == [TENANT_A]
    assert _counts(capsys) == {"InsightsFailed": 0}
    assert ads.get_connection(TENANT_A)["status"] == "needs_reauth"
    assert env.jobs.connected_tenants() == [TENANT_A]  # the sweep still watches its running ads


def test_a_finished_campaign_is_completed_even_when_meta_refuses_the_token(env, monkeypatch):
    connect(env)
    _active(env)
    yesterday = (ads.now() - timedelta(days=1)).date().isoformat()
    ads.table().update_item(Key=ads.campaign_key(TENANT_A, CAMP), UpdateExpression="SET endDate = :e, startDate = :e",
                            ExpressionAttributeValues={":e": yesterday})

    def revoked(*args):
        raise MetaGraphError("token_expired")
    monkeypatch.setattr(env.graph, "insights", revoked)
    env.jobs.handler({"job": "insights"})
    assert ads.get_campaign(TENANT_A, CAMP)["status"] == "completed"


def test_restart_and_start_failures_are_counted(env, monkeypatch, capsys):
    connect(env)
    _stranded(env, monkeypatch)

    def down(campaign_id, payload):
        raise ClientError({"Error": {"Code": "ServiceUnavailable"}}, "StartExecution")
    monkeypatch.setattr(env.jobs, "_start_execution", down)
    capsys.readouterr()
    env.jobs.handler({"job": "sweep"})
    assert _counts(capsys)["PublishStartFailed"] == 1

    def broken(tenant_id):
        raise RuntimeError("campaign query failed")
    monkeypatch.setattr(env.jobs, "restart_stranded", broken)
    env.jobs.handler({"job": "sweep"})
    assert _counts(capsys)["PublishRestartFailed"] == 1
