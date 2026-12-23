"""A company invoice must not stay payable on a request cancelled while it
was made, and its Dashboard refund is found through the invoice."""

from types import SimpleNamespace

from shared import stripe_client
from test_catering import (COMPANY, LOC_A, body_of, c, env, signed, staff, stream_record,  # noqa: F401
                           webhook)

CTX = SimpleNamespace(invoked_function_arn="arn:fn")


def run(env, item):
    return env.m["lifecycle"].handler({"Records": [stream_record(item, old={**item, "status": "offer_sent"})]}, CTX)


def voids(env):
    return [x["path"] for x in env.stripe.calls if x["path"].endswith("/void")]


def during_send(env, action):
    """`action` runs while Stripe sends the invoice."""
    real = env.stripe

    def racing(method, path, params=None, **kw):
        out = real(method, path, params, **kw)
        if path.endswith("/send"):
            action()
        return out

    env.monkeypatch.setattr(stripe_client, "request", racing)


def cancel(env, rid):
    assert staff(env, "POST", "/cancel", body={"reason": "Sjukdom"}, request_id=rid)["statusCode"] == 200


def test_cancelled_while_the_invoice_is_made_voids_it(env):
    rid, _ = signed(env, **COMPANY)
    during_send(env, lambda: cancel(env, rid))
    assert run(env, c.load(LOC_A, rid)) == {"batchItemFailures": []}
    assert c.load(LOC_A, rid)["status"] == "cancelled"
    assert voids(env) == ["/v1/invoices/in_1/void"]


def test_a_newer_version_while_still_signed_voids_nothing(env):
    rid, _ = signed(env, **COMPANY)
    item = c.load(LOC_A, rid)
    during_send(env, lambda: env.res.Table("test-catering-requests").update_item(
        Key={"PK": item["PK"], "SK": item["SK"]}, UpdateExpression="SET version = version + :one",
        ExpressionAttributeValues={":one": 1}))
    run(env, item)
    assert voids(env) == []


def test_a_retry_after_cancel_voids_the_earlier_attempt_and_creates_nothing(env):
    rid, _ = signed(env, **COMPANY)
    item = c.load(LOC_A, rid)
    cancel(env, rid)
    real = env.stripe

    def earlier_attempt(method, path, params=None, **kw):
        if method == "GET" and path == "/v1/customers":
            return {"data": [{"id": "cus_1", "metadata": {"requestId": rid}}]}
        if method == "GET" and path == "/v1/invoices":
            return {"data": [{"id": "in_old", "status": "open", "metadata": {"requestId": rid}}]}
        assert not (method == "POST" and path in ("/v1/invoices", "/v1/customers"))
        return real(method, path, params, **kw)

    env.monkeypatch.setattr(stripe_client, "request", earlier_attempt)
    assert run(env, item) == {"batchItemFailures": []}
    assert voids(env) == ["/v1/invoices/in_old/void"]


def _paid_invoice(env):
    rid, _ = signed(env, **COMPANY)
    run(env, c.load(LOC_A, rid))
    meta = {"locationId": LOC_A, "requestId": rid}
    webhook(env, "invoice.paid", {"id": "in_1", "status": "paid", "metadata": meta})
    return rid, meta


def _invoice_payments(env, invoice):
    real = env.stripe

    def fake(method, path, params=None, **kw):
        if path == "/v1/invoice_payments":
            assert params["payment"] == {"type": "payment_intent", "payment_intent": "pi_inv"}
            return {"data": [{"invoice": invoice}]}
        return real(method, path, params, **kw)

    env.monkeypatch.setattr(stripe_client, "request", fake)


def test_a_dashboard_refund_of_a_company_invoice_is_recorded(env):
    rid, meta = _paid_invoice(env)
    _invoice_payments(env, {"id": "in_1", "metadata": meta})
    result = body_of(webhook(env, "charge.refunded", {"metadata": {}, "payment_intent": "pi_inv",
                                                      "amount_refunded": 5000}))
    assert result["result"] != "ignored"
    assert int(c.load(LOC_A, rid)["refundedAmount"]) == 5000


def test_a_refund_of_another_invoice_is_ignored(env):
    rid, meta = _paid_invoice(env)
    _invoice_payments(env, {"id": "in_other", "metadata": meta})
    assert body_of(webhook(env, "charge.refunded", {"metadata": {}, "payment_intent": "pi_inv",
                                                    "amount_refunded": 5000}))["result"] == "ignored"
    assert not c.load(LOC_A, rid).get("refundedAmount")
