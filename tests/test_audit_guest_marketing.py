"""A moved booking or an undone no-show is not a new booking; a failed
marketing-send run logs one countable marker."""

import logging

import pytest
from botocore.exceptions import ClientError

from test_marketing import (RES_TABLE, admin, booking, draft, env, load, make_subscribers,  # noqa: F401
                            stats_rows, stream, subscriber)
from test_marketing_segment import CTX
from shared import marketing as m
from tenant_support import TENANT_A


def unsubscribe(env):
    env.table.update_item(Key=m.sub_key(TENANT_A, m.subscriber_id(TENANT_A, "anna@example.se")),
                          UpdateExpression="SET #s = :s", ExpressionAttributeNames={"#s": "status"},
                          ExpressionAttributeValues={":s": "unsubscribed"})


@pytest.mark.parametrize("new,old", [(booking(version=2, date="2026-10-22"), None),
                                     (booking(status="arrived"), booking(status="no_show"))])
def test_a_moved_or_undone_booking_neither_counts_nor_resubscribes(env, new, old):
    sync = load("marketing-sync")
    sync.handler(stream(RES_TABLE, booking()), None)
    unsubscribe(env)
    sync.handler(stream(RES_TABLE, {**new, "reservationId": "r2"}, old=old), None)
    assert subscriber(env)["status"] == "unsubscribed"
    assert next(r for r in stats_rows(env) if r["channel"] == "instagram")["bookings"] == 1


def test_a_confirmed_hold_is_a_new_booking(env):
    sync = load("marketing-sync")
    sync.handler(stream(RES_TABLE, booking(version=2), old=booking(status="held", version=1)), None)
    assert subscriber(env)["status"] == "subscribed"


def test_a_failed_send_run_logs_the_marker_once(env, caplog):
    fn, sender = load("marketing"), load("marketing-send")
    make_subscribers(env, 1)
    for _ in range(2):
        _, cmp = draft(env, fn)
        admin(fn, "POST", f"/marketing/campaigns/{cmp['campaignId']}/send", {})

    def broken(*args, **kwargs):
        raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "Query")

    sender._run_campaign = broken
    with caplog.at_level(logging.INFO):
        sender.handler({"source": "schedule"}, CTX)
    assert caplog.text.count("MARKETING_SEND_RUN_FAILED") == 1
