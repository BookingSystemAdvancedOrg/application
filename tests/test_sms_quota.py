"""shared/sms_quota.py: the guest SMS allowance per Swedish calendar month."""

from datetime import datetime, timezone

import boto3
import pytest
from moto import mock_aws

from shared import dynamo as shared_dynamo
from shared import sms_quota, tenant
from tenant_support import REGION, TENANT_A, TENANT_B, tenant_row

TABLE = "test-finance"
KEY = {"PK": f"TENANT#{TENANT_A}", "SK": "SMSMONTH#2026-12"}
DEC = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("FINANCE_TABLE_NAME", TABLE)
    with mock_aws():
        shared_dynamo._resource = None
        shared_dynamo._client = None
        ddb = boto3.client("dynamodb", region_name=REGION)
        ddb.create_table(TableName=TABLE, BillingMode="PAY_PER_REQUEST",
                         KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
                         AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                                               {"AttributeName": "SK", "AttributeType": "S"}])
        yield boto3.resource("dynamodb", region_name=REGION).Table(TABLE)
        shared_dynamo._resource = None
        shared_dynamo._client = None


def test_month_is_the_swedish_calendar_month():
    # 23:30 UTC on 30 Nov is already 00:30 on 1 Dec in Stockholm.
    assert sms_quota.month_key(datetime(2026, 11, 30, 23, 30, tzinfo=timezone.utc)) == "2026-12"
    assert sms_quota.month_key(datetime(2026, 12, 31, 22, 59, tzinfo=timezone.utc)) == "2026-12"
    assert sms_quota.month_key(datetime(2026, 12, 31, 23, 0, tzinfo=timezone.utc)) == "2027-01"
    assert sms_quota.resets_on("2026-12") == "2027-01-01" and sms_quota.resets_on("2026-05") == "2026-06-01"


def test_claim_counts_up_to_the_limit_then_refuses(aws):
    assert [sms_quota.claim(TENANT_A, 3, DEC)[0] for _ in range(5)] == [True, True, True, False, False]
    assert aws.get_item(Key=KEY)["Item"]["used"] == 3  # the refused ones are not counted


def test_a_new_month_starts_at_zero(aws):
    assert sms_quota.claim(TENANT_A, 1, DEC)[0] and not sms_quota.claim(TENANT_A, 1, DEC)[0]
    assert sms_quota.claim(TENANT_A, 1, datetime(2027, 1, 1, 9, 0, tzinfo=timezone.utc)) == (True, "2027-01")


def test_tenants_have_their_own_counter(aws):
    assert sms_quota.claim(TENANT_A, 1, DEC)[0]
    assert sms_quota.claim(TENANT_B, 1, DEC)[0]
    assert not sms_quota.claim(TENANT_A, 1, DEC)[0]


def test_limit_zero_sends_nothing(aws):
    assert sms_quota.claim(TENANT_A, 0, DEC) == (False, "2026-12")
    assert "Item" not in aws.get_item(Key=KEY)


def test_release_gives_the_slot_back(aws):
    allowed, month = sms_quota.claim(TENANT_A, 1, DEC)
    assert allowed and not sms_quota.claim(TENANT_A, 1, DEC)[0]
    sms_quota.release(TENANT_A, month)
    assert sms_quota.claim(TENANT_A, 1, DEC)[0]


def test_raising_the_limit_lets_more_through(aws):
    for _ in range(2):
        sms_quota.claim(TENANT_A, 2, DEC)
    assert not sms_quota.claim(TENANT_A, 2, DEC)[0]
    assert sms_quota.claim(TENANT_A, 5, DEC)[0]


def test_claims_past_the_limit_are_refused_by_the_condition(aws):
    # Atomicity under concurrency is DynamoDB's conditional write; moto is not
    # thread safe, so this checks the condition itself, one claim at a time.
    results = [sms_quota.claim(TENANT_A, 5, DEC)[0] for _ in range(20)]
    assert results == [True] * 5 + [False] * 15
    assert aws.get_item(Key=KEY)["Item"]["used"] == 5


def test_usage_reads_used_limit_and_fallbacks(aws):
    assert sms_quota.usage(TENANT_A, 600, DEC) == {"month": "2026-12", "used": 0, "limit": 600, "fellBack": 0,
                                                    "resetsOn": "2027-01-01"}
    sms_quota.claim(TENANT_A, 1, DEC)
    sms_quota.claim(TENANT_A, 1, DEC)
    assert sms_quota.record_fallback(TENANT_A, "2026-12")
    out = sms_quota.usage(TENANT_A, 1, DEC)
    assert out["used"] == 1 and out["limit"] == 1 and out["fellBack"] == 1


def test_without_a_table_everything_is_allowed_and_nothing_counted(aws, monkeypatch):
    monkeypatch.delenv("FINANCE_TABLE_NAME")
    assert sms_quota.claim(TENANT_A, 0, DEC)[0] is True
    assert sms_quota.record_fallback(TENANT_A) is False
    assert sms_quota.usage(TENANT_A, 7, DEC)["used"] == 0


def test_an_unreachable_table_never_blocks_a_sms(aws, monkeypatch):
    monkeypatch.setenv("FINANCE_TABLE_NAME", "no-such-table")
    assert sms_quota.claim(TENANT_A, 1, DEC)[0] is True
    assert sms_quota.usage(TENANT_A, 1, DEC)["used"] == 0


def test_limit_of_reads_the_plan_limit_and_defaults_to_300():
    row = tenant_row(TENANT_A)
    assert sms_quota.limit_of(row) == 300
    row = {**row, "entitlements": {**(row.get("entitlements") or {}), "limits": {"smsPerMonth": 1500}}}
    assert sms_quota.limit_of(row) == 1500


def test_a_tenant_without_the_limit_reads_its_plan_row_not_the_contract_default(aws, monkeypatch):
    # Rolled out before the console copied smsPerMonth to the tenant: Pro still gets 2500, Bas 600.
    monkeypatch.setenv("TENANT_TABLE_NAME", "test-tenant")
    ddb = boto3.client("dynamodb", region_name=REGION)
    ddb.create_table(TableName="test-tenant", BillingMode="PAY_PER_REQUEST",
                     KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
                     AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                                           {"AttributeName": "SK", "AttributeType": "S"}])
    plans = boto3.resource("dynamodb", region_name=REGION).Table("test-tenant")
    plans.put_item(Item={"PK": "PLAN#starter", "SK": "PLAN", "limits": {"smsPerMonth": 600}})
    plans.put_item(Item={"PK": "PLAN#growth", "SK": "PLAN", "limits": {"smsPerMonth": 2500}})
    tenant.reset_caches()
    assert sms_quota.limit_of(tenant_row(TENANT_A, planId="starter")) == 600
    assert sms_quota.limit_of(tenant_row(TENANT_A, planId="growth")) == 2500
    assert sms_quota.limit_of(tenant_row(TENANT_A, planId="growth", limits={"smsPerMonth": 10})) == 10   # own value wins
    assert sms_quota.limit_of(tenant_row(TENANT_A, planId="free")) == 300     # no row (Free): the contract default
    assert sms_quota.limit_of(tenant_row(TENANT_A)) == 300                    # no plan id


# --- the platform counter (all restaurants together, in parts) ---

PLATFORM_KEY = {"PK": "PLATFORM", "SK": "SMSMONTH#2026-12"}


def test_platform_claims_parts_up_to_the_cap(aws, monkeypatch):
    monkeypatch.setenv("SMS_PLATFORM_PARTS_PER_MONTH", "5")
    assert sms_quota.claim_platform(3, DEC) == (True, "2026-12")
    assert sms_quota.claim_platform(3, DEC) == (False, None)              # 3 + 3 would pass 5
    assert sms_quota.claim_platform(2, DEC) == (True, "2026-12")
    assert sms_quota.claim_platform(1, DEC)[0] is False
    assert aws.get_item(Key=PLATFORM_KEY)["Item"]["used"] == 5
    sms_quota.release_platform(2, "2026-12")
    assert sms_quota.claim_platform(1, DEC)[0] is True


def test_a_message_larger_than_the_whole_cap_is_refused_in_a_new_month(aws, monkeypatch):
    monkeypatch.setenv("SMS_PLATFORM_PARTS_PER_MONTH", "1")
    assert sms_quota.claim_platform(2, DEC)[0] is False
    assert "Item" not in aws.get_item(Key=PLATFORM_KEY)


def test_the_platform_month_is_utc_like_the_aws_bill(aws, monkeypatch):
    monkeypatch.setenv("SMS_PLATFORM_PARTS_PER_MONTH", "5")
    assert sms_quota.claim_platform(1, datetime(2026, 12, 31, 23, 30, tzinfo=timezone.utc)) == (True, "2026-12")


@pytest.mark.parametrize("cap", [None, "", "many"])
def test_no_platform_cap_allows_everything_and_counts_nothing(aws, monkeypatch, cap):
    monkeypatch.delenv("SMS_PLATFORM_PARTS_PER_MONTH", raising=False)
    if cap is not None:
        monkeypatch.setenv("SMS_PLATFORM_PARTS_PER_MONTH", cap)
    assert sms_quota.claim_platform(9, DEC) == (True, None)
    assert "Item" not in aws.get_item(Key=PLATFORM_KEY)


def test_an_unreachable_table_never_blocks_on_the_platform_cap(aws, monkeypatch):
    monkeypatch.setenv("SMS_PLATFORM_PARTS_PER_MONTH", "5")
    monkeypatch.setenv("FINANCE_TABLE_NAME", "no-such-table")
    assert sms_quota.claim_platform(1, DEC) == (True, None)


def test_has_room_follows_the_allowance_and_booqys_own_cap(aws, monkeypatch):
    row = tenant_row(TENANT_A, limits={"smsPerMonth": 2})
    assert sms_quota.has_room(row, DEC)
    sms_quota.claim(TENANT_A, 2, DEC)
    assert sms_quota.has_room(row, DEC) and aws.get_item(Key=KEY)["Item"]["used"] == 1   # reads only
    sms_quota.claim(TENANT_A, 2, DEC)
    assert not sms_quota.has_room(row, DEC)
    other = tenant_row(TENANT_B, limits={"smsPerMonth": 2})
    monkeypatch.setenv("SMS_PLATFORM_PARTS_PER_MONTH", "3")
    assert sms_quota.has_room(other, DEC)
    sms_quota.claim_platform(3, DEC)
    assert not sms_quota.has_room(other, DEC)
    monkeypatch.delenv("FINANCE_TABLE_NAME")
    assert sms_quota.has_room(row, DEC)
