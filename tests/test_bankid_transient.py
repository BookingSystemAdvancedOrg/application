"""A status poll BankID did not answer: the outcome is unknown, so it stays
pending (never signed, never failed) and logs BANKID_TRANSIENT; a refused
certificate still answers 503 and logs SIGNING_UNAVAILABLE at once."""

import http.client
import logging
import socket
import ssl
import time
import urllib.error

import pytest

from error_body import err
from shared import bankid, signing
from shared import catering as c
from shared import catering_signing as sign
from test_bankid_signing_fixes import COMPLETE, _http_error, _session, rp, use_bankid  # noqa: F401
from test_catering import LOC_A, body_of, env, guest, staff  # noqa: F401 - env fixture
from test_catering_v2 import cf, locked  # noqa: F401 - cf fixture

LOST = [ConnectionResetError("reset"), http.client.RemoteDisconnected("closed"), http.client.IncompleteRead(b""),
        urllib.error.URLError(socket.gaierror("no dns")), urllib.error.URLError(ConnectionRefusedError("refused"))]
TIMEOUTS = [TimeoutError("timed out"), urllib.error.URLError(TimeoutError("timed out"))]
TLS = [ssl.SSLError("alert"), urllib.error.URLError(ssl.SSLError("handshake failure")),
       urllib.error.URLError(ssl.SSLCertVerificationError("expired"))]


def _collect():
    return bankid._call("collect", {"orderRef": "r"})


@pytest.mark.parametrize("error", LOST, ids=repr)
def test_a_lost_collect_is_retried_once(rp, error):  # noqa: F811
    seen, answers = rp
    answers += [error, {"status": "pending"}]
    assert _collect() == {"status": "pending"}
    answers += [error, error]
    with pytest.raises(bankid.SigningTransient):
        _collect()
    assert len(seen) == 4


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_a_5xx_collect_is_retried_once(rp, status):  # noqa: F811
    seen, answers = rp
    answers += [_http_error(status, None), {"status": "pending"}]
    assert _collect() == {"status": "pending"}
    answers += [_http_error(status, None), _http_error(status, None)]
    with pytest.raises(bankid.SigningTransient):
        _collect()
    assert len(seen) == 4


@pytest.mark.parametrize("error", TIMEOUTS, ids=repr)
def test_a_timed_out_collect_is_transient_without_a_retry(rp, error):  # noqa: F811
    seen, answers = rp
    answers.append(error)
    with pytest.raises(bankid.SigningTransient):
        _collect()
    assert len(seen) == 1


def test_the_retry_needs_time_left(rp, monkeypatch):  # noqa: F811
    seen, answers = rp
    monkeypatch.setitem(bankid._deadline, "at", time.monotonic() + 9)
    answers.append(ConnectionResetError("reset"))
    with pytest.raises(bankid.SigningTransient):
        _collect()
    assert len(seen) == 1


@pytest.mark.parametrize("make", [lambda e=e: e for e in TLS] + [
    lambda s=s: _http_error(s, None) for s in (401, 403, 404, 405, 415, 429)])
def test_tls_and_refused_collects_are_never_transient(rp, make):  # noqa: F811
    seen, answers = rp
    answers.append(make())
    with pytest.raises(bankid.SigningUnavailable) as exc:
        _collect()
    assert not isinstance(exc.value, bankid.SigningTransient) and len(seen) == 1


@pytest.mark.parametrize("make", [lambda e=e: e for e in LOST + TIMEOUTS] + [lambda: _http_error(500, None)])
def test_a_sign_is_never_retried_or_transient(rp, make):  # noqa: F811
    seen, answers = rp
    answers.append(make())
    with pytest.raises(bankid.SigningUnavailable) as exc:
        bankid._call("sign", {})
    assert not isinstance(exc.value, bankid.SigningTransient) and len(seen) == 1


@pytest.mark.parametrize("answer", [{}, {"status": "new"}])
def test_an_unknown_collect_status_is_not_a_failed_signature(rp, answer):  # noqa: F811
    _, answers = rp
    answers.append(answer)
    with pytest.raises(bankid.SigningUnavailable):
        bankid.collect({"orderRef": "r"})


# --- through the handlers -------------------------------------------------------------------

def test_an_unanswered_guest_poll_stays_pending_and_the_next_one_signs(cf, caplog):  # noqa: F811
    use_bankid(cf, [{"status": "pending", "hintCode": "userSign"}, bankid.SigningTransient("timed out"), COMPLETE])
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    guest(cf, "POST", "/sign/status", rid, token)
    before = c.load(LOC_A, rid)
    with caplog.at_level(logging.INFO):
        response = guest(cf, "POST", "/sign/status", rid, token)
    body = body_of(response)
    assert response["statusCode"] == 200 and body["status"] == "pending" and body["hintCode"] == "userSign"
    assert body["qrData"].startswith("bankid.qst.")
    assert caplog.text.count("BANKID_TRANSIENT") == 1 and "SIGNING_UNAVAILABLE" not in caplog.text
    assert c.load(LOC_A, rid) == before  # nothing recorded, the session is kept
    assert body_of(guest(cf, "POST", "/sign/status", rid, token))["status"] == "complete"


def test_an_unanswered_restaurant_poll_stays_pending(cf, caplog):  # noqa: F811
    use_bankid(cf, [COMPLETE, bankid.SigningTransient("502 http_502"), COMPLETE])
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    guest(cf, "POST", "/sign/status", rid, token)
    staff(cf, "POST", "/restaurant-sign", request_id=rid)
    with caplog.at_level(logging.INFO):
        response = staff(cf, "POST", "/restaurant-sign/status", request_id=rid)
    assert response["statusCode"] == 200 and body_of(response)["state"] == "pending"
    assert "BANKID_TRANSIENT" in caplog.text and "SIGNING_UNAVAILABLE" not in caplog.text
    assert _session(rid, "restaurant")["orderRef"] == "ref-2"
    assert c.load(LOC_A, rid)["status"] == c.CUSTOMER_SIGNED


def test_an_unanswered_poll_past_the_orders_life_is_a_503(cf, caplog):  # noqa: F811
    use_bankid(cf, [bankid.SigningTransient("timed out")])
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    before = c.load(LOC_A, rid)
    later = time.time() + c.SIGNING_OPEN_SECONDS + 5
    cf.monkeypatch.setattr(sign.time, "time", lambda: later)
    with caplog.at_level(logging.INFO):
        response = guest(cf, "POST", "/sign/status", rid, token)
    assert response["statusCode"] == 503 and "SIGNING_UNAVAILABLE" in caplog.text
    assert c.load(LOC_A, rid) == before  # still unknown: not failed, not signed


def test_a_refused_certificate_while_polling_alarms_at_once(cf, caplog):  # noqa: F811
    use_bankid(cf, [bankid.SigningUnavailable("403 unauthorized")])
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    with caplog.at_level(logging.INFO):
        response = guest(cf, "POST", "/sign/status", rid, token)
    assert response["statusCode"] == 503 and body_of(response) == err("signing_unavailable")
    assert "SIGNING_UNAVAILABLE" in caplog.text and "BANKID_TRANSIENT" not in caplog.text


def test_the_webhook_still_sees_an_unanswered_collect_as_a_failure(cf):  # noqa: F811
    """Answering 200 there would end the provider's retries."""
    use_bankid(cf, [bankid.SigningTransient("timed out")])
    rid, token = locked(cf)
    guest(cf, "POST", "/sign", rid, token)
    cf.monkeypatch.setattr(signing, "status", lambda order: {"parties": [{"role": "customer", "signedAt": 1}]})
    with pytest.raises(signing.SigningUnavailable):
        sign.apply_status(c.load(LOC_A, rid))
