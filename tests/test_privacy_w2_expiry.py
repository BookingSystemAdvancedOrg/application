"""Privacy track, wave 2: expiry of a signed, unpaid contract keeps its signing record."""

import pytest

from test_catering_v2 import LOC_A, c, cf, customer_signs, locked, restaurant_countersigns  # noqa: F401 - fixture
from test_catering_v2 import env as catering_env  # noqa: F401 - cf depends on it


@pytest.fixture
def env(catering_env):  # noqa: F811 - the name `cf` asks for
    return catering_env


def test_expiring_a_signed_unpaid_contract_keeps_the_signing_record(cf):  # noqa: F811
    rid, token = locked(cf)
    customer_signs(cf, rid, token)
    restaurant_countersigns(cf, rid)
    before = c.load(LOC_A, rid)
    assert before["status"] == "signed"
    expire = {"action": "expire", "kind": "offer", "locationId": LOC_A, "requestId": rid}
    assert cf.m["lifecycle"].handler(expire, None) == {"result": "expired"}
    after = c.load(LOC_A, rid)
    assert after["status"] == "expired" and after["signing"] == before["signing"]
    assert set(after["signing"]["signatures"]) == {"customer", "restaurant"}
