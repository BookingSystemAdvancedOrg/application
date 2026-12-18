"""Direct BankID (SEB) as the catering signing provider: the secret's
defaults per environment, prod refusing BankID's test environment, "not
configured" without an alarm, the RP certificate's days left (lifecycle
cert_check, an EMF metric) and what the signer sees (userVisibleData).
No network: BankID's API is never called."""

import base64
import json
import logging
import os
import pathlib
import re
import ssl
from datetime import datetime, timezone

import boto3
import pytest
from moto import mock_aws

from error_body import err
from shared import bankid, signing
from shared import catering as c
from test_catering import LOC_A, OFFER, REGION, body_of, create, env, guest, sent_offer, staff  # noqa: F401
from test_catering_signing import webhook

ROOT = pathlib.Path(__file__).resolve().parents[1]
TEST_CERT = ROOT / "shared" / "bankid_certs" / "fp-test.pem"


@pytest.fixture
def secret(monkeypatch):
    """A signing-provider secret in moto; set(value) stores a JSON value."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "t")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "t")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("ENVIRONMENT", "dev")
    with mock_aws():
        sm = boto3.client("secretsmanager", region_name=REGION)
        arn = sm.create_secret(Name="signing", SecretString="{}")["ARN"]
        monkeypatch.setenv("SIGNING_PROVIDER_SECRET_ARN", arn)
        bankid.reset_cache()

        def put(value):
            sm.put_secret_value(SecretId="signing", SecretString=value if isinstance(value, str) else json.dumps(value))
            bankid.reset_cache()
        yield put
    bankid.reset_cache()


def _split_test_cert():
    text = TEST_CERT.read_text()
    cert = re.search(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", text, re.S).group(0)
    key = re.search(r"-----BEGIN ENCRYPTED PRIVATE KEY-----.+?-----END ENCRYPTED PRIVATE KEY-----", text, re.S).group(0)
    return cert, key


# --- configuration ---------------------------------------------------------------------

def test_test_environment_uses_the_bundled_test_ca_and_rp_certificate(secret):
    secret({"provider": "bankid_direct", "environment": "test"})
    assert signing.provider() == "bankid_direct"
    ctx = bankid._context(bankid._config())
    assert isinstance(ctx, ssl.SSLContext)
    assert any("Test BankID" in str(ca.get("subject")) for ca in ctx.get_ca_certs())


def test_prod_uses_the_prod_ca_and_needs_its_own_certificate(secret, monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    secret({"provider": "bankid_direct", "environment": "prod"})
    with pytest.raises(bankid.SigningUnavailable) as exc:
        signing.provider()
    assert not isinstance(exc.value, bankid.SigningNotConfigured)
    cert, key = _split_test_cert()
    secret({"provider": "bankid_direct", "environment": "prod", "certPem": cert, "keyPem": key,
            "keyPassword": "qwerty123"})
    ctx = bankid._context(bankid._config())
    subjects = " ".join(str(ca.get("subject")) for ca in ctx.get_ca_certs())
    assert "BankID SSL Root CA v1" in subjects and "Test BankID" not in subjects
    assert bankid._HOSTS[bankid._config()["environment"]] == "https://appapi2.bankid.com"


def test_an_encrypted_key_without_its_password_is_unavailable(secret):
    cert, key = _split_test_cert()
    secret({"provider": "bankid_direct", "environment": "test", "certPem": cert, "keyPem": key,
            "keyPassword": "wrong"})
    with pytest.raises(bankid.SigningUnavailable):
        bankid._context(bankid._config())


def test_prod_refuses_bankids_test_environment_and_the_simulator(secret, monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    for value in ({"provider": "bankid_direct", "environment": "test"}, {"provider": "simulator"}):
        secret(value)
        with pytest.raises(bankid.SigningUnavailable) as exc:
            signing.provider()
        assert not isinstance(exc.value, bankid.SigningNotConfigured)


@pytest.mark.parametrize("value", [{"provider": "bankid_direct"}, {"provider": "bankid_direct", "environment": "x"},
                                   {"provider": "bankid_direct", "environment": "test", "certPem": "only-a-cert"}])
def test_an_unusable_bankid_setup_is_unavailable(secret, value):
    secret(value)
    with pytest.raises(bankid.SigningUnavailable) as exc:
        signing.provider()
    assert not isinstance(exc.value, bankid.SigningNotConfigured)


@pytest.mark.parametrize("value", ["   ", "{}", json.dumps({"provider": "esign", "baseUrl": "x"}),
                                   json.dumps({"provider": "nope"})])
def test_no_known_provider_is_not_configured(secret, value):
    secret(value)
    with pytest.raises(bankid.SigningNotConfigured):
        signing.provider()


def test_an_unset_arn_or_a_secret_without_a_value_is_not_configured(secret, monkeypatch):
    sm = boto3.client("secretsmanager", region_name=REGION)
    monkeypatch.setenv("SIGNING_PROVIDER_SECRET_ARN", sm.create_secret(Name="empty-signing")["ARN"])
    bankid.reset_cache()
    with pytest.raises(bankid.SigningNotConfigured):
        signing.provider()
    monkeypatch.delenv("SIGNING_PROVIDER_SECRET_ARN")
    bankid.reset_cache()
    with pytest.raises(bankid.SigningNotConfigured):
        signing.provider()


def test_a_malformed_secret_is_unavailable_not_unconfigured(secret):
    secret("{not json")
    with pytest.raises(bankid.SigningUnavailable) as exc:
        signing.provider()
    assert not isinstance(exc.value, bankid.SigningNotConfigured)


def test_the_older_provider_name_still_works(secret):
    secret({"provider": "bankid", "environment": "test"})
    assert signing.provider() == "bankid_direct"


# --- certificate days left -------------------------------------------------------------

def test_cert_days_left_with_the_bundled_test_certificate(secret):
    secret({"provider": "bankid_direct", "environment": "test"})
    days = bankid.cert_days_left()
    assert days > 0
    # FPTestcert5_20240610 ends 2029-05-28 21:59:59 UTC.
    assert bankid.cert_days_left(now=datetime(2029, 5, 27, 22, 0, tzinfo=timezone.utc)) == 0
    assert bankid.cert_days_left(now=datetime(2029, 5, 26, 21, 0, tzinfo=timezone.utc)) == 2
    assert bankid.cert_days_left(now=datetime(2029, 6, 1, tzinfo=timezone.utc)) < 0


def test_cert_days_left_reads_the_certificate_in_the_secret(secret):
    cert, key = _split_test_cert()
    secret({"provider": "bankid_direct", "environment": "test", "certPem": cert, "keyPem": key,
            "keyPassword": "qwerty123"})
    assert bankid.cert_days_left(now=datetime(2029, 5, 18, 21, 0, tzinfo=timezone.utc)) == 10


def test_cert_days_left_is_none_for_the_simulator_or_without_a_provider(secret, monkeypatch):
    secret({"provider": "simulator"})
    assert bankid.cert_days_left() is None
    secret("{}")
    assert bankid.cert_days_left() is None
    monkeypatch.delenv("SIGNING_PROVIDER_SECRET_ARN")
    bankid.reset_cache()
    assert bankid.cert_days_left() is None


def test_cert_days_left_never_leaves_the_certificate_on_disk(secret, monkeypatch):
    cert, key = _split_test_cert()
    written = []
    real = bankid.tempfile.mkstemp

    def spy(*a, **kw):
        fd, path = real(*a, **kw)
        written.append(path)
        return fd, path
    monkeypatch.setattr(bankid.tempfile, "mkstemp", spy)
    secret({"provider": "bankid_direct", "environment": "test", "certPem": cert, "keyPem": key,
            "keyPassword": "qwerty123"})
    bankid.cert_days_left()
    bankid._context(bankid._config())
    assert written and not any(os.path.exists(p) for p in written)


# --- the lifecycle's daily cert_check --------------------------------------------------

def _emf_lines(out):
    return [json.loads(line) for line in out.splitlines() if line.startswith("{") and '"_aws"' in line]


def test_cert_check_emits_the_days_left_as_an_emf_metric(env, capsys):  # noqa: F811
    boto3.client("secretsmanager", region_name=REGION).put_secret_value(
        SecretId="signing", SecretString=json.dumps({"provider": "bankid_direct", "environment": "test"}))
    bankid.reset_cache()
    capsys.readouterr()
    assert env.m["lifecycle"].handler({"action": "cert_check"}, None) == {"result": "emitted"}
    (line,) = _emf_lines(capsys.readouterr().out)
    (directive,) = line["_aws"]["CloudWatchMetrics"]
    assert directive["Namespace"] == "Booqy/dev"
    assert directive["Metrics"] == [{"Name": "BankIdCertDaysLeft", "Unit": "Count"}]
    assert isinstance(line["BankIdCertDaysLeft"], int) and line["BankIdCertDaysLeft"] > 0


def test_cert_check_emits_nothing_for_the_simulator_or_without_a_provider(env, capsys):  # noqa: F811
    capsys.readouterr()
    assert env.m["lifecycle"].handler({"action": "cert_check"}, None) == {"result": "not_configured"}
    env.monkeypatch.delenv("SIGNING_PROVIDER_SECRET_ARN")
    bankid.reset_cache()
    assert env.m["lifecycle"].handler({"action": "cert_check"}, None) == {"result": "not_configured"}
    assert _emf_lines(capsys.readouterr().out) == []


def test_a_broken_cert_check_fails_the_invocation_so_the_errors_alarm_fires(env, capsys, caplog):  # noqa: F811
    boto3.client("secretsmanager", region_name=REGION).put_secret_value(
        SecretId="signing", SecretString=json.dumps({"provider": "bankid_direct", "environment": "test",
                                                     "certPem": "junk", "keyPem": "junk"}))
    bankid.reset_cache()
    capsys.readouterr()
    with caplog.at_level(logging.INFO), pytest.raises(bankid.SigningUnavailable):
        env.m["lifecycle"].handler({"action": "cert_check"}, None)
    assert _emf_lines(capsys.readouterr().out) == []
    assert '"certCheck": "failed"' in caplog.text


# --- not configured: 503 signing_not_configured, no alarm ------------------------------

def _not_configured(env):  # noqa: F811
    boto3.client("secretsmanager", region_name=REGION).put_secret_value(SecretId="signing", SecretString="{}")
    bankid.reset_cache()


def test_locking_an_offer_without_a_provider_answers_not_configured_without_an_alarm(env, caplog):  # noqa: F811
    rid = body_of(create(env))["requestId"]
    _not_configured(env)
    with caplog.at_level(logging.INFO):
        response = staff(env, "POST", "/offer/version", body=OFFER, request_id=rid)
    assert response["statusCode"] == 503 and body_of(response) == err("signing_not_configured")
    assert "SIGNING_NOT_CONFIGURED" in caplog.text and "SIGNING_UNAVAILABLE" not in caplog.text
    assert all(r.levelno < logging.WARNING for r in caplog.records if "SIGNING" in r.getMessage())
    assert c.load(LOC_A, rid)["status"] == "requested"


def test_guest_signing_without_a_provider_answers_not_configured_without_an_alarm(env, caplog):  # noqa: F811
    env.monkeypatch.setattr(bankid.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("no network"))
    boto3.client("secretsmanager", region_name=REGION).put_secret_value(
        SecretId="signing", SecretString=json.dumps({"provider": "bankid_direct", "environment": "test"}))
    bankid.reset_cache()
    rid, token = sent_offer(env, sign=False)
    _not_configured(env)
    env.monkeypatch.delenv("SIGNING_PROVIDER_SECRET_ARN")
    bankid.reset_cache()
    with caplog.at_level(logging.INFO):
        response = staff(env, "POST", "/restaurant-sign", request_id=rid)
        assert body_of(response) == err("signing_not_configured")
        response = guest(env, "POST", "/sign", rid, token)
    assert response["statusCode"] in (409, 503)  # legacy: the restaurant signs first
    assert "SIGNING_NOT_CONFIGURED" in caplog.text and "SIGNING_UNAVAILABLE" not in caplog.text


def test_customer_signing_without_a_provider_answers_not_configured(env, caplog):  # noqa: F811
    from shared import catering_signing
    env.monkeypatch.setattr(catering_signing, "NEW_SIGN_ORDER", c.CUSTOMER_FIRST)
    env.monkeypatch.setattr(bankid.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("no network"))
    boto3.client("secretsmanager", region_name=REGION).put_secret_value(
        SecretId="signing", SecretString=json.dumps({"provider": "bankid_direct", "environment": "test"}))
    bankid.reset_cache()
    rid, token = sent_offer(env, sign=False)
    _not_configured(env)
    with caplog.at_level(logging.INFO):
        response = guest(env, "POST", "/sign", rid, token)
    assert response["statusCode"] == 503 and body_of(response) == err("signing_not_configured")
    assert "SIGNING_NOT_CONFIGURED" in caplog.text and "SIGNING_UNAVAILABLE" not in caplog.text


def test_the_webhook_without_a_provider_answers_200_and_records_nothing(env, caplog):  # noqa: F811
    rid, _ = sent_offer(env, sign=False)
    order = c.load(LOC_A, rid)["signing"]["order"]
    sessions = {"restaurant": {"kind": "bankid", "orderRef": "ref-1", "startedAt": 1, "signedAt": None}}
    c.dynamo.table(c.requests_table()).update_item(
        Key=c.request_key(LOC_A, rid), UpdateExpression="SET signing.#o = :o", ExpressionAttributeNames={"#o": "order"},
        ExpressionAttributeValues={":o": {**order, "provider": "bankid_direct", "sessions": sessions}})
    env.monkeypatch.setattr(signing, "status", lambda o: {"complete": False, "parties": [
        {"role": "restaurant", "signedAt": 1, "method": "bankid"}]})
    _not_configured(env)
    with caplog.at_level(logging.INFO):
        response = webhook(env, rid, order["callbackToken"], {"eventId": "evt-nc"})
    assert response["statusCode"] == 200 and json.loads(response["body"])["result"] == "signing_not_configured"
    assert "SIGNING_WEBHOOK_FAILED" not in caplog.text and "SIGNING_UNAVAILABLE" not in caplog.text
    history = c.dynamo.table(c.history_table()).get_item(
        Key={"PK": f"REQUEST#{rid}", "SK": "AUDIT#SIGNING#evt-nc"}).get("Item")
    assert history is None  # a retry once it is configured is handled


# --- what the signer sees --------------------------------------------------------------

ORDER = {"pdfSha256": "ab" * 32, "summary": "# Cateringoffert via Booqy\n\nFrån: Roma Södermalm\n\nSäljare: Roma AB\n\n"
         "Kund: Anna Svensson\n\nLeverans: 2026-12-20 kl 12:00\n\nGäster: 40\n\nTotalt: 5 000 kr inkl. moms\n\n"
         "Sista dag att signera: 2026-12-15\n\nOffertversion: 1"}


def test_visible_text_is_simple_markdown_with_the_hash_and_the_role():
    text = signing._visible_text(ORDER, "customer")
    paragraphs = text.split("\n\n")
    assert paragraphs[:2] == ["# Cateringoffert via Booqy", "Från: Roma Södermalm"]
    assert "Gäster: 40" in paragraphs and "Totalt: 5 000 kr inkl. moms" in paragraphs
    assert paragraphs[-3:] == ["## Signering", f"Dokument-ID (SHA-256): {'ab' * 16}",
                               "Jag godkänner offerten och villkoren och signerar via Booqy."]
    assert signing._visible_text(ORDER, "restaurant").endswith("Restaurangen godkänner offerten och signerar via Booqy.")
    assert all(line.strip() == line for line in text.splitlines())


def test_visible_text_is_capped_on_a_paragraph_and_keeps_the_role():
    long = {**ORDER, "summary": "# Cateringoffert\n\n" + "\n\n".join(f"Rad {i}: " + "x" * 60 for i in range(60))}
    text = signing._visible_text(long, "customer")
    assert len(text) <= signing.VISIBLE_MAX
    assert text.endswith("Jag godkänner offerten och villkoren och signerar via Booqy.") and "\n\nRad " in text
    assert "xxxxx\n\n## Signering" in text  # cut between paragraphs, never inside one


def test_names_lose_markdown_characters():
    assert signing.plain("  *Roma*  #1 | `AB`\n_x_ ") == "Roma 1 AB x"


def test_bankid_gets_base64_utf8_visible_data_and_the_full_hash(secret, monkeypatch):
    secret({"provider": "bankid_direct", "environment": "test"})
    calls = []

    def fake_call(path, body, **_):
        calls.append(body)
        return {"orderRef": "r", "autoStartToken": "a", "qrStartToken": "q", "qrStartSecret": "s"}
    monkeypatch.setattr(bankid, "_call", fake_call)
    order = {**ORDER, "provider": "bankid_direct", "ref": "x", "parties": [{"role": "customer"}], "sessions": {}}
    signing.start(order, "customer", "203.0.113.9")
    (body,) = calls
    assert body["userVisibleDataFormat"] == "simpleMarkdownV1"
    assert base64.b64decode(body["userVisibleData"]).decode("utf-8") == signing._visible_text(order, "customer")
    assert base64.b64decode(body["userNonVisibleData"]).decode() == f"sha256:{'ab' * 32}"


def test_the_offer_summary_heads_with_booqy_and_names_the_restaurant(env, monkeypatch):  # noqa: F811
    seen = []
    real = signing.create_order

    def spy(request, offer, pdf, parties, callback_url=None):
        seen.append(offer["summary"])
        return real(request, offer, pdf, parties, callback_url)
    monkeypatch.setattr(signing, "create_order", spy)
    sent_offer(env, sign=False)
    (summary,) = seen
    lines = summary.split("\n\n")
    assert lines[:2] == ["# Cateringoffert via Booqy", "Från: Roma Södermalm"]
    assert "Säljare: Roma AB" in lines and "Kund: Anna Svensson" in lines and lines[-1] == "Offertversion: 1"


