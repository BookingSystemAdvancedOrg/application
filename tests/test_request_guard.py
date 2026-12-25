"""Whose attempts count together (shared/request_guard.py)."""

from datetime import datetime, timezone

import pytest

from shared import request_guard
from test_manage_auth import _GuardTable

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def key(value, kind="ip"):
    return request_guard._key(kind, value, 600, 1)


def test_one_ipv6_network_is_one_client():
    assert key("2001:db8:1:2::1") == key("2001:db8:1:2:ffff:eeee:dddd:cccc")
    assert key("2001:db8:1:2::1") != key("2001:db8:1:3::1")


def test_an_ipv4_address_written_as_ipv6_is_the_ipv4_address():
    assert key("::ffff:1.2.3.4") == key("1.2.3.4")
    assert key("1.2.3.4") != key("1.2.3.5")


@pytest.mark.parametrize("value", ["1.2.3.4", "+46701234567", "46701234567", "guest@example.se", "loc-a-1", 7])
def test_everything_else_keeps_its_value(value):
    assert request_guard.client(value) == value


def test_check_and_consume_share_the_network_counter(monkeypatch):
    monkeypatch.setenv("REQUEST_GUARD_TABLE_NAME", "guard")
    table = _GuardTable()
    monkeypatch.setattr(request_guard, "table", lambda name: table)
    request_guard.check([("ip", "2001:db8::1", 1, 600)], NOW)
    with pytest.raises(request_guard.Limited):
        request_guard.check([("ip", "2001:db8::2", 1, 600)], NOW)
    request_guard.check([("ip", "2001:db8:0:1::1", 1, 600)], NOW)

    budget = [request_guard._budget_key("tr", f"2001:db8::{n}", 600, NOW)[0] for n in (1, 2)]
    assert budget[0] == budget[1]
