"""Every 5xx answer leaves one line in the log (shared/responses.py): what
failed, never the request, the guest or the response body."""

import json
import logging

import pytest
from botocore.exceptions import ClientError

from shared import dynamo, tenant
from shared.responses import json_response
from tenant_support import LOC_A, TENANT_A, load_fn, with_tenant_claims

DENIED = ("User: arn:aws:sts::123456789012:assumed-role/some-role/fn is not authorized to perform: "
          "dynamodb:Query on resource: arn:aws:dynamodb:eu-north-1:123456789012:table/location")
RESERVATION = "/locations/{locationId}/reservations"
ENV = {"ENVIRONMENT": "dev", "AWS_DEFAULT_REGION": "eu-north-1", "TENANT_TABLE_NAME": "t", "LOCATION_TABLE_NAME": "l",
       "LOCATION_ID_INDEX_NAME": "i", "RESERVATION_TABLE_NAME": "r", "SLOT_OCCUPANCY_TABLE_NAME": "s"}


class BrokenTable:
    def __init__(self, error):
        self.error = error

    def __getattr__(self, name):
        def call(**kwargs):
            raise self.error
        return call


def aws_error(code, message, operation="Query"):
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


def lines(caplog):
    found = [r for r in caplog.records if "http_5xx" in r.getMessage()]
    return [(r.levelno, json.loads(r.getMessage())) for r in found]


def answer(status=503, body=None, error=None):
    if error is None:
        return json_response(status, body or {"error": "service unavailable"})
    try:
        raise error
    except type(error):
        return json_response(status, body or {"error": "service unavailable"})


@pytest.mark.parametrize("function,method,route,query", [
    ("create-pending-reservation", "POST", f"{RESERVATION}/manual", None),
    ("cancel-reservation", "POST", RESERVATION + "/{reservationId}/cancel", None),
    ("mark-arrived", "POST", RESERVATION + "/{reservationId}/status", None),
    ("tenant-site-config", "GET", "/site-config", {"tenantId": TENANT_A}),
])
def test_a_missing_permission_is_one_line_the_alarm_sees(monkeypatch, caplog, function, method, route, query):
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    tenant.reset_caches()
    monkeypatch.setattr(dynamo, "table", lambda name: BrokenTable(aws_error("AccessDeniedException", DENIED)))
    app = load_fn(function, "error_log_" + function.replace("-", "_"))
    event = with_tenant_claims({
        "routeKey": f"{method} {route}", "queryStringParameters": query, "body": "{}",
        "pathParameters": {"locationId": LOC_A, "reservationId": "res-1"},
        "requestContext": {"http": {"method": method, "sourceIp": "203.0.113.5"}}})

    assert app.handler(event, None)["statusCode"] == 503

    assert len([r for r in caplog.records if "AccessDenied" in r.getMessage()]) == 1
    [(level, line)] = lines(caplog)
    assert level == logging.ERROR
    assert line["status"] == 503 and line["awsCode"] == "AccessDeniedException"
    assert line["exception"] == "ClientError" and line["operation"] in ("Query", "GetItem")
    assert line["message"] == DENIED


def test_other_aws_errors_are_logged_without_their_message(caplog):
    answer(error=aws_error("ValidationException", "Invalid value: guest@example.se +46701234567", "UpdateItem"))
    assert lines(caplog) == [(logging.ERROR, {
        "event": "http_5xx", "status": 503, "code": "service_unavailable", "exception": "ClientError",
        "awsCode": "ValidationException", "operation": "UpdateItem"})]
    assert "guest@" not in caplog.text and "+4670" not in caplog.text


def test_a_guests_address_in_an_access_denied_message_is_masked(caplog):
    answer(error=aws_error("AuthorizationError", "not authorized to perform: SNS:Publish on resource: +46701234567",
                           "Publish"))
    answer(error=aws_error("AccessDenied", "not authorized to perform ses:SendEmail on identity/guest@example.se",
                           "SendEmail"))
    assert [line["message"] for _, line in lines(caplog)] == [
        "not authorized to perform: SNS:Publish on resource: ***",
        "not authorized to perform ses:SendEmail on identity/***"]


def test_the_aws_error_behind_a_wrapped_one_is_named(caplog):
    class ServiceFailure(Exception):
        pass
    try:
        try:
            raise aws_error("AccessDeniedException", DENIED)
        except ClientError:
            raise ServiceFailure("guest@example.se") from None
    except ServiceFailure:
        json_response(503, {"error": "service unavailable"})
    [(_, line)] = lines(caplog)
    assert line["exception"] == "ServiceFailure" and line["awsCode"] == "AccessDeniedException"
    assert "guest@" not in caplog.text


def test_without_an_exception_it_is_a_warning(caplog):
    answer(502, {"error": "refund_failed", "guest": "guest@example.se"})
    assert lines(caplog) == [(logging.WARNING, {"event": "http_5xx", "status": 502, "code": "refund_failed"})]


def test_4xx_and_2xx_leave_no_line(caplog):
    answer(404, {"error": "not found"}, error=ValueError("x"))
    answer(200, {"ok": True})
    assert not lines(caplog)


def test_logging_never_breaks_the_answer(caplog):
    broken = aws_error("AccessDenied", "x")
    broken.response = {"Error": None}
    assert answer(error=broken)["statusCode"] == 503
