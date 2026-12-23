"""Privacy track, wave 2 review: a dry run leaves the expiry of an unsettled
charge alone, and the docs do not promise a history clean-up that the table
policy refuses."""

from pathlib import Path

import pytest

from test_data_retention import PK, Context, env as dr_env  # noqa: F401 - fixture

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("status", ["pending", "processing"])
@pytest.mark.parametrize("sk", ["RESERVATION#2025-01-10#fee-old", "RESERVATION#2026-10-10#fee-new"])
def test_dry_run_keeps_the_expiry_of_an_unsettled_charge(dr_env, monkeypatch, status, sk):  # noqa: F811
    monkeypatch.setenv("DRY_RUN", "true")
    t = dr_env["t"]["reservation"]
    key, pointer = {"PK": PK, "SK": sk}, {"PK": PK, "SK": f"RID#{sk.rsplit('#', 1)[1]}"}
    t.update_item(Key=key, UpdateExpression="SET #t = :t, payment = :p", ExpressionAttributeNames={"#t": "ttl"},
                  ExpressionAttributeValues={":t": 1, ":p": {"status": status}})
    before = t.get_item(Key=pointer).get("Item")
    dr_env["app"].handler({}, Context())
    assert t.get_item(Key=key)["Item"]["ttl"] == 1
    assert t.get_item(Key=pointer).get("Item") == before


def test_the_history_clean_up_is_documented_as_blocked():
    docs = " ".join((ROOT / "docs/privacy.md").read_text().split())
    code = " ".join((ROOT / "functions/guest-privacy/app.py").read_text().split())
    assert "DenyHistoryMutation" in docs and "DenyHistoryMutation" in code
    assert "data-retention's next run does it" not in docs
    assert "data-retention's next run strips them" not in code
