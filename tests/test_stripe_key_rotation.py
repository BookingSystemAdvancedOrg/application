"""The platform Stripe key is rotated while a warm container still holds the
old one: a 401 reads the secret again and repeats the call once with the same
idempotency key. A key that stays refused is an unknown outcome with the
STRIPE_KEY_REFUSED log line (alarm), never a "failed" payment."""

import io
import json
import urllib.error

import boto3
import pytest

from shared import stripe_client
from test_fee_charge_races import charge, no_show
from test_guarantee import g, stored  # noqa: F401 (g: fixture)
from test_reservations import env  # noqa: F401 (fixture used by g)
from test_tenant_account import app, body_of, make_event  # noqa: F401 (app: fixture)

OLD, NEW = "sk_test_old", "sk_test_new"


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Stripe:
    """Accepts only `valid` as key; records (key, idempotency key) per call."""

    def __init__(self, valid=NEW, status=401):
        self.valid, self.status, self.calls = valid, status, []

    def __call__(self, req, timeout):
        key = req.get_header("Authorization").removeprefix("Bearer ")
        self.calls.append((key, req.get_header("Idempotency-key")))
        if key != self.valid:
            raise urllib.error.HTTPError(req.full_url, self.status, "x", {}, io.BytesIO(
                json.dumps({"error": {"type": "invalid_request_error", "message": f"Invalid API Key: {key}"}}).encode()))
        return Response(b'{"id": "pi_1", "status": "succeeded", "url": "https://connect.stripe.com/x"}')


def secret(monkeypatch, value, cached=OLD):
    """The secret holds `value`; a warm container has `cached`."""
    arn = boto3.client("secretsmanager", region_name="eu-north-1").create_secret(
        Name="stripe-rotated", SecretString=json.dumps({"apiKey": value}))["ARN"]
    monkeypatch.setenv("STRIPE_SECRET_ARN", arn)
    monkeypatch.setitem(stripe_client._key_cache, "key", cached)


def use(monkeypatch, fake):
    monkeypatch.setattr(stripe_client.urllib.request, "urlopen", fake)
    return fake


REAL_REQUEST = stripe_client.request


def test_a_rotated_key_is_read_again_and_the_call_repeated_once(env, monkeypatch, caplog):
    secret(monkeypatch, NEW)
    stripe = use(monkeypatch, Stripe())
    assert stripe_client.request("POST", "/v1/refunds", {"amount": 5}, idempotency_key="refund-1")["id"] == "pi_1"
    assert stripe.calls == [(OLD, "refund-1"), (NEW, "refund-1")]
    assert "STRIPE_KEY_REFUSED" not in caplog.text
    stripe_client.request("GET", "/v1/refunds")
    assert stripe.calls[2:] == [(NEW, None)]


@pytest.mark.parametrize("current, calls", [(OLD, 1), (NEW, 2)])
def test_a_key_that_stays_refused_leaves_the_fee_pending_and_logs_the_marker(g, monkeypatch, caplog, current, calls):
    rid, item = no_show(g)
    secret(monkeypatch, current)
    stripe = use(monkeypatch, Stripe(valid="sk_test_none"))
    monkeypatch.setattr(stripe_client, "request", REAL_REQUEST)
    assert charge(g, item)["payment"]["status"] == "pending"
    assert stored(g, rid)["status"] == "no_show" and stored(g, rid)["payment"]["status"] == "pending"
    assert len(stripe.calls) == calls and {key for _, key in stripe.calls} == {f"no_show-{rid}-1"}
    assert caplog.text.count("STRIPE_KEY_REFUSED") == 1
    assert "sk_test" not in caplog.text

    secret_works = use(monkeypatch, Stripe(valid=current))  # the key is accepted again: staff press charge
    assert charge(g, stored(g, rid))["status"] == "no_show_charged"
    assert secret_works.calls[-1] == (current, f"no_show-{rid}-1")


def test_other_4xx_stay_answers(env, monkeypatch):
    secret(monkeypatch, NEW)
    stripe = use(monkeypatch, Stripe(status=403))
    with pytest.raises(stripe_client.StripeError):
        stripe_client.request("GET", "/v1/refunds")
    assert len(stripe.calls) == 1


# --- tenant-account keeps its own key for the v2 account link --------------------------------

@pytest.mark.parametrize("current, status, calls", [(NEW, 200, 2), (OLD, 503, 1)])
def test_the_onboarding_link_follows_a_rotated_key(app, monkeypatch, caplog, current, status, calls):
    module, _ = app
    secret(monkeypatch, current)
    module._stripe_key = OLD
    stripe = Stripe()
    monkeypatch.setattr(module.urllib.request, "urlopen", stripe)
    response = module.handler(make_event("POST", "/tenant/stripe/account-link"), None)
    assert response["statusCode"] == status and len(stripe.calls) == calls
    assert ("STRIPE_KEY_REFUSED" in caplog.text) is (status == 503) and "sk_test" not in caplog.text
