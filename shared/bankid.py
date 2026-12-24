"""BankID's own RP API v6 (mutual TLS) and the signing-provider secret.

Booqy signs catering offers with BankID directly (SEB is the relying party
bank): one RP certificate, Booqy's, for every restaurant on the platform.
The secret (SIGNING_PROVIDER_SECRET_ARN, JSON) picks the provider in
shared/signing.py, which is what the handlers use:

    {"provider": "bankid_direct" (or the older "bankid"), "environment": "test" | "prod",
     "certPem"?, "keyPem"?, "keyPassword"?, "caPem"?}
        environment "test": BankID's public test environment
            (appapi2.test.bankid.com). caPem defaults to bankid_certs/ca-test.pem;
            without certPem/keyPem the bundled public test RP certificate
            (bankid_certs/fp-test.pem, BankID's FPTestcert, public passphrase)
            is used. Refused when ENVIRONMENT=prod.
        environment "prod": appapi2.bankid.com. caPem defaults to
            bankid_certs/ca-prod.pem; certPem + keyPem (Booqy's RP certificate
            from SEB, infrastructure/scripts/bankid-install-cert.sh) are
            required; keyPem may be encrypted when keyPassword is given.

    {"provider": "simulator"}
        Dev only (refused when ENVIRONMENT=prod), shared/signing.py.

Errors: SigningNotConfigured (a SigningUnavailable) when there is no
provider at all: the ARN unset, the secret without a value, empty, or no
known provider. The handlers answer 503 signing_not_configured and log it
as info (no alarm: an environment that has not been set up yet). Anything
else that keeps signing from working is SigningUnavailable (503
signing_unavailable, logged as SIGNING_UNAVAILABLE, which alarms).
Only an HTTP 400 from BankID (alreadyInProgress, invalidParameters, ...) is
SigningRejected (409 signing_<errorCode>); 401/403 (a refused RP
certificate), 404, 405, 415, 429 and every 5xx are SigningUnavailable, so
the alarm fires. 503 maintenance is retried once without telling the user
(BankID's error table). A collect (only) that got no answer, a 5xx or a lost
connection, is SigningTransient (a SigningUnavailable), after one retry when
the first try failed fast: the order's outcome is unknown, neither signed nor
failed, and the next poll asks again (catering_signing.poll logs
BANKID_TRANSIENT, which alarms when it repeats). A TLS error is never
transient: it can be Booqy's certificate being refused. Timeouts stay well under the 28 s Lambda budget:
_TIMEOUT per call, _CANCEL_TIMEOUT for cancel.

    start(end_user_ip, visible_text, document_hash, web=None)
        web: {"referringDomain", "userAgent"} for BankID's risk checks (optional)
        -> {"orderRef", "autoStartToken", "qrStartToken", "qrStartSecret", "startedAt"}
    collect(order)
        -> {"status": "pending" | "failed" | "complete", "hintCode",
            "completion": {"name", "personalNumber", "signature", "ocspResponse", ...}}
    cancel(order)   best effort
    qr_data(order)  -> the animated QR string for "now" (changes every second)
    cert_days_left(now=None) -> whole days until the RP certificate expires
        (bankid_direct), None for the simulator or when not configured

Key material is never logged and only written to a private temporary
file for as long as ssl needs it.
"""

import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import ssl
import tempfile
import time
import logging
import urllib.error
import urllib.parse
import urllib.request

import boto3
from botocore.exceptions import ClientError

PROVIDERS = ("bankid", "bankid_direct", "simulator")
_HOSTS = {"test": "https://appapi2.test.bankid.com", "prod": "https://appapi2.bankid.com"}
_CERTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bankid_certs")
_CA_FILES = {"test": os.path.join(_CERTS, "ca-test.pem"), "prod": os.path.join(_CERTS, "ca-prod.pem")}
# BankID's public test RP certificate (FPTestcert5_20240610, valid to 2029-05-28): the
# passphrase is published by BankID with the certificate, it protects nothing.
_TEST_CERT_FILE = os.path.join(_CERTS, "fp-test.pem")
_TEST_CERT_PASSWORD = "qwerty123"
_CERT_RE = re.compile(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.S)
_TIMEOUT = 8
_CANCEL_TIMEOUT = 3
_RETRY_WITHIN = 3  # seconds: retry once only when the first answer came fast
# The invocation's deadline (set_deadline, from the Lambda context): every BankID call
# is cut to what is left, so a slow BankID ends in a 503 the handler answers, never a
# Lambda timeout (the catering Lambdas have 28 s, capped by the HTTP API's 30 s).
_KEEP = 3  # seconds left after a call for the DynamoDB and S3 writes and the answer
_RETRY_LEFT = 10  # seconds: the retry only with at least this much left
logger = logging.getLogger()
_cache = {"config": None, "at": 0.0, "context": None}
_deadline = {"at": None}


def set_deadline(context):
    """From the handler, per invocation: the Lambda context's remaining time
    (None outside Lambda, e.g. tests: no deadline)."""
    remaining = getattr(context, "get_remaining_time_in_millis", None)
    _deadline["at"] = time.monotonic() + remaining() / 1000 if callable(remaining) else None


def time_left():
    """Seconds left in this invocation, None when no deadline is set."""
    return None if _deadline["at"] is None else _deadline["at"] - time.monotonic()


class SigningUnavailable(Exception):
    """The provider can't be reached or is set up wrong (503)."""


class SigningTransient(SigningUnavailable):
    """A collect got no answer (network, timeout, 5xx): the order's outcome is unknown, ask again."""


class SigningNotConfigured(SigningUnavailable):
    """No signing provider is set up in this environment (503, no alarm)."""


class SigningRejected(Exception):
    """The provider refused the request (e.g. an order is already running)."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def reset_cache():
    _cache.update(config=None, at=0.0, context=None)


def _read_secret():
    arn = os.environ.get("SIGNING_PROVIDER_SECRET_ARN")
    if not arn:
        raise SigningNotConfigured("SIGNING_PROVIDER_SECRET_ARN is not set")
    try:
        raw = boto3.client("secretsmanager").get_secret_value(SecretId=arn).get("SecretString")
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
            raise SigningNotConfigured("the signing-provider secret has no value") from None
        raise SigningUnavailable("the signing-provider secret can't be read") from None
    except Exception:  # noqa: BLE001 - network, credentials
        raise SigningUnavailable("the signing-provider secret can't be read") from None
    if not (raw or "").strip():
        raise SigningNotConfigured("the signing-provider secret is empty")
    try:
        config = json.loads(raw)
    except ValueError:
        raise SigningUnavailable("the signing-provider secret is not JSON") from None
    if not isinstance(config, dict) or config.get("provider") not in PROVIDERS:
        raise SigningNotConfigured("no known signing provider in the secret")
    return config


def _check(config):
    prod = os.environ.get("ENVIRONMENT") == "prod"
    if config["provider"] == "simulator":
        if prod:
            raise SigningUnavailable("the signing simulator only runs in dev")
        return
    environment = config.get("environment")
    if environment not in _HOSTS:
        raise SigningUnavailable("unknown BankID environment")
    if environment == "test" and prod:
        raise SigningUnavailable("BankID's test environment only runs in dev")
    has_cert, has_key = bool(config.get("certPem")), bool(config.get("keyPem"))
    if has_cert != has_key or (environment == "prod" and not has_cert):
        raise SigningUnavailable("BankID needs certPem and keyPem")


def _config():
    now = time.monotonic()
    if _cache["config"] is None or now - _cache["at"] > 300:
        config = _read_secret()
        _check(config)
        _cache.update(config=config, at=now, context=None)
    return _cache["config"]


def provider():
    return _config()["provider"]


# --- BankID RP API v6 --------------------------------------------------------------------

def _context(config):
    if _cache["context"] is None:
        environment = config["environment"]
        path = None
        try:
            if config.get("caPem"):
                ctx = ssl.create_default_context(cadata=config["caPem"])
            else:
                ctx = ssl.create_default_context(cafile=_CA_FILES[environment])
            if config.get("certPem"):
                fd, path = tempfile.mkstemp(suffix=".pem")  # 0600
                with os.fdopen(fd, "w") as f:
                    f.write(config["certPem"].strip() + "\n" + config["keyPem"].strip() + "\n")
                ctx.load_cert_chain(path, password=config.get("keyPassword") or None)
            else:
                ctx.load_cert_chain(_TEST_CERT_FILE, password=_TEST_CERT_PASSWORD)
        except (KeyError, ssl.SSLError, OSError, ValueError, TypeError):
            raise SigningUnavailable("BankID certificate is not usable") from None
        finally:
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass
        _cache["context"] = ctx
    return _cache["context"]


def _connection_lost(exc):
    """A network error or timeout, never a TLS one (a refused or expired certificate)."""
    cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    return isinstance(cause, (OSError, http.client.HTTPException)) and not isinstance(cause, ssl.SSLError)


def _may_retry(began):
    return time.monotonic() - began < _RETRY_WITHIN and (time_left() is None or time_left() > _RETRY_LEFT)


def _call(path, body, timeout=_TIMEOUT, retry=True):
    config = _config()
    # Only collect can simply be asked again; a repeated sign could answer alreadyInProgress.
    no_answer = SigningTransient if path == "collect" else SigningUnavailable
    left = time_left()
    if left is not None:
        timeout = min(timeout, left - _KEEP)
        if timeout < 1:
            logger.warning("BANKID_NO_TIME %s", json.dumps({"path": path, "left": round(left, 1)}))
            raise no_answer("no time left in this request for BankID")
    base = _HOSTS[config["environment"]]
    request = urllib.request.Request(f"{base}/rp/v6.0/{path}", data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
    began = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=_context(config)) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            error = json.loads(exc.read() or b"{}")
        except (ValueError, OSError, http.client.HTTPException):
            error = {}
        if not isinstance(error, dict):
            error = {}
        code = error.get("errorCode") or f"http_{exc.code}"
        if exc.code == 400:
            # The request itself was refused: alreadyInProgress, or invalidParameters
            # (also an unknown, cancelled or already collected orderRef).
            logger.warning("BANKID_REJECTED %s", json.dumps({
                "path": path, "status": exc.code, "errorCode": code,
                "details": str(error.get("details") or "")[:200]}))
            raise SigningRejected(code) from None
        lost = path == "collect" and exc.code >= 500
        if (code == "maintenance" or lost) and retry and _may_retry(began):
            time.sleep(1)  # BankID: retry maintenance without telling the user
            return _call(path, body, timeout=timeout, retry=False)
        # 401/403 (Booqy's RP certificate refused), 404, 405, 415, 429, 5xx: our side or
        # BankID's, never the user's: SigningUnavailable, which the handlers log and alarm on.
        logger.warning("BANKID_UNAVAILABLE %s", json.dumps({
            "path": path, "status": exc.code, "errorCode": code, "details": str(error.get("details") or "")[:200]}))
        raise (SigningTransient if lost else SigningUnavailable)(f"{exc.code} {code}") from None
    except (OSError, http.client.HTTPException, ValueError) as exc:  # URLError and TimeoutError are OSErrors
        if path != "collect" or not _connection_lost(exc):
            raise SigningUnavailable(str(exc)) from None
        timed_out = isinstance(getattr(exc, "reason", exc), TimeoutError)  # has used its time: the next poll asks
        if retry and not timed_out and _may_retry(began):
            time.sleep(1)
            return _call(path, body, timeout=timeout, retry=False)
        raise SigningTransient(str(exc) or type(exc).__name__) from None


_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$")


def web_info(origin, user_agent):
    """BankID's optional `web` object (fraud and risk checks) from the request's
    Origin/Referer and User-Agent: the host only (punycode, lowercase), the user
    agent cut to 512 characters. Anything BankID would refuse is left out."""
    web = {}
    host = urllib.parse.urlsplit(origin or "").hostname if origin else None
    if host:
        try:
            host = host.encode("idna").decode("ascii").lower()
        except UnicodeError:
            host = None
    if host and _DOMAIN_RE.match(host):
        web["referringDomain"] = host
    agent = " ".join(str(user_agent or "").split())[:512]
    if agent:
        web["userAgent"] = agent
    return web or None


def _b64(text):
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def start(end_user_ip, visible_text, document_hash, web=None):
    started = int(time.time())
    body = {
        "endUserIp": end_user_ip or "127.0.0.1",
        "userVisibleData": _b64(visible_text[:1500]),
        "userVisibleDataFormat": "simpleMarkdownV1",
        "userNonVisibleData": _b64(f"sha256:{document_hash}"),
    }
    if web:
        body["web"] = web
    result = _call("sign", body)
    return {"orderRef": result["orderRef"], "autoStartToken": result["autoStartToken"],
            "qrStartToken": result["qrStartToken"], "qrStartSecret": result["qrStartSecret"],
            "startedAt": started}


def collect(order, timeout=_TIMEOUT):
    result = _call("collect", {"orderRef": order["orderRef"]}, timeout=timeout)
    if result.get("status") not in ("pending", "failed", "complete"):
        raise SigningUnavailable("BankID's collect answered no known status")  # never read as failed
    out = {"status": result.get("status"), "hintCode": result.get("hintCode")}
    if result.get("status") == "complete":
        data = result.get("completionData") or {}
        user = data.get("user") or {}
        out["completion"] = {"name": user.get("name"), "personalNumber": user.get("personalNumber"),
                             "signature": data.get("signature"), "ocspResponse": data.get("ocspResponse"),
                             "bankIdIssueDate": data.get("bankIdIssueDate"),
                             "stepUp": data.get("stepUp"), "device": data.get("device")}
    return out


def cancel(order):
    try:
        _call("cancel", {"orderRef": order["orderRef"]}, timeout=_CANCEL_TIMEOUT, retry=False)
    except (SigningRejected, SigningUnavailable):
        pass


def qr_data(order, now=None):
    """bankid.<qrStartToken>.<seconds since start>.<HMAC(qrStartSecret, seconds)>"""
    seconds = max(0, int((now or time.time()) - int(order["startedAt"])))
    code = hmac.new(str(order["qrStartSecret"]).encode(), str(seconds).encode(), hashlib.sha256).hexdigest()
    return f"bankid.{order['qrStartToken']}.{seconds}.{code}"


def mask_personal_number(value):
    if not isinstance(value, str) or len(value) < 8:
        return None
    return f"{value[:8]}-****"


# --- certificate expiry ------------------------------------------------------------------

def _not_after(cert_pem):
    """notAfter of the first certificate in a PEM text, as epoch seconds.
    Only the certificate goes to the temporary file, never a key."""
    match = _CERT_RE.search(cert_pem or "")
    if not match:
        raise SigningUnavailable("no certificate in certPem")
    fd, path = tempfile.mkstemp(suffix=".pem")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(match.group(0) + "\n")
        decoded = ssl._ssl._test_decode_cert(path)  # noqa: SLF001 - stdlib, no extra dependency
        return ssl.cert_time_to_seconds(decoded["notAfter"])
    except (ssl.SSLError, OSError, KeyError, ValueError):
        raise SigningUnavailable("certPem can't be read") from None
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def cert_days_left(now=None):
    """Whole days until the RP client certificate expires (negative once it
    has), for bankid_direct; None for the simulator or when no provider is
    configured. SigningUnavailable when the setup is broken."""
    try:
        config = _config()
    except SigningNotConfigured:
        return None
    if config["provider"] == "simulator":
        return None
    if config.get("certPem"):
        pem = config["certPem"]
    else:
        with open(_TEST_CERT_FILE, encoding="ascii") as f:
            pem = f.read()
    if now is None:
        now = time.time()
    elif hasattr(now, "timestamp"):  # a datetime
        now = now.timestamp()
    seconds = _not_after(pem) - now
    return int(seconds // 86400)
