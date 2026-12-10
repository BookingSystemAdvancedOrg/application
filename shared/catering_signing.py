"""Both-party signing of a catering offer version (issue 5, C2/C8; D3), shared
by catering-offer (the restaurant), catering-customer (the customer) and
catering-signing-webhook. The provider is behind shared/signing.py.

The head item carries `signing` for the offer version being signed:

    {"offerVersion", "pdfKey", "pdfSha256", "order": <signing order>,
     "signOrder": "customer_first" (absent: legacy, restaurant first),
     "signatures": {"restaurant"|"customer": {"name", "personalNumberMasked"?,
                    "role"?, "method", "signedAt", "evidenceKey"}}}

Two signing orders, chosen per version at lock (NEW_SIGN_ORDER) and kept
on the version, so an offer in flight always finishes in its own order:

  customer_first (D3)  lock = send: the customer is told at once (notice
      catering_offer_sent) and signs first (BankID, or simple acceptance
      where the restaurant allows it) -> customer_signed (notice
      catering_customer_signed to the owner); then the restaurant signs in
      admin by countersignBy -> signed (binding).
  legacy (restaurant first)  the restaurant signs, then sends; the customer
      signs -> signed (binding).

The first party's evidence is kept next to the offer PDF under offers/
(unlocked, tagged retention=offer, so it expires with an offer that is
never signed). When the second party has signed the contract is binding
(the unlocked offers/ copies of both parties' evidence stay until that
lifecycle rule removes them, up to 13 months; the head lists them as
signing.pendingEvidenceKept for the guest export and erasure. Deleting them
at binding needs s3:DeleteObjectVersion on */offers/*, not granted yet):
the request is `signed` and the evidence package is written under
<tenant>/signed/<requestId>/vNNNN/: the offer PDF (the exact S3 version that
was signed, pdfVersionId), both parties' evidence and a manifest of SHA-256
hashes, every object with its own Object Lock retention (DOCUMENT_LOCK_MODE /
DOCUMENT_LOCK_DAYS; the bucket has no default lock). `signature` on the
head is always the customer's. Each party's BankID evidence (the signed
text, signature and OCSP response from BankID's collect) is the proof of
that party's signature; no provider seals the PDF itself. signedPdfKey
points at signed.pdf (the offer's pages unchanged plus a "Signaturer" page
from catering-document) when it could be made, else at offer.pdf.
(sealedPdfKey on requests signed through the former provider is still
served as "signed".)

Offers in flight on a provider that is no longer active (signing.retired):
signatures already recorded stay; the stored order is replaced by a fresh
one for the same document when a party starts (begin) or polls (poll:
failed, hint cancelled, so the page offers to try again), and the webhook
records nothing for it. Nobody meets a dead end; nothing of the old
provider's state is trusted without BankID evidence.

Retention: the package's lock (retain_until) ends with the bookkeeping
period the repo documents for the request (docs/privacy.md section 2): 31
December of the later of the signing and the delivery year plus 7 years in
prod. The head keeps it as signing.lockedUntil (also in the manifest) for
the guest export and erasure (functions/guest-privacy), which keep the
locked evidence and erase the rest.
"""

import base64
import hashlib
import json
import logging
import os
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from shared import catering as c
from shared import bankid, retention, signing, site

logger = logging.getLogger()

RESTAURANT = "restaurant"
CUSTOMER = "customer"
CUSTOMER_FIRST = c.CUSTOMER_FIRST
# The order new versions are locked in: customer first since 2026-11-30
# (together with catering.GUEST_TOTALS_ONLY = True), once every live site-*
# repo ran site-kit 0.8.2. Rollback: RESTAURANT_FIRST / False. Versions keep
# the order they were locked in, so offers in flight finish in their own order.
NEW_SIGN_ORDER = CUSTOMER_FIRST
customer_first = c.customer_first


def new_versions_customer_first():
    return NEW_SIGN_ORDER == CUSTOMER_FIRST


# What the customer agrees to with simple acceptance (C8), the same words as
# the guest's accept form: customer first it is not binding until the
# restaurant has signed too.
ACCEPT_TEXT_CUSTOMER_FIRST = "Jag godkänner offerten och villkoren. Avtalet blir bindande när restaurangen också har signerat."
ACCEPT_TEXT_LEGACY = "Jag godkänner offerten och villkoren och att detta är ett bindande avtal."


FINALIZING = "signing_finalizing"
# A claim on finalizing older than this belongs to a request that died (the Lambda
# has 28 s): the next one may take it over.
FINALIZE_STALE_SECONDS = 60


class NotReady(Exception):
    """The order can't be signed by this party now (409 with the code)."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _s3():
    return boto3.client("s3")


def local_today(s, now=None):
    """Today in the location's calendar (the signing record keeps its time zone
    from the lock; older records: Europe/Stockholm)."""
    return c.local_today({"timezone": (s or {}).get("timezone")}, now or c.now_utc())


def customer_deadline_passed(item, s, now=None):
    """Sista dag att signera (validUntil) has passed in the location's calendar."""
    valid = item.get("validUntil")
    return bool(valid) and date.fromisoformat(str(valid)) < local_today(s, now)


def cancel_quietly(order):
    """Best effort: closes the provider's document; False when it could not."""
    try:
        signing.cancel(order)
        return True
    except (signing.SigningUnavailable, signing.SigningRejected, BotoCoreError, ClientError):
        logger.warning(json.dumps({"signing": "cancel_failed", "provider": (order or {}).get("provider")}))
        return False


def bucket():
    return os.environ["CATERING_DOCUMENTS_BUCKET_NAME"]


def retain_until(now=None, item=None):
    """Until when a binding contract's evidence package is locked.

    Dev: DOCUMENT_LOCK_DAYS from now (1 day, GOVERNANCE). Prod
    (DOCUMENT_LOCK_YEAR_END): the bookkeeping period the repo documents for
    the request itself (shared/retention.accounting_end, docs/privacy.md):
    31 December of the year the contract belongs to plus DOCUMENT_LOCK_DAYS
    in whole years (2557 = 7, Bokföringslagen 7 kap. 2 §). That year is the
    later of the signing year and the delivery year, so a December signature
    for a January delivery stays locked as long as the request's records."""
    now = now or c.now_utc()
    days = int(os.environ["DOCUMENT_LOCK_DAYS"])
    if os.environ.get("DOCUMENT_LOCK_YEAR_END") != "true":
        return now + timedelta(days=days)
    year = now.year
    delivery = retention.parse_day((item or {}).get("deliveryDate"))
    if delivery and delivery.year > year:
        year = delivery.year
    end = retention.accounting_end(date(year, 1, 1), max(1, round(days / 365.25)))
    return datetime(end.year, end.month, end.day, 23, 59, 59, tzinfo=timezone.utc)


def lock_configured():
    return bool(os.environ.get("DOCUMENT_LOCK_MODE") and os.environ.get("DOCUMENT_LOCK_DAYS"))


def put_locked(key, body, content_type, until=None):
    """Writes an evidence object with its own retention (C7); -> its version id."""
    extra = {}
    if lock_configured():
        extra = {"ObjectLockMode": os.environ["DOCUMENT_LOCK_MODE"],
                 "ObjectLockRetainUntilDate": until or retain_until()}
    return _s3().put_object(Bucket=bucket(), Key=key, Body=body, ContentType=content_type,
                            ChecksumAlgorithm="SHA256", **extra).get("VersionId")


def _put_pending(key, body):
    """Evidence of a contract not yet binding: unlocked, expires with the offer."""
    _s3().put_object(Bucket=bucket(), Key=key, Body=body, ContentType="application/json",
                     ChecksumAlgorithm="SHA256", Tagging="retention=offer")
    return key


def _read(key, version=None):
    params = {"Bucket": bucket(), "Key": key, **({"VersionId": version} if version else {})}
    return _s3().get_object(**params)["Body"].read()


def _signed_pdf(s):
    """The offer PDF exactly as signed (its S3 version), checked against the hash."""
    pdf = _read(s["pdfKey"], s.get("pdfVersionId"))
    if hashlib.sha256(pdf).hexdigest() != s["pdfSha256"]:
        raise c.Unavailable("document_mismatch")
    return pdf


def signed_prefix(item, version):
    return f"{item['tenantId']}/signed/{item['requestId']}/v{int(version):04d}/"


def _current(item):
    """The signing record of the current offer version, or NotReady."""
    s = item.get("signing") or {}
    if item.get("status") not in (c.OFFER_SENT, c.CUSTOMER_SIGNED) or not s.get("order") \
            or int(s.get("offerVersion") or 0) != int(item.get("currentOfferVersion") or 0):
        raise NotReady("not_signable")
    return s


def restaurant_return_url(item):
    """Where the provider's signing page sends the restaurant back (admin)."""
    admin = c.admin_url(os.environ.get("ADMIN_DASHBOARD_URL"), item)
    return f"{admin}?signering=klar" if admin else None


def customer_return_url(tenant_id, tenant_row, item):
    """Where the provider's signing page sends the guest back (the site)."""
    base, slug = site.base(tenant_id, tenant_row)
    if not base:
        return None
    page = site.page(base, slug, f"/catering/{item['locationId']}/{item['requestId']}")
    return f"{page}{'&' if slug else '?'}signering=klar"


RESTAURANT_SIGNATURE_REQUIRED = "restaurant_signature_required"


def restaurant_signed(item):
    return bool(((item.get("signing") or {}).get("signatures") or {}).get(RESTAURANT))


def _order_update(item, s, order, role):
    """Saves the provider's order state (sessions) without bumping the head
    version, so polling never races the owner or the guest. Conditional on
    the role's session the caller read (its orderRef, or none), so two tabs
    can never overwrite each other's BankID order: ConditionalCheckFailed
    (a ClientError) when another request replaced it in between."""
    stored = s.get("order") or {}
    prev = (stored.get("sessions") or {}).get(role) or {}
    names = {"#o": "order", "#r": role}
    values = {":o": order, ":v": int(s["offerVersion"])}
    condition = "signing.offerVersion = :v"
    if signing.retired(stored):
        # Replacing a retired provider's order (whatever its sessions look like):
        # still that order, so a renewal by another request is never overwritten.
        names.pop("#r")
        names["#p"] = "provider"
        condition += " AND signing.#o.#p = :prov"
        values[":prov"] = stored.get("provider")
        if stored.get("ref"):
            names["#ref"] = "ref"
            condition += " AND signing.#o.#ref = :ref"
            values[":ref"] = stored["ref"]
    elif prev.get("orderRef"):
        condition += " AND signing.#o.sessions.#r.orderRef = :prev"
        values[":prev"] = prev["orderRef"]
    elif prev:  # the simulator's redirect session has no orderRef
        condition += " AND signing.#o.sessions.#r.startedAt = :prev"
        values[":prev"] = prev.get("startedAt")
    else:
        condition += " AND attribute_not_exists(signing.#o.sessions.#r)"
    c.dynamo.table(c.requests_table()).update_item(
        Key=c.request_key(item["locationId"], item["requestId"]),
        UpdateExpression="SET signing.#o = :o",
        ConditionExpression=condition,
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values)


def _conflict(exc):
    return isinstance(exc, ClientError) and exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def callback_url(item, order=None):
    """The provider's callback for a new order on this request: the
    configured webhook, else the one of the order it replaces (its token removed)."""
    base = os.environ.get("SIGNING_WEBHOOK_URL")
    if base:
        return f"{base}?l={item['locationId']}&r={item['requestId']}"
    old = (order or {}).get("callbackUrl")
    if not old:
        return None
    parts = urlsplit(old)
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query) if k != "t"])
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _turn(item, role):
    """NotReady when it is not `role`'s turn on the current version."""
    status = item.get("status")
    if customer_first(item):
        if role == CUSTOMER and status != c.OFFER_SENT:
            raise NotReady("already_signed")
        if role == RESTAURANT and status != c.CUSTOMER_SIGNED:
            raise NotReady("awaiting_customer")
        return
    if status != c.OFFER_SENT:
        raise NotReady("not_signable")
    if role == CUSTOMER and not c.offer_at_customer(item):
        raise NotReady("awaiting_restaurant")


def begin(item, role, ip, return_url=None, web=None):
    """-> the provider's start result ({"kind": "bankid", ...}), or
    {"state": "signed"} when the party's previous BankID order turned out
    complete (signed in the app, never collected): it is recorded instead."""
    s = _current(item)
    _turn(item, role)
    if (s.get("signatures") or {}).get(role):
        raise NotReady("already_signed")
    order = s["order"]
    renewed = signing.retired(order)
    if renewed:
        # An offer in flight from the retired provider: a fresh BankID order for the
        # same document replaces it here (stored below, conditional on the old session).
        order = _renewed(item, s)
    result, order = signing.start(order, role, ip, return_url, web)
    if result.get("kind") == "signed":
        done = _complete(item, s, role, result, order, ip)
        if done["state"] == "busy":  # another request is recording it right now: poll status
            raise NotReady("signing_in_progress")
        return done
    try:
        _order_update(item, s, order, role)
    except ClientError as exc:
        if not _conflict(exc):
            raise
        # Another request (a double tap, a second tab) stored its order first: ours is
        # never polled, so close it at BankID; the page keeps polling the stored one.
        if order.get("provider") in ("bankid", "bankid_direct"):
            bankid.cancel(order["sessions"][role])
        raise NotReady("signing_in_progress") from None
    now = c.now_utc()
    c.transact([c.audit_put(item["requestId"], f"signing_started_{role}", role, now,
                            version=int(s["offerVersion"]), ip=ip, provider=order["provider"],
                            replaced="provider_retired" if renewed else None)])
    return result


def _renewed(item, s):
    return signing.renew(s["order"], item["requestId"], s["offerVersion"], callback_url(item, s["order"]))


def _drop_retired(item, s, role):
    """A status poll on an order from the retired provider: the stale order
    is replaced by a fresh one without sessions, and the page is told the
    signing stopped (BankID's own `cancelled`: "Försök igen"), so the party
    simply starts again with BankID instead of meeting a dead end."""
    try:
        _order_update(item, s, _renewed(item, s), role)
    except ClientError as exc:
        if not _conflict(exc):
            raise  # a conflict: another request replaced it already
    c.transact([c.audit_put(item["requestId"], f"signing_failed_{role}", role, c.now_utc(),
                            hint="provider_retired")])
    return {"state": "failed", "hint": "cancelled"}


def poll(item, role, ip, _again=True, qr_only=False):
    """-> {"state": "pending", "hint", "qrData"} | {"state": "failed", "hint"} | {"state": "signed"}

    qr_only (?qr=1 on the status routes): the page asks every second for a
    fresh QR code, but BankID wants collect at most every 2 s, so every
    other poll only answers the current qrData and the last hint stored on
    the session, without calling BankID (collect)."""
    s = item.get("signing") or {}
    if (s.get("signatures") or {}).get(role) \
            and int(s.get("offerVersion") or 0) == int(item.get("currentOfferVersion") or 0):
        # Already signed on this version, whatever the status now (customer
        # first, the restaurant's signature moves it to signed): a late poll
        # after the provider's callback is still a success.
        return {"state": "signed"}
    s = _current(item)
    if (s.get("signatures") or {}).get(role):
        return {"state": "signed"}
    if signing.retired(s["order"]):
        return _drop_retired(item, s, role)
    if not ((s["order"].get("sessions") or {}).get(role)):
        raise NotReady("no_signing_started")  # e.g. a new version replaced the order being signed
    session = s["order"]["sessions"][role]
    if qr_only and not session.get("signedAt"):
        return {"state": "pending", "hint": session.get("hint"), "qrData": signing.qr(s["order"], role)}
    result, order = signing.collect(s["order"], role)
    if result.get("gone") and _again:
        # BankID no longer knows this order. Another poll (a second tab) may have
        # collected it a moment ago and stored or recorded it, or another tab
        # started a newer one: follow the stored state once before giving up.
        seen = (s["order"].get("sessions") or {}).get(role) or {}
        for wait in (0, 1):  # the other poll saves its completion right after its collect
            time.sleep(wait)
            fresh = c.load(item["locationId"], item["requestId"])
            fs = fresh.get("signing") or {}
            now_session = ((fs.get("order") or {}).get("sessions") or {}).get(role) or {}
            if (fs.get("signatures") or {}).get(role) or now_session.get("signedAt") \
                    or (now_session.get("orderRef") and now_session.get("orderRef") != seen.get("orderRef")):
                return poll(fresh, role, ip, _again=False)
    if result["state"] == "pending":
        current = (order.get("sessions") or {}).get(role) or {}
        if result.get("hint") and result["hint"] != current.get("hint"):
            # Kept on the session (written only when it changes), so a qr=1 poll can answer it.
            order = {**order, "sessions": {**order["sessions"], role: {**current, "hint": result["hint"]}}}
        if order is not s["order"]:
            try:
                _order_update(item, s, order, role)
            except ClientError as exc:
                if not _conflict(exc):
                    raise
                return _pending_now(item, role, result)
        return {"state": "pending", "hint": result.get("hint"), "qrData": signing.qr(order, role)}
    if result["state"] == "failed":
        try:
            _order_update(item, s, order, role)
        except ClientError as exc:
            if not _conflict(exc):
                raise
            return _pending_now(item, role, result)  # a newer session replaced this one: keep it
        c.transact([c.audit_put(item["requestId"], f"signing_failed_{role}", role, c.now_utc(),
                                hint=result.get("hint"))])
        return {"state": "failed", "hint": result.get("hint")}
    done = _complete(item, s, role, result, order, ip)
    if done["state"] == "busy":
        # Another request (a second tab, an overlapping poll) is recording this
        # signature right now: keep polling, the next poll answers signed.
        return {"state": "pending", "hint": session.get("hint"), "qrData": None}
    return done


def _pending_now(item, role, result):
    """Pending on the session stored now (another request replaced ours)."""
    fresh = c.load(item["locationId"], item["requestId"])
    return {"state": "pending", "hint": result.get("hint") or "outstandingTransaction",
            "qrData": signing.qr((fresh.get("signing") or {}).get("order") or {}, role)}


def _evidence_of(item, s, role, result, order):
    """The completion's evidence: fresh from the provider, or (a retry after
    record() failed) read back from where _complete stored it."""
    if result.get("evidence"):
        return result["evidence"]
    keys = ((order.get("sessions") or {}).get(role) or {}).get("evidenceKeys") or []
    return {_pending_name(key): _read(key) for key in keys}


def _complete(item, s, role, result, order, ip):
    """A collect that answered complete. BankID hands out a completion only
    once, so it is saved first (evidence under offers/, unlocked; the session
    with signedAt and the evidence keys), and only then recorded: if record()
    fails, the next poll finishes it from what was saved."""
    version = int(s["offerVersion"])
    evidence = _evidence_of(item, s, role, result, order)
    session = (order.get("sessions") or {}).get(role) or {}
    if result.get("evidence") and session.get("signedAt"):
        pending = f"{item['tenantId']}/offers/{item['requestId']}/v{version:04d}-"
        keys = [_put_pending(pending + name, body) for name, body in evidence.items()]
        order = {**order, "sessions": {**order["sessions"], role: {**session, "evidenceKeys": keys}}}
        try:
            _order_update(item, s, order, role)
        except ClientError as exc:
            if not _conflict(exc):
                raise
            # Another tab replaced the session in between: the completion is still in
            # hand, so record it anyway (record writes the order with it).
    _audit_ip(item, role, evidence, ip)
    signer = {**(result.get("signer") or {}), "method": session.get("method") or "bankid"}
    # One finalize run per request: its claim and, once written, its locked package,
    # so a retry after the head moved reuses the package instead of writing another.
    run = {"ref": uuid.uuid4().hex}
    retried = waited = 0
    while True:
        try:
            record(item, role, signer, evidence, ip, order, run=run)
            return {"state": "signed"}
        except c.InvalidState as exc:
            # Recorded a moment earlier by another poll (same signature), another request
            # is finalizing it now, or the head moved on (a reminder, a note): look again.
            fresh = c.load(item["locationId"], item["requestId"])
            fs = fresh.get("signing") or {}
            if (fs.get("signatures") or {}).get(role) and int(fs.get("offerVersion") or 0) == version:
                return {"state": "signed"}
            if int(fs.get("offerVersion") or 0) != version \
                    or fresh.get("status") not in (c.OFFER_SENT, c.CUSTOMER_SIGNED):
                raise
            if exc.code == FINALIZING:
                if waited == 2:
                    return {"state": "busy"}
                waited += 1
                time.sleep(1)
            elif retried:
                raise
            else:
                retried = 1
            item, s = fresh, fs


def _audit_ip(item, role, evidence, ip):
    """BankID's same-device check: the device that signed (collect's
    device.ipAddress) against the IP of the poll that completed it. A QR code
    scanned on a phone differs by design, so this is only noted in the
    history, never refused."""
    body = evidence.get(f"{role}-bankid.json")
    if not body or not ip:
        return
    try:
        device = (json.loads(body).get("device") or {})
    except ValueError:
        return
    signed_ip = device.get("ipAddress") if isinstance(device, dict) else None
    if signed_ip and signed_ip != ip:
        try:
            c.transact([c.audit_put(item["requestId"], f"signing_ip_mismatch_{role}", role, c.now_utc(),
                                    ip=ip, deviceIp=signed_ip)])
        except (c.InvalidState, BotoCoreError, ClientError):
            logger.warning(json.dumps({"signing": "ip_audit_failed", "requestId": item["requestId"]}))


def accept(item, signer, ip, user_agent):
    """Simple acceptance by the customer (C8): name (+ role and authority for
    a company), the exact PDF hash, time, IP and user agent. It only records
    the customer: direct BankID and the simulator sign per role on the same
    order, so customer first the restaurant signs on it next."""
    s = _current(item)
    _turn(item, CUSTOMER)
    now = c.now_utc()
    evidence = {"customer-acceptance.json": json.dumps({
        "requestId": item["requestId"], "offerVersion": int(s["offerVersion"]), "pdfSha256": s["pdfSha256"],
        "acceptedAt": c.iso(now), "method": "simple_acceptance", "signer": signer, "ip": ip,
        "userAgent": (user_agent or "")[:300],
        "text": ACCEPT_TEXT_CUSTOMER_FIRST if customer_first(item) else ACCEPT_TEXT_LEGACY,
    }, ensure_ascii=False).encode("utf-8")}
    order = s["order"]
    signing.cancel(order)  # the customer's BankID order, if one is still running, is no longer needed
    record(item, CUSTOMER, {**signer, "method": "simple_acceptance"}, evidence, ip, order)


def record(item, role, signer, evidence, ip, order, run=None):
    """Stores one party's signature: evidence first, then the head item
    conditionally on status + version. The second party's signature
    completes it (binding, locked evidence package); the first one's
    evidence waits unlocked under offers/.

    The binding signature is finalized by one request at a time: a claim
    (signing.finalizing, conditional on the head version) before any locked
    object is written, so two tabs or overlapping polls never write two
    locked packages. InvalidState(FINALIZING) when another request holds it.
    `run` ({"ref"}, kept by the caller across retries) re-takes its own claim
    and reuses the package it already wrote."""
    s = item["signing"]
    version = int(s["offerVersion"])
    prefix = signed_prefix(item, version)
    other = CUSTOMER if role == RESTAURANT else RESTAURANT
    completes = bool((s.get("signatures") or {}).get(other))
    cf = customer_first(item)
    now = c.now_utc()
    if role == CUSTOMER and customer_deadline_passed(item, s, now):
        # Signed after Sista dag att signera (a provider page still open, the end of a
        # BankID poll after midnight): never recorded, and the provider's document is
        # closed, so the customer cannot sign it there either.
        cancel_quietly(s.get("order"))
        raise NotReady("offer_expired")
    names = {"#o": "order"}
    if not completes:
        # Evidence names carry the role already (restaurant-bankid.json, customer-acceptance.json, ...).
        pending = f"{item['tenantId']}/offers/{item['requestId']}/v{version:04d}-"
        keys = [_put_pending(pending + name, body) for name, body in evidence.items()]
        entry = _entry(signer, now, keys)
        signatures = {**(s.get("signatures") or {}), role: entry}
        sets = ["signing.signatures = :sigs", "signing.#o = :o", "updatedAt = :now"]
        values = {":sigs": signatures, ":o": order, ":now": c.iso(now)}
        to_status = None
        if role == RESTAURANT:
            sets.append("restaurantSignedAt = :now")
            if not cf and not s.get("sendRequired"):  # locked before the send step: goes out on the signature
                sets += ["notice = :n", "guestOfferSent = :gs"]
                values.update({":n": c.offer_sent_notice(item, now, version), ":gs": True})
            action = "signed_restaurant"
        else:
            # Customer first: the customer has signed; the restaurant signs next.
            sets += ["customerSignedAt = :now", "notice = :n"]
            values[":n"] = c.notice(c.N_CUSTOMER_SIGNED, now, version=version)
            to_status = c.CUSTOMER_SIGNED
            action = "signed_customer_pending"
        audit = c.audit_put(item["requestId"], action, role, now, version=version, pdfSha256=s["pdfSha256"], ip=ip,
                            method=signer.get("method"), evidence=keys[0] if keys else None)
        c.transact([c.head_update(item, to_status=to_status, sets=sets, values=values, names=names), audit])
        return
    run = run if run is not None else {"ref": uuid.uuid4().hex}
    package = run.get("package")
    if package and package["version"] == version:
        signed_key, signed_version, signatures, manifest_version = package["result"]
        own = package["own"]
        now = package["now"]
        until = package.get("until")
    else:
        _claim_finalize(item, s, run["ref"], now)
        try:
            pdf = _signed_pdf(s)  # before anything is locked
            own = [prefix + name for name in evidence]
            entry = _entry(signer, now, own)
            signatures = {**(s.get("signatures") or {}), role: entry}
            until = retain_until(now, item) if lock_configured() else None
            signed_key, signed_version, signatures, manifest_version = _finalize(
                item, s, signatures, prefix, pdf, evidence=evidence, until=until)
        except Exception:
            _release_finalize(item, run["ref"])
            raise
        run["package"] = {"version": version, "own": own, "now": now, "until": until,
                          "result": (signed_key, signed_version, signatures, manifest_version)}
    customer = signatures[CUSTOMER]
    signature = {**{k: customer.get(k) for k in ("name", "personalNumberMasked", "role", "method", "evidenceKey")},
                 "signedAt": customer["signedAt"], "documentHash": (item.get("offer") or {}).get("documentHash"),
                 "pdfSha256": s["pdfSha256"], "provider": order.get("provider"), "signedPdfKey": signed_key}
    sets = ["signing.signatures = :sigs", "signing.#o = :o", "updatedAt = :now", "signature = :sig",
            "signedAt = :now", "signedOfferVersion = :v", "notice = :n", "signedPdfKey = :pdf",
            "signedPdfVersionId = :pv", "signing.manifestVersionId = :mv"]
    values = {":sigs": signatures, ":o": order, ":now": c.iso(now),
              ":sig": {k: v for k, v in signature.items() if v is not None}, ":v": version,
              ":n": c.notice(c.N_SIGNED, now), ":pdf": signed_key, ":pv": signed_version or "-",
              ":mv": manifest_version or "-"}
    if role == RESTAURANT:
        sets.append("restaurantSignedAt = :now")
    if until:  # the package's lock: what the guest export and an erasure report
        sets.append("signing.lockedUntil = :lu")
        values[":lu"] = c.iso(until)
    pending = _pending_copies(s, order, role)
    if pending:  # unlocked copies left under offers/ (bucket lifecycle): the guest export lists them
        sets.append("signing.pendingEvidenceKept = :pk")
        values[":pk"] = pending
    if cf and item.get("customerType") == c.PRIVATE:
        sets.append("payBy = :payBy")  # S4: online payment by the day before Leverans
        values[":payBy"] = c.pay_by(local_today(s, now), item.get("deliveryDate"))
    audit = c.audit_put(item["requestId"], "signed_restaurant" if role == RESTAURANT else "signed", role, now,
                        version=version, pdfSha256=s["pdfSha256"], ip=ip, method=signer.get("method"),
                        evidence=own[0] if own else None)
    c.transact([c.head_update(item, to_status=c.SIGNED, sets=sets, values=values, names=names,
                              removes=("signing.finalizing",)), audit])


def _pending_copies(s, order, role):
    """The unlocked offers/ objects of this version that the binding package
    now also holds locked: the completing party's evidence (_complete saved
    it there first: the order's session evidenceKeys) and the first party's
    (moved in by _finalize, its signature entry's evidenceKey)."""
    keys = set(((order.get("sessions") or {}).get(role) or {}).get("evidenceKeys") or [])
    for entry in (s.get("signatures") or {}).values():
        key = str((entry or {}).get("evidenceKey") or "")
        if "/offers/" in key:
            keys.add(key)
    return sorted(keys)


def _claim_finalize(item, s, ref, now):
    """Takes the single-writer claim on finalizing this version: the head
    still at the version this request read (a winner's binding write bumps
    it), and no live claim by another request (or a stale one, or our own).
    Not a head version bump, so the record's head_update still matches.
    InvalidState(FINALIZING) when it can't be taken."""
    stale = c.iso(now - timedelta(seconds=FINALIZE_STALE_SECONDS))
    try:
        c.dynamo.table(c.requests_table()).update_item(
            Key=c.request_key(item["locationId"], item["requestId"]),
            UpdateExpression="SET signing.finalizing = :f",
            ConditionExpression="attribute_exists(PK) AND #v = :version AND signing.offerVersion = :ov AND "
                                "(attribute_not_exists(signing.finalizing) OR signing.finalizing.#ref = :ref "
                                "OR signing.finalizing.#at < :stale)",
            ExpressionAttributeNames={"#v": "version", "#ref": "ref", "#at": "at"},
            ExpressionAttributeValues={":f": {"ref": ref, "at": c.iso(now)}, ":version": int(item.get("version") or 0),
                                       ":ov": int(s["offerVersion"]), ":ref": ref, ":stale": stale})
    except ClientError as exc:
        if not _conflict(exc):
            raise
        raise c.InvalidState(FINALIZING) from None


def _release_finalize(item, ref):
    """Best effort: frees our claim when finalizing failed, so the next poll
    need not wait for it to go stale."""
    try:
        c.dynamo.table(c.requests_table()).update_item(
            Key=c.request_key(item["locationId"], item["requestId"]),
            UpdateExpression="REMOVE signing.finalizing",
            ConditionExpression="signing.finalizing.#ref = :ref",
            ExpressionAttributeNames={"#ref": "ref"}, ExpressionAttributeValues={":ref": ref})
    except (BotoCoreError, ClientError):
        pass


def _entry(signer, now, keys):
    return {k: v for k, v in {**signer, "signedAt": c.iso(now), "evidenceKey": keys[0] if keys else None}.items()
            if v is not None}


def _pending_name(key):
    """offers/<rid>/v0001-restaurant-bankid.json -> restaurant-bankid.json"""
    return key.rsplit("/", 1)[1].split("-", 1)[1]


def _finalize(item, s, signatures, prefix, pdf, *, evidence=None, until=None):
    """The evidence package once the contract is binding: the signed PDF (a
    locked copy of the version the parties signed), the second party's
    evidence, the first party's evidence moved in from offers/ (either
    role: legacy keeps the restaurant's there, customer first the
    customer's) and a manifest of hashes.
    -> (pdf key, its version id, signatures, the manifest's version id).
    The head stores both version ids, so readers never rely on "latest"."""
    files = {"offer.pdf": pdf, **(evidence or {})}
    for role in (RESTAURANT, CUSTOMER):
        entry = dict(signatures.get(role) or {})
        if entry.get("evidenceKey") and "/offers/" in entry["evidenceKey"]:
            name = _pending_name(entry["evidenceKey"])
            files[name] = _read(entry["evidenceKey"])
            signatures = {**signatures, role: {**entry, "evidenceKey": prefix + name}}
    shown = _with_signature_page(item, s, pdf, signatures, files)
    if shown:
        files["signed.pdf"] = shown
    pdf_name = "signed.pdf" if shown else "offer.pdf"
    pdf_version = None
    for name, body in files.items():
        version = put_locked(prefix + name, body,
                             "application/pdf" if name.endswith(".pdf") else "application/json", until)
        pdf_version = version if name == pdf_name else pdf_version
    manifest = {"requestId": item["requestId"], "offerVersion": int(s["offerVersion"]), "pdfSha256": s["pdfSha256"],
                "signOrder": s.get("signOrder") or c.RESTAURANT_FIRST,
                "files": {name: hashlib.sha256(body).hexdigest() for name, body in files.items()},
                "signatures": signatures, "createdAt": c.iso(c.now_utc()),
                **({"lockedUntil": c.iso(until)} if until else {})}
    manifest_version = put_locked(prefix + "manifest.json",
                                  json.dumps(manifest, ensure_ascii=False, default=str).encode("utf-8"),
                                  "application/json", until)
    return prefix + pdf_name, pdf_version, signatures, manifest_version


APPENDIX_READ_TIMEOUT = 12  # seconds: catering-document renders the page (weasyprint)
APPENDIX_MIN_LEFT = 5  # seconds of the request needed to try it at all


def _with_signature_page(item, s, pdf, signatures, files):
    """"Signerad offert (PDF)": the signed offer's pages unchanged plus a
    "Signaturer" page (catering-document): who signed, when, how, the hash
    and BankID's orderRef. offer.pdf stays the exact bytes that were signed.
    None (the offer PDF is served as before) where catering-document can't
    be called (catering-customer, legacy order) or fails: never blocks binding."""
    function = os.environ.get("CATERING_DOCUMENT_FUNCTION_NAME")
    if not function:
        return None
    left = bankid.time_left()
    if left is not None and left < APPENDIX_MIN_LEFT:
        # Too little of the request left (a slow BankID collect before it): binding
        # first, offer.pdf is served; never a Lambda timeout.
        logger.warning(json.dumps({"signing": "appendix_skipped", "requestId": item["requestId"],
                                   "left": round(left, 1)}))
        return None
    read_timeout = APPENDIX_READ_TIMEOUT if left is None else min(APPENDIX_READ_TIMEOUT, left - 3)
    rows = []
    for role in (CUSTOMER, RESTAURANT):
        entry = signatures.get(role) or {}
        if not entry:
            continue
        order_ref = None
        try:
            order_ref = json.loads(files.get(f"{role}-bankid.json") or b"{}").get("bankidOrderRef")
        except ValueError:
            pass
        # No personalNumberMasked: the guest is served signed.pdf, and the masked
        # number still shows the restaurant signer's date of birth (staff only).
        # The locked {role}-bankid.json evidence holds the full identity.
        rows.append({"role": role, "name": entry.get("name"), "method": entry.get("method"),
                     "signedAt": entry.get("signedAt"), "bankidOrderRef": order_ref})
    payload = {"mode": "signed_appendix", "requestId": item["requestId"],
               "pdf": base64.b64encode(pdf).decode("ascii"),
               "appendix": {"offerVersion": int(s["offerVersion"]), "pdfSha256": s["pdfSha256"], "signatures": rows}}
    try:
        client = boto3.client("lambda", config=Config(connect_timeout=3, read_timeout=read_timeout,
                                                      retries={"max_attempts": 0}))
        response = client.invoke(FunctionName=function, Payload=json.dumps(payload, default=str).encode("utf-8"))
        body = json.loads(response["Payload"].read() or b"{}")
        if response.get("FunctionError") or not body.get("appendix"):
            raise ValueError(str(body.get("errorMessage") or "no appendix")[:200])
        shown = base64.b64decode(body["pdf"])
        if hashlib.sha256(shown).hexdigest() != body.get("sha256"):
            raise ValueError("appendix hash mismatch")
        return shown
    except Exception as exc:  # noqa: BLE001 - the appendix is a convenience, the evidence is the proof
        logger.warning(json.dumps({"signing": "appendix_failed", "requestId": item["requestId"],
                                   "error": type(exc).__name__}))
        return None


def apply_status(item):
    """Webhook: re-reads the order from the provider and records each party
    that has signed there but not here, in signing order (the order's
    parties list it: customer first for customer-first versions)."""
    s = _current(item)
    if signing.retired(s["order"]):
        # Nothing to re-read: the retired provider's state is never trusted or
        # recorded without BankID evidence; the parties start again with BankID.
        return []
    state = signing.status(s["order"])
    done = []
    for party in state["parties"]:
        if party.get("signedAt") and not (s.get("signatures") or {}).get(party["role"]):
            result, order = signing.collect(s["order"], party["role"])
            if result["state"] != "signed":
                break
            record(item, party["role"], {**(result.get("signer") or {}), "method": party.get("method") or "provider"},
                   _evidence_of(item, s, party["role"], result, order), None, order)
            done.append(party["role"])
            item = c.load(item["locationId"], item["requestId"])
            if item.get("status") not in (c.OFFER_SENT, c.CUSTOMER_SIGNED):
                break
            s = item["signing"]
    return done


def presign(key, version=None, seconds=300):
    params = {"Bucket": bucket(), "Key": key, **({"VersionId": version} if version else {})}
    return _s3().generate_presigned_url("get_object", ExpiresIn=seconds, Params=params)


def document_ref(item, doc_id):
    """(key, version id or None). offer: the current offer PDF as rendered;
    signed: the signed copy; signature: the customer's signature evidence."""
    if doc_id == "offer":
        s = item.get("signing") or {}
        return s.get("pdfKey"), s.get("pdfVersionId")
    if doc_id == "signed":  # a sealed PDF from the former provider when there is one, else our locked copy
        key, version = ((item.get("sealedPdfKey"), item.get("sealedPdfVersionId")) if item.get("sealedPdfKey")
                        else (item.get("signedPdfKey"), item.get("signedPdfVersionId")))
        return key, version if version and version != "-" else None
    if doc_id == "signature":
        return (item.get("signature") or {}).get("evidenceKey"), None
    return None, None
