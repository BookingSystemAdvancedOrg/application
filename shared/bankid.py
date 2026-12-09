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

    start(end_user_ip, visible_text, document_hash)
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
import json
import os
import re
import ssl
import tempfile
import time
import urllib.error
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
_TIMEOUT = 15
_cache = {"config": None, "at": 0.0, "context": None}


class SigningUnavailable(Exception):
    """The provider can't be reached or is set up wrong (503)."""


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


def _call(path, body):
    config = _config()
    base = _HOSTS[config["environment"]]
    request = urllib.request.Request(f"{base}/rp/v6.0/{path}", data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT, context=_context(config)) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            error = json.loads(exc.read() or b"{}")
        except ValueError:
            error = {}
        code = error.get("errorCode") or f"http_{exc.code}"
        if exc.code >= 500 or code in ("maintenance", "internalError", "requestTimeout"):
            raise SigningUnavailable(code) from None
        raise SigningRejected(code) from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise SigningUnavailable(str(exc)) from None


def _b64(text):
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def start(end_user_ip, visible_text, document_hash):
    started = int(time.time())
    result = _call("sign", {
        "endUserIp": end_user_ip or "127.0.0.1",
        "userVisibleData": _b64(visible_text[:1500]),
        "userVisibleDataFormat": "simpleMarkdownV1",
        "userNonVisibleData": _b64(f"sha256:{document_hash}"),
    })
    return {"orderRef": result["orderRef"], "autoStartToken": result["autoStartToken"],
            "qrStartToken": result["qrStartToken"], "qrStartSecret": result["qrStartSecret"],
            "startedAt": started}


def collect(order):
    result = _call("collect", {"orderRef": order["orderRef"]})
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
        _call("cancel", {"orderRef": order["orderRef"]})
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
