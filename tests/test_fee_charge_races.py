"""A booking fee is taken at most once and its record ends at what Stripe did:
two staff charging at once, a late "failed" answer after the money was taken,
and the webhook that repairs a fee recorded as failed."""

import io
import json
import urllib.error
from datetime import timedelta

import pytest

from shared import guarantee, stripe_client
from shared import reservations as r
from test_guarantee import (ACCOUNT, LOC_A, START, body_of, confirmed_booking, g, hook, staff_payment,  # noqa: F401
                            staff_status, stored, stripe_event)
from test_reservations import env, load  # noqa: F401 (env: fixture used by g)

IN_USE = {"type": "idempotency_error", "code": "idempotency_key_in_use"}


def no_show(g):
    """A booking marked no-show without a charge yet: (rid, the item)."""
    rid, _ = confirmed_booking(g)
    g["clock"].value = START + timedelta(minutes=30)
    assert staff_status(g, rid, "no_show", chargeFee=False)["statusCode"] == 200
    return rid, r.load(LOC_A, rid)


def charge(g, item):
    return guarantee.run_charge(item, guarantee.KIND_NO_SHOW, g["clock"].value, "staff", amount=60000)


def failing(g, monkeypatch, error):
    fake = g["stripe"]

    def request(method, path, *args, **kwargs):
        if path == "/v1/payment_intents":
            raise error
        return fake(method, path, *args, **kwargs)
    monkeypatch.setattr(stripe_client, "request", request)


def http_error(monkeypatch, code, error):
    monkeypatch.setattr(stripe_client, "_api_key", lambda: "sk_test_x")

    def opener(req, timeout):
        raise urllib.error.HTTPError(req.full_url, code, "x", {}, io.BytesIO(json.dumps({"error": error}).encode()))
    monkeypatch.setattr(stripe_client.urllib.request, "urlopen", opener)


def test_a_key_in_use_is_an_unknown_outcome_other_conflicts_are_answers(monkeypatch):
    http_error(monkeypatch, 409, IN_USE)
    with pytest.raises(stripe_client.StripeUnavailable):
        stripe_client.request("POST", "/v1/payment_intents", {"amount": 1}, idempotency_key="k")
    http_error(monkeypatch, 409, {"type": "invalid_request_error", "code": "resource_already_exists"})
    with pytest.raises(stripe_client.StripeError):
        stripe_client.request("POST", "/v1/payment_intents", {"amount": 1}, idempotency_key="k")


@pytest.mark.parametrize("error", [
    stripe_client.StripeUnavailable("stripe 409"),
    # The same key sent with other parameters (a charge started by an older release): it exists at Stripe.
    stripe_client.StripeError(400, {"type": "idempotency_error"}),
])
def test_an_unknown_outcome_leaves_the_fee_pending(g, monkeypatch, error):
    rid, item = no_show(g)
    failing(g, monkeypatch, error)
    assert charge(g, item)["payment"]["status"] == "pending"
    assert stored(g, rid)["payment"]["status"] == "pending" and stored(g, rid)["status"] == "no_show"
    monkeypatch.setattr(stripe_client, "request", g["stripe"])
    assert body_of(staff_payment(g, rid, action="charge"))["status"] == "no_show_charged"
    assert g["stripe"].keys("/v1/payment_intents") == [f"no_show-{rid}-1"]


@pytest.mark.parametrize("late", ["decline", "processing", "succeeded"])
def test_a_late_answer_never_overwrites_a_taken_fee(g, monkeypatch, late):
    rid, item = no_show(g)
    started = guarantee.begin_charge_update(item, guarantee.KIND_NO_SHOW, g["clock"].value, "staff", 60000)
    guarantee.record_outcome(started, guarantee.KIND_NO_SHOW, "succeeded", "pi_taken", None, g["clock"].value, "stripe")
    before = stored(g, rid)
    monkeypatch.setattr(guarantee, "begin_charge_update", lambda *a: started)
    g["stripe"].charge = late
    done = charge(g, item)
    assert done["status"] == "no_show_charged" and done["payment"]["paymentIntentId"] == "pi_taken"
    assert stored(g, rid) == before  # nor a second receipt to the guest


def test_two_parallel_charges_make_one_stripe_charge(g, monkeypatch):
    rid, item = no_show(g)
    fake, second = g["stripe"], []

    def request(method, path, *args, **kwargs):
        if path == "/v1/payment_intents" and not second:
            second.append(None)
            second[0] = charge(g, item)  # the other member of staff, while the first call is at Stripe
            return {"id": second[0]["payment"]["paymentIntentId"], "status": "succeeded"}  # same key, same answer
        return fake(method, path, *args, **kwargs)
    monkeypatch.setattr(stripe_client, "request", request)
    first = charge(g, item)
    assert first["status"] == second[0]["status"] == "no_show_charged"
    assert first["payment"]["paymentIntentId"] == second[0]["payment"]["paymentIntentId"]
    assert fake.keys("/v1/payment_intents") == [f"no_show-{rid}-1"]
    assert [h["action"] for h in stored(g, rid)["history"]].count("fee") == 1


def test_a_charge_started_from_an_old_screen_answers_the_charged_booking(g):
    rid, item = no_show(g)
    charge(g, item)
    assert charge(g, item)["status"] == "no_show_charged"
    assert len(g["stripe"].keys("/v1/payment_intents")) == 1


def _succeeded(g, rid, **metadata):
    return stripe_event("payment_intent.succeeded", {"id": "pi_taken", "metadata": {
        "reservationId": rid, "locationId": LOC_A, "feeKind": "no_show", "attempt": "1", **metadata}})


def test_the_webhook_repairs_a_fee_recorded_as_failed(g, hook):
    rid, item = no_show(g)
    g["stripe"].charge = "decline"
    assert charge(g, item)["status"] == "no_show_charge_failed"
    (call,) = [c for c in g["stripe"].calls if c["path"] == "/v1/payment_intents"]
    assert call["params"]["metadata"]["attempt"] == "1"

    assert body_of(hook(_succeeded(g, rid, attempt="2")))["result"] == "other_attempt"
    assert body_of(hook(_succeeded(g, rid, feeKind="late_cancel")))["result"] == "ignored"
    assert body_of(hook(_succeeded(g, rid, attempt=None)))["result"] == "already_settled"
    assert stored(g, rid)["status"] == "no_show_charge_failed"

    assert body_of(hook(_succeeded(g, rid)))["result"] == "recorded"
    done = stored(g, rid)
    assert done["status"] == "no_show_charged" and done["notice"]["type"] == "fee_charged"
    assert done["payment"]["status"] == "succeeded" and done["payment"]["paymentIntentId"] == "pi_taken"
    assert "error" not in done["payment"]
    assert body_of(hook(_succeeded(g, rid)))["result"] == "already_settled"


def test_a_late_event_of_an_older_attempt_does_not_settle_the_new_one(g, hook):
    rid, item = no_show(g)
    g["stripe"].charge = "decline"
    charge(g, item)
    g["stripe"].charge = "unavailable"
    assert charge(g, r.load(LOC_A, rid))["payment"]["attempt"] == 2
    failed = {"id": "pi_declined", "metadata": {"reservationId": rid, "locationId": LOC_A, "feeKind": "no_show",
                                                "attempt": "1"}}
    assert body_of(hook(stripe_event("payment_intent.payment_failed", failed)))["result"] == "other_attempt"
    assert stored(g, rid)["payment"]["status"] == "pending"


# --- a fee Stripe could not answer for is retried by the 15 minute job --------------------------

def markers_of_fees():
    from boto3.dynamodb.conditions import Key
    return r.dynamo.table(r.reservation_table()).query(
        KeyConditionExpression=Key("PK").eq(r.location_pk(LOC_A)) & Key("SK").begins_with("FEE#"))["Items"]


@pytest.fixture
def waiting(g):
    rid, item = no_show(g)
    g["stripe"].charge = "unavailable"
    charge(g, item)
    assert [m["reservationId"] for m in markers_of_fees()] == [rid]
    return rid


def test_a_waiting_fee_is_charged_by_the_next_run_with_the_same_key(g, waiting):
    now = g["clock"].value
    guarantee.retry_fees(LOC_A, now + timedelta(minutes=15))
    assert stored(g, waiting)["payment"]["status"] == "pending" and len(markers_of_fees()) == 1
    g["stripe"].charge = "succeeded"
    guarantee.retry_fees(LOC_A, now + timedelta(minutes=30))
    assert stored(g, waiting)["status"] == "no_show_charged" and markers_of_fees() == []
    assert set(g["stripe"].keys("/v1/payment_intents")) == {f"no_show-{waiting}-1"}


def test_a_fee_still_waiting_after_a_day_is_failed_and_the_restaurant_told(g, waiting):
    now = g["clock"].value
    for hours in (6, 12, 18, 24):  # Stripe forgets the key after 24 h: never sent again after that
        guarantee.retry_fees(LOC_A, now + timedelta(hours=hours))
    item = stored(g, waiting)
    assert item["status"] == "no_show_charge_failed" and item["notice"]["type"] == "fee_failed"
    assert item["payment"]["error"] == "stripe_unavailable" and markers_of_fees() == []
    assert len(g["stripe"].keys("/v1/payment_intents")) == 4


def test_a_fee_settled_meanwhile_is_not_charged_again(g, hook, waiting):
    assert body_of(hook(_succeeded(g, waiting)))["result"] == "recorded"
    guarantee.retry_fees(LOC_A, g["clock"].value + timedelta(minutes=15))
    assert markers_of_fees() == [] and len(g["stripe"].keys("/v1/payment_intents")) == 1


def test_a_guest_who_came_after_all_is_not_charged(g, waiting):
    assert staff_status(g, waiting, "arrived")["statusCode"] == 200
    g["stripe"].charge = "succeeded"
    guarantee.retry_fees(LOC_A, g["clock"].value + timedelta(minutes=15))
    assert stored(g, waiting)["status"] == "arrived" and markers_of_fees() == []
    assert len(g["stripe"].keys("/v1/payment_intents")) == 1


def test_the_reminder_job_retries_waiting_fees(g, waiting, monkeypatch):
    monkeypatch.setenv("STRIPE_SECRET_ARN", "arn:stripe")
    g["stripe"].charge = "succeeded"
    g["clock"].value += timedelta(minutes=15)
    load("reservation-reminders", "fee_reminders").handler({}, None)
    assert stored(g, waiting)["status"] == "no_show_charged"


def test_the_retry_only_needs_the_rights_the_job_has(g, waiting, monkeypatch):
    """reservation-reminders may not PutItem on the reservation table: a retry Stripe does not answer
    writes nothing, and it keeps who started the fee."""
    before = stored(g, waiting)
    table = r.dynamo.table(r.reservation_table())
    monkeypatch.setattr(type(table), "put_item", lambda *a, **k: pytest.fail("PutItem"), raising=False)
    guarantee.retry_fees(LOC_A, g["clock"].value + timedelta(minutes=15))
    assert stored(g, waiting) == before and len(markers_of_fees()) == 1


def test_a_function_stopped_during_the_stripe_call_leaves_its_fee_to_the_job(g, monkeypatch):
    rid, item = no_show(g)
    failing(g, monkeypatch, KeyboardInterrupt())  # the Lambda timeout: nothing after the call runs
    with pytest.raises(KeyboardInterrupt):
        charge(g, item)
    monkeypatch.setattr(stripe_client, "request", g["stripe"])
    guarantee.retry_fees(LOC_A, g["clock"].value + timedelta(minutes=1))  # it may still be running
    assert stored(g, rid)["payment"]["status"] == "pending" and len(markers_of_fees()) == 1
    guarantee.retry_fees(LOC_A, g["clock"].value + timedelta(minutes=15))
    assert stored(g, rid)["status"] == "no_show_charged" and markers_of_fees() == []


def test_one_fee_without_an_answer_does_not_hold_up_the_others(g, monkeypatch):
    waiting_ids = []
    g["stripe"].charge = "unavailable"
    now = START + timedelta(minutes=30)
    for _ in range(2):
        g["clock"].value = now - timedelta(days=3)
        rid, _ = confirmed_booking(g)
        g["clock"].value = now
        assert staff_status(g, rid, "no_show")["statusCode"] == 200
        waiting_ids.append(rid)
    stuck, other = sorted(waiting_ids)
    g["stripe"].charge = "succeeded"
    fake = g["stripe"]

    def request(method, path, *args, **kwargs):
        if kwargs.get("idempotency_key") == f"no_show-{stuck}-1":
            raise stripe_client.StripeUnavailable("idempotency key already used")
        return fake(method, path, *args, **kwargs)
    monkeypatch.setattr(stripe_client, "request", request)
    guarantee.retry_fees(LOC_A, now + timedelta(minutes=15))
    assert stored(g, stuck)["payment"]["status"] == "pending" and stored(g, other)["status"] == "no_show_charged"
    assert [m["reservationId"] for m in markers_of_fees()] == [stuck]

    monkeypatch.setattr(guarantee, "FEE_RETRY_SECONDS", 0)  # out of time: nothing more is asked
    monkeypatch.setattr(stripe_client, "request", lambda *a, **k: pytest.fail("Stripe asked"))
    guarantee.retry_fees(LOC_A, now + timedelta(minutes=30))
    assert len(markers_of_fees()) == 1
