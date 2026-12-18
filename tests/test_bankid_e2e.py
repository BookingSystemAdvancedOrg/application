"""Catering BankID signing end to end through the real handlers:
catering-requests (the guest asks) -> catering-offer (lock = send) ->
catering-customer (sign, sign/status) -> catering-offer (restaurant-sign,
restaurant-sign/status) -> catering-document (signed.pdf) ->
notification, catering-lifecycle (company invoice) and the guest's checkout.

BankID's RP API v6 is replaced at the transport (urllib's urlopen), so
shared/bankid.py builds and parses every request and answer itself. The
fake answers like BankID's test environment: /sign gives an orderRef and
the QR tokens; /collect answers pending outstandingTransaction, pending
userSign, then complete with the documented completionData (user, device,
bankIdIssueDate, stepUp, signature as base64 XML echoing the signed
userVisibleData, ocspResponse); a second collect of a completed order is
400 invalidParameters, as at BankID. Also: ?qr=1 polls never call collect,
and the restaurant's endUserIp is the viewer IP from the admin CloudFront."""

import base64
import hashlib
import io
import json
import urllib.error
from types import SimpleNamespace

import boto3
import pytest

from shared import bankid
from shared import catering as c
from shared import catering_signing as sign
from tenant_support import TENANT_A, with_tenant_claims
from test_catering import (BUCKET, COMPANY, LOC_A, OFFER, REGION, body_of, create, env, guest, notify,  # noqa: F401
                           staff, stream_record)
from test_catering_v2 import cf  # noqa: F401 - fixture

ANNA = {"personalNumber": "199001011234", "name": "Anna Svensson", "givenName": "Anna", "surname": "Svensson",
        "ip": "203.0.113.9"}
KARL = {"personalNumber": "198001019876", "name": "Karl Ek", "givenName": "Karl", "surname": "Ek",
        "ip": "198.51.100.20"}
_BASE = "/locations/{locationId}/catering/requests/{requestId}"


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeBankID:
    """BankID RP API v6 at the transport. Each /sign takes the next signer;
    its order is collected pending outstandingTransaction, pending userSign,
    complete; after that BankID no longer knows it (400 invalidParameters)."""

    def __init__(self, signers):
        self.signers = list(signers)
        self.calls = []
        self.orders = {}

    def urlopen(self, request, timeout=None, context=None):
        path = request.full_url.rsplit("/", 1)[1]
        body = json.loads(request.data)
        assert request.full_url.startswith("https://appapi2.test.bankid.com/rp/v6.0/")
        self.calls.append((path, body))
        if path == "sign":
            ref = f"order-{len(self.orders) + 1}"
            self.orders[ref] = {"signer": self.signers.pop(0), "sign": body, "collects": 0}
            return _Response(json.dumps({"orderRef": ref, "autoStartToken": f"ast-{ref}",
                                         "qrStartToken": f"qst-{ref}", "qrStartSecret": f"qss-{ref}"}).encode())
        if path == "cancel":
            self.orders.get(body["orderRef"], {})["cancelled"] = True
            return _Response(b"{}")
        order = self.orders.get(body["orderRef"])
        if not order or order.get("cancelled") or order["collects"] >= 3:
            raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(json.dumps(
                {"errorCode": "invalidParameters", "details": "No such order"}).encode()))
        order["collects"] += 1
        step = order["collects"]
        if step < 3:
            return _Response(json.dumps({"orderRef": body["orderRef"], "status": "pending",
                                         "hintCode": "outstandingTransaction" if step == 1 else "userSign"}).encode())
        return _Response(json.dumps(self.complete(body["orderRef"], order)).encode())

    @staticmethod
    def signature_xml(order):
        """BankID's signature: an XML-DSig document whose bankIdSignedData
        holds what the user saw and signed (base64, as sent to /sign)."""
        sent = order["sign"]
        return ('<?xml version="1.0" encoding="UTF-8" standalone="no"?>'
                '<Signature xmlns="http://www.w3.org/2000/09/xmldsig#"><SignedInfo>'
                '<CanonicalizationMethod Algorithm="http://www.w3.org/TR/2001/REC-xml-c14n-20010315"/>'
                '<SignatureMethod Algorithm="http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"/>'
                '</SignedInfo><SignatureValue>c2lnbmF0dXJl</SignatureValue><Object>'
                '<bankIdSignedData xmlns="http://www.bankid.com/signature/v1.0.0/types" Id="bidSignedData">'
                f'<usrVisibleData charset="UTF-8" visible="wysiwys">{sent["userVisibleData"]}</usrVisibleData>'
                f'<usrNonVisibleData>{sent["userNonVisibleData"]}</usrNonVisibleData>'
                '<srvInfo><name>Qm9vcXk=</name><nonce>bm9uY2U=</nonce></srvInfo>'
                '</bankIdSignedData></Object></Signature>')

    def complete(self, ref, order):
        user = order["signer"]
        return {"orderRef": ref, "status": "complete", "completionData": {
            "user": {k: user[k] for k in ("personalNumber", "name", "givenName", "surname")},
            "device": {"ipAddress": user["ip"], "uhi": "OZeJr+6R6Q8Q4o4zB7ZnPZvcXg8="},
            "bankIdIssueDate": "2024-02-01", "stepUp": {"mrtd": False},
            "signature": base64.b64encode(self.signature_xml(order).encode()).decode(),
            "ocspResponse": base64.b64encode(b"ocsp-" + ref.encode()).decode()}}

    def paths(self):
        return [p for p, _ in self.calls]


def use_fake_bankid(env, signers=(ANNA, KARL)):
    boto3.client("secretsmanager", region_name=REGION).put_secret_value(
        SecretId="signing", SecretString=json.dumps({"provider": "bankid_direct", "environment": "test"}))
    bankid.reset_cache()
    fake = FakeBankID(signers)
    env.monkeypatch.setattr(bankid, "_context", lambda config: None)  # no TLS: the transport is faked
    env.monkeypatch.setattr(bankid.urllib.request, "urlopen", fake.urlopen)
    env.monkeypatch.setattr(sign.time, "sleep", lambda s: None)
    return fake


def guest_poll(env, rid, token, qr=False, ip=ANNA["ip"]):
    event = {"routeKey": f"POST {_BASE}/customer/sign/status",
             "pathParameters": {"locationId": LOC_A, "requestId": rid},
             "headers": {"X-Order-Token": token}, "requestContext": {"http": {"sourceIp": ip}}}
    if qr:
        event["queryStringParameters"] = {"qr": "1"}
    response = env.m["customer"].handler(event, None)
    assert response["statusCode"] == 200, response["body"]
    return body_of(response)


def staff_event(method, suffix, rid, *, headers=None, query=None, source_ip=KARL["ip"]):
    event = {"routeKey": f"{method} {_BASE}{suffix}", "pathParameters": {"locationId": LOC_A, "requestId": rid},
             "headers": headers or {}, "requestContext": {"http": {"sourceIp": source_ip}}}
    if query:
        event["queryStringParameters"] = query
    return with_tenant_claims(event)


def restaurant(env, method, suffix, rid, **kw):
    response = env.m["offer"].handler(staff_event(method, suffix, rid, **kw), None)
    assert response["statusCode"] == 200, response["body"]
    return body_of(response)


def _s3():
    return boto3.client("s3", region_name=REGION)


def _get(key):
    return _s3().get_object(Bucket=BUCKET, Key=key)["Body"].read()


def _blank_pdf(title):
    from pypdf import PdfWriter
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": title})
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _with_document_function(env):
    """catering-document's real handler behind the Lambda invoke (signed_appendix);
    only the HTML-to-PDF step is a blank page."""
    document = env.m["document"]
    pages = {}

    def render_appendix(page_html):
        pages["html"] = page_html
        return _blank_pdf("Signaturer")
    env.monkeypatch.setattr(document, "HTML_RENDER", render_appendix)
    offer_pdf = _blank_pdf("Offert")
    env.monkeypatch.setattr(document, "render_pdf", lambda page: offer_pdf)

    class FakeLambda:
        def invoke(self, FunctionName, Payload):
            assert FunctionName == "catering-document:live"
            return {"Payload": io.BytesIO(json.dumps(document.handler(json.loads(Payload), None)).encode())}
    real_client = boto3.client
    env.monkeypatch.setattr(sign.boto3, "client",
                            lambda name, **kw: FakeLambda() if name == "lambda" else real_client(name, **kw))
    env.monkeypatch.setenv("CATERING_DOCUMENT_FUNCTION_NAME", "catering-document:live")
    return pages, offer_pdf


def _notify(module, ses, sns, before, after):
    """The notification Lambda on the stream record of one change: (mails, sms)."""
    ses.calls.clear()
    sns.calls.clear()
    assert module.handler({"Records": [stream_record(after, old=before)]}, None) == {"batchItemFailures": []}
    return list(ses.calls), list(sns.calls)


def _to(mails, address):
    return [m for m in mails if m["Destination"] == {"ToAddresses": [address]}]


@pytest.mark.parametrize("customer", ["private", "company"])
def test_both_parties_sign_with_bankid_through_the_real_handlers(cf, notify, customer):
    pytest.importorskip("pypdf")
    from pypdf import PdfReader
    module, ses, sns = notify
    pages, offer_pdf = _with_document_function(cf)
    bank = use_fake_bankid(cf)
    extra = COMPANY if customer == "company" else {}

    # 1. The guest asks (catering-requests), the owner locks version 1 = sends it (customer first).
    created = create(cf, **extra)
    assert created["statusCode"] == 201, created["body"]
    rid, token = body_of(created)["requestId"], body_of(created)["token"]
    asked = c.load(LOC_A, rid)
    assert asked["status"] == "requested"
    assert staff(cf, "POST", "/offer/version", body=OFFER, request_id=rid)["statusCode"] == 200
    sent = c.load(LOC_A, rid)
    assert sent["status"] == c.OFFER_SENT and sent["notice"]["type"] == "catering_offer_sent"
    assert sent["signing"]["signOrder"] == "customer_first"
    s = sent["signing"]
    stored_pdf = _s3().get_object(Bucket=BUCKET, Key=s["pdfKey"], VersionId=s["pdfVersionId"])["Body"].read()
    assert stored_pdf == offer_pdf and hashlib.sha256(offer_pdf).hexdigest() == s["pdfSha256"]
    mails, sms = _notify(module, ses, sns, asked, sent)
    assert _to(mails, "anna@example.se")[0]["Message"]["Subject"]["Data"] == "Din cateringoffert från Roma Södermalm"
    view = body_of(guest(cf, "GET", "", rid, token))
    assert view["canSign"] is True and view["signingOpen"] is False

    # 2. The guest signs: start, two pending collects (with qr=1 polls between), complete.
    start = body_of(cf.m["customer"].handler({
        "routeKey": f"POST {_BASE}/customer/sign", "pathParameters": {"locationId": LOC_A, "requestId": rid},
        "headers": {"X-Order-Token": token, "origin": "https://roma.example.se", "user-agent": "E2E-Agent/1"},
        "body": json.dumps({"offerVersion": 1}), "requestContext": {"http": {"sourceIp": ANNA["ip"]}}}, None))
    assert set(start) == {"status", "kind", "autoStartToken", "qrData"}
    assert start["status"] == "pending" and start["kind"] == "bankid" and start["autoStartToken"] == "ast-order-1"
    assert start["qrData"].startswith("bankid.qst-order-1.0.")
    sent_sign = bank.calls[0][1]
    assert sent_sign["endUserIp"] == ANNA["ip"] and sent_sign["userVisibleDataFormat"] == "simpleMarkdownV1"
    assert sent_sign["web"] == {"referringDomain": "roma.example.se", "userAgent": "E2E-Agent/1"}
    assert base64.b64decode(sent_sign["userNonVisibleData"]).decode() == f"sha256:{s['pdfSha256']}"
    shown = base64.b64decode(sent_sign["userVisibleData"]).decode()
    assert "Jag godkänner offerten och villkoren och signerar via Booqy." in shown and s["pdfSha256"][:32] in shown
    assert body_of(guest(cf, "GET", "", rid, token))["signingOpen"] is True

    first = guest_poll(cf, rid, token)
    # qrData moves with the clock (one frame per second), so only its order and shape are compared.
    assert set(first) == {"status", "hintCode", "qrData"}
    assert first["status"] == "pending" and first["hintCode"] == "outstandingTransaction"
    assert first["qrData"].startswith("bankid.qst-order-1.")
    collects = bank.paths().count("collect")
    qr_only = guest_poll(cf, rid, token, qr=True)
    assert qr_only["status"] == "pending" and qr_only["hintCode"] == "outstandingTransaction"
    assert qr_only["qrData"].startswith("bankid.qst-order-1.")
    assert guest_poll(cf, rid, token)["hintCode"] == "userSign"
    assert guest_poll(cf, rid, token, qr=True)["hintCode"] == "userSign"  # the stored hint, BankID not asked
    assert bank.paths().count("collect") == collects + 1
    done = guest_poll(cf, rid, token)
    assert done["status"] == "complete" and done["request"]["status"] == c.CUSTOMER_SIGNED
    assert done["request"]["customerSigned"] is True and done["request"]["signingOpen"] is False
    assert "signing" not in done["request"]  # the guest never sees the personal number
    # A late poll (another tab) of the collected order: still complete, BankID not asked again.
    assert guest_poll(cf, rid, token)["status"] == "complete"
    assert bank.paths() == ["sign", "collect", "collect", "collect"]

    after_customer = c.load(LOC_A, rid)
    assert after_customer["notice"]["type"] == "catering_customer_signed" and after_customer["customerSignedAt"]
    pending_key = after_customer["signing"]["signatures"]["customer"]["evidenceKey"]
    assert pending_key == f"{TENANT_A}/offers/{rid}/v0001-customer-bankid.json"
    assert "ObjectLockMode" not in _s3().head_object(Bucket=BUCKET, Key=pending_key)  # not binding yet
    mails, sms = _notify(module, ses, sns, sent, after_customer)
    assert _to(mails, "anna@example.se")[0]["Message"]["Subject"]["Data"].startswith("Du har signerat offerten, ")
    assert _to(mails, "agare@roma.se") and sms[0]["PhoneNumber"] == "+46709999999"
    staff_view = restaurant(cf, "GET", "", rid)
    assert staff_view["signing"]["customer"]["name"] == "Anna Svensson"
    assert staff_view["signing"]["customer"]["personalNumberMasked"] == "19900101-****"

    # 3. The restaurant countersigns in admin (through the admin CloudFront: viewer IP trusted).
    cf.monkeypatch.setenv("CLOUDFRONT_EDGE_SECRET", "edge-secret")
    edge = {"x-booqy-edge": "edge-secret", "x-booqy-viewer-ip": KARL["ip"],
            "origin": "https://admin.example.se", "user-agent": "E2E-Admin/1"}
    started = restaurant(cf, "POST", "/restaurant-sign", rid, headers=edge, source_ip="130.176.0.1")
    assert set(started) == {"kind", "autoStartToken", "qrData"} and started["autoStartToken"] == "ast-order-2"
    assert bank.calls[-1][1]["endUserIp"] == KARL["ip"]
    assert "Restaurangen godkänner offerten och signerar via Booqy." in base64.b64decode(bank.calls[-1][1]["userVisibleData"]).decode()
    assert restaurant(cf, "GET", "", rid)["signingOpen"] is True
    poll = dict(headers=edge, source_ip="130.176.0.1")
    first = restaurant(cf, "POST", "/restaurant-sign/status", rid, **poll)
    assert first["state"] == "pending" and first["hint"] == "outstandingTransaction"
    collects = bank.paths().count("collect")
    qr_only = restaurant(cf, "POST", "/restaurant-sign/status", rid, query={"qr": "1"}, **poll)
    assert qr_only == {"state": "pending", "hint": "outstandingTransaction", "qrData": qr_only["qrData"]}
    assert qr_only["qrData"].startswith("bankid.qst-order-2.") and bank.paths().count("collect") == collects
    assert restaurant(cf, "POST", "/restaurant-sign/status", rid, **poll)["hint"] == "userSign"
    signed = restaurant(cf, "POST", "/restaurant-sign/status", rid, **poll)
    assert signed["state"] == "signed" and signed["request"]["status"] == c.SIGNED
    assert "signingOpen" not in signed["request"]
    assert bank.paths() == ["sign", "collect", "collect", "collect", "sign", "collect", "collect", "collect"]
    assert not any(o.get("cancelled") for o in bank.orders.values())

    # 4. Binding: the locked evidence package under signed/, both BankID evidence files, the PDFs.
    item = c.load(LOC_A, rid)
    prefix = f"{TENANT_A}/signed/{rid}/v0001/"
    assert item["status"] == c.SIGNED and item["notice"]["type"] == "catering_signed"
    assert item["signedOfferVersion"] == 1 and item["signedAt"] and item["restaurantSignedAt"]
    sigs = item["signing"]["signatures"]
    assert sigs["customer"]["evidenceKey"] == prefix + "customer-bankid.json"
    assert sigs["restaurant"]["evidenceKey"] == prefix + "restaurant-bankid.json"
    assert {r: (sigs[r]["name"], sigs[r]["personalNumberMasked"], sigs[r]["method"]) for r in sigs} == {
        "customer": ("Anna Svensson", "19900101-****", "bankid"),
        "restaurant": ("Karl Ek", "19800101-****", "bankid")}
    assert item["signature"]["name"] == "Anna Svensson" and item["signature"]["provider"] == "bankid_direct"
    assert item["signedPdfKey"] == prefix + "signed.pdf"
    names = ("offer.pdf", "signed.pdf", "customer-bankid.json", "restaurant-bankid.json", "manifest.json")
    for name in names:
        head = _s3().head_object(Bucket=BUCKET, Key=prefix + name)
        assert head["ObjectLockMode"] == "GOVERNANCE" and head["ObjectLockRetainUntilDate"], name
    manifest = json.loads(_get(prefix + "manifest.json"))
    assert manifest["signOrder"] == "customer_first" and manifest["pdfSha256"] == s["pdfSha256"]
    assert set(manifest["files"]) == set(names) - {"manifest.json"}
    for name, digest in manifest["files"].items():
        assert hashlib.sha256(_get(prefix + name)).hexdigest() == digest, name
    assert manifest["signatures"]["customer"]["evidenceKey"] == prefix + "customer-bankid.json"
    assert _get(prefix + "offer.pdf") == offer_pdf  # the exact bytes both parties signed
    assert len(PdfReader(io.BytesIO(_get(prefix + "signed.pdf"))).pages) == 2  # offer + Signaturer
    for text in ("Anna Svensson", "Karl Ek", "order-1", "order-2", s["pdfSha256"]):
        assert text in pages["html"], text
    # signed.pdf is served to the guest: never a personal number, not even the restaurant
    # signer's masked one (its first 8 digits are the date of birth). The evidence has them.
    assert "-****" not in pages["html"] and "Personnummer" not in pages["html"]

    for role, user, ref, orders in (("customer", ANNA, "order-1", 0), ("restaurant", KARL, "order-2", 1)):
        evidence = json.loads(_get(prefix + f"{role}-bankid.json"))
        sent_body = [b for p, b in bank.calls if p == "sign"][orders]
        assert evidence["role"] == role and evidence["provider"] == "bankid_direct"
        assert evidence["bankidOrderRef"] == ref and evidence["signingRef"].startswith(f"{rid}-v0001-")
        assert evidence["pdfSha256"] == s["pdfSha256"] and isinstance(evidence["collectedAt"], int)
        assert evidence["user"] == {"name": user["name"], "personalNumber": user["personalNumber"]}
        assert evidence["device"] == {"ipAddress": user["ip"], "uhi": "OZeJr+6R6Q8Q4o4zB7ZnPZvcXg8="}
        assert evidence["bankIdIssueDate"] == "2024-02-01" and evidence["stepUp"] == {"mrtd": False}
        assert base64.b64decode(evidence["ocspResponse"]) == b"ocsp-" + ref.encode()
        xml = base64.b64decode(evidence["signature"]).decode()
        assert xml.startswith("<?xml") and "bankIdSignedData" in xml
        assert f"<usrVisibleData charset=\"UTF-8\" visible=\"wysiwys\">{sent_body['userVisibleData']}" in xml
        assert base64.b64decode(sent_body["userVisibleData"]).decode() == evidence["visibleText"]
        raw = json.dumps(evidence)
        assert "qss-" not in raw and "ast-" not in raw and "qrStartSecret" not in raw and "autoStartToken" not in raw
    session_dump = json.dumps(item["signing"]["order"]["sessions"], default=str)
    assert "evidenceKeys" in session_dump  # the saved completion, read back if record() fails

    # 5. Notices and the history.
    mails, sms = _notify(module, ses, sns, after_customer, item)
    assert _to(mails, "anna@example.se") and _to(mails, "agare@roma.se")
    assert any("signerat av båda och bindande" in x["Message"] for x in sms)
    history = list(reversed(c.history(rid)))
    actions = [h["action"] for h in history]
    signing_actions = [a for a in actions if a.startswith("sign")]
    # The restaurant's countersignature is the binding one (signed_restaurant, version 1).
    assert signing_actions == ["signing_started_customer", "signed_customer_pending", "signing_started_restaurant",
                               "signed_restaurant"], actions
    by = {h["action"]: h for h in history}
    assert by["signing_started_customer"]["ip"] == ANNA["ip"] and by["signing_started_restaurant"]["ip"] == KARL["ip"]
    binding = by["signed_restaurant"]
    assert binding["ip"] == KARL["ip"] and binding["evidence"] == prefix + "restaurant-bankid.json"
    assert binding["method"] == "bankid" and binding["pdfSha256"] == s["pdfSha256"] and binding["version"] == 1
    assert by["signed_customer_pending"]["method"] == "bankid" and by["signed_customer_pending"]["ip"] == ANNA["ip"]
    assert by["signed_customer_pending"]["evidence"] == pending_key
    assert not any(a.startswith("signing_ip_mismatch") or a.startswith("signing_failed") for a in actions)

    # 6. After binding: the guest sees the signed copy; a private guest pays, a company is invoiced.
    view = body_of(guest(cf, "GET", "", rid, token))
    assert view["status"] == c.SIGNED and view["documents"] == ["offer", "signed"]
    link = body_of(cf.m["customer"].handler({
        "routeKey": f"GET {_BASE}/customer/documents/{{docId}}", "headers": {"X-Order-Token": token},
        "pathParameters": {"locationId": LOC_A, "requestId": rid, "docId": "signed"},
        "requestContext": {"http": {"sourceIp": ANNA["ip"]}}}, None))
    assert "signed.pdf" in link["url"] and link["expiresIn"] == 300
    if customer == "private":
        assert view["canPay"] is True and item["payBy"] == "2026-10-19"
        checkout = guest(cf, "POST", "/checkout", rid, token)
        assert checkout["statusCode"] == 200 and body_of(checkout)["checkoutUrl"].startswith("https://checkout.stripe.com/")
    else:
        assert view["canPay"] is False
        result = cf.m["lifecycle"].handler({"Records": [stream_record(item, old=after_customer)]},
                                           SimpleNamespace(invoked_function_arn="arn:fn"))
        assert result == {"batchItemFailures": []}
        invoiced = c.load(LOC_A, rid)
        assert invoiced["status"] == "confirmed" and invoiced["stripeInvoiceId"] == "in_1"
        assert any(x["path"] == "/v1/invoices/in_1/finalize" for x in cf.stripe.calls)
        assert body_of(guest(cf, "GET", "", rid, token))["invoiceUrl"] == "https://invoice.stripe.com/i/in_1"


# --- ?qr=1 never asks BankID ----------------------------------------------------------------------

def test_a_qr_only_guest_poll_never_calls_collect(cf):
    bank = use_fake_bankid(cf)
    created = body_of(create(cf))
    rid, token = created["requestId"], created["token"]
    staff(cf, "POST", "/offer/version", body=OFFER, request_id=rid)
    guest(cf, "POST", "/sign", rid, token)
    for _ in range(5):
        answer = guest_poll(cf, rid, token, qr=True)
        assert answer["status"] == "pending" and answer["qrData"].startswith("bankid.qst-order-1.")
        assert answer["hintCode"] is None  # nothing collected yet: no hint stored
    assert bank.paths() == ["sign"]
    assert guest_poll(cf, rid, token)["hintCode"] == "outstandingTransaction"
    assert guest_poll(cf, rid, token, qr=True)["hintCode"] == "outstandingTransaction"
    assert bank.paths() == ["sign", "collect"]


def test_a_qr_only_restaurant_poll_never_calls_collect(cf):
    bank = use_fake_bankid(cf)
    created = body_of(create(cf))
    rid, token = created["requestId"], created["token"]
    staff(cf, "POST", "/offer/version", body=OFFER, request_id=rid)
    guest(cf, "POST", "/sign", rid, token)
    for _ in range(3):
        guest_poll(cf, rid, token)
    restaurant(cf, "POST", "/restaurant-sign", rid)
    calls = len(bank.calls)
    for _ in range(4):
        answer = restaurant(cf, "POST", "/restaurant-sign/status", rid, query={"qr": "1"})
        assert answer["state"] == "pending" and answer["qrData"].startswith("bankid.qst-order-2.")
    assert len(bank.calls) == calls


def test_a_qr_only_poll_without_a_session_is_none_and_after_signing_is_complete(cf):
    bank = use_fake_bankid(cf)
    created = body_of(create(cf))
    rid, token = created["requestId"], created["token"]
    staff(cf, "POST", "/offer/version", body=OFFER, request_id=rid)
    assert guest_poll(cf, rid, token, qr=True)["status"] == "none"
    guest(cf, "POST", "/sign", rid, token)
    for _ in range(3):
        guest_poll(cf, rid, token)
    assert guest_poll(cf, rid, token, qr=True)["status"] == "complete"
    assert bank.paths() == ["sign", "collect", "collect", "collect"]


# --- the restaurant's endUserIp ---------------------------------------------------------------------

def _customer_signed(env):
    created = body_of(create(env))
    rid, token = created["requestId"], created["token"]
    staff(env, "POST", "/offer/version", body=OFFER, request_id=rid)
    guest(env, "POST", "/sign", rid, token)
    for _ in range(3):
        guest_poll(env, rid, token)
    assert c.load(LOC_A, rid)["status"] == c.CUSTOMER_SIGNED
    return rid


def test_restaurant_sign_uses_the_viewer_ip_from_the_admin_cloudfront(cf):
    bank = use_fake_bankid(cf)
    rid = _customer_signed(cf)
    cf.monkeypatch.setenv("CLOUDFRONT_EDGE_SECRET", "edge-secret")
    restaurant(cf, "POST", "/restaurant-sign", rid, source_ip="130.176.0.1",
               headers={"x-booqy-edge": "edge-secret", "x-booqy-viewer-ip": "203.0.113.7"})
    assert bank.calls[-1][0] == "sign" and bank.calls[-1][1]["endUserIp"] == "203.0.113.7"
    (started,) = [h for h in c.history(rid) if h["action"] == "signing_started_restaurant"]
    assert started["ip"] == "203.0.113.7"


@pytest.mark.parametrize("secret, sent", [(None, "edge-secret"), ("edge-secret", "wrong"), ("edge-secret", None)])
def test_restaurant_sign_falls_back_to_the_source_ip_without_a_trusted_edge(cf, secret, sent):
    bank = use_fake_bankid(cf)
    rid = _customer_signed(cf)
    if secret:
        cf.monkeypatch.setenv("CLOUDFRONT_EDGE_SECRET", secret)
    else:
        cf.monkeypatch.delenv("CLOUDFRONT_EDGE_SECRET", raising=False)
    headers = {"x-booqy-viewer-ip": "203.0.113.7", **({"x-booqy-edge": sent} if sent else {})}
    restaurant(cf, "POST", "/restaurant-sign", rid, source_ip="130.176.0.1", headers=headers)
    assert bank.calls[-1][1]["endUserIp"] == "130.176.0.1"
