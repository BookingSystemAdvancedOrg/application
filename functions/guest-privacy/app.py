"""guest-privacy

TRIGGER:
    API Gateway -- Auth: JWT (owner only)
    GET    /privacy/notice                  the saved privacy notice (or the
                                            filled template) + the template
    PUT    /privacy/notice                  {body} save a new version
    DELETE /privacy/notice                  back to the template
    GET    /privacy/consents?email=&phone=  one guest's consent state and
                                            history (newest first)
    POST   /privacy/consents/withdraw       {email?, phone?, channels}
                                            withdraw on the guest's behalf
    GET    /privacy/guests?email=&phone=    everything stored about one guest
                                            (JSON export, GDPR art. 15/20)
    POST   /privacy/guests/erase            {email?, phone?} erase one guest
                                            (GDPR art. 17)

PURPOSE:
    The restaurant (controller) edits the privacy notice its guests see
    (shared/privacy_notice.py) and handles a guest who asks, by phone or in
    person, to stop getting offers. A withdrawal is a new record in the
    consent log (shared/consent.py), never an overwrite, and it affects
    marketing only: booking and order messages go out as before. The
    subscriber list is updated in the same step so no campaign reaches the
    guest. Not behind the "marketing" feature: a restaurant that turned
    marketing off must still be able to answer a guest.

    Export and erasure cover the marketing subscriber and welcome-offer
    rows, the consent log, and the guest's bookings, orders, catering
    requests and card receipts left from before 2026-11-13 in every location
    of the restaurant. Erasure:
      * consent: a withdrawal (source "erasure", by subject: the address is
        not written again) on every channel with records, then at once
        what data-retention does after a withdrawal: the records holding
        the address are deleted and a bare suppression record (no address,
        TTL) is kept. Without DeleteItem on the log the withdrawal stays and
        data-retention collapses it at its next run
      * subscriber row and the welcome-offer address/code rows: deleted
        (a code reserved by a checkout or redeemed stays: it holds no address);
        a bounced/complained subscriber row loses the address but keeps the
        hashed block, like data-retention does
      * bookings, orders, catering requests: anonymised with the retention
        rules (shared/retention.anonymise_update): receipt fields and company
        invoice details stay (bokföringslagen); a catering signature keeps
        its method, time, hashes and evidence key, not the guest's name or
        masked personal number, and the signing order keeps only its reference
      * catering offer documents in the history (OFFER#vNNNN): the guest's
        name, e-mail and a private guest's delivery address removed
        (offerRecordsAnonymised; the request gets offersAnonymisedAt). Needs
        UpdateItem on the history table; without it data-retention's next
        run does it
      * catering signature evidence: the binding contract's locked package
        in the documents bucket (signed/: the guest's BankID evidence with
        name and personal number, the manifest, the signed PDF) is kept
        until its Object Lock ends (contract and bookkeeping, BFL 7 kap. 2 §).
        The row records it (privacyErasure {at, legalBasis, kept}) and the
        answer lists it (keptEvidence). The unlocked files under offers/
        (offer PDFs, a first signature's evidence of an offer never made
        binding, the unlocked copies of a binding contract's evidence that
        stay there until the 13-month lifecycle rule: signing.pendingEvidenceKept)
        are deleted, every version, when CATERING_DOCUMENTS_BUCKET_NAME is set
        (documentsDeleted); the PDF of a signed version stays, and so does a
        file still under an Object Lock (documentsLocked)
      * the Stripe Customer a card guarantee made (name, e-mail, phone, saved
        card on the restaurant's account): deleted before the booking is
        anonymised (stripeCustomersDeleted). While the fee is open (running,
        failed and chargeable again, being refunded, disputed) the booking
        and its card stay, listed in "kept" with reason fee_open. When Stripe
        does not answer (stripe_unavailable) or says no (stripe_refused) the
        booking stays too, so erasing again finds it and finishes
      * still in progress (a coming booking, a guest at the table, an open
        order, a catering request not yet delivered or closed) is kept and
        listed as "kept": the restaurant cancels it first, then erases again

    Feature data (guest register, reviews, gift cards, queue, tickets, phone
    calls) is asked for through the privacy.export / privacy.erase hooks
    (shared/feature_hooks.py): the export gets `features: {<feature-id>:
    items}`, the erasure their counts, and what a feature still needs
    (keptItems) joins "kept". The hooks get the ids of the guest's bookings
    (the phone assistant finds the call that made one), so an erasure asks
    them before it anonymises the bookings: a repeat still finds them. A
    failing feature makes the whole call 503; erasure is safe to repeat.

    Logs carry the tenant id and counts only, never the guest's address.

ENV_VARS:
    ENVIRONMENT, TENANT_TABLE_NAME, LOCATION_TABLE_NAME, LOCATION_ID_INDEX_NAME,
    USER_TABLE_NAME, CONSENT_TABLE_NAME, MARKETING_TABLE_NAME (optional),
    RESERVATION_TABLE_NAME, ORDER_TABLE_NAME, CATERING_TABLE_NAME,
    CATERING_REQUEST_HISTORY_TABLE_NAME (export: the guest's signing events),
    CATERING_DOCUMENTS_BUCKET_NAME (optional: erasure deletes unlocked offer files),
    STRIPE_SECRET_ARN, STRIPE_API_VERSION (erasure: the guest's Stripe Customer)

AWS RESOURCE ACCESS:
    GetItem/UpdateItem on the tenant table (PROFILE); Query/PutItem/
    DeleteItem on the consent table (DeleteItem: erasure only); GetItem/UpdateItem/DeleteItem/Query on the marketing
    table; Query on the location table (own partition); Query/UpdateItem on
    the reservation, order and catering-requests tables; Query on the
    catering-request-history table (export; erasure also UpdateItem on its
    OFFER# rows, see above); with the documents bucket:
    s3:ListBucketVersions (prefix */offers/*), s3:DeleteObjectVersion and
    s3:GetObjectRetention on */offers/* (never signed/, which is locked);
    secretsmanager:GetSecretValue on the platform Stripe key (erasure).
"""

import json
import logging
import os
from datetime import datetime, timedelta, timezone

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import BotoCoreError, ClientError

from shared import catering, consent, departure, dynamo, feature_hooks, guarantee, http, marketing, orders
from shared import privacy_notice, retention
from shared import tenant
from shared import marketing_offer as offer
from shared import reservations as r
from shared import stripe_client as stripe
from shared import super_access

logger = logging.getLogger()
logger.setLevel(logging.INFO)

_NOTICE = "/privacy/notice"
_CONSENTS = "/privacy/consents"
_WITHDRAW = "/privacy/consents/withdraw"
_GUESTS = "/privacy/guests"
_ERASE = "/privacy/guests/erase"

# (kind, table env, SK prefix, export key) of the guest rows per location.
_GUEST_ROWS = (("booking", "RESERVATION_TABLE_NAME", "RESERVATION#", "bookings"),
               ("order", "ORDER_TABLE_NAME", "ORDER#", "orders"),
               ("catering", "CATERING_TABLE_NAME", "REQUEST#", "cateringRequests"),
               ("card", "ORDER_TABLE_NAME", "CARD#", "cardPayments"))
_CATERING_IN_PROGRESS = (catering.REQUESTED, catering.OFFER_SENT, catering.CUSTOMER_SIGNED,
                         catering.CHANGE_REQUESTED, catering.SIGNED, catering.CONFIRMED)

# One Stripe call, and the time left for everything after the last one.
_STRIPE_SECONDS = 5
_FINISH_SECONDS = 4
_KEPT_FIELDS = ("kind", "locationId", "status", "date", "id")


def _notice(ctx, method, event):
    row = tenant.get_tenant(ctx.tenant_id, fresh=True) or ctx.tenant
    if method == "GET":
        return http.respond(200, {"notice": privacy_notice.public(row), "template": privacy_notice.template(row)})
    key = {"PK": tenant.tenant_pk(ctx.tenant_id), "SK": "PROFILE"}
    table = dynamo.table(os.environ["TENANT_TABLE_NAME"])
    if method == "DELETE":
        table.update_item(Key=key, UpdateExpression="REMOVE privacyNotice",
                          ConditionExpression="attribute_exists(PK)")
        tenant.invalidate(ctx.tenant_id)
        logger.info(json.dumps({"privacyNotice": "reset", "tenantId": ctx.tenant_id}))
        return http.respond(200, {"notice": privacy_notice.public({**row, "privacyNotice": None})})
    body = privacy_notice.validate(http.body(event, allowed={"body"}).get("body"))
    previous = row.get("privacyNotice") if isinstance(row.get("privacyNotice"), dict) else {}
    version = int(previous.get("version") or 0) + 1
    saved = {"body": body, "version": version, "updatedAt": consent.now_iso(), "updatedBy": ctx.sub}
    table.update_item(Key=key, UpdateExpression="SET privacyNotice = :p", ConditionExpression="attribute_exists(PK)",
                      ExpressionAttributeValues={":p": saved})
    tenant.invalidate(ctx.tenant_id)
    logger.info(json.dumps({"privacyNotice": "saved", "tenantId": ctx.tenant_id, "version": version}))
    return http.respond(200, {"notice": privacy_notice.public({**row, "privacyNotice": saved})})


def _guest(raw_email, raw_phone):
    """(email, phone) normalised; at least one is required."""
    email = raw_email.strip().lower() if isinstance(raw_email, str) and raw_email.strip() else None
    if email and not marketing.valid_email(email):
        raise ValueError("email is invalid")
    phone = r.normalize_phone(raw_phone) if isinstance(raw_phone, str) and raw_phone.strip() else None
    if not email and not phone:
        raise ValueError("email or phone is required")
    return email, phone


def _view(record):
    keep = ("at", "action", "channel", "source", "text", "textVersion", "locationId", "ref")
    out = {k: record.get(k) for k in keep if record.get(k) is not None}
    actor = record.get("actor")
    out["by"] = "guest" if actor in (None, "guest") else ("system" if actor == "ses" else "restaurant")
    return out


def _lookup(ctx, table, email, phone):
    result = {}
    for channel, identifier in ((consent.EMAIL, email), (consent.SMS, phone)):
        if not identifier:
            continue
        sid = consent.subject(ctx.tenant_id, channel, identifier)
        history = consent.history(table, ctx.tenant_id, sid)
        state = "none" if not history else ("granted" if history[0].get("action") == consent.GRANT else "withdrawn")
        result[channel] = {"state": state, "history": [_view(h) for h in history]}
    return result


def _consents(ctx, method, path, event):
    name = consent.table_name()
    if not name:
        return http.error(503, "consent log unavailable")
    table = dynamo.table(name)
    if method == "GET" and path == _CONSENTS:
        q = http.query(event)
        email, phone = _guest(q.get("email"), q.get("phone"))
        return http.respond(200, _lookup(ctx, table, email, phone))
    data = http.body(event, allowed={"email", "phone", "channels"})
    email, phone = _guest(data.get("email"), data.get("phone"))
    channels = data.get("channels")
    if not isinstance(channels, list) or not channels or any(c not in consent.CHANNELS for c in channels):
        raise ValueError("channels must be a non-empty list of email/sms")
    withdrawn = []
    for channel in consent.CHANNELS:
        identifier = email if channel == consent.EMAIL else phone
        if channel not in channels or not identifier:
            continue
        # The subscriber list follows even without a grant on record (a
        # subscriber from before the consent log): no campaign reaches them.
        if channel == consent.EMAIL and os.environ.get("MARKETING_TABLE_NAME"):
            _unsubscribe(ctx.tenant_id, email)
        if consent.state(table, ctx.tenant_id, channel, identifier) != "granted":
            continue  # nothing to withdraw: no record is added
        consent.withdraw(table, tenant_id=ctx.tenant_id, channel=channel, identifier=identifier, source="admin",
                         actor=ctx.sub)
        withdrawn.append(channel)
    logger.info(json.dumps({"consent": "withdrawn_by_restaurant", "tenantId": ctx.tenant_id, "channels": withdrawn}))
    return http.respond(200, {"withdrawn": withdrawn, **_lookup(ctx, table, email, phone)})


def _unsubscribe(tenant_id, email):
    try:
        dynamo.table(os.environ["MARKETING_TABLE_NAME"]).update_item(
            Key=marketing.sub_key(tenant_id, marketing.subscriber_id(tenant_id, email)),
            UpdateExpression="SET #st = :u, unsubscribedAt = :now, unsubscribedVia = :via",
            ConditionExpression="#st IN (:s, :p)", ExpressionAttributeNames={"#st": "status"},
            ExpressionAttributeValues={":u": "unsubscribed", ":s": "subscribed", ":p": "pending",
                                       ":now": marketing.now_iso(), ":via": "restaurant"})
    except ClientError as exc:
        if not dynamo.conditional_failed(exc):
            raise


# --- export and erasure ----------------------------------------------------------------

def _plain(value):
    """DynamoDB values -> JSON (string sets become sorted lists)."""
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


_CARD_LINK_EXPORTED = ("expiresAt", "partySize", "sends", "textedAt", "doneAt")


def _export_view(item):
    """A stored row without keys, hashes, expiry and the card links'
    bearer secrets (url, code, Stripe sessions, earlier links)."""
    view = {k: _plain(v) for k, v in item.items()
            if k not in ("PK", "SK", "ttl", marketing.MOVED_FROM) and not k.endswith("Hash")}
    if isinstance(view.get("guaranteeLink"), dict):
        view["guaranteeLink"] = {k: v for k, v in view["guaranteeLink"].items() if k != "url"}
    if isinstance(view.get("cardLink"), dict):
        view["cardLink"] = {k: v for k, v in view["cardLink"].items() if k in _CARD_LINK_EXPORTED}
    return view


_GUEST_EVENT_FIELDS = ("action", "at", "ip", "method", "version", "pdfSha256")


_CATERING_PRICE_FIELDS = (*catering.PRICE_FIELDS, "discount")  # D4: the guest sees totals only
_CATERING_INTERNAL = ("draft",)  # the restaurant's unsent working copy is not the guest's data


def _no_prices(value):
    """The export goes to the guest: no per-dish price, subtotal or discount amount anywhere (D4)."""
    if isinstance(value, dict):
        return {k: _no_prices(v) for k, v in value.items() if k not in _CATERING_PRICE_FIELDS}
    if isinstance(value, list):
        return [_no_prices(v) for v in value]
    return value


def _catering_export(item):
    """A catering request as staff see it (signature: name, masked personal
    number, signedAt; no provider state or evidence keys), without per-dish
    prices (D4: the restaurant hands the export to the guest) and without the
    unsent draft, plus the guest's own events from the history (signing with
    IP and method)."""
    view = _no_prices({k: v for k, v in _export_view(catering.staff_view(item)).items()
                       if k not in _CATERING_INTERNAL})
    view["signatureEvidence"] = _signature_evidence(item)
    request_id = item.get("requestId")
    if request_id and os.environ.get("CATERING_REQUEST_HISTORY_TABLE_NAME"):
        view["events"] = [{k: _plain(e[k]) for k in _GUEST_EVENT_FIELDS if e.get(k) is not None}
                          for e in catering.history(request_id) if e.get("by") in ("guest", "customer")]
    return view


# What the guest's signature evidence file holds, per signing method (GDPR art. 15).
_BANKID_CONTENTS = ["namn", "personnummer", "IP-adress och enhet", "den signerade texten", "BankID-signatur",
                    "OCSP-svar"]
_EVIDENCE_CONTENTS = {"bankid": _BANKID_CONTENTS, "simulator": _BANKID_CONTENTS,
                      "simple_acceptance": ["namn", "roll", "IP-adress", "webbläsare", "den godkända texten"]}
CONTRACT_BASIS = "avtal och bokföringslagen 7 kap. 2 §"


def _signature_evidence(item):
    """The guest's own signature evidence in the documents bucket: the file,
    what it holds, whether it is locked and until when, the legal basis.
    Never its contents: the full personal number stays in the locked file."""
    s = item.get("signing") or {}
    entry = (s.get("signatures") or {}).get("customer") or {}
    sig = item.get("signature") or {}
    key = entry.get("evidenceKey") or sig.get("evidenceKey")
    if not key:
        return []
    method = entry.get("method") or sig.get("method")
    out = {"file": str(key).rsplit("/", 1)[-1], "method": method,
           "signedAt": entry.get("signedAt") or sig.get("signedAt"),
           "contains": _EVIDENCE_CONTENTS.get(method, ["namn", "IP-adress", "underskriftsbevis"])}
    if "/signed/" in str(key):
        pdf = str(item.get("signedPdfKey") or "").rsplit("/", 1)[-1]
        out.update({"locked": True, "alsoIn": [f for f in ("manifest.json", pdf) if f], "legalBasis": CONTRACT_BASIS})
        if s.get("lockedUntil"):
            out["lockedUntil"] = s["lockedUntil"]
    else:
        out["locked"] = False  # the first signature of an offer never made binding: erased with the offer files
        return [out]
    # Binding: the unlocked copy under offers/ (written before the contract was binding)
    # stays until the offer files' lifecycle rule (13 months) or an erasure removes it.
    kept = [k for k in (s.get("pendingEvidenceKept") or []) if _pending_role(k) == "customer"]
    return [out] + [{"file": str(k).rsplit("/", 1)[-1], "method": method, "signedAt": out["signedAt"],
                     "contains": out["contains"], "locked": False, "copyOf": out["file"]} for k in kept]


def _pending_role(key):
    """offers/<rid>/v0001-customer-bankid.json -> customer"""
    return str(key).rsplit("/", 1)[-1].split("-", 2)[1] if "-" in str(key).rsplit("/", 1)[-1] else None


def _erasure_note(evidence, now):
    """privacyErasure on the row: what the erasure kept and why."""
    locked = [e for e in evidence if e.get("locked")]
    if not locked:
        return None
    return {"at": now, "legalBasis": CONTRACT_BASIS,
            "kept": [{k: e[k] for k in ("file", "alsoIn", "lockedUntil") if e.get(k)} for e in locked]}


def _offer_files_bucket():
    """The documents bucket, when this function may erase unlocked offer
    files there (CATERING_DOCUMENTS_BUCKET_NAME with ListBucketVersions,
    DeleteObjectVersion and GetObjectRetention on */offers/*); else None and
    S3 is left alone."""
    return os.environ.get("CATERING_DOCUMENTS_BUCKET_NAME") or None


def _is_locked(s3, bucket, error):
    """Whether an AccessDenied of DeleteObjects is an Object Lock: S3 says so
    in its text, else the version's own retention is asked, so that a changed
    text never stops an erasure for good."""
    if "object lock" in str(error.get("Message")).lower():
        return True
    if not error.get("VersionId"):
        return False
    try:
        lock = s3.get_object_retention(Bucket=bucket, Key=error["Key"], VersionId=error["VersionId"])["Retention"]
    except ClientError:
        return False  # no retention, or not readable: the denial was something else
    until = lock.get("RetainUntilDate")
    return until is not None and until > datetime.now(timezone.utc)


def _delete_offer_files(tenant_id, item):
    """Every version of the request's files under offers/ (offer PDFs and the
    pending evidence of a first signature: unlocked, no legal value), except
    the PDF of a signed version, which is kept like the locked package. A
    file with an Object Lock (offers from before the locks were set per
    file) cannot go before its lock ends: it stays and is counted.
    -> (versions deleted, versions still locked)."""
    bucket = _offer_files_bucket()
    if not bucket:
        return 0, 0
    keep = (item.get("signing") or {}).get("pdfKey") if item.get("signedOfferVersion") else None
    s3 = boto3.client("s3")
    prefix = f"{tenant_id}/offers/{item['requestId']}/"
    gone = []
    for page in s3.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=prefix):
        for entry in (page.get("Versions") or []) + (page.get("DeleteMarkers") or []):
            if entry["Key"] != keep:
                gone.append({"Key": entry["Key"], "VersionId": entry["VersionId"]})
    locked = 0
    for start in range(0, len(gone), 1000):
        answer = s3.delete_objects(Bucket=bucket, Delete={"Objects": gone[start:start + 1000], "Quiet": True})
        # S3 answers 200 and lists what it did not delete.
        for error in answer.get("Errors") or []:
            if error.get("Code") != "AccessDenied" or not _is_locked(s3, bucket, error):
                raise ClientError({"Error": {"Code": error.get("Code") or "Unknown",
                                             "Message": "an offer file was not deleted"}}, "DeleteObjects")
            locked += 1
    if locked:
        logger.warning(json.dumps({"guestData": "offerFilesLocked", "tenantId": tenant_id, "files": locked}))
    return len(gone) - locked, locked


def _anonymise_offers(table_name, item, now):
    """The request's history loses the guest's name, e-mail, (private guest)
    delivery address and own messages, as data-retention does
    (retention.history_row_anonymise_update); then the request records it
    (offersAnonymisedAt, guestTextAnonymisedAt). Needs UpdateItem on the history table. Today
    the table's resource policy (DenyHistoryMutation) denies it to every
    principal, data-retention too, so the rows stay as they are until the
    policy exempts both roles (docs/privacy.md section 7).
    -> offer rows changed."""
    history = os.environ.get("CATERING_REQUEST_HISTORY_TABLE_NAME")
    request_id = item.get("requestId")
    if not history or not request_id:
        return 0
    table = dynamo.table(history)
    changed = 0
    try:
        request = {"KeyConditionExpression": Key("PK").eq(f"REQUEST#{request_id}")}
        while True:
            page = table.query(**request)
            for row in page.get("Items") or []:
                update = retention.history_row_anonymise_update(row, item, now)
                if not update:
                    continue
                expr, names, values = update
                table.update_item(Key={"PK": row["PK"], "SK": row["SK"]}, UpdateExpression=expr,
                                  ExpressionAttributeNames=names, ExpressionAttributeValues=values)
                changed += row["SK"].startswith("OFFER#")
            if "LastEvaluatedKey" not in page:
                break
            request["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in ("AccessDeniedException", "AccessDenied"):
            raise
        logger.warning(json.dumps({"guestData": "offerRecordsLeftForRetention", "tenantId": item.get("tenantId")}))
        return changed
    try:
        dynamo.table(table_name).update_item(
            Key={"PK": item["PK"], "SK": item["SK"]}, UpdateExpression=retention.CATERING_HISTORY_DONE,
            ConditionExpression="attribute_exists(#pk)",
            ExpressionAttributeNames={"#oa": "offersAnonymisedAt", "#gt": "guestTextAnonymisedAt", "#pk": "PK"},
            ExpressionAttributeValues={":oa": now})
    except ClientError as exc:
        if not consent.conditional_failed(exc):
            raise
    return changed


def _matches(item, email, phone):
    stored_email = item.get("customerEmail") or item.get("receiptEmail")
    if email and isinstance(stored_email, str) and stored_email.strip().lower() == email:
        return True
    return bool(phone and item.get("customerPhone") == phone)


def _location_ids(tenant_id):
    """The restaurant's locations, deleted ones too (DELETEDLOCATION# markers):
    their guest data is still stored."""
    for location in tenant.list_locations(tenant_id):
        yield location.get("locationId") or str(location.get("SK", "")).removeprefix("LOCATION#")
    table = dynamo.table(os.environ["LOCATION_TABLE_NAME"])
    request = {"KeyConditionExpression": Key("PK").eq(tenant.tenant_pk(tenant_id))
               & Key("SK").begins_with("DELETEDLOCATION#"), "ConsistentRead": True}
    while True:
        page = table.query(**request)
        for row in page.get("Items") or []:
            yield str(row["SK"]).removeprefix("DELETEDLOCATION#")
        if "LastEvaluatedKey" not in page:
            return
        request["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _guest_rows(ctx, email, phone):
    """(kind, table name, item) of every booking, order and catering request
    of the guest in the restaurant's locations."""
    # shortcut: reads each location's whole partition (no index by contact), fine for rare owner requests;
    # add a GSI on a hashed contact if a location's history grows past what 28 s can read.
    for location_id in _location_ids(ctx.tenant_id):
        for kind, env, prefix, _ in _GUEST_ROWS:
            name = os.environ.get(env)
            if not name:
                continue
            table = dynamo.table(name)
            request = {"KeyConditionExpression": Key("PK").eq(f"LOCATION#{location_id}")
                       & Key("SK").begins_with(prefix)}
            while True:
                page = table.query(**request)
                for item in page.get("Items") or []:
                    if _matches(item, email, phone):
                        yield kind, name, {**item, "locationId": item.get("locationId") or location_id}
                if "LastEvaluatedKey" not in page:
                    break
                request["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _marketing_rows(tenant_id, email):
    """(subscriber row, welcome-offer address row, code row), None where absent."""
    if not email or not os.environ.get("MARKETING_TABLE_NAME"):
        return None, None, None
    table = dynamo.table(os.environ["MARKETING_TABLE_NAME"])
    sub = table.get_item(Key=marketing.sub_key(tenant_id, marketing.subscriber_id(tenant_id, email)),
                         ConsistentRead=True).get("Item")
    address = table.get_item(Key=offer.email_key(tenant_id, offer.owner_key(tenant_id, email)),
                             ConsistentRead=True).get("Item")
    code = None
    if address and address.get("code"):
        code = table.get_item(Key=offer.code_key(tenant_id, address["code"]), ConsistentRead=True).get("Item")
    return sub, address, code


def _campaign_codes(tenant_id, email):
    """The codes campaigns mailed to this address (their ownerKey is a hash of
    it). Reads the tenant's code partition, filtered: rare, owner-triggered."""
    if not email or not os.environ.get("MARKETING_TABLE_NAME"):
        return []
    table = dynamo.table(os.environ["MARKETING_TABLE_NAME"])
    request = {"KeyConditionExpression": Key("PK").eq(offer.code_pk(tenant_id)) & Key("SK").begins_with("CODE#"),
               "FilterExpression": Attr("ownerKey").eq(offer.owner_key(tenant_id, email))
               & Attr("campaignId").exists(), "ConsistentRead": True}
    found = []
    while True:
        page = table.query(**request)
        found.extend(page.get("Items") or [])
        if "LastEvaluatedKey" not in page:
            return found
        request["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _hook(ctx, name, email, phone, rows):
    """privacy.export / privacy.erase on every deployed feature, with the ids
    of the guest's bookings among `rows`. A failure or a refusal raises
    HookFailed (the caller answers 503)."""
    subjects = {c: consent.subject(ctx.tenant_id, c, i) for c, i in ((consent.EMAIL, email), (consent.SMS, phone))
                if i}
    payload = {"tenantId": ctx.tenant_id, "subjects": subjects}
    payload.update({k: v for k, v in (("email", email), ("phone", phone)) if v})
    booked = [item["reservationId"] for kind, _, item in rows if kind == "booking" and item.get("reservationId")]
    if booked:
        payload["reservationIds"] = booked
    # Features on now or ever on are asked (a feature turned off may still
    # hold the guest's data); a tenant that never had one invokes nothing.
    results = feature_hooks.call(name, payload, targets=feature_hooks.targets_for(name, ctx.tenant, ever=True))
    for feature_id, answer in results.items():
        if not answer["ok"]:
            logger.error(json.dumps({"hook": name, "feature": feature_id, "code": answer.get("code")}))
            raise feature_hooks.HookFailed(feature_id)
    return results


def _export(ctx, email, phone):
    out = {"email": email, "phone": phone, "bookings": [], "orders": [], "cateringRequests": [], "cardPayments": []}
    name = consent.table_name()
    out["consents"] = _lookup(ctx, dynamo.table(name), email, phone) if name else {}
    sub, _, code = _marketing_rows(ctx.tenant_id, email)
    out["subscriber"] = _export_view(sub) if sub else None
    out["welcomeOfferCode"] = ({k: _plain(code.get(k)) for k in ("code", "percent", "status", "expiresAt",
                                                                "createdAt", "redeemedAt") if code.get(k) is not None}
                               if code else None)
    out["campaignCodes"] = [{k: _plain(c.get(k)) for k in ("code", "campaignId", "percent", "status", "expiresAt",
                                                          "createdAt", "redeemedAt") if c.get(k) is not None}
                            for c in _campaign_codes(ctx.tenant_id, email)]
    keys = {kind: key for kind, _, _, key in _GUEST_ROWS}
    rows = list(_guest_rows(ctx, email, phone))
    for kind, _, item in rows:
        out[keys[kind]].append(_catering_export(item) if kind == "catering" else _export_view(item))
    out["features"] = {f: a.get("items") or [] for f, a in _hook(ctx, "privacy.export", email, phone, rows).items()}
    out["exportedAt"] = consent.now_iso()
    logger.info(json.dumps({"guestData": "exported", "tenantId": ctx.tenant_id,
                            "rows": sum(len(out[k]) for k in keys.values()),
                            "featureItems": {f: len(v) for f, v in out["features"].items()}}))
    return out


def _in_progress(kind, item, today):
    if kind == "booking":
        if item.get("status") == r.ARRIVED and item.get("endsAt"):  # at the table now
            return r.parse_iso(item["endsAt"]) > r.now_utc() and not departure.has_left(item)
        return item.get("status") in r.ACTIVE and str(item.get("date") or "") >= today
    if kind == "order":
        # An abandoned checkout is stored for days (late Stripe events) but is over once it can't be paid.
        return item.get("status") in orders.OPEN_STATUSES or orders.awaiting_payment(item, orders.now_utc())
    if kind == "card":
        return False
    return item.get("status") in _CATERING_IN_PROGRESS


def _kept(kind, item, reason=None):
    out = {"kind": kind, "locationId": item["locationId"], "status": item.get("status"),
           "date": item.get("date") or item.get("deliveryDate"),
           "id": item.get("reservationId") or item.get("orderId") or item.get("requestId")}
    return {**out, "reason": reason} if reason else out


def _as_stored(table_name, item):
    """The booking as it is now (a Query: the role has no GetItem), or None."""
    found = dynamo.table(table_name).query(
        KeyConditionExpression=Key("PK").eq(item["PK"]) & Key("SK").eq(item["SK"]), ConsistentRead=True)["Items"]
    return {**found[0], "locationId": item["locationId"]} if found else None


class _Cards:
    """Deletes the Stripe Customers of the bookings an erasure anonymises. A
    Stripe that does not answer is not asked again in the same call."""

    def __init__(self, context):
        self.context = context
        self.down = False
        self.deleted = 0

    def _timeout(self):
        if self.context is None:
            return _STRIPE_SECONDS
        left = self.context.get_remaining_time_in_millis() / 1000 - _FINISH_SECONDS
        return min(_STRIPE_SECONDS, left) if left >= 1 else None

    def forget(self, item):
        """None when nothing of the booking is left in Stripe, else why the
        booking has to stay as it is."""
        if not item.get("stripeCustomerId") or not item.get("stripeAccountId"):
            return None
        try:
            if self.down or not (timeout := self._timeout()):
                return "stripe_unavailable"
            if guarantee.fee_disputed(item, timeout=timeout):
                return "fee_open"
            if not (timeout := self._timeout()):
                return "stripe_unavailable"
            outcome = guarantee.forget_customer(item, timeout=timeout)
        except stripe.StripeUnavailable:
            outcome = "StripeUnavailable"
        except stripe.StripeError:
            outcome = "StripeError"
        if outcome == "deleted":
            self.deleted += 1
            return None
        self.down = outcome == "StripeUnavailable"
        logger.warning(json.dumps({"guestData": "stripeCustomerKept", "tenantId": item.get("tenantId"),
                                   "reservationId": item.get("reservationId"), "reason": outcome}))
        return "stripe_unavailable" if self.down else "stripe_refused"


def _anonymise(name, kind, item, now, note=None):
    """False when it was already done, or a fee started since `item` was read."""
    expr, names, values = retention.anonymise_update(kind, item, now, note=note, also=guarantee.CARD_FIELDS)
    names["#pk"] = "PK"
    condition = "attribute_exists(#pk) AND attribute_not_exists(#a)"
    if kind == "booking":
        names["#pay"] = "payment"
        if "payment" in item:
            condition += " AND #pay = :seen"
            values[":seen"] = item["payment"]
        else:
            condition += " AND attribute_not_exists(#pay)"
    try:
        dynamo.table(name).update_item(
            Key={"PK": item["PK"], "SK": item["SK"]}, UpdateExpression=expr, ConditionExpression=condition,
            ExpressionAttributeNames=names, ExpressionAttributeValues=values)
        return True
    except ClientError as exc:
        if not consent.conditional_failed(exc):
            raise
        return False


def _delete_marketing(tenant_id, email):
    sub, address, code = _marketing_rows(tenant_id, email)
    table = dynamo.table(os.environ["MARKETING_TABLE_NAME"])
    deleted = 0
    if sub and sub.get("status") in retention.SUBSCRIBER_SUPPRESSED:
        # Bounced/complained: keep the hashed block (as data-retention does), drop the address.
        expr, names, values = retention.subscriber_strip_update(sub, consent.now_iso())
        try:
            table.update_item(Key={"PK": sub["PK"], "SK": sub["SK"]}, UpdateExpression=expr,
                              ConditionExpression="#s = :s", ExpressionAttributeNames=names,
                              ExpressionAttributeValues=values)
            deleted += 1
        except ClientError as exc:
            if not consent.conditional_failed(exc):
                raise
        sub = None
    for row in (sub, address):
        if row:
            table.delete_item(Key={"PK": row["PK"], "SK": row["SK"]})
            deleted += 1
    if code and code.get("status") not in ("reserved", "redeemed"):
        try:
            table.delete_item(Key={"PK": code["PK"], "SK": code["SK"]}, ConditionExpression="#s = :s",
                              ExpressionAttributeNames={"#s": "status"},
                              ExpressionAttributeValues={":s": code.get("status")})
            deleted += 1
        except ClientError as exc:
            if not consent.conditional_failed(exc):
                raise
    # Codes a campaign mailed to this address, and the rows that remember them.
    pointer_sid = marketing.subscriber_id(tenant_id, email)
    for campaign_code in _campaign_codes(tenant_id, email):
        if campaign_code.get("status") in ("reserved", "redeemed"):
            continue  # in use by an order, or evidence of a paid one
        try:
            table.delete_item(Key={"PK": campaign_code["PK"], "SK": campaign_code["SK"]}, ConditionExpression="#s = :s",
                              ExpressionAttributeNames={"#s": "status"},
                              ExpressionAttributeValues={":s": campaign_code.get("status")})
            deleted += 1
        except ClientError as exc:
            if not consent.conditional_failed(exc):
                raise
            continue
        table.delete_item(Key=offer.campaign_code_key(tenant_id, campaign_code["campaignId"], pointer_sid))
        deleted += 1
    return deleted


def _erase(ctx, email, phone, context=None):
    now = consent.now_iso()
    # A booking from yesterday (UTC) may still be today in Stockholm: one day of margin.
    today = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    result = {"consentWithdrawn": [], "marketingRowsDeleted": 0, "anonymised": 0, "kept": [], "keptEvidence": [],
              "documentsDeleted": 0, "documentsLocked": 0, "offerRecordsAnonymised": 0, "stripeCustomersDeleted": 0}
    name = consent.table_name()
    if name:
        table = dynamo.table(name)
        for channel, identifier in ((consent.EMAIL, email), (consent.SMS, phone)):
            sid = consent.subject(ctx.tenant_id, channel, identifier) if identifier else None
            latest = consent.history(table, ctx.tenant_id, sid, limit=1) if sid else []
            if not latest:
                continue
            result["consentWithdrawn"].append(channel)
            if latest[0].get("action") == consent.SUPPRESSED:
                continue  # already erased: only the bare suppression record is left
            # By subject only: the erasure itself must not write the address again.
            withdrawal = consent.withdraw(table, tenant_id=ctx.tenant_id, channel=channel, subject_id=sid,
                                          source="erasure", actor=ctx.sub)
            # Then the records that hold the address go now, not at data-retention's next run.
            if not consent.suppress_now(table, tenant_id=ctx.tenant_id, withdrawal=withdrawal,
                                        ttl=retention.suppression_ttl(withdrawal["at"], retention.policy())):
                logger.warning(json.dumps({"guestData": "consentKeptForRetention", "tenantId": ctx.tenant_id,
                                           "channel": channel}))
    if email and os.environ.get("MARKETING_TABLE_NAME"):
        result["marketingRowsDeleted"] = _delete_marketing(ctx.tenant_id, email)
    # Bookings with a card last: a slow Stripe must not hold up the rest.
    rows = sorted(_guest_rows(ctx, email, phone), key=lambda row: bool(row[2].get("stripeCustomerId")))
    features = _hook(ctx, "privacy.erase", email, phone, rows)
    result["features"] = {f: {"erased": a.get("erased") or {}, "kept": a.get("kept") or {}}
                          for f, a in features.items()}
    cards = _Cards(context)
    for kind, table_name, item in rows:
        if kind == "booking" and item.get("stripeCustomerId"):
            item = _as_stored(table_name, item)  # a fee may have started since the rows were read
            if not item:
                continue
        if _in_progress(kind, item, today):
            result["kept"].append(_kept(kind, item))
            continue
        if kind == "booking":
            reason = "fee_open" if guarantee.fee_open(item) else cards.forget(item)
            if reason:
                result["kept"].append(_kept(kind, item, reason))
                continue
        note = None
        if kind == "catering":
            # The locked contract evidence stays (contract and bookkeeping), and the
            # row says so; the unlocked offer files go.
            evidence = _signature_evidence(item)
            note = _erasure_note(evidence, now)
            if note:
                result["keptEvidence"].append({"id": item.get("requestId"), "locationId": item["locationId"], **note})
            deleted, locked = _delete_offer_files(ctx.tenant_id, item)
            result["documentsDeleted"] += deleted
            result["documentsLocked"] += locked
            if _offer_files_bucket() and not locked and (item.get("signing") or {}).get("pendingEvidenceKept"):
                # Those copies were under offers/ too: gone now, so the export stops listing them.
                try:
                    dynamo.table(table_name).update_item(
                        Key={"PK": item["PK"], "SK": item["SK"]}, UpdateExpression="REMOVE signing.pendingEvidenceKept",
                        ConditionExpression="attribute_exists(PK)")
                except ClientError as exc:
                    if not consent.conditional_failed(exc):
                        raise
        if not item.get("anonymisedAt"):
            done = _anonymise(table_name, kind, item, now, note)
            result["anonymised"] += int(done)
            if kind == "booking" and not done:
                item = _as_stored(table_name, item)
                if item and not item.get("anonymisedAt"):  # staff charged a fee in the same moment
                    result["kept"].append(_kept(kind, item, "fee_open"))
        if kind == "catering" and not item.get("guestTextAnonymisedAt"):
            result["offerRecordsAnonymised"] += _anonymise_offers(table_name, item, now)
    result["stripeCustomersDeleted"] = cards.deleted
    for answer in features.values():
        result["kept"].extend({k: kept.get(k) for k in _KEPT_FIELDS} for kept in answer.get("keptItems") or [])
    logger.info(json.dumps({"guestData": "erased", "tenantId": ctx.tenant_id, "anonymised": result["anonymised"],
                            "kept": len(result["kept"]), "keptEvidence": len(result["keptEvidence"]),
                            "documentsDeleted": result["documentsDeleted"],
                            "stripeCustomersDeleted": result["stripeCustomersDeleted"],
                            "marketingRows": result["marketingRowsDeleted"],
                            "channels": result["consentWithdrawn"], "features": result["features"]}))
    return result


def _guests(ctx, method, path, event, context):
    if method == "GET" and path == _GUESTS:
        q = http.query(event)
        email, phone = _guest(q.get("email"), q.get("phone"))
        return http.respond(200, _export(ctx, email, phone))
    data = http.body(event, allowed={"email", "phone"})
    email, phone = _guest(data.get("email"), data.get("phone"))
    return http.respond(200, _erase(ctx, email, phone, context))


@super_access.guard
def handler(event, context):
    method, path = http.route(event)
    try:
        ctx = tenant.for_jwt(event, owner_only=True)
        if path == _NOTICE and method in ("GET", "PUT", "DELETE"):
            return _notice(ctx, method, event)
        if (path == _CONSENTS and method == "GET") or (path == _WITHDRAW and method == "POST"):
            return _consents(ctx, method, path, event)
        if (path == _GUESTS and method == "GET") or (path == _ERASE and method == "POST"):
            return _guests(ctx, method, path, event, context)
        return http.error(404, "not found")
    except tenant.TenantError as exc:
        return exc.response()
    except ValueError as exc:
        return http.error(400, str(exc))
    except feature_hooks.HookFailed as exc:
        logger.error(json.dumps({"guestPrivacy": "feature_failed", "feature": exc.feature_id}))
        return http.error(503, "privacy service unavailable")
    except (BotoCoreError, ClientError):
        logger.exception("guest-privacy failed")
        return http.error(503, "privacy service unavailable")
