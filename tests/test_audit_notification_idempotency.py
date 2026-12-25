"""Audit #23 and #30: a failed stream record must not make later records in
the batch go out twice, and a replayed record (DLQ replay, stream retry)
must not send a notice that already went out."""

import boto3
import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

from test_notification import NOW, booking, env, record, run  # noqa: F401 - env is a fixture
from tenant_support import REGION

GUARD_TABLE = "test-request-guard"


@pytest.fixture
def guarded(env, monkeypatch):  # noqa: F811 - the imported fixture
    boto3.client("dynamodb", region_name=REGION).create_table(
        TableName=GUARD_TABLE, BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"}],
    )
    monkeypatch.setenv("REQUEST_GUARD_TABLE_NAME", GUARD_TABLE)
    return env


def _guard_rows():
    return boto3.resource("dynamodb", region_name=REGION).Table(GUARD_TABLE).scan()["Items"]


def test_retryable_failure_stops_the_batch_so_later_records_are_not_sent_twice(env):  # noqa: F811
    module, ses, sns = env
    ses.fail = ["Throttling"]
    first = record(booking(), event_name="INSERT", seq="11")
    second = record(booking(reservationId="b" * 32, customerEmail="bo@example.se"), event_name="INSERT", seq="12")

    result = run(module, first, second)

    assert result == {"batchItemFailures": [{"itemIdentifier": "11"}]}
    # Lambda redelivers from sequence 11, so record 12 must not have gone out yet.
    assert ses.calls == [] and sns.calls == []


def test_unexpected_failure_stops_the_batch_too(env, monkeypatch):  # noqa: F811
    module, ses, sns = env

    def boom(*args, **kwargs):
        raise RuntimeError("template bug")

    monkeypatch.setattr(module.messages, "guest_email", boom)
    first = record(booking(), event_name="INSERT", seq="21")
    second = record(booking(reservationId="b" * 32), event_name="INSERT", seq="22")

    result = run(module, first, second)

    assert result == {"batchItemFailures": [{"itemIdentifier": "21"}]}
    assert sns.calls == []


def test_replayed_record_is_not_sent_again(guarded):
    module, ses, sns = guarded
    item = booking()

    run(module, record(item, event_name="INSERT", seq="31"))
    sent_mail, sent_sms = len(ses.calls), len(sns.calls)
    assert sent_mail >= 1 and sent_sms == 1

    # The same stream record again (DLQ replay of the whole failed range).
    assert run(module, record(item, event_name="INSERT", seq="31")) == {"batchItemFailures": []}
    assert len(ses.calls) == sent_mail and len(sns.calls) == sent_sms

    rows = _guard_rows()
    assert len(rows) == 1 and rows[0]["PK"].startswith("sent#") and int(rows[0]["ttl"]) > 0
    # Only hashes: no reservation id, tenant id or address in the key.
    assert item["reservationId"] not in rows[0]["PK"] and item["tenantId"] not in rows[0]["PK"]


def test_a_new_notice_on_the_same_booking_is_still_sent(guarded):
    module, ses, sns = guarded
    run(module, record(booking(), event_name="INSERT", seq="41"))
    before = len(sns.calls)

    changed = booking(notice={"id": "m" * 32, "type": "changed", "at": module._now().isoformat()})
    run(module, record(changed, old=booking(), seq="42"))

    assert len(sns.calls) == before + 1


def test_marker_is_released_when_nothing_went_out_so_the_retry_sends(guarded):
    module, ses, sns = guarded
    ses.fail = ["Throttling"]
    item = booking()

    assert run(module, record(item, event_name="INSERT", seq="51")) == {"batchItemFailures": [{"itemIdentifier": "51"}]}
    assert ses.calls == [] and sns.calls == [] and _guard_rows() == []

    assert run(module, record(item, event_name="INSERT", seq="51")) == {"batchItemFailures": []}
    assert len(sns.calls) == 1


def test_guard_table_unreachable_still_sends(env, monkeypatch):  # noqa: F811
    module, ses, sns = env
    monkeypatch.setenv("REQUEST_GUARD_TABLE_NAME", "no-such-table")

    assert run(module, record(booking(), event_name="INSERT", seq="61")) == {"batchItemFailures": []}
    assert len(sns.calls) == 1


# --- leases: a run that was killed never swallows a message ---

ITEM = {"seq": "71", "event_name": "INSERT"}


class Context:
    """A Lambda context whose remaining seconds are given in turn (the last one repeats)."""

    def __init__(self, *seconds):
        self.seconds = list(seconds)

    def get_remaining_time_in_millis(self):
        return (self.seconds.pop(0) if len(self.seconds) > 1 else self.seconds[0]) * 1000


def _table():
    return boto3.resource("dynamodb", region_name=REGION).Table(GUARD_TABLE)


def _marker(module, item, **state):
    key = module._marker_key("test-reservation", record(item, **ITEM))
    _table().put_item(Item={"PK": key, "ttl": 1, **state})
    return key


def test_a_finished_record_is_marked_sent_without_a_lease(guarded):
    module, _, _ = guarded
    run(module, record(booking(), **ITEM))
    (row,) = _guard_rows()
    assert row["state"] == "sent" and "leaseUntil" not in row and int(row["ttl"]) > 0


def test_the_lease_ends_a_second_after_the_run(guarded, monkeypatch):
    module, _, _ = guarded
    rows = []
    monkeypatch.setattr(module, "_reservation", lambda _record: rows.extend(_guard_rows()))
    module.handler({"Records": [record(booking(), **ITEM)]}, Context(20))
    assert rows[0]["state"] == "sending" and rows[0]["leaseUntil"] == int(NOW.timestamp()) + 21


def test_an_expired_lease_is_sent(guarded):
    """The run that claimed it was killed (timeout, out of memory) before anything was finished."""
    module, ses, sns = guarded
    _marker(module, booking(), state="sending", leaseUntil=int(NOW.timestamp()) - 1)
    assert run(module, record(booking(), **ITEM)) == {"batchItemFailures": []}
    assert len(sns.calls) == 1 and _guard_rows()[0]["state"] == "sent"


@pytest.fixture
def slept(guarded, monkeypatch):
    waits = []
    monkeypatch.setattr(guarded[0].time, "sleep", waits.append)
    return waits


@pytest.mark.parametrize("lease, left, waited", [(9, 28, 10), (25, 28, 25), (25, 2, None)])
def test_a_live_lease_is_waited_for_so_the_stream_retries_outlast_it(guarded, slept, lease, left, waited):
    """5 quick retries would be used up while the lease of a killed run still runs."""
    module, _, sns = guarded
    _marker(module, booking(), state="sending", leaseUntil=int(NOW.timestamp()) + lease)
    out = module.handler({"Records": [record(booking(), **ITEM)]}, Context(left))
    assert out == {"batchItemFailures": [{"itemIdentifier": "71"}]} and sns.calls == []
    assert slept == ([] if waited is None else [pytest.approx(waited, abs=1)])


def test_a_live_lease_is_a_batch_failure_and_keeps_its_marker(guarded, slept):
    module, ses, sns = guarded
    _marker(module, booking(), state="sending", leaseUntil=int(NOW.timestamp()) + 9)
    assert run(module, record(booking(), **ITEM)) == {"batchItemFailures": [{"itemIdentifier": "71"}]}
    assert ses.calls == [] and sns.calls == []
    assert _guard_rows()[0]["leaseUntil"] == int(NOW.timestamp()) + 9


@pytest.mark.parametrize("state", [{"state": "sent"}, {}])  # {}: written before the leases
def test_sent_and_old_markers_are_skipped(guarded, state):
    module, ses, sns = guarded
    _marker(module, booking(), **state)
    assert run(module, record(booking(), **ITEM)) == {"batchItemFailures": []}
    assert ses.calls == [] and sns.calls == []


def test_a_read_timeout_releases_the_marker(guarded, monkeypatch):
    module, ses, sns = guarded

    def slow(**_kwargs):
        raise ReadTimeoutError(endpoint_url="https://email.eu-north-1.amazonaws.com")
    with monkeypatch.context() as m:
        m.setattr(ses, "send_email", slow)
        assert run(module, record(booking(), **ITEM)) == {"batchItemFailures": [{"itemIdentifier": "71"}]}
    assert _guard_rows() == []
    run(module, record(booking(), **ITEM))
    assert len(sns.calls) == 1


def test_a_failed_sent_write_is_logged_and_ignored(guarded, monkeypatch, caplog):
    module, _, sns = guarded
    real = module.dynamo.table

    class Table:
        def __init__(self, table):
            self.table = table

        def put_item(self, **kwargs):
            if kwargs["Item"].get("state") == "sent":
                raise ClientError({"Error": {"Code": "InternalServerError", "Message": "x"}}, "PutItem")
            return self.table.put_item(**kwargs)
    monkeypatch.setattr(module.dynamo, "table", lambda name: Table(real(name)) if name == GUARD_TABLE else real(name))
    assert run(module, record(booking(), **ITEM)) == {"batchItemFailures": []}
    assert len(sns.calls) == 1 and "sent_not_written" in caplog.text


def test_short_of_time_the_next_record_is_not_claimed(guarded):
    module, _, sns = guarded
    first, second = booking(), booking(reservationId="b" * 32, SK="RESERVATION#2026-09-20#" + "b" * 32)
    out = module.handler({"Records": [record(first, seq="1"), record(second, seq="2")]}, Context(28, 17))
    assert out == {"batchItemFailures": [{"itemIdentifier": "2"}]}
    assert len(sns.calls) == 1 and len(_guard_rows()) == 1


def test_the_first_record_starts_whatever_time_is_left(guarded):
    module, _, sns = guarded
    assert module.handler({"Records": [record(booking(), seq="1")]}, Context(10)) == {"batchItemFailures": []}
    assert len(sns.calls) == 1


def test_provider_calls_end_well_before_the_lambda_timeout(guarded):
    module, _, _ = guarded
    module._clients.clear()
    for name in ("ses", "sesv2", "sns", "s3"):
        config = module._client(name).meta.config
        assert (config.connect_timeout, config.read_timeout) == (2, 6)
        assert config.retries == {"mode": "standard", "total_max_attempts": 2}
