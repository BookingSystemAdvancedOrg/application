"""catering-offer

TRIGGER:
    API Gateway -- Auth: JWT (owner; staff may read)
    GET  /locations/{locationId}/catering/requests/{requestId}
    PUT  /locations/{locationId}/catering/requests/{requestId}/offer        save a draft
    POST /locations/{locationId}/catering/requests/{requestId}/offer/version  lock version N
                                                                     (customer first: = send to the customer)
    POST /locations/{locationId}/catering/requests/{requestId}/restaurant-sign         owner signs version N
    POST /locations/{locationId}/catering/requests/{requestId}/restaurant-sign/status  poll / after the return
                                                                     (?qr=1: fresh QR code only, no BankID collect)
    POST /locations/{locationId}/catering/requests/{requestId}/offer/send   {"version"} legacy: send signed version N
    POST /locations/{locationId}/catering/requests/{requestId}/decline      {"reason"}
    POST /locations/{locationId}/catering/requests/{requestId}/cancel       {"reason"}
    POST /locations/{locationId}/catering/requests/{requestId}/refund       {"amount"?, "reason"?, "notifyGuest"?}
    POST /locations/{locationId}/catering/requests/{requestId}/delivered
    GET  /locations/{locationId}/catering/requests/{requestId}/documents/{docId}
    GET  /locations/{locationId}/catering/invoices
    POST /locations/{locationId}/catering/invoices/{invoiceId}/mark-paid

PURPOSE:
    The restaurant's side of a catering request (shared/catering.py):

    - The owner adjusts the offer freely (lines, prices, discount, delivery
      fee, equipment return and cleaning trays, message, Leverans, the
      three dates) and locks it as a version: every version is a new,
      immutable OFFER#vN in the history; the guest can only sign the
      latest. Locking renders the offer PDF (catering-document), cancels
      the previous version's signing order and opens a new one
      (shared/signing.py). The signing order is chosen at lock
      (shared/catering_signing.py NEW_SIGN_ORDER) and kept per version:
        customer first (D3): 1. lock = "Skicka offerten": the guest is told
          at once and signs first; 2. the restaurant signs (restaurant-sign,
          409 awaiting_customer before the customer, countersign_expired
          after countersignBy) and the contract is binding. A new version
          voids a customer signature that is not binding yet.
        legacy: 1. lock, 2. the restaurant signs, 3. send (offer/send, 409
          restaurant_signature_required for an unsigned version); then the
          guest signs. offer/send is idempotent for customer-first versions.
      The three dates (shared/catering.py): Leverans (deliveryDate +
      deliveryTime, the guest's, the owner may move it: capacity moves with
      it), Sista dag att signera (validUntil, default_valid_until) and, for
      companies, Fakturan ska vara betald senast (invoiceDueDate, default
      Leverans + paymentTermsDays; refused at binding when it has passed:
      409 invoice_due_passed).
      Cleaning (D1): cleaningTrays (bleck, prefilled estimate_trays) x the
      location's cleaningFeePerTray when the equipment comes back not
      cleaned; an older admin's fixed cleaningFee (kr) is still accepted.
      The version keeps its own copy of the return choice, the trays and
      the fee, so changing the location's fee never touches an offer
      already sent or signed.
      Sending holds the portions on the day (capacity) - the difference
      when a new version replaces an older one, both days when Leverans moves.
    - Decline (before the contract is binding, also customer_signed)
      releases the capacity and tells the guest.
    - Cancel (after signing, illness / force majeure) refunds a paid private
      order, voids an open company invoice (a paid one is refunded if it
      was paid through Stripe; Bankgiro payments are refunded by hand) and
      tells the guest.
    - Refund (owner): (part of) a paid request back without cancelling it,
      on confirmed / delivered / closed requests, capped at the signed
      total less earlier refunds: a private Checkout or a company invoice
      paid by card through Stripe (explicit amount, key
      cat-refund-<requestId>-<n>), a Bankgiro invoice as a manual refund
      owed (no Stripe call). The guest is told (catering_refunded) unless
      notifyGuest is false. Rules: shared/refunds.py, shared/catering_refunds.py.
      A cancel refunds what is left the same way.
    - Delivered: confirmed -> delivered, or closed when already paid.
    - Mark paid: a company paid the invoice by Bankgiro.
    - documents/{offer|signed|signature}: a 5-minute download link to the
      current offer PDF, the signed copy, or the customer's signature evidence.

    Every write is conditional on status + version (409 changed_retry when
    someone else changed it first) and appends an AUDIT# history entry.

ENV_VARS:
    ENVIRONMENT, TENANT_TABLE_NAME, LOCATION_TABLE_NAME, LOCATION_ID_INDEX_NAME,
    USER_TABLE_NAME, CATERING_REQUESTS_TABLE_NAME, CATERING_REQUEST_HISTORY_TABLE_NAME,
    CATERING_DOCUMENTS_BUCKET_NAME, CATERING_DOCUMENT_FUNCTION_NAME, STRIPE_SECRET_ARN, STRIPE_API_VERSION,
    SIGNING_PROVIDER_SECRET_ARN, SIGNING_WEBHOOK_URL, ADMIN_DASHBOARD_URL, SITE_DOMAIN, CUSTOMER_SITE_URL,
    DOCUMENT_LOCK_MODE, DOCUMENT_LOCK_DAYS, DOCUMENT_LOCK_YEAR_END
"""

import base64
import json
import logging
import os
from datetime import date, timedelta
from zoneinfo import ZoneInfo

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from shared import catering as c
from shared import catering_refunds as cr
from shared import catering_signing as sign
from shared import catering_stripe as cs
from shared import http, prices, refunds, signing, tenant
from shared import orders as o
from shared import stripe_client as stripe
from shared import super_access
from shared.messages import restaurant_name

logger = logging.getLogger()
logger.setLevel(logging.INFO)

_BASE = "/locations/{locationId}/catering/requests/{requestId}"
_ROUTES = {
    ("GET", _BASE): "view",
    ("PUT", _BASE + "/offer"): "draft",
    ("POST", _BASE + "/offer/version"): "version",
    ("POST", _BASE + "/offer/send"): "send",
    ("POST", _BASE + "/restaurant-sign"): "restaurant_sign",
    ("POST", _BASE + "/restaurant-sign/status"): "restaurant_sign_status",
    ("POST", _BASE + "/decline"): "decline",
    ("POST", _BASE + "/cancel"): "cancel",
    ("POST", _BASE + "/refund"): "refund",
    ("POST", _BASE + "/delivered"): "delivered",
    ("GET", _BASE + "/documents/{docId}"): "document",
    ("GET", "/locations/{locationId}/catering/invoices"): "invoices",
    ("POST", "/locations/{locationId}/catering/invoices/{invoiceId}/mark-paid"): "mark_paid",
}
_EDITABLE = (c.REQUESTED, c.CHANGE_REQUESTED, c.OFFER_SENT, c.CUSTOMER_SIGNED)
_CANCELLABLE = (c.SIGNED, c.CONFIRMED, c.DELIVERED)
_OFFER_FIELDS = {"lines", "discountPercent", "deliveryFee", "equipmentReturn", "cleaningFee", "cleaningTrays",
                 "message", "validUntil", "invoiceDueDate", "serviceIncluded", "deliveryDate", "deliveryTime"}
_LINE_REFS = ("menuItemId", "dishId", "packageId")
default_valid_until = c.default_valid_until  # shared with tests and mirrored in admin


def _unit_price(value):
    unit = c.kronor_to_ore(value, "unitPrice")
    if unit > prices.MAX_ITEM_PRICE_ORE:
        raise ValueError(prices.TOO_HIGH)
    return unit

def _ctx(event, *, owner):
    location_id = http.path_id(event, "locationId")
    ctx = tenant.for_jwt(event, location_id=location_id, feature="catering", owner_only=owner, area="catering")
    return location_id, ctx


def _load(event, location_id, ctx):
    item = c.load(location_id, http.path_id(event, "requestId"))
    if item.get("tenantId") != ctx.tenant_id:
        raise c.NotFound
    return item


def _today(location, now):
    return now.astimezone(ZoneInfo(location.get("timezone") or "Europe/Stockholm")).date()


def _leverans(data, item, location, now):
    """Leverans on the offer (S9): the guest's date and time unless the owner
    moves them; then not in the past, within a year, not a closed day and,
    today, at least an hour ahead. The owner is not bound by the lead time."""
    day = data.get("deliveryDate") or item.get("deliveryDate")
    time_ = data.get("deliveryTime") or item.get("deliveryTime")
    today = _today(location, now)
    if data.get("deliveryDate") is not None:
        try:
            wanted = date.fromisoformat(str(data["deliveryDate"]))
        except (TypeError, ValueError):
            raise ValueError("deliveryDate must be YYYY-MM-DD") from None
        if wanted < today:
            raise ValueError("deliveryDate must not be in the past")
        if wanted > today + timedelta(days=365):
            raise ValueError("deliveryDate must be within a year")
        if wanted.isoformat() != item.get("deliveryDate") and c.closed_day(location, wanted.isoformat()):
            raise c.InvalidState("catering_closed_day", field="deliveryDate")
        day = wanted.isoformat()
    if data.get("deliveryTime") is not None and (not isinstance(data["deliveryTime"], str)
                                                 or not c._TIME.fullmatch(data["deliveryTime"])):
        raise ValueError("deliveryTime must be HH:MM")
    if (data.get("deliveryDate") is not None or data.get("deliveryTime") is not None) and day and time_:
        try:
            c.check_time(location, day, time_, now)
        except c.Unavailable:
            raise c.FieldError("deliveryTime must be at least an hour from now", "deliveryTime") from None
    return day, time_


def _cleaning(data, lines, equipment, settings):
    """(fee öre, trays | None, price per tray öre | None). D1: trays x the
    location's price per tray; an older admin's fixed cleaningFee (kr) only
    without cleaningTrays."""
    if data.get("cleaningTrays") is not None and data.get("cleaningFee") is not None:
        raise ValueError("send cleaningTrays or cleaningFee, not both")
    if data.get("cleaningFee") is not None:  # legacy admin: a fixed fee, no trays stored
        return (0 if equipment == c.CLEANED else c.kronor_to_ore(data["cleaningFee"], "cleaningFee")), None, None
    if data.get("cleaningTrays") is not None:
        trays = c.whole(data["cleaningTrays"], 0, c.MAX_TRAYS, "cleaningTrays")
    else:
        trays = c.estimate_trays(lines)
    return c.cleaning_fee(settings, equipment, trays), trays, int(settings["cleaningFeePerTray"]) * 100


def _offer_from(data, item, settings, location, now):
    unknown = sorted(set(data) - _OFFER_FIELDS)
    if unknown:
        raise ValueError(f"unsupported fields: {', '.join(unknown)}")
    raw_lines = data.get("lines")
    if not isinstance(raw_lines, list) or not raw_lines or len(raw_lines) > c.MAX_LINES:
        raise ValueError(f"lines must be a list of 1-{c.MAX_LINES} lines")
    lines = []
    for raw in raw_lines:
        if not isinstance(raw, dict) or set(raw) - {"name", "unitPrice", "quantity", *_LINE_REFS}:
            raise ValueError("each line needs name, unitPrice (kr) and quantity")
        line = {
            "name": c.text(raw.get("name"), "line name", required=True, max_length=120),
            "unitPrice": _unit_price(raw.get("unitPrice")),
            "quantity": c.whole(raw.get("quantity"), 1, c.MAX_LINE_QTY, "quantity"),
        }
        for ref in _LINE_REFS:  # where the line came from: counts towards the day's capacity
            if raw.get(ref):
                line[ref] = c.text(raw[ref], ref, max_length=128)
        lines.append(line)
    discount = c.whole(data.get("discountPercent", 0), 0, 50, "discountPercent")
    fee = c.kronor_to_ore(data.get("deliveryFee", 0), "deliveryFee")
    equipment = c.equipment_return(data.get("equipmentReturn", item.get("equipmentReturn")))
    cleaning, trays, per_tray = _cleaning(data, lines, equipment, settings)
    if cleaning > prices.MAX_ITEM_PRICE_ORE:
        raise ValueError(prices.TOO_HIGH)
    service = data.get("serviceIncluded", item.get("serviceIncluded", settings["defaultServiceIncluded"]))
    if not isinstance(service, bool):
        raise ValueError("serviceIncluded must be true or false")
    today = _today(location, now)
    delivery_date, delivery_time = _leverans(data, item, location, now)
    rate = c.vat_rate_for(service, date.fromisoformat(delivery_date) if delivery_date else today)
    for line in lines:
        line["vatRate"] = rate
    totals = c.totals(lines, discount, fee, cleaning, rate)
    if totals["total"] <= 0:
        raise ValueError("offer total must be more than 0 kr")
    if totals["total"] > c.MAX_TOTAL_ORE:
        raise ValueError(f"offer total may be at most {c.MAX_TOTAL_ORE // 100} kr")
    valid = data.get("validUntil") or default_valid_until(today, settings["offerValidDays"], delivery_date)
    # Restaurant-first versions (phase A, older admins) may still end on the delivery day.
    c.check_valid_until(valid, delivery_date, today, legacy=not sign.new_versions_customer_first())
    offer = {
        "lines": lines,
        "totals": totals,
        "equipmentReturn": equipment,
        "serviceIncluded": service,
        "portions": sum(line["quantity"] for line in lines if any(line.get(r) for r in _LINE_REFS)),
        "message": c.text(data.get("message"), "message", max_length=c.MESSAGE_MAX) or "",
        "validUntil": str(valid),
        "deliveryDate": delivery_date,
        "deliveryTime": delivery_time,
    }
    if trays is not None:
        offer.update(cleaningTrays=trays, cleaningFeePerTray=per_tray)
    offer.update(_invoice_due(data.get("invoiceDueDate"), item, settings, delivery_date, today, str(valid)))
    return {k: v for k, v in offer.items() if v is not None}


def _invoice_due(value, item, settings, delivery_date, today, valid_until):
    """Fakturan ska vara betald senast: companies only (D2.3, S4); after the
    last day the contract can become binding (countersignBy customer first,
    validUntil legacy), so a signed offer can always be countersigned."""
    if item.get("customerType") != c.COMPANY:
        if value is not None:
            raise ValueError("invoiceDueDate is only for company customers")
        return {}
    last = c.last_signing_day(valid_until, delivery_date, today, sign.new_versions_customer_first())
    due = value or c.default_invoice_due(delivery_date, settings["paymentTermsDays"], today, after=last)
    c.check_invoice_due(due, delivery_date, today, after=last)
    return {"invoiceDueDate": str(due)}


def _complete_draft(draft, item, settings, location, now):
    """A saved draft at lock: drafts from before Leverans, the trays and the
    invoice date get the defaults; every date is checked again, so a stale
    draft is never sent already expired."""
    today = _today(location, now)
    offer = dict(draft)
    offer.setdefault("deliveryDate", item.get("deliveryDate"))
    offer.setdefault("deliveryTime", item.get("deliveryTime"))
    c.check_valid_until(offer.get("validUntil"), offer.get("deliveryDate"), today,
                        legacy=not sign.new_versions_customer_first())
    offer.update(_invoice_due(offer.get("invoiceDueDate") if item.get("customerType") == c.COMPANY else None,
                              item, settings, offer.get("deliveryDate"), today, offer["validUntil"]))
    return {k: v for k, v in offer.items() if v is not None}


def _check_valid_until(valid, item, location, now, *, legacy=False):
    c.check_valid_until(valid, item.get("deliveryDate"), _today(location, now), legacy=legacy)


def _staff(item):
    """The staff view plus nextSignOrder: the order the NEXT locked version gets
    (sign.NEW_SIGN_ORDER), so the admin shows the right steps before any version exists."""
    return {**c.staff_view(item), "nextSignOrder": sign.NEW_SIGN_ORDER}


def _view(event):
    location_id, ctx = _ctx(event, owner=False)
    return _view_of(_load(event, location_id, ctx), ctx)


def _view_of(item, ctx):
    offers = []
    for v in range(1, int(item.get("currentOfferVersion") or 0) + 1):
        try:
            offer = c.load_offer(item["requestId"], v)
            row = {k: offer.get(k) for k in ("version", "lines", "totals", "equipmentReturn", "validUntil",
                                              "message", "documentHash", "createdAt", "createdBy")}
            # catering v2, only on versions that have them
            row.update({k: offer[k] for k in ("cleaningTrays", "cleaningFeePerTray", "invoiceDueDate", "deliveryDate",
                                              "deliveryTime", "signOrder") if offer.get(k) is not None})
            offers.append(row)
        except c.NotFound:
            pass
    settings = c.settings_of(ctx.location)
    left = c.capacity_left(item["locationId"], settings, item["deliveryDate"]) if item.get("deliveryDate") else None
    signed = next((o_ for o_ in offers if int(o_["version"]) == int(item.get("signedOfferVersion") or 0)), None)
    total = int(((signed or {}).get("totals") or {}).get("total") or 0)
    estimate_lines = (item.get("draft") or {}).get("lines") or (item.get("request") or {}).get("lines") or []
    return http.respond(200, {**_staff(item), "offers": offers,
                              "history": c.history(item["requestId"]),
                              "cleaningTraysEstimate": c.estimate_trays(estimate_lines),
                              "capacityLeft": left,
                              # cleaningFee: the legacy fixed fee, for admins from before the trays
                              "settings": {**c.public_settings(settings), "cleaningFee": settings["cleaningFee"]},
                              # what an owner refund can still give back (öre)
                              "refundable": cr.refundable(item, total) if signed else 0})


def _draft(event):
    location_id, ctx = _ctx(event, owner=True)
    item = _load(event, location_id, ctx)
    if item["status"] not in _EDITABLE:
        raise c.InvalidState("not_editable")
    now = c.now_utc()
    draft = _offer_from(http.body(event), item, c.settings_of(ctx.location), ctx.location, now)
    # reviewedAt: the restaurant has started on it ("Under granskning"; status stays requested).
    c.transact([c.head_update(item, sets=["draft = :d", "updatedAt = :now",
                                          "reviewedAt = if_not_exists(reviewedAt, :now)"],
                              values={":d": draft, ":now": c.iso(now)})])
    return http.respond(200, _staff(c.load(location_id, item["requestId"])))


def _send(event):
    """POST .../offer/send {"version"}: step 3, the signed version to the
    guest (notice catering_offer_sent). Never an unsigned one."""
    location_id, ctx = _ctx(event, owner=True)
    item = _load(event, location_id, ctx)
    data = http.body(event, required=False)
    if sign.customer_first(item) and item["status"] in (c.OFFER_SENT, c.CUSTOMER_SIGNED):
        return http.respond(200, _staff(item))  # sent when it was locked
    if set(data) - {"version"} or not isinstance(data.get("version"), int) or isinstance(data["version"], bool):
        # An offer body here is an older admin trying to send an unsigned version in one go.
        raise c.InvalidState(sign.RESTAURANT_SIGNATURE_REQUIRED)
    version = data["version"]
    s = item.get("signing") or {}
    if item["status"] != c.OFFER_SENT or version != int(item.get("currentOfferVersion") or 0) \
            or int(s.get("offerVersion") or 0) != version:
        raise c.InvalidState("not_current_version")
    if not sign.restaurant_signed(item):
        raise c.InvalidState(sign.RESTAURANT_SIGNATURE_REQUIRED)
    if c.offer_at_customer(item):
        return http.respond(200, _staff(item))
    now = c.now_utc()
    _check_valid_until(item.get("validUntil"), item, ctx.location, now, legacy=True)
    c.transact([
        c.head_update(item, sets=["sentToCustomerAt = :now", "notice = :n", "updatedAt = :now",
                                  "guestOfferSent = :gs"],
                      values={":now": c.iso(now), ":n": c.offer_sent_notice(item, now, version), ":gs": True}),
        c.audit_put(item["requestId"], "offer_sent_to_customer", ctx.sub, now, version=version,
                    channels=c.guest_channels(item)),
    ])
    logger.info(json.dumps({"catering": "offer_sent_to_customer", "requestId": item["requestId"], "version": version}))
    return http.respond(200, _staff(c.load(location_id, item["requestId"])))


def _version(event):
    """POST .../offer/version: locks the offer as version N. Customer first:
    that is "Skicka offerten", the guest is told and signs first. Legacy:
    the guest does not get it until the restaurant has signed and sent it."""
    location_id, ctx = _ctx(event, owner=True)
    item = _load(event, location_id, ctx)
    if item["status"] not in _EDITABLE:
        raise c.InvalidState("not_editable")
    now = c.now_utc()
    today = _today(ctx.location, now)
    settings = c.settings_of(ctx.location)
    body = http.body(event, required=False)
    if body:
        offer = _offer_from(body, item, settings, ctx.location, now)
    elif item.get("draft"):
        offer = _complete_draft(item["draft"], item, settings, ctx.location, now)
    else:
        raise ValueError("send an offer (lines, ...) or save a draft first")
    customer_first = sign.new_versions_customer_first()
    version = int(item.get("currentOfferVersion") or 0) + 1
    offer = {**offer, "version": version, "terms": settings["terms"],
             "signOrder": c.CUSTOMER_FIRST if customer_first else c.RESTAURANT_FIRST}
    day, time_ = offer.get("deliveryDate") or item.get("deliveryDate"), offer.get("deliveryTime") or item.get("deliveryTime")
    countersign = c.countersign_by(offer["validUntil"], day, today) if customer_first else None
    document = c.offer_document(item, offer, ctx.tenant, ctx.location, settings)
    doc_hash = c.document_hash(document)
    pdf = _render_pdf(ctx, item, version, document)
    restaurant = {"role": sign.RESTAURANT, "name": ctx.tenant.get("legalName") or ctx.tenant.get("name"),
                  "email": settings.get("notifyEmail") or ctx.location.get("email"),
                  "returnUrl": sign.restaurant_return_url(item)}
    customer = {"role": sign.CUSTOMER, "name": (item.get("signatory") or {}).get("name") or item.get("customerName"),
                "email": item.get("customerEmail"), "company": item.get("companyName"),
                "returnUrl": sign.customer_return_url(ctx.tenant_id, ctx.tenant, item)}
    # signingCloses: the last party's deadline (customer first: countersignBy).
    order = signing.create_order(
        item, {**offer, "summary": _summary(ctx, {**item, "deliveryDate": day, "deliveryTime": time_}, offer),
               "signingCloses": countersign or offer["validUntil"]}, pdf["bytes"],
        [customer, restaurant] if customer_first else [restaurant, customer], sign.callback_url(item))
    signing_record = {"offerVersion": version, "pdfKey": pdf["key"], "pdfVersionId": pdf["versionId"],
                      "pdfSha256": pdf["sha256"], "order": order, "signatures": {},
                      # the location's calendar for the signing deadlines (the webhook has no location)
                      "timezone": ctx.location.get("timezone") or "Europe/Stockholm",
                      **({"signOrder": c.CUSTOMER_FIRST} if customer_first else {"sendRequired": True})}
    held = int(item.get("capacityHeld") or 0)
    portions = int(offer["portions"])
    if day != item.get("deliveryDate") and held:
        capacity = [c.capacity_change(location_id, settings, item["deliveryDate"], -held),
                    c.capacity_change(location_id, settings, day, portions)]
    else:
        capacity = [c.capacity_change(location_id, settings, day, portions - held)]
    offer_item = {**c.offer_key(item["requestId"], version), **offer, "documentHash": doc_hash,
                  "document": document, "pdfKey": pdf["key"], "pdfVersionId": pdf["versionId"],
                  "pdfSha256": pdf["sha256"],
                  "createdAt": c.iso(now), "createdBy": ctx.sub}
    summary = {k: offer[k] for k in ("version", "lines", "totals", "validUntil", "message", "portions")}
    summary.update({k: offer[k] for k in ("cleaningTrays", "cleaningFeePerTray", "invoiceDueDate") if k in offer})
    summary["documentHash"] = doc_hash
    summary["pdfSha256"] = pdf["sha256"]
    equipment = offer.get("equipmentReturn") or c.equipment_return(item.get("equipmentReturn"))
    summary["equipmentReturn"] = equipment
    sets = ["currentOfferVersion = :v", "offer = :o", "validUntil = :valid", "capacityHeld = :held",
            "updatedAt = :now", "offerSentAt = :now", "equipmentReturn = :eq", "signing = :sg",
            "reviewedAt = if_not_exists(reviewedAt, :now)", "deliveryDate = :day", "deliveryTime = :time"]
    values = {":v": version, ":o": summary, ":valid": offer["validUntil"], ":held": portions,
              ":eq": equipment, ":sg": signing_record, ":now": c.iso(now), ":day": day, ":time": time_}
    removes = ["draft", "changeMessage", "expiresAt", "restaurantSignedAt", "customerSignedAt", "payBy"]
    if offer.get("invoiceDueDate"):
        sets.append("invoiceDueDate = :due")
        values[":due"] = offer["invoiceDueDate"]
    else:
        removes.append("invoiceDueDate")
    if customer_first:
        # Lock = send: the guest hears about it now (notice catering_offer_sent) and signs first.
        sets += ["sentToCustomerAt = :now", "notice = :n", "countersignBy = :cb", "guestOfferSent = :gs"]
        # resign: this version voids the guest's signature on the previous one.
        resign = {"resign": True} if item["status"] == c.CUSTOMER_SIGNED else {}
        values.update({":n": c.offer_sent_notice(item, now, version, **resign), ":cb": countersign, ":gs": True})
    else:
        # The guest hears about it once the restaurant has signed and sent it.
        removes += ["sentToCustomerAt", "countersignBy"]
        if c.offer_at_customer(item):  # remember it: sentToCustomerAt goes now
            sets.append("guestOfferSent = :gs")
            values[":gs"] = True
    audits = [c.audit_put(item["requestId"], "offer_version", ctx.sub, now, version=version,
                          total=offer["totals"]["total"], documentHash=doc_hash, pdfSha256=pdf["sha256"],
                          signOrder=offer["signOrder"])]
    if item["status"] == c.CUSTOMER_SIGNED:
        audits.append(c.audit_put(item["requestId"], "customer_signature_voided", ctx.sub, now,
                                  version=int(item.get("currentOfferVersion") or 0)))
    if (day, time_) != (item.get("deliveryDate"), item.get("deliveryTime")):
        audits.append(c.audit_put(item["requestId"], "delivery_changed", ctx.sub, now,
                                  **{"from": f"{item.get('deliveryDate')} {item.get('deliveryTime')}",
                                     "to": f"{day} {time_}"}))
    if customer_first:
        audits.append(c.audit_put(item["requestId"], "offer_sent_to_customer", ctx.sub, now, version=version,
                                  channels=c.guest_channels(item)))
    try:
        c.transact([
            {"Put": {"TableName": c.history_table(), "Item": c.serialize(offer_item),
                     "ConditionExpression": "attribute_not_exists(SK)"}},
            c.head_update(item, to_status=c.OFFER_SENT, sets=sets, removes=removes, values=values),
            *capacity, *audits,
        ])
    except Exception:
        signing.cancel(order)
        raise
    signing.cancel((item.get("signing") or {}).get("order"))  # only now: the new version replaced the open order
    logger.info(json.dumps({"catering": "offer_version", "requestId": item["requestId"], "version": version,
                            "signOrder": offer["signOrder"]}))
    return http.respond(200, _staff(c.load(location_id, item["requestId"])))


def _render_pdf(ctx, item, version, document):
    """catering-document renders and stores the PDF; -> {key, sha256, bytes}."""
    payload = {"tenantId": ctx.tenant_id, "requestId": item["requestId"], "version": version,
               "document": c.plain(document),
               "restaurant": {"name": ctx.location.get("name"), "address": ctx.location.get("address"),
                              "phone": ctx.location.get("phoneNumber"), "email": ctx.location.get("email")}}
    response = boto3.client("lambda").invoke(FunctionName=os.environ["CATERING_DOCUMENT_FUNCTION_NAME"],
                                             Payload=json.dumps(payload, default=str).encode("utf-8"))
    body = json.loads(response["Payload"].read() or b"{}")
    if response.get("FunctionError") or not body.get("key"):
        logger.error(json.dumps({"document": "failed", "requestId": item["requestId"],
                                 "error": str(body.get("errorMessage"))[:300]}))
        raise c.Unavailable("document_unavailable")
    return {"key": body["key"], "versionId": body.get("versionId"), "sha256": body["sha256"],
            "bytes": base64.b64decode(body["pdf"])}


def _summary(ctx, item, offer):
    """What BankID shows each party (simpleMarkdownV1, shared/signing.py
    adds the document hash and the role sentence): who, when, how much,
    which version. Names go through signing.plain (no markup)."""
    seller = signing.plain(ctx.tenant.get("legalName") or ctx.tenant.get("name"))
    restaurant = signing.plain(restaurant_name(ctx.tenant, ctx.location)) or seller
    buyer = signing.plain(item.get("companyName") or item.get("customerName"))
    return (f"# Cateringoffert från {restaurant}\n\n"
            + (f"Säljare: {seller}\n\n" if seller else "")
            + f"Kund: {buyer}\n\n"
            + f"Leverans: {item.get('deliveryDate')} kl {item.get('deliveryTime')}\n\n"
            + (f"Gäster: {int(item['guests'])}\n\n" if item.get("guests") else "")
            + f"Totalt: {c.money(offer['totals']['total'])} inkl. moms\n\n"
            + f"Sista dag att signera: {offer.get('validUntil')}\n\n"
            + (f"Fakturan ska vara betald senast: {offer['invoiceDueDate']}\n\n" if offer.get("invoiceDueDate") else "")
            + f"Offertversion: {int(offer['version'])}")


def _restaurant_sign(event):
    location_id, ctx = _ctx(event, owner=True)
    item = _load(event, location_id, ctx)
    http.body(event, allowed=set(), required=False)
    today = _today(ctx.location, c.now_utc())
    if sign.customer_first(item):
        # The customer signs first; then the restaurant until countersignBy.
        if item["status"] == c.OFFER_SENT:
            raise sign.NotReady("awaiting_customer")
        deadline = item.get("countersignBy") or item.get("validUntil")
        if deadline and date.fromisoformat(deadline) < today:
            raise c.InvalidState("countersign_expired")
        if not c.invoice_due_ok(item, today):
            raise c.InvalidState("invoice_due_passed")
    elif item.get("validUntil") and date.fromisoformat(item["validUntil"]) < today:
        raise c.InvalidState("offer_expired")
    result = sign.begin(item, sign.RESTAURANT, http.source_ip(event), sign.restaurant_return_url(item),
                        signing.bankid.web_info(http.header(event, "origin") or http.header(event, "referer"),
                                                http.header(event, "user-agent")))
    if result.get("state") == "signed":  # the previous BankID order was signed in the app: recorded now
        return http.respond(200, {"state": "signed", "request": _staff(c.load(location_id, item["requestId"]))})
    return http.respond(200, result)


def _restaurant_sign_status(event):
    location_id, ctx = _ctx(event, owner=True)
    item = _load(event, location_id, ctx)
    http.body(event, allowed=set(), required=False)
    result = sign.poll(item, sign.RESTAURANT, http.source_ip(event),
                       qr_only=http.query(event).get("qr") == "1")  # ?qr=1: QR code only, no BankID collect
    if result["state"] == "signed":
        return http.respond(200, {"state": "signed", "request": _staff(c.load(location_id, item["requestId"]))})
    return http.respond(200, result)


def _reason(event, required):
    data = http.body(event, allowed={"reason"}, required=required)
    return c.text(data.get("reason"), "reason", required=required, max_length=500)


def _decline(event):
    location_id, ctx = _ctx(event, owner=True)
    item = _load(event, location_id, ctx)
    if item["status"] not in _EDITABLE:
        raise c.InvalidState("not_declinable")
    if ctx.super and item["status"] in (c.OFFER_SENT, c.CUSTOMER_SIGNED):
        super_access.refuse("an offer")            # voids a sent or signed offer
    reason = _reason(event, required=False)
    now = c.now_utc()
    signing.cancel((item.get("signing") or {}).get("order"))
    c.transact([
        c.head_update(item, to_status=c.DECLINED, sets=["declineReason = :r", "notice = :n", "updatedAt = :now",
                                                         "capacityHeld = :zero"],
                      values={":r": reason or "", ":n": c.notice(c.N_DECLINED, now), ":now": c.iso(now),
                              ":zero": 0}),
        c.capacity_change(location_id, c.settings_of(ctx.location), item["deliveryDate"],
                          -int(item.get("capacityHeld") or 0)),
        c.audit_put(item["requestId"], "declined", ctx.sub, now, reason=reason),
    ])
    return http.respond(200, _staff(c.load(location_id, item["requestId"])))


def _cancel(event):
    location_id, ctx = _ctx(event, owner=True)
    item = _load(event, location_id, ctx)
    if item["status"] not in _CANCELLABLE:
        raise c.InvalidState("not_cancellable")
    reason = _reason(event, required=True)
    now = c.now_utc()
    account = item.get("stripeAccountId") or o.stripe_account(ctx.tenant, ctx.location)
    refund_note = None
    if item.get("customerType") == c.PRIVATE and not item.get("paid"):
        # An open Checkout must not take money for a cancelled request; a
        # payment that still lands is refunded by catering-stripe-webhook.
        cs.expire_checkout(item.get("stripeAccountId"), item.get("checkoutSessionId"))
    if item.get("customerType") == c.PRIVATE and item.get("paid") and item.get("paymentIntentId"):
        item = _refund_rest(item, account, ctx, now)
        refund_note = "refunded"
    elif item.get("stripeInvoiceId"):
        invoice = cs.get_invoice(account, item["stripeInvoiceId"])
        if invoice.get("status") == "open":
            cs.void_invoice(account, item["stripeInvoiceId"])
            refund_note = "invoice_voided"
        elif invoice.get("status") == "paid":
            intent = cs.invoice_payment_intent(account, invoice)
            if item.get("paid"):
                item = _refund_rest(item, account, ctx, now)
            elif intent:  # paid at Stripe, invoice.paid not here yet: all of it back
                cs.refund_payment(account, intent, item["requestId"], item["locationId"])
            # paid by Bankgiro: the restaurant pays back by hand
            refund_note = "refunded" if intent else "refund_manually"
    c.transact([
        c.head_update(item, to_status=c.CANCELLED, sets=[
            "cancelReason = :r", "refundNote = :rn", "notice = :n", "updatedAt = :now", "capacityHeld = :zero"],
            values={":r": reason, ":rn": refund_note or "none", ":n": c.notice(c.N_CANCELLED, now),
                    ":now": c.iso(now), ":zero": 0}),
        c.capacity_change(location_id, c.settings_of(ctx.location), item["deliveryDate"],
                          -int(item.get("capacityHeld") or 0)),
        c.audit_put(item["requestId"], "cancelled", ctx.sub, now, reason=reason, refund=refund_note),
    ])
    return http.respond(200, _staff(c.load(location_id, item["requestId"])))


def _refund_rest(item, account, ctx, now):
    """What is left of a paid request back, as part of a cancellation
    (shared/catering_refunds.py; nothing when it is already all refunded)."""
    if not cr.refundable(item, statuses=_CANCELLABLE):
        return item
    item, _ = cr.refund(item, account, None, now, ctx.sub, notify=False, cancel=True, statuses=_CANCELLABLE)
    return item


def _refund(event):
    """POST .../refund {amount?, reason?, notifyGuest?}: owner only, (part
    of) a paid request back without cancelling it."""
    location_id, ctx = _ctx(event, owner=True)
    item = _load(event, location_id, ctx)
    data = http.body(event, allowed={"amount", "reason", "notifyGuest"}, required=False)
    account = item.get("stripeAccountId") or o.stripe_account(ctx.tenant, ctx.location)
    item, entry = cr.refund(item, account, data.get("amount"), c.now_utc(), ctx.sub,
                            reason=refunds.parse_reason(data.get("reason")),
                            notify=refunds.parse_notify(data.get("notifyGuest")))
    logger.info(json.dumps({"catering": "refunded", "requestId": item["requestId"],
                            "amount": (entry or {}).get("amount"), "manual": bool((entry or {}).get("manual"))}))
    return _view_of(item, ctx)


def _delivered(event):
    location_id, ctx = _ctx(event, owner=False)
    item = _load(event, location_id, ctx)
    if item["status"] != c.CONFIRMED:
        raise c.InvalidState("not_confirmed")
    now = c.now_utc()
    target = c.CLOSED if item.get("paid") else c.DELIVERED
    c.transact([
        c.head_update(item, to_status=target, sets=["delivered = :t", "deliveredAt = :now", "updatedAt = :now"],
                      values={":t": True, ":now": c.iso(now)}),
        c.audit_put(item["requestId"], "delivered", ctx.sub, now, status=target),
    ])
    return http.respond(200, _staff(c.load(location_id, item["requestId"])))


def _document(event):
    location_id, ctx = _ctx(event, owner=False)
    item = _load(event, location_id, ctx)
    key, version = sign.document_ref(item, http.path_id(event, "docId"))
    if not key:
        raise c.NotFound
    return http.respond(200, {"url": sign.presign(key, version), "expiresIn": 300})


def _invoices(event):
    location_id, ctx = _ctx(event, owner=True)
    rows = [{k: i.get(k) for k in ("requestId", "companyName", "customerName", "deliveryDate", "stripeInvoiceId",
                                   "invoiceNumber", "invoiceStatus", "invoiceUrl", "paid", "status")}
            for i in c.list_requests(location_id) if i.get("stripeInvoiceId")]
    rows.sort(key=lambda r: r.get("deliveryDate") or "", reverse=True)
    return http.respond(200, {"invoices": rows})


def _mark_paid(event):
    location_id, ctx = _ctx(event, owner=True)
    invoice_id = http.path_id(event, "invoiceId")
    match = [i for i in c.list_requests(location_id) if i.get("stripeInvoiceId") == invoice_id]
    if not match or match[0].get("tenantId") != ctx.tenant_id:
        raise c.NotFound
    item = match[0]
    account = item.get("stripeAccountId") or o.stripe_account(ctx.tenant, ctx.location)
    cs.pay_out_of_band(account, invoice_id)
    # invoice.paid arrives through the webhook and sets paid / closes the request.
    c.transact([c.audit_put(item["requestId"], "invoice_marked_paid", ctx.sub, c.now_utc(), invoice=invoice_id)])
    return http.respond(202, {"status": "marking_paid"})


_HANDLERS = {"view": _view, "draft": _draft, "version": _version, "send": _send, "decline": _decline, "cancel": _cancel,
             "refund": _refund,
             "delivered": _delivered, "document": _document, "invoices": _invoices, "mark_paid": _mark_paid,
             "restaurant_sign": _restaurant_sign, "restaurant_sign_status": _restaurant_sign_status}


@super_access.guard
def handler(event, context):
    signing.bankid.set_deadline(context)  # BankID calls and the appendix fit in the 28 s
    method, path = http.route(event)
    action = _ROUTES.get((method, path))
    if not action:
        return http.error(404, "not found")
    try:
        return _HANDLERS[action](event)
    except tenant.TenantError as exc:
        return exc.response()
    except c.NotFound:
        return http.error(404, "not found")
    except c.InvalidState as exc:
        return c.state_error(409, exc)
    except refunds.Conflict as exc:
        return http.error(409, exc.code)
    except sign.NotReady as exc:
        return http.error(409, exc.code)
    except c.Unavailable as exc:
        return http.error(503, exc.code)
    except signing.SigningRejected as exc:
        logger.warning("SIGNING_REJECTED %s", json.dumps({"code": exc.code}))
        return http.error(409, f"signing_{exc.code}")
    except signing.SigningNotConfigured as exc:
        # No provider in this environment yet: expected, not an outage (no alarm).
        logger.info("SIGNING_NOT_CONFIGURED %s", json.dumps({"reason": str(exc)}))
        return http.error(503, "signing_not_configured")
    except signing.SigningUnavailable:
        logger.exception("SIGNING_UNAVAILABLE")
        return http.error(503, "signing_unavailable")
    except stripe.StripeError as exc:
        logger.error(json.dumps({"stripe": "rejected", "code": exc.code, "message": str(exc)}))
        return http.error(502, "payment_provider_rejected")
    except stripe.StripeUnavailable:
        return http.error(503, "payment_unavailable")
    except ValueError as exc:
        return c.bad_request(exc)
    except (BotoCoreError, ClientError):
        logger.exception("catering service unavailable")
        return http.error(503, "catering service unavailable")
