"""Log terms the infrastructure repo's metric filters match on: changing one
here silences its alarm (accounting/main.tf, monitoring/silent-failures)."""

import pytest

from tenant_support import load_fn


@pytest.mark.parametrize("error,status,alarms", [(KeyError("vat"), 500, True), (ValueError("bad month"), 400, False)])
def test_only_an_unexpected_accounting_error_logs_the_alarm_phrase(monkeypatch, caplog, error, status, alarms):
    app = load_fn("accounting", "accounting_markers_app")

    def fail(event):
        raise error
    monkeypatch.setattr(app, "_ctx", fail)

    response = app.handler({"routeKey": f"GET {app._ROOT}", "rawPath": app._ROOT, "headers": {},
                            "requestContext": {"http": {"method": "GET", "path": app._ROOT}}}, None)

    assert response["statusCode"] == status
    assert ("accounting failed" in [r.getMessage() for r in caplog.records]) is alarms


@pytest.mark.parametrize("outcome,alarms", [("other", True), ("already", False)])
def test_only_a_code_on_two_orders_logs_the_alarm_term(monkeypatch, caplog, outcome, alarms):
    app = load_fn("marketing-sync", "marketing_sync_markers_app")

    class Table:
        def get_item(self, **kw):
            return {"Item": {"campaignId": "c1"}}
    monkeypatch.setattr(app.offer, "redeem_code", lambda *args, **kw: outcome)

    app._redeem(Table(), "t1", {"orderId": "o2"}, {"code": "HEJ10", "amount": 100}, 1000)

    assert ("code_used_twice" in caplog.text) is alarms
