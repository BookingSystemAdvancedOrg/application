"""marketing-sync

TRIGGER:
    * DynamoDB Streams (event source mappings, ReportBatchItemFailures):
        reservation table  INSERT/MODIFY
        order table        MODIFY (the payment turning paid)
    * EventBridge: SES events for marketing emails (configuration set
      "marketing"): Bounce, Complaint, Delivery.

PURPOSE:
    Keeps the marketing data in step with what guests actually do, without
    any other function knowing about marketing:
      reservation becomes reserved (online booking, card guarantee done)
          -> +1 booking / +party size guests for the day, channel and
             campaign it came from (its `attribution`)
          -> guest ticked "offers": subscribed (consent time + source kept)
      reservation arrives, or is reserved for a date
          -> the subscriber's last visit (for "visited within / not since");
             a date still ahead is held apart and counts once it is here
      reservation cancelled, missed or moved
          -> its held date is taken back (also from the address it had,
             when the date and the e-mail changed in one edit)
      order payment turns paid
          -> +1 order and its total for its channel and campaign
          -> its welcome-offer code is used up (offer results); a pending
             sign-up behind the code is confirmed and its grant goes into
             the consent log
          -> guest ticked "offers" when ordering: subscribed
      SES bounce (permanent) or complaint for a marketing email
          -> the address is suppressed for good; campaign counters (also
             for Google review requests: their MSG# row carries the
             consent subject, so a complaint withdraws without a subscriber)
    Only tenants whose plan has "marketing" get statistics and subscribers.
    A ticked box on a later booking subscribes a guest again after they
    unsubscribed (that is a new consent); bounced and complained addresses
    stay suppressed.

ENV_VARS:
    ENVIRONMENT, TENANT_TABLE_NAME, LOCATION_TABLE_NAME, LOCATION_ID_INDEX_NAME,
    MARKETING_TABLE_NAME, RESERVATION_TABLE_NAME, ORDER_TABLE_NAME,
    CONSENT_TABLE_NAME (optional)

AWS RESOURCE ACCESS:
    Stream read on the reservation and order tables; GetItem/PutItem/
    UpdateItem on the marketing table; Query/PutItem on the consent table;
    tenant-context read policy.
"""

import json
import logging
import os

from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import ClientError

from shared import consent, dynamo, marketing as m, tenant
from shared import marketing_offer as offer

logger = logging.getLogger()
logger.setLevel(logging.INFO)

_deserializer = TypeDeserializer()
_COUNTED = ("reserved", "arrived")
_SUPPRESSED = ("bounced", "complained")
_NO_VISIT = ("cancelled", "no_show")  # status prefixes (shared/reservations.py)


def _image(raw):
    return {k: _deserializer.deserialize(v) for k, v in (raw or {}).items()}


def _table():
    return dynamo.table(m.table_name())


def _table_name_of(arn):
    parts = (arn or "").split(":table/", 1)
    return parts[1].split("/", 1)[0] if len(parts) == 2 else None


def _has_marketing(tenant_id):
    row = tenant.get_tenant(tenant_id) if tenant_id else None
    if not row or row.get("status") != "active":
        return None
    features = ((row.get("entitlements") or {}).get("features") or {})
    return row if features.get("marketing") else None


def _attr(item):
    a = item.get("attribution") or {}
    return a.get("channel") or "direct", a.get("campaign"), a.get("campaignId")


# --- reservations ----------------------------------------------------------------------

def _reservation(new, old):
    tenant_id = new.get("tenantId")
    tenant_row = _has_marketing(tenant_id)
    if not tenant_row:
        return
    table = _table()
    status, was = new.get("status"), (old or {}).get("status")
    # A moved booking arrives as an INSERT (delete + put on the new date) with
    # a bumped version, and an undone no-show comes back to reserved/arrived:
    # neither is a new booking, so neither counts again nor re-subscribes.
    is_new = was in ("pending", "held") if old else int(new.get("version") or 1) == 1
    if status == "reserved" and is_new and new.get("source") == "online" \
            and m.first_time(table, tenant_id, "BOOKING", new.get("reservationId")):
        channel, campaign, campaign_id = _attr(new)
        day = m.local_day(new.get("createdAt"), new.get("timezone"))
        guests = int(new.get("partySize") or 0)
        m.bump_stats(table, tenant_id, day, new.get("locationId"), channel, campaign, bookings=1, guests=guests)
        m.bump_campaign(table, tenant_id, campaign_id, bookings=1, guests=guests)
    # The old row's date is not on a move's INSERT, so every date held for the
    # booking goes; the one it has now is put back below.
    email, was_email = new.get("customerEmail"), (old or new).get("customerEmail")
    moved = new.get("date") != old.get("date") if old else not is_new
    if m.valid_email(was_email) and (str(status).startswith(_NO_VISIT) or moved
                                     or (m.valid_email(email) and email != was_email)):
        m.forget_visit(table, tenant_id, m.subscriber_id(tenant_id, was_email), new.get("reservationId"))
    # The date and the address changed in one edit: the new row says whose visit it was.
    if not old and moved and new.get(m.MOVED_FROM):
        m.forget_visit(table, tenant_id, new[m.MOVED_FROM], new.get("reservationId"))
    if status in _COUNTED and m.valid_email(new.get("customerEmail")):
        _subscriber(table, tenant_row, new, opted_in=bool(new.get("marketingOptIn")) and is_new)


def _subscriber(table, tenant_row, item, *, opted_in, source="booking"):
    m.upsert_subscriber(table, tenant_id=item["tenantId"], restaurant=tenant_row.get("name"),
                        email=item["customerEmail"], name=item.get("customerName"), source=source,
                        ref_id=item.get("reservationId") or item.get("orderId") or "",
                        location_id=item.get("locationId"), visit=item.get("date"), opted_in=opted_in,
                        expected=item.get("status") == "reserved" and source == "booking")


# --- orders ---------------------------------------------------------------------------

def _order(new, old):
    if new.get("paymentStatus") != "paid" or (old or {}).get("paymentStatus") == "paid":
        return
    tenant_id = new.get("tenantId")
    table = _table()
    total = int(new.get("totalAmount") or 0)
    discount = new.get("discount") or {}
    if discount.get("code") and tenant_id:
        # Always, even if the plan lost marketing meanwhile: the code is used.
        _redeem(table, tenant_id, new, discount, total)
    tenant_row = _has_marketing(tenant_id)
    if not tenant_row:
        return
    if m.first_time(table, tenant_id, "ORDER", new.get("orderId")):
        channel, campaign, campaign_id = _attr(new)
        day = m.local_day(new.get("createdAt"), new.get("timezone"))
        m.bump_stats(table, tenant_id, day, new.get("locationId"), channel, campaign, orders=1, revenueOre=total)
        m.bump_campaign(table, tenant_id, campaign_id, orders=1, revenueOre=total)
    if m.valid_email(new.get("customerEmail")):
        _subscriber(table, tenant_row, new, opted_in=bool(new.get("marketingOptIn")), source="order")


def _redeem(table, tenant_id, order, discount, total):
    code_item = table.get_item(Key=offer.code_key(tenant_id, discount["code"]), ConsistentRead=True).get("Item") or {}
    campaign_id = code_item.get("campaignId")
    outcome = offer.redeem_code(table, tenant_id, discount["code"], order.get("orderId"), total,
                                int(discount.get("amount") or 0), campaign_id=campaign_id)
    if outcome == "other":
        # Two paid orders on one code: should never happen (checkout holds
        # it). The marketing-sync-code-used-twice log alarm fires on it.
        logger.error(json.dumps({"marketing": "code_used_twice", "tenantId": tenant_id, "code": discount["code"],
                                 "orderId": order.get("orderId")}))
        return
    if campaign_id:
        return  # a campaign's code goes to an address that is already subscribed: nothing to confirm
    if code_item.get("subscriberId"):
        # Using the code proves the address is theirs: a pending sign-up counts as confirmed.
        m.confirm_subscriber(table, tenant_id, code_item["subscriberId"], via="code_used")
        # Not tied to the confirm's result: that is a conditional update and returns
        # False on a retry, which would never recover a lost grant.
        _grant_welcome_offer(table, tenant_id, code_item["subscriberId"], order)


def _grant_welcome_offer(table, tenant_id, sid, order):
    """The grant in the consent log for a sign-up confirmed by using its code,
    as the email-link confirmation writes it (marketing-public). Without it
    marketing-send skips the guest while the lists count them. A failure fails
    the stream record so it is retried up to 3 times, then sent to the dropped-records queue (alarmed). It
    runs on every delivery for a subscriber confirmed via the code, so a
    redelivery recovers a lost grant; a grant this order already wrote is not
    written again (the log is append only)."""
    name = consent.table_name()
    if not name:
        return
    row = table.get_item(Key=m.sub_key(tenant_id, sid)).get("Item") or {}
    if not row.get("email") or row.get("status") != "subscribed" or row.get("confirmedVia") != "code_used":
        return
    log, ref = dynamo.table(name), order.get("orderId")
    subject = consent.subject(tenant_id, consent.EMAIL, row["email"])
    if any(r.get("action") == consent.GRANT and r.get("source") == "welcome_offer" and r.get("ref") == ref
           for r in consent.history(log, tenant_id, subject)):
        return
    version = row.get("consentVersion")
    consent.grant(log, tenant_id=tenant_id, restaurant=row.get("restaurantName"),
                  version=version if version in consent.TEXTS else "welcome_offer_v1",
                  channels=[consent.EMAIL], email=row["email"], location_id=order.get("locationId"),
                  source="welcome_offer", ref=ref)


# --- SES events -------------------------------------------------------------------------

def _ses(detail):
    kind = detail.get("eventType") or detail.get("notificationType")
    message_id = (detail.get("mail") or {}).get("messageId")
    if kind not in ("Bounce", "Complaint", "Delivery") or not message_id:
        return
    table = _table()
    ref = table.get_item(Key={"PK": f"MSG#{message_id}", "SK": "MSG"}).get("Item")
    if not ref:
        return
    tenant_id, campaign_id, sid = ref["tenantId"], ref.get("campaignId"), ref["subscriberId"]
    if kind == "Delivery":
        m.bump_campaign(table, tenant_id, campaign_id, delivered=1)
        return
    if kind == "Bounce" and (detail.get("bounce") or {}).get("bounceType") != "Permanent":
        return  # transient: mailbox full, try again next campaign
    status = "bounced" if kind == "Bounce" else "complained"
    try:
        table.update_item(
            Key=m.sub_key(tenant_id, sid),
            UpdateExpression="SET #st = :s, suppressedAt = :now",
            ConditionExpression="attribute_exists(PK)",
            ExpressionAttributeNames={"#st": "status"},
            ExpressionAttributeValues={":s": status, ":now": m.now_iso()})
    except ClientError as exc:
        if not dynamo.conditional_failed(exc):
            raise
    m.bump_campaign(table, tenant_id, campaign_id, **{status: 1})
    logger.info(json.dumps({"marketing": status, "tenantId": tenant_id, "campaignId": campaign_id}))
    if kind == "Complaint" and consent.table_name():
        # "This is spam" is a withdrawal: the consent log records it too.
        email = (table.get_item(Key=m.sub_key(tenant_id, sid)).get("Item") or {}).get("email")
        subject_id = ref.get("consentSubject")  # review requests: the guest may have no subscriber row
        if email or subject_id:
            consent.withdraw(dynamo.table(consent.table_name()), tenant_id=tenant_id, channel=consent.EMAIL,
                             identifier=email, subject_id=None if email else subject_id, source="complaint",
                             actor="ses")


def handler(event, context):
    if event.get("source") == "aws.ses" or "detail-type" in event:
        _ses(event.get("detail") or {})
        return {"ok": True}
    failures = []
    reservations = os.environ.get("RESERVATION_TABLE_NAME")
    orders = os.environ.get("ORDER_TABLE_NAME")
    for record in event.get("Records") or []:
        try:
            ddb = record.get("dynamodb") or {}
            try:
                new, old = _image(ddb.get("NewImage")), _image(ddb.get("OldImage"))
            except (KeyError, TypeError, ValueError):
                # a record that cannot be read never will be: skip, do not block the stream
                logger.exception("marketing-sync skipped an unreadable record")
                continue
            if not new:
                continue
            name = _table_name_of(record.get("eventSourceARN"))
            if name == reservations:
                _reservation(new, old)
            elif name == orders:
                _order(new, old)
        except Exception:  # noqa: BLE001  any failure while handling a record is retried up to 3 times, then dropped
            logger.exception("marketing-sync record failed")
            seq = (record.get("dynamodb") or {}).get("SequenceNumber")
            if seq:
                failures.append({"itemIdentifier": seq})
    return {"batchItemFailures": failures}

