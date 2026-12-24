"""Catering signing: one interface, one implementation per provider
(docs/orchestrator/CATERING-SIGNING-HANDOFF.md).

The provider is the `provider` field of the signing-provider secret
(SIGNING_PROVIDER_SECRET_ARN, shared/bankid.py loads it):

    simulator      dev only: BankID-like, completes on the second status poll,
                   signed by "Test Testsson". {"startKind": "redirect"} in the
                   secret makes it behave like a provider with its own signing
                   page instead (start answers a URL, the return completes it).
    bankid_direct  BankID's RP API v6 (shared/bankid.py) with Booqy's own RP
                   certificate from SEB, the same for every restaurant: each
                   party signs the offer in their BankID app (autostart on the
                   same device, animated QR code on another). "bankid" is the
                   older name.

A signing order is a plain dict the caller stores on the request
(`signing.order`) and passes back in; the functions return what changed
in it. Each party signs per role on the same order, in the order of
`parties`: the customer, then the restaurant for customer-first versions
(shared/catering_signing.py); the restaurant, then the customer for
versions locked before that.

    create_order(request, offer, pdf_bytes, parties, callback_url) -> order
        parties: [{"role": "restaurant" | "customer", "name", "email", "company"?, "returnUrl"?}]
    start(order, role, end_user_ip, return_url, web=None) -> (result, order)
        return_url: where a provider's own signing page sends the party back
        (the simulator's redirect mode); web: bankid.web_info(...)
        result {"kind": "bankid", "autoStartToken", "qrData"} | {"kind": "redirect", "url"}
        | {"kind": "signed", "state": "signed", "signer", "evidence"}: the party's
        previous BankID order turned out complete (signed in the app, never
        collected); the caller records it instead of a new order being started
    collect(order, role) -> (result, order)
        result {"state": "pending" | "signed" | "failed", "hint"?, "signer"?, "evidence"?, "gone"?}
        gone: BankID no longer knows the orderRef (cancelled, expired from
        collect, or already collected by another poll); state "failed",
        hint "expiredTransaction"
        signer {"name", "personalNumberMasked"}; evidence {filename: bytes}: the
        BankID completion data (signature, OCSP response) per signature
    qr(order, role) -> the current BankID QR string (kind "bankid" only)
    cancel(order) -> None (best effort)
    status(order) -> {"complete", "parties": [{"role", "signedAt"?, "method"}]}
    verify_webhook(order, headers, raw_body, query) -> {"eventId"} | None (reject)

BankID does not call back: the parties' apps poll collect. The generic
webhook stays for a provider that does (and the simulator, so dev can
exercise it): the order carries a random token in its callback URL
(`callbackToken`, compared in constant time), and the webhook always
re-reads the state with status() and never trusts the callback body.

What BankID shows the signer (userVisibleData, simpleMarkdownV1): the
offer summary (catering-offer _summary: restaurant, customer, Leverans,
guests, total, deadlines, version), the document's SHA-256 and the role
sentence; userNonVisibleData carries the full PDF SHA-256.
"""

import base64
import hashlib
import json
import re
import secrets
import time

from shared import bankid, safe_compare
from shared.bankid import (SigningNotConfigured, SigningRejected, SigningTransient,  # noqa: F401 - re-exported
                           SigningUnavailable)
from shared import super_context

ROLES = ("restaurant", "customer")
_OLD_COLLECT_TIMEOUT = 4  # seconds: start() = collect old + cancel + sign, under the Lambda's 28 s
_ROLE_TEXT = {"restaurant": "Restaurangen godkänner offerten och signerar via Booqy.",
              "customer": "Jag godkänner offerten med villkoren och signerar via Booqy."}


def provider():
    name = bankid._config()["provider"]
    return "bankid_direct" if name == "bankid" else name


def _config():
    return bankid._config()


def _now():
    return int(time.time())


def create_order(request, offer, pdf_bytes, parties, callback_url=None):
    super_context.refuse_money("signing")
    return _new_order(request["requestId"], offer["version"], hashlib.sha256(pdf_bytes).hexdigest(),
                      offer.get("summary") or "", parties, callback_url)


def _new_order(request_id, version, sha, summary, parties, callback_url):
    token = secrets.token_urlsafe(24)
    return {
        "provider": provider(),
        "ref": f"{request_id}-v{int(version):04d}-{token[:8]}",
        "pdfSha256": sha,
        "summary": summary,
        "parties": [{k: p.get(k) for k in ("role", "name", "email")} for p in parties],
        "callbackToken": token,
        "callbackUrl": f"{callback_url}&t={token}" if callback_url and "?" in callback_url
        else (f"{callback_url}?t={token}" if callback_url else None),
        "sessions": {},
        "createdAt": _now(),
    }


ACTIVE_PROVIDERS = ("simulator", "bankid", "bankid_direct")


def retired(order):
    """An order stored by a provider this code no longer runs (offers in
    flight when BankID replaced it): it can neither be started nor
    collected. The callers replace it with renew() so the party simply
    starts again with BankID; signatures already recorded on the request
    (signing.signatures, with their evidence) stay valid."""
    return bool(order) and order.get("provider") not in ACTIVE_PROVIDERS


def renew(order, request_id, version, callback_url=None):
    """A fresh order on the active provider for the same document (its hash,
    summary and parties), without the retired order's sessions, ids or
    callback token: nothing of the old provider is carried over or called."""
    super_context.refuse_money("signing")
    parties = [p for p in (order.get("parties") or []) if isinstance(p, dict) and p.get("role") in ROLES]
    return _new_order(request_id, version, order["pdfSha256"], order.get("summary") or "",
                      parties or [{"role": role} for role in ROLES], callback_url)


def _active(order):
    """Defence in depth: an order from a retired provider never reaches
    BankID (the callers renew it first, catering_signing)."""
    if retired(order):
        raise SigningRejected("provider_retired")


def _party(order, role):
    if role not in ROLES:
        raise ValueError("unknown signing role")
    return next((p for p in order["parties"] if p["role"] == role), {})


VISIBLE_MAX = 1500  # characters of userVisibleData, far below BankID's 40 000 bytes of base64
_MARKDOWN = str.maketrans({ch: " " for ch in "*#|`\\_~[]<>\r\n\t"})
# simpleMarkdownV1 only allows U+0020-U+007E and U+00A0-U+FFEF (plus tab, CR, LF,
# which plain() removes anyway): anything else makes /sign answer invalidParameters.
_OUTSIDE_BANKID = re.compile("[^\u0020-\u007e\u00a0-\uffef]")


def plain(text):
    """A value (a name) safe inside simpleMarkdownV1: no markup characters,
    nothing outside BankID's character set, one line."""
    return " ".join(_OUTSIDE_BANKID.sub(" ", str(text or "").translate(_MARKDOWN)).split())


def _visible_text(order, role):
    """userVisibleData (simpleMarkdownV1): the offer summary (heading naming
    Booqy as the signing party, "Från: <restaurant>", then customer, Leverans,
    guests, total, deadlines, version), the document's hash and what the signer agrees to. Paragraphs
    are separated by blank lines; at most VISIBLE_MAX characters."""
    tail = f"\n\n## Signering\n\nDokument-ID (SHA-256): {order['pdfSha256'][:32]}\n\n{_ROLE_TEXT[role]}"
    summary = str(order.get("summary") or "").strip()
    room = VISIBLE_MAX - len(tail)
    if len(summary) > room:
        cut = summary.rfind("\n\n", 0, room)
        summary = summary[:cut if cut > 0 else room].rstrip()
    return summary + tail


def start(order, role, end_user_ip, return_url=None, web=None):
    _active(order)
    _party(order, role)
    sessions = dict(order.get("sessions") or {})
    saved = sessions.get(role) or {}
    if saved.get("signedAt"):
        # A completion was saved (evidence under offers/) but its record() failed: no new
        # order, the caller records the saved one (catering_signing._complete reads the
        # evidence back from evidenceKeys).
        return {"kind": "signed", "state": "signed", "signer": saved.get("signer")}, order
    if order["provider"] == "simulator":
        if _config().get("startKind") == "redirect":
            sessions[role] = {"kind": "redirect", "startedAt": _now()}
            return {"kind": "redirect", "url": return_url or ""}, {**order, "sessions": sessions}
        ref = hashlib.sha256(f"{order['ref']}{role}{time.time_ns()}".encode()).hexdigest()[:32]
        session = {"kind": "bankid", "orderRef": f"sim-{ref}", "autoStartToken": f"sim-{ref}",
                   "qrStartToken": f"sim-{ref}", "qrStartSecret": "simulator", "startedAt": _now(), "polls": 0}
    else:
        old = sessions.get(role)
        if old and old.get("orderRef"):
            # The party may have signed the old order in the app without any page
            # collecting it (tab discarded, closed): collect it before cancelling, so
            # a finished signature is recorded instead of thrown away.
            try:
                previous = bankid.collect(old, timeout=_OLD_COLLECT_TIMEOUT)
            except SigningRejected:
                previous = {"status": "failed"}  # BankID no longer knows it: start afresh
            except SigningUnavailable:
                previous = {"status": "unknown"}  # not reachable now: still try to close it
            if previous.get("status") == "complete":
                result, done = _completed(order, role, old, previous)
                return {"kind": "signed", **result}, done
            if previous.get("status") != "failed":
                bankid.cancel(old)
        session = {"kind": "bankid", **bankid.start(end_user_ip, _visible_text(order, role), order["pdfSha256"], web)}
    sessions[role] = session
    result = {"kind": "bankid", "autoStartToken": session["autoStartToken"], "qrData": bankid.qr_data(session)}
    return result, {**order, "sessions": sessions}


def qr(order, role):
    session = (order.get("sessions") or {}).get(role) or {}
    return bankid.qr_data(session) if session.get("kind") == "bankid" else None


def _signed(order, role, session, signer, evidence, method):
    sessions = {**order["sessions"], role: {**session, "signedAt": _now(), "method": method,
                                           "signer": signer}}
    return {"state": "signed", "signer": signer, "evidence": evidence}, {**order, "sessions": sessions}


def _evidence_file(order, role, session, completion):
    """{role}-bankid.json: Booqy's reference (signingRef) and BankID's own
    orderRef (what BankID and SEB look a transaction up by), never the
    session's qrStartSecret or autoStartToken."""
    body = {"signingRef": order["ref"], "bankidOrderRef": session.get("orderRef"), "role": role,
            "pdfSha256": order["pdfSha256"], "provider": order["provider"], "collectedAt": _now(),
            "visibleText": _visible_text(order, role), **completion}
    return {f"{role}-bankid.json": json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")}


def collect(order, role):
    sessions = order.get("sessions") or {}
    session = sessions.get(role)
    if not session:
        return {"state": "failed", "hint": "no_session"}, order
    if session.get("signedAt"):
        return {"state": "signed", "signer": session.get("signer")}, order
    _active(order)
    if order["provider"] == "simulator":
        signer = {"name": "Test Testsson", "personalNumberMasked": "19000000-****"}
        completion = {"user": {"name": "Test Testsson", "personalNumber": "190000000000"},
                      "signature": base64.b64encode(b"<simulated/>").decode(), "ocspResponse": "", "simulated": True}
        if session["kind"] == "redirect":
            return _signed(order, role, session, signer, _evidence_file(order, role, session, completion), "simulator")
        if int(session.get("polls") or 0) < 1:
            pending = {**session, "polls": int(session.get("polls") or 0) + 1}
            return {"state": "pending", "hint": "outstandingTransaction"}, {**order, "sessions": {**sessions, role: pending}}
        return _signed(order, role, session, signer, _evidence_file(order, role, session, completion), "simulator")
    try:
        result = bankid.collect(session)
    except SigningRejected as exc:
        if exc.code != "invalidParameters":
            raise
        # BankID no longer knows the order: cancelled, past its collect window
        # (3 minutes after completion) or collected already by another poll.
        rest = {k: v for k, v in sessions.items() if k != role}
        return {"state": "failed", "hint": "expiredTransaction", "gone": True}, {**order, "sessions": rest}
    if result["status"] == "pending":
        return {"state": "pending", "hint": result.get("hintCode")}, order
    if result["status"] != "complete":
        rest = {k: v for k, v in sessions.items() if k != role}
        return {"state": "failed", "hint": result.get("hintCode")}, {**order, "sessions": rest}
    return _completed(order, role, session, result)


def _completed(order, role, session, result):
    """A BankID collect that answered complete -> the signed result."""
    done = result["completion"]
    signer = {"name": done.get("name"), "personalNumberMasked": bankid.mask_personal_number(done.get("personalNumber"))}
    completion = {"user": {"name": done.get("name"), "personalNumber": done.get("personalNumber")},
                  **{k: done.get(k) for k in ("signature", "ocspResponse", "bankIdIssueDate", "stepUp", "device")}}
    return _signed(order, role, session, signer, _evidence_file(order, role, session, completion), "bankid")


def cancel(order):
    if not order or order.get("provider") not in ("bankid", "bankid_direct"):
        return
    for session in (order.get("sessions") or {}).values():
        if session.get("orderRef") and not session.get("signedAt"):
            bankid.cancel(session)


def status(order):
    parties = []
    for p in order.get("parties") or []:
        session = (order.get("sessions") or {}).get(p["role"]) or {}
        parties.append({"role": p["role"], "signedAt": session.get("signedAt"), "method": session.get("method")})
    return {"complete": bool(parties) and all(p["signedAt"] for p in parties), "parties": parties}


def verify_webhook(order, headers, raw_body, query):
    """The order's own random token (`t`) in constant time. Neither the
    simulator nor direct BankID calls back; accepting their token lets dev
    exercise the webhook path. The body is never trusted, only used to name
    the event."""
    token = (query or {}).get("t")
    expected = (order or {}).get("callbackToken")
    if not isinstance(token, str) or not expected or not safe_compare.equal(expected, token):
        return None
    try:
        event_id = json.loads(raw_body or "{}").get("eventId")
    except ValueError:
        event_id = None
    if not isinstance(event_id, str) or not event_id or len(event_id) > 128:
        event_id = hashlib.sha256((raw_body or "").encode("utf-8")).hexdigest()
    return {"eventId": event_id}
