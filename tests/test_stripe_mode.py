"""Dev never uses live Stripe, prod never the sandbox (shared/stripe_mode.py)."""

import json
from unittest import mock

import pytest

from shared import stripe_client, stripe_mode

LIVE, TEST = "sk_live_abc", "sk_test_abc"


@pytest.mark.parametrize("env,key,ok", [
    ("prod", LIVE, True), ("prod", "rk_live_abc", True), ("prod", TEST, False), ("prod", "rk_test_abc", False),
    ("dev", TEST, True), ("dev", "rk_test_abc", True), ("dev", LIVE, False), ("dev", "rk_live_abc", False),
    ("", LIVE, False), ("", TEST, True),            # no environment: never live
    ("Prod", LIVE, False),                          # exactly "prod"
    ("prod", None, False), ("dev", "pk_test_abc", False),
])
def test_secret_key_mode(env, key, ok):
    assert stripe_mode.secret_key_allowed(key, env) is ok
    if ok:
        assert stripe_mode.check_secret_key(key, env) == key
    else:
        with pytest.raises(stripe_mode.WrongStripeMode) as err:
            stripe_mode.check_secret_key(key, env)
        assert "abc" not in str(err.value)          # the key is never in the message


@pytest.mark.parametrize("env,key,out", [
    ("prod", "pk_live_1", "pk_live_1"), ("prod", "pk_test_1", None),
    ("dev", "pk_test_1", "pk_test_1"), ("dev", "pk_live_1", None),
    (None, "pk_live_1", None), ("dev", "", None),
])
def test_publishable_key_mode(monkeypatch, env, key, out):
    if env is None:
        monkeypatch.delenv("ENVIRONMENT", raising=False)
    else:
        monkeypatch.setenv("ENVIRONMENT", env)
    monkeypatch.setenv("STRIPE_PUBLISHABLE_KEY", key)
    assert stripe_mode.publishable_key() == out


@pytest.mark.parametrize("env,key,ok", [("dev", LIVE, False), ("prod", TEST, False), ("dev", TEST, True),
                                        ("prod", LIVE, True)])
def test_stripe_client_refuses_the_other_mode(monkeypatch, env, key, ok):
    monkeypatch.setenv("ENVIRONMENT", env)
    monkeypatch.setenv("STRIPE_SECRET_ARN", "arn:aws:secretsmanager:eu-north-1:1:secret:x")
    stripe_client.reset_cache()
    sm = mock.Mock()
    sm.get_secret_value.return_value = {"SecretString": json.dumps({"apiKey": key})}
    try:
        with mock.patch("boto3.client", return_value=sm):
            if ok:
                assert stripe_client._api_key() == key
            else:
                with pytest.raises(stripe_client.StripeUnavailable) as err:
                    stripe_client._api_key()
                assert "abc" not in str(err.value)
                assert stripe_client._key_cache["key"] is None
    finally:
        stripe_client.reset_cache()
