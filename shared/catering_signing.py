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
never signed). When the second party has signed the contract is binding:
the request is `signed` and the evidence package is written under
<tenant>/signed/<requestId>/vNNNN/: the offer PDF (the exact S3 version that
was signed, pdfVersionId), both parties' evidence and a manifest of SHA-256
hashes, every object with its own Object Lock retention (DOCUMENT_LOCK_MODE /
DOCUMENT_LOCK_DAYS; the bucket has no default lock). `signature` on the
head is always the customer's.

A provider that seals the document itself (Scrive) adds its sealed PDF to
the package. Sealing runs after the last signature, so when it is not ready
yet the request is signed anyway (the contract is binding) with
`signing.sealPending`; the provider's next callback stores the sealed PDF
(store_sealed) and the webhook answers 503 until then, so the provider
retries.
"""

import hashlib
import json
import logging
import os
from datetime import date, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from shared import catering as c
from shared import signing, site

logger = logging.getLogger()

RESTAURANT = "restaurant"
CUSTOMER = "customer"
CUSTOMER_FIRST = c.CUSTOMER_FIRST
# The order new versions are locked in. Phase A ships "restaurant_first" (old
# admins and sites keep working); phase D flips it to "customer_first" once
# the new admin and site-kit are live. Versions keep the order they were locked in.
# Flip only after the IAM change (CATERING-SIGNING-HANDOFF.md): customer first,
# catering-customer writes offers/ and catering-offer writes signed/.
# The same commit sets catering.GUEST_TOTALS_ONLY = True (D4 for guest JSON).
NEW_SIGN_ORDER = c.RESTAURANT_FIRST
customer_first = c.customer_first


def new_versions_customer_first():
    return NEW_SIGN_ORDER == CUSTOMER_FIRST


# What the customer agrees to with simple acceptance (C8), the same words as
# the guest's accept form: customer first it is not binding until the
# restaurant has signed too.
ACCEPT_TEXT_CUSTOMER_FIRST = "Jag godkänner offerten och villkoren. Avtalet blir bindande när restaurangen också har signerat."
ACCEPT_TEXT_LEGACY = "Jag godkänner offerten och villkoren och att detta är ett bindande avtal."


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


def retain_until(now=None):
    """DOCUMENT_LOCK_DAYS from now; with DOCUMENT_LOCK_YEAR_END (prod) rounded
    up to the end of that calendar year, since Bokföringslagen counts the
    7 years from the end of the year the record belongs to."""
    until = (now or c.now_utc()) + timedelta(days=int(os.environ["DOCUMENT_LOCK_DAYS"]))
    if os.environ.get("DOCUMENT_LOCK_YEAR_END") == "true":
        until = until.replace(month=12, day=31, hour=23, minute=59, second=59, microsecond=0)
    return until


def put_locked(key, body, content_type):
    """Writes an evidence object with its own retention (C7); -> its version id."""
    extra = {}
    mode, days = os.environ.get("DOCUMENT_LOCK_MODE"), os.environ.get("DOCUMENT_LOCK_DAYS")
    if mode and days:
        extra = {"ObjectLockMode": mode, "ObjectLockRetainUntilDate": retain_until()}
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


def _order_update(item, s, order):
    """Saves the provider's order state (sessions) without bumping the head
    version, so polling never races the owner or the guest."""
    c.dynamo.table(c.requests_table()).update_item(
        Key=c.request_key(item["locationId"], item["requestId"]),
        UpdateExpression="SET signing.#o = :o",
        ConditionExpression="signing.offerVersion = :v",
        ExpressionAttributeNames={"#o": "order"},
        ExpressionAttributeValues={":o": order, ":v": int(s["offerVersion"])})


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


def begin(item, role, ip, return_url=None):
    s = _current(item)
    _turn(item, role)
    if (s.get("signatures") or {}).get(role):
        raise NotReady("already_signed")
    result, order = signing.start(s["order"], role, ip, return_url)
    _order_update(item, s, order)
    now = c.now_utc()
    c.transact([c.audit_put(item["requestId"], f"signing_started_{role}", role, now,
                            version=int(s["offerVersion"]), ip=ip, provider=order["provider"])])
    return result


def poll(item, role, ip):
    """-> {"state": "pending", "hint", "qrData"} | {"state": "failed", "hint"} | {"state": "signed"}"""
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
    if not ((s["order"].get("sessions") or {}).get(role)):
        raise NotReady("no_signing_started")  # e.g. a new version replaced the order being signed
    result, order = signing.collect(s["order"], role)
    if result["state"] == "pending":
        if order is not s["order"]:
            _order_update(item, s, order)
        return {"state": "pending", "hint": result.get("hint"), "qrData": signing.qr(order, role)}
    if result["state"] == "failed":
        _order_update(item, s, order)
        c.transact([c.audit_put(item["requestId"], f"signing_failed_{role}", role, c.now_utc(),
                                hint=result.get("hint"))])
        return {"state": "failed", "hint": result.get("hint")}
    try:
        record(item, role, {**result["signer"], "method": order["sessions"][role].get("method") or "bankid"},
               result.get("evidence") or {}, ip, order)
    except c.InvalidState:
        # The provider's callback recorded it a moment earlier (same signature).
        fresh = c.load(item["locationId"], item["requestId"])
        if ((fresh.get("signing") or {}).get("signatures") or {}).get(role):
            return {"state": "signed"}
        raise
    return {"state": "signed"}


def accept(item, signer, ip, user_agent):
    """Simple acceptance by the customer (C8): name (+ role and authority for
    a company), the exact PDF hash, time, IP and user agent. Customer first:
    the restaurant still signs, so a provider whose document needs every
    party in order (Scrive: party 1 never signed) gets a new restaurant-only
    order for the same PDF; simulator and direct BankID sign per role."""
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
    if customer_first(item) and order.get("provider") == "scrive":
        pdf = _signed_pdf(s)
        restaurant = next((p for p in order.get("parties") or [] if p.get("role") == RESTAURANT), {})
        offer = {"version": int(s["offerVersion"]), "summary": order.get("summary") or "",
                 "validUntil": item.get("validUntil"), "signingCloses": item.get("countersignBy")}
        replacement = signing.create_order(item, offer, pdf, [
            {"role": RESTAURANT, "name": restaurant.get("name"), "email": restaurant.get("email"),
             "returnUrl": restaurant_return_url(item)}], callback_url(item, order))
        try:
            record(item, CUSTOMER, {**signer, "method": "simple_acceptance"}, evidence, ip, replacement,
                   provider_seal=False)
        except Exception:
            signing.cancel(replacement)
            raise
        signing.cancel(order)  # only now: the restaurant-only order replaced it
        return
    signing.cancel(order)  # the provider's customer step is no longer needed
    # Legacy: the provider's document is now canceled: it never seals, so nothing to wait for.
    # Customer first (simulator, direct BankID): the restaurant signs on the same order next.
    record(item, CUSTOMER, {**signer, "method": "simple_acceptance"}, evidence, ip, order,
           provider_seal=False)


def record(item, role, signer, evidence, ip, order, provider_seal=True):
    """Stores one party's signature: evidence first, then the head item
    conditionally on status + version. The second party's signature
    completes it (binding, locked evidence package); the first one's
    evidence waits unlocked under offers/."""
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
                sets.append("notice = :n")
                values[":n"] = c.notice(c.N_OFFER_SENT, now, version=version)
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
    pdf = _signed_pdf(s)  # before anything is locked
    own = [prefix + name for name in evidence]
    entry = _entry(signer, now, own)
    signatures = {**(s.get("signatures") or {}), role: entry}
    signed_key, signed_version, signatures, sealed = _finalize(item, s, signatures, prefix, pdf, provider_seal,
                                                                order=order, evidence=evidence)
    customer = signatures[CUSTOMER]
    signature = {**{k: customer.get(k) for k in ("name", "personalNumberMasked", "role", "method", "evidenceKey")},
                 "signedAt": customer["signedAt"], "documentHash": (item.get("offer") or {}).get("documentHash"),
                 "pdfSha256": s["pdfSha256"], "provider": order.get("provider"), "signedPdfKey": signed_key}
    sets = ["signing.signatures = :sigs", "signing.#o = :o", "updatedAt = :now", "signature = :sig",
            "signedAt = :now", "signedOfferVersion = :v", "notice = :n", "signedPdfKey = :pdf",
            "signedPdfVersionId = :pv"]
    values = {":sigs": signatures, ":o": order, ":now": c.iso(now),
              ":sig": {k: v for k, v in signature.items() if v is not None}, ":v": version,
              ":n": c.notice(c.N_SIGNED, now), ":pdf": signed_key, ":pv": signed_version or "-"}
    if role == RESTAURANT:
        sets.append("restaurantSignedAt = :now")
    if cf and item.get("customerType") == c.PRIVATE:
        sets.append("payBy = :payBy")  # S4: online payment by the day before Leverans
        values[":payBy"] = c.pay_by(local_today(s, now), item.get("deliveryDate"))
    if sealed == "pending":
        sets.append("signing.sealPending = :true")
        values[":true"] = True
    elif sealed:
        sets += ["sealedPdfKey = :sk", "sealedPdfVersionId = :sv"]
        values.update({":sk": sealed[0], ":sv": sealed[1] or "-"})
    audit = c.audit_put(item["requestId"], "signed_restaurant" if role == RESTAURANT else "signed", role, now,
                        version=version, pdfSha256=s["pdfSha256"], ip=ip, method=signer.get("method"),
                        evidence=own[0] if own else None)
    c.transact([c.head_update(item, to_status=c.SIGNED, sets=sets, values=values, names=names), audit])


def _entry(signer, now, keys):
    return {k: v for k, v in {**signer, "signedAt": c.iso(now), "evidenceKey": keys[0] if keys else None}.items()
            if v is not None}


def _pending_name(key):
    """offers/<rid>/v0001-restaurant-bankid.json -> restaurant-bankid.json"""
    return key.rsplit("/", 1)[1].split("-", 1)[1]


def _finalize(item, s, signatures, prefix, pdf, provider_seal=True, *, order=None, evidence=None):
    """The evidence package once the contract is binding: the signed PDF (a
    locked copy of the version the parties signed), the second party's
    evidence, the first party's evidence moved in from offers/ (either
    role: legacy keeps the restaurant's there, customer first the
    customer's), the provider's own evidence, and a manifest of hashes.
    -> (pdf key, its version id, signatures, sealed): sealed is (key,
    version id) of the provider's sealed PDF, "pending" or None."""
    files = {"offer.pdf": pdf, **(evidence or {})}
    sealed = None
    try:
        provider_files = signing.fetch_evidence(order or s["order"]) if provider_seal else {}
    except signing.EvidenceNotReady:
        provider_files, sealed = {}, "pending"
    files.update(provider_files)
    for role in (RESTAURANT, CUSTOMER):
        entry = dict(signatures.get(role) or {})
        if entry.get("evidenceKey") and "/offers/" in entry["evidenceKey"]:
            name = _pending_name(entry["evidenceKey"])
            files[name] = _read(entry["evidenceKey"])
            signatures = {**signatures, role: {**entry, "evidenceKey": prefix + name}}
    pdf_version = None
    for name, body in files.items():
        version = put_locked(prefix + name, body,
                             "application/pdf" if name.endswith(".pdf") else "application/json")
        pdf_version = version if name == "offer.pdf" else pdf_version
        if name in provider_files and name.endswith(".pdf"):
            sealed = (prefix + name, version)
    manifest = {"requestId": item["requestId"], "offerVersion": int(s["offerVersion"]), "pdfSha256": s["pdfSha256"],
                "signOrder": s.get("signOrder") or c.RESTAURANT_FIRST,
                "files": {name: hashlib.sha256(body).hexdigest() for name, body in files.items()},
                "signatures": signatures, "createdAt": c.iso(c.now_utc())}
    put_locked(prefix + "manifest.json", json.dumps(manifest, ensure_ascii=False, default=str).encode("utf-8"),
               "application/json")
    return prefix + "offer.pdf", pdf_version, signatures, sealed


def store_sealed(item):
    """Adds the provider's sealed PDF to a signed request's locked package
    (raises EvidenceNotReady while the provider is still sealing)."""
    s = item["signing"]
    files = signing.fetch_evidence(s["order"])
    prefix = signed_prefix(item, s["offerVersion"])
    sealed = None
    for name, body in files.items():
        version = put_locked(prefix + name, body, "application/pdf" if name.endswith(".pdf") else "application/json")
        sealed = (prefix + name, version) if name.endswith(".pdf") else sealed
    now = c.now_utc()
    put_locked(prefix + "manifest-sealed.json", json.dumps({
        "requestId": item["requestId"], "offerVersion": int(s["offerVersion"]),
        "files": {name: hashlib.sha256(body).hexdigest() for name, body in files.items()},
        "createdAt": c.iso(now)}).encode("utf-8"), "application/json")
    sets, values = ["updatedAt = :now"], {":now": c.iso(now)}
    if sealed:
        sets += ["sealedPdfKey = :sk", "sealedPdfVersionId = :sv"]
        values.update({":sk": sealed[0], ":sv": sealed[1] or "-"})
    try:
        c.dynamo.table(c.requests_table()).update_item(
            Key=c.request_key(item["locationId"], item["requestId"]),
            UpdateExpression=f"SET {', '.join(sets)} REMOVE signing.sealPending",
            ConditionExpression="signing.sealPending = :true AND signing.offerVersion = :v",
            ExpressionAttributeValues={**values, ":true": True, ":v": int(s["offerVersion"])})
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        return  # stored by a concurrent callback
    c.transact([c.audit_put(item["requestId"], "sealed", "provider", now, version=int(s["offerVersion"]),
                            sealedPdfKey=sealed[0] if sealed else None)])


def _clear_seal_pending(item):
    try:
        c.dynamo.table(c.requests_table()).update_item(
            Key=c.request_key(item["locationId"], item["requestId"]),
            UpdateExpression="SET updatedAt = :now REMOVE signing.sealPending",
            ConditionExpression="signing.sealPending = :true",
            ExpressionAttributeValues={":now": c.iso(c.now_utc()), ":true": True})
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise


def apply_status(item):
    """Webhook: re-reads the order from the provider and records each party
    that has signed there but not here, in signing order (the order's
    parties list it: customer first for customer-first versions); then stores the
    provider's sealed PDF if it was not ready when the contract became
    binding (raises EvidenceNotReady while it still is not)."""
    if (item.get("signing") or {}).get("sealPending"):
        if (item.get("signature") or {}).get("method") == "simple_acceptance" and not customer_first(item):
            # Legacy: set before simple acceptance skipped the seal: none will come. (Customer
            # first: the restaurant completes on a provider order that does seal.)
            _clear_seal_pending(item)
            return []
        store_sealed(item)
        return ["sealed"]
    s = _current(item)
    state = signing.status(s["order"])
    done = []
    for party in state["parties"]:
        if party.get("signedAt") and not (s.get("signatures") or {}).get(party["role"]):
            result, order = signing.collect(s["order"], party["role"])
            if result["state"] != "signed":
                break
            record(item, party["role"], {**(result.get("signer") or {}), "method": party.get("method") or "provider"},
                   result.get("evidence") or {}, None, order)
            done.append(party["role"])
            item = c.load(item["locationId"], item["requestId"])
            if (item.get("signing") or {}).get("sealPending"):
                raise signing.EvidenceNotReady("sealing")  # recorded; the provider's retry stores the seal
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
    if doc_id == "signed":  # the provider's sealed PDF when there is one, else our locked copy
        key, version = ((item.get("sealedPdfKey"), item.get("sealedPdfVersionId")) if item.get("sealedPdfKey")
                        else (item.get("signedPdfKey"), item.get("signedPdfVersionId")))
        return key, version if version and version != "-" else None
    if doc_id == "signature":
        return (item.get("signature") or {}).get("evidenceKey"), None
    return None, None
