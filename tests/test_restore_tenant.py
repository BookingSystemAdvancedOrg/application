"""scripts/restore-tenant.py: copy one restaurant's rows from a restored table."""

import importlib.util
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

SCRIPT = Path(__file__).parents[1] / "scripts" / "restore-tenant.py"
spec = importlib.util.spec_from_file_location("restore_tenant", SCRIPT)
restore_tenant = importlib.util.module_from_spec(spec)
spec.loader.exec_module(restore_tenant)

ARGS = ["--source", "dev-menu-restore", "--target", "dev-menu", "--tenant", "t1"]


LAYOUT = "dev-published-layout-snapshot"
LAYOUT_ARGS = ["--source", f"{LAYOUT}-restore", "--target", LAYOUT, "--tenant", "t1", "--apply", "--force"]


@pytest.fixture
def tables(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-north-1")
    with mock_aws():
        dynamodb = boto3.resource("dynamodb")
        made = {}
        for name in ("dev-location", "dev-menu", "dev-menu-restore",
                     LAYOUT, f"{LAYOUT}-restore"):
            made[name] = dynamodb.create_table(
                TableName=name, BillingMode="PAY_PER_REQUEST",
                KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
                AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                                      {"AttributeName": "SK", "AttributeType": "S"}])
        made["dev-location"].put_item(Item={"PK": "TENANT#t1", "SK": "LOCATION#l1"})
        made["dev-location"].put_item(Item={"PK": "TENANT#t2", "SK": "LOCATION#l2"})
        yield made["dev-menu-restore"], made["dev-menu"]


def dish(sk, location="l1", **fields):
    return {"PK": f"LOCATION#{location}", "SK": sk, **fields}


def rows(table):
    return {(i["PK"], i["SK"]): i for i in table.scan()["Items"]}


def test_dry_run_counts_per_type_and_writes_nothing(tables, capsys):
    source, target = tables
    source.put_item(Item=dish("MENU#a", name="Soup"))
    source.put_item(Item=dish("MENU#b", name="Fish"))
    source.put_item(Item=dish("CATEGORIES", version=1))

    assert restore_tenant.main(ARGS) == 0

    assert rows(target) == {}
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "erasure" in out
    assert [line.split() for line in out.splitlines() if "missing" in line] == [
        ["CATEGORIES", "missing", "1"], ["MENU", "missing", "2"]]


def test_apply_never_touches_another_tenant(tables):
    source, target = tables
    source.put_item(Item=dish("MENU#a", name="Soup"))
    source.put_item(Item=dish("MENU#x", location="l2", name="Old"))
    other = dish("MENU#y", location="l2", name="Theirs")
    target.put_item(Item=other)

    assert restore_tenant.main(ARGS + ["--apply", "--force"]) == 0

    assert rows(target) == {("LOCATION#l1", "MENU#a"): dish("MENU#a", name="Soup"),
                            ("LOCATION#l2", "MENU#y"): other}


def test_notice_removed_and_transient_rows_skipped(tables):
    source, target = tables
    source.put_item(Item=dish("MENU#a", name="Soup", notice={"id": "n1"}))
    source.put_item(Item=dish("LOCK#2026-01-01#t1", version=3))
    source.put_item(Item=dish("COUNTER#2026-01-01", n=3))
    source.put_item(Item=dish("HOLD#h1"))
    source.put_item(Item=dish("MENU#expired", ttl=1))

    assert restore_tenant.main(ARGS + ["--apply"]) == 0

    assert rows(target) == {("LOCATION#l1", "MENU#a"): dish("MENU#a", name="Soup")}


def test_newer_row_kept_without_force(tables, capsys):
    source, target = tables
    source.put_item(Item=dish("MENU#a", name="Soup", price=90, tags=["v"]))
    target.put_item(Item=dish("MENU#a", name="Soup", price=95, tags=["v"]))

    assert restore_tenant.main(ARGS + ["--apply"]) == 0
    assert rows(target)[("LOCATION#l1", "MENU#a")]["price"] == 95
    assert "newer" in capsys.readouterr().out

    assert restore_tenant.main(ARGS + ["--apply", "--force"]) == 0
    assert rows(target)[("LOCATION#l1", "MENU#a")]["price"] == 90


def test_prefix_limits_the_rows(tables):
    source, target = tables
    source.put_item(Item=dish("MENU#a"))
    source.put_item(Item=dish("CATEGORIES"))

    restore_tenant.main(ARGS + ["--apply", "--prefix", "MENU#"])

    assert list(rows(target)) == [("LOCATION#l1", "MENU#a")]


def test_row_changed_while_running_is_not_overwritten(tables):
    _, target = tables
    target.put_item(Item=dish("MENU#a", price=95))

    assert not restore_tenant._put(target, dish("MENU#a", price=90), dish("MENU#a", price=80))
    assert not restore_tenant._put(target, dish("MENU#a", price=90), None)
    assert rows(target)[("LOCATION#l1", "MENU#a")]["price"] == 95


def layout_tables(pending=False):
    source, target = (boto3.resource("dynamodb").Table(name) for name in (f"{LAYOUT}-restore", LAYOUT))
    source.put_item(Item=dish("LAYOUT#ACTIVATION", currentVersion=1, **({"pendingVersion": 2} if pending else {})))
    source.put_item(Item=dish("LAYOUT#v1", isCurrent=True))
    return source, target


def test_lost_published_layout_comes_back_whole_also_after_an_interrupted_run(tables):
    source, target = layout_tables()
    target.put_item(Item=dish("LAYOUT#ACTIVATION", currentVersion=1))

    assert restore_tenant.main(LAYOUT_ARGS) == 0

    assert rows(target) == rows(source)


@pytest.mark.parametrize("live", [
    dish("LAYOUT#ACTIVATION", currentVersion=2),  # changed after the restore point
    dish("LAYOUT#v2", isCurrent=True),            # published after the restore point
])
def test_published_layout_is_never_mixed(tables, capsys, live):
    _, target = layout_tables()
    target.put_item(Item=live)

    assert restore_tenant.main(LAYOUT_ARGS) == 1

    assert rows(target) == {(live["PK"], live["SK"]): live}
    assert "blocked" in capsys.readouterr().out


def test_published_layout_with_a_waiting_change_is_blocked(tables):
    _, target = layout_tables(pending=True)

    assert restore_tenant.main(LAYOUT_ARGS) == 1
    assert rows(target) == {}


def test_published_layout_refuses_a_prefix(tables):
    with pytest.raises(SystemExit):
        restore_tenant.main(LAYOUT_ARGS + ["--prefix", "LAYOUT#v"])


@pytest.mark.parametrize("source, target", [
    ("dev-reservation-restore", "dev-reservation"),
    ("menu-restore", "dev-menu"),
    ("dev-menu", "dev-menu"),
])
def test_table_outside_the_list_refused(tables, source, target):
    with pytest.raises(SystemExit):
        restore_tenant.main(["--source", source, "--target", target, "--tenant", "t1", "--apply"])
