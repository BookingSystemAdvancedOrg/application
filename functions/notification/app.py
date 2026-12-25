"""notification

TRIGGER:
    DynamoDB Streams (event source mappings, ReportBatchItemFailures):
      * Reservation table - filtered upstream to INSERT/MODIFY records whose
        NewImage carries a ``notice`` (shared/reservations.py). Handled here.
      * Order table - filtered upstream the same way (a ``notice`` on the
        order, shared/orders.py). Handled here.
      * Catering-requests table - same notice contract
        (shared/catering.py, shared/catering_messages.py): guest e-mail /
        SMS with their magic link, restaurant SMS / e-mail with a link into
        the admin app.

PURPOSE:
    Tells guests and restaurants about table bookings, orders, catering and
    feature notices. Table bookings:

      notice type               guest (email + SMS*)      restaurant (email)
      confirmed                 confirmation + link       new online booking
      changed                   new date/time + link      -
      changed_by_guest          new booking + link        guest changed it
                                (the guest changed it     (any source)
                                from the manage link)
      card_added                card saved + terms        -
                                (the card link of a booking that grew past
                                the threshold; texted like the link)
      cancelled_by_guest        cancellation receipt      guest cancelled
      cancelled_by_restaurant   cancellation notice       -
      reminder                  reminder + cancel link    -
      fee_charged               fee receipt               -
      fee_refunded              refund receipt (amount,   -
                                restaurant's reason)
      fee_failed                -                         charge failed (any source)
      fee_refund_failed         -                         a fee refund came back
                                                          (refund.failed)

    * SMS only when the tenant enabled it (tenant.notifications.sms) and
      the booking has a Nordic phone number (+46, +45, +47, +358, +354;
      SMS_ALLOWED_PREFIXES) - other numbers get the email only, so the
      public booking form can't be used to send SMS to expensive foreign
      numbers. One exception to the setting: the confirmation of a booking
      made with a card link by SMS (the item carries guaranteeLink: a phone
      booking by staff or the AI agent) is always texted, because that SMS
      told the guest the confirmation comes by SMS; the Nordic rule still
      applies. The same for a cancellation by the restaurant
      (cancelled_by_restaurant), for a booking the phone assistant made without
      an e-mail address (confirmed, changed, cancelled_by_guest;
      reservations.always_texted), and in dev (ENVIRONMENT=dev) for every
      notice but the reminder. Restaurant emails go to the location's email
      unless tenant.notifications.staffEmails is false.

    A record is sent once per notice id: when OldImage carries the same
    notice id the write was about something else and is skipped. Notices
    older than 24 h (e.g. a replayed DLQ batch) are dropped, not sent late.
    With REQUEST_GUARD_TABLE_NAME set, a sent marker (sent#<sha256 of
    table, item key and notice id>, TTL 2 days) is claimed with a
    conditional put before sending: state "sending" with leaseUntil = when
    this run must have ended, then state "sent" once the record is done. A
    record whose marker says sent (or has no state: written before the
    leases) already went out (stream retry, dlq-replay of a whole failed
    range) and is skipped. One left on "sending" by a run that was killed is
    sent again when its lease has expired; while the lease runs the record is
    returned as failed, after waiting for the lease as long as this run can: the
    stream gives up after 5 quick retries, which a lease of 28 s outlives. A record that raises gives its marker
    back. Table unset or unreachable: sent without the check.
    So nothing is lost, and the price is a rare duplicate: when SES or SNS
    took the message but the answer never arrived (timeout), or the run was
    killed between the send and "sent".

    Every SES, SNS and S3 call ends within about 17 s (2 tries of 2 s connect
    and 6 s read), and with less than 18 s left no further record is started:
    it is returned as failed and the next run begins with it.

    A failing record ends the batch: Lambda redelivers from the first
    reported sequence number, so later records are left for that
    redelivery instead of being sent twice.

    Delivery: the guest email is sent first; a retryable failure there
    fails just that record (batchItemFailures) so it is retried without
    resending anything, and so does one in the restaurant email when nothing
    went to the guest (fee_failed). After the guest email went out, SMS and restaurant
    email failures are logged, never retried - a guest never gets the same
    email twice because of a failing SMS.

    Catering: the owner steps go first. With REQUEST_GUARD_TABLE_NAME every
    step has its own sent marker (<record marker>#<step>), so a retryable
    failure on any step retries the record and the retry sends only the
    steps that did not go out. Without the guard only a failure before
    anything went out is retried. CATERING_OWNER_NOT_NOTIFIED (alarm) is
    logged once per record when the owner had to be told and no owner
    channel worked (no contact at all, or every owner step failed and the
    record is not retried); a missing SMS number alone is no alert.

    The SMS carries one link, "Avboka" (the manage link with ?steg=avboka),
    as a short link (shared/short_link.py, purpose manage) so it fits one
    part; the row could not be written: the long link.
    The manage link is rebuilt from the booking (shared/manage_link.py) on
    the tenant's site (shared/site.py): its own domain once attached, else
    its slug address (<slug>.booqy.se); in dev without either on
    CUSTOMER_SITE_URL with ?restaurang=<slug>. Without any the message has
    no link.

    Food orders (shared/order_messages.py):

      notice type        guest
      order_confirmed    receipt e-mail (paid) - no SMS yet
      order_started      SMS "the restaurant has started on your order,
                         ready around HH:MM / served at table X" - when
                         staff press "Påbörja"; e-mail when no SMS can be sent
      order_ready        SMS "ready to collect" - pickup orders; e-mail when
                         no SMS can be sent
      order_refunded     e-mail + SMS (owner refund without cancelling: amount,
                         the restaurant's message in the e-mail)
      order_cancelled    e-mail + SMS (declined or cancelled by the restaurant,
                         refund amount in the e-mail)
      order_refund_failed  the RESTAURANT only (location e-mail, else the
                         tenant's reply-to; sent even with staff e-mails off,
                         like fee_failed): a refund came back (refund.failed),
                         pay the guest back another way
      order_gift_card_unreturned  the RESTAURANT only, the same way: a
                         cancelled order's gift card is void, pay its part back

    Feature notices (CONTRACTS.md 9.4): a direct invoke (InvocationType
    Event, retries 0) with {"notice": {"version": 1, "kind":
    "<feature-id>.<message>", "tenantId", "locationId"?, "channel": "email" |
    "sms", "to", "subject"?, "text", "html"?, "replyTo": "location" |
    "tenant" | null}} sends one message the feature already wrote, with the
    restaurant's sender name and From, Reply-To, the SMS prefixes, part
    counting and the dev outbox. A bad payload is logged (never `to` or the
    text) and dropped. A caller that must know the outcome invokes with
    RequestResponse and reads the return value {"status": "sent" |
    "dropped", "reason"?}; a send that fails (SNS, SES) raises, which that
    caller sees as a FunctionError (nothing was sent). That is how
    create-pending-reservation texts a staff phone booking's card link
    (kind reservations.guarantee-link, counted as a booking SMS).

    SMS allowance: every SMS sent here counts one against the restaurant's
    smsPerMonth (plan limit, Booqy Console may override; calendar month,
    Europe/Stockholm; shared/sms_quota.py, atomic counter in the finance
    table, a fiction number held in the dev outbox counts nothing). When the
    month's allowance is used up the SMS is not sent: the guest gets the
    same message by e-mail when there is an address (the booking, order and
    catering e-mails; a feature notice may carry ``fallbackEmail``), otherwise
    it is dropped (a direct notice answers {"status": "dropped", "reason":
    "sms_limit"}; with the e-mail {"status": "sent", "via": "email"}). The
    miss is recorded (fellBack on the month's row). The same happens when all
    restaurants together would pass SMS_PLATFORM_PARTS_PER_MONTH (below AWS's
    monthly SMS spend limit), logged as smsAllowance platform_limit. Orders still text both
    messages (started, ready) within the allowance.

    Order SMS don't depend on tenant.notifications.sms - telling the guest
    the food is ready is what ordering is - but still go to Nordic numbers
    only. The same once-per-notice-id and 24 h rules apply.

ENV_VARS:
    ENVIRONMENT, TENANT_TABLE_NAME, LOCATION_TABLE_NAME, LOCATION_ID_INDEX_NAME,
    RESERVATION_TABLE_NAME, ORDER_TABLE_NAME, CATERING_REQUESTS_TABLE_NAME
    (route those tables' stream records), CATERING_LINK_SIGNING_KEY_SECRET_ARN,
    NO_REPLY_EMAIL_ADDRESS (SES From), ADMIN_DASHBOARD_URL, SITE_DOMAIN, CUSTOMER_SITE_URL,
    RESERVATION_LINK_KEY_SECRET_ARN,
    SMS_ALLOWED_PREFIXES (optional, comma-separated, default the Nordic codes),
    MAIL_OUTBOX_BUCKET_NAME (dev only, optional - see "Dev mail outbox"),
    SES_CONFIGURATION_SET (optional, the transactional SES configuration set),
    REQUEST_GUARD_TABLE_NAME (optional, sent markers; unset: no marker),
    SHORT_LINK_BASE (optional, short links of restaurants without a live site of their own),
    SMS_PLATFORM_PARTS_PER_MONTH (optional, SMS parts of all restaurants together; unset: no cap)

DEV MAIL OUTBOX:
    When MAIL_OUTBOX_BUCKET_NAME is set (infrastructure var.mail_outbox,
    never in prod) a copy of every email and SMS is saved to that bucket as
    JSON (best effort). Dev sends for real to everyone, like prod, except to
    fiction recipients (a PTS fiction number, an address at example.*, .test,
    .invalid): those only land in the outbox (shared/dev_mail.py). While dev's
    SES is in the sandbox an unverified recipient is refused by SES; that is
    logged and the outbox copy is the record. The operator console lists the
    outbox ("Mail outbox"). Keys are outbox/<inverted epoch ms>-<id>.json so a
    listing is newest first. ENVIRONMENT=prod ignores the setting.

    FINANCE_TABLE_NAME -- finance table: +1 emails per email, and per SMS +1
        sms plus the message's parts (smsParts and by type: smsBooking,
        smsReminder, smsOrder, smsCatering; shared/sms.py) on the
        restaurant's and the location's day rows (shared/finance.py). The
        parts are what the restaurant is invoiced for. Unset: not counted.

AWS RESOURCE ACCESS:
    Stream read on the three tables; GetItem/Query on the tenant table and
    GetItem on locations (tenant-context policy); ses:SendEmail on the
    no-reply identity (also SES v2 SendEmail with raw content: the booking
    confirmation carries its .ics, same IAM action); sns:Publish (SMS,
    Resource "*" by AWS design); GetSecretValue on the link signing key;
    UpdateItem on the finance table (counters, and the SMSMONTH# allowance row); PutItem/DeleteItem on the
    request-guard table (sent markers); PutItem on the reservation table's LINK#* rows
    (short links); dev only: s3:PutObject on the mail outbox's outbox/* prefix.
"""

import hashlib
import json
import logging
import math
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.utils import formataddr, parseaddr

import boto3
from boto3.dynamodb.types import TypeDeserializer
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from shared import catering, catering_messages, finance, manage_link, messages
from shared import contracts, marketing, order_messages, orders, site, sms, sms_quota, tenant
from shared import calendar_invite, dev_mail, dynamo, reservations, short_link

logger = logging.getLogger()
logger.setLevel(logging.INFO)

_deserializer = TypeDeserializer()
_STALE_AFTER = timedelta(hours=24)
_SENT_MARKER_TTL = timedelta(days=2)  # sent markers in the guard table
_SENDING, _SENT = "sending", "sent"
_CLIENT_CONFIG = Config(connect_timeout=2, read_timeout=6, retries={"mode": "standard", "total_max_attempts": 2})
_START_SECONDS = 18  # with less time left, a record waits for the next run
_END_SECONDS = 3  # kept free for the answer when waiting for another run's lease
_FULL_RUN_SECONDS = 28  # the Lambda timeout, when there is no context to ask
_SENDER_ID = re.compile(r"[A-Za-z0-9 ]{1,11}")
_RETRYABLE = {
    "Throttling", "ThrottlingException", "TooManyRequestsException", "ServiceUnavailable",
    "ServiceUnavailableException", "InternalFailure", "InternalError", "RequestTimeout",
    "RequestTimeoutException", "LimitExceededException",
}
_STAFF_NOTICES = {"confirmed", "cancelled_by_guest"}
_clients = {}
_run = {"leaseUntil": 0}  # when this run has surely ended (epoch seconds), set by handler()


def _client(name):
    if name not in _clients:
        _clients[name] = boto3.client(name, config=_CLIENT_CONFIG)
    return _clients[name]


def _now():
    return datetime.now(timezone.utc)


class Retry(Exception):
    """A transient failure before anything was sent - retry the record.
    ``lease_until`` (epoch seconds) when another run holds it."""

    def __init__(self, *args, lease_until=0):
        super().__init__(*args)
        self.lease_until = lease_until


def _image(raw):
    return {k: _deserializer.deserialize(v) for k, v in (raw or {}).items()}


def _table_name_of(arn):
    # arn:aws:dynamodb:<region>:<account>:table/<name>/stream/<label>
    parts = (arn or "").split(":table/", 1)
    return parts[1].split("/", 1)[0] if len(parts) == 2 else None


def _error_code(exc):
    """The AWS error code of a ClientError (MessageRejected = SES sandbox or an unverified address)."""
    if isinstance(exc, ClientError):
        return exc.response.get("Error", {}).get("Code") or "unknown"
    return type(exc).__name__


def _retryable(exc):
    if isinstance(exc, BotoCoreError):
        return True
    return isinstance(exc, ClientError) and exc.response.get("Error", {}).get("Code") in _RETRYABLE


# --- where the guest's link points ----------------------------------------------------

def _site(tenant_id, tenant_row):
    """(base_url, slug) of the tenant's public site (shared/site.py), or (None, None)."""
    try:
        return site.base(tenant_id, tenant_row)
    except (BotoCoreError, ClientError) as exc:
        if _retryable(exc):
            raise Retry from exc
        raise


# --- sending ---------------------------------------------------------------------------

def _from_address(tenant_row, location):
    display = messages.restaurant_name(tenant_row, location).replace('"', "").replace("\n", " ")[:60]
    return formataddr((display, os.environ["NO_REPLY_EMAIL_ADDRESS"]), charset="utf-8")


def _reply_to(tenant_row, location):
    address = (location or {}).get("email") or tenant_row.get("replyToEmail") or tenant_row.get("contactEmail")
    return [address] if address else []


# --- dev mail outbox --------------------------------------------------------------------

_INVERT_MS = 10 ** 13 - 1


def _outbox_bucket():
    if os.environ.get("ENVIRONMENT") == "prod":
        return None
    return os.environ.get("MAIL_OUTBOX_BUCKET_NAME") or None


def _to_outbox(bucket, entry):
    """Save one message to the dev outbox. A failure is retryable like SES."""
    now = _now()
    message_id = f"{_INVERT_MS - int(now.timestamp() * 1000):013d}-{uuid.uuid4().hex[:12]}"
    body = {"id": message_id, "at": now.isoformat().replace("+00:00", "Z"), **entry}
    try:
        _client("s3").put_object(
            Bucket=bucket, Key=f"outbox/{message_id}.json",
            Body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            ContentType="application/json; charset=utf-8",
        )
    except (BotoCoreError, ClientError):
        logger.exception("mail outbox write failed")
        raise
    logger.info("saved %s to the dev mail outbox: %s", entry.get("channel"), message_id)


def _raw_email(to, subject, text, html_body, *, source, reply_to, attachments):
    """MIME bytes: text + html alternatives, then the attachments
    ((filename, content type, str) each, base64 so CRLF survives)."""
    msg = EmailMessage(policy=policy.SMTP.clone(cte_type="7bit"))  # SES: 7-bit safe MIME
    msg["From"], msg["To"], msg["Subject"] = source, to, subject
    if reply_to:
        msg["Reply-To"] = ", ".join(reply_to)
    msg.set_content(text)
    if html_body:
        msg.add_alternative(html_body, subtype="html")
    for filename, content_type, data in attachments:
        rest = content_type.partition("/")[2]  # text/... only: data is a str
        subtype, *params = [p.strip() for p in rest.split(";")]
        extra = dict(p.split("=", 1) for p in params if "=" in p and not p.startswith("charset="))
        msg.add_attachment(data, subtype=subtype, filename=filename, cte="base64", params=extra)
    return msg.as_bytes()


def _send_email(to, subject, text, html_body, *, source, reply_to, tenant_id=None, location_id=None,
                attachments=None):
    bucket = _outbox_bucket()
    if bucket:
        entry = {"channel": "email", "to": to, "from": source, "replyTo": reply_to,
                 "subject": subject, "text": text, "html": html_body}
        if attachments:
            entry["attachments"] = [{"filename": f, "contentType": c, "content": d} for f, c, d in attachments]
        if dev_mail.deliver_email(to):
            # Dev sends for real (testers book and order with their own address) and the outbox
            # keeps a best-effort copy. While dev's SES is in the sandbox an unverified
            # recipient is refused: the outbox copy is then the record, not an error.
            refused = False
            try:
                _ses_send(to, subject, text, html_body, source=source, reply_to=reply_to, attachments=attachments)
            except ClientError as exc:
                if not dev_mail.sandbox_refusal(exc, to, source):
                    raise
                refused = True
                logger.info("dev SES sandbox: recipient not verified, kept in the outbox only")
            if not refused:  # SES sent nothing when it refused, so nothing is counted
                finance.count(tenant_id, emails=1, location_id=location_id)
            try:
                _to_outbox(bucket, entry)
            except (BotoCoreError, ClientError):
                logger.warning("could not copy the email to the dev mail outbox", exc_info=True)
            return
        _to_outbox(bucket, entry)
        finance.count(tenant_id, emails=1, location_id=location_id)
        return
    _ses_send(to, subject, text, html_body, source=source, reply_to=reply_to, attachments=attachments)
    finance.count(tenant_id, emails=1, location_id=location_id)


def _ses_send(to, subject, text, html_body, *, source, reply_to, attachments=None):
    if attachments:
        # SES v2 SendEmail with raw content: the same ses:SendEmail action
        # and configuration set as the simple path, so no IAM change.
        extra = {}
        if os.environ.get("SES_CONFIGURATION_SET"):
            extra["ConfigurationSetName"] = os.environ["SES_CONFIGURATION_SET"]
        raw = _raw_email(to, subject, text, html_body, source=source, reply_to=reply_to, attachments=attachments)
        _client("sesv2").send_email(
            FromEmailAddress=source, Destination={"ToAddresses": [to]},
            Content={"Raw": {"Data": raw}}, **extra,
        )
        return
    message = {"Subject": {"Data": subject, "Charset": "UTF-8"},
               "Body": {"Text": {"Data": text, "Charset": "UTF-8"}}}
    if html_body:
        message["Body"]["Html"] = {"Data": html_body, "Charset": "UTF-8"}
    extra = {}
    if os.environ.get("SES_CONFIGURATION_SET"):
        extra["ConfigurationSetName"] = os.environ["SES_CONFIGURATION_SET"]  # transactional, not marketing
    _client("ses").send_email(
        Source=source, Destination={"ToAddresses": [to]}, Message=message,
        ReplyToAddresses=reply_to, **extra,
    )


def sms_allowed(phone):
    """SMS go to Nordic numbers only: a booking form open to anyone must not
    be a way to send SMS to expensive foreign numbers (SMS pumping). Other
    guests still get the e-mail."""
    return isinstance(phone, str) and phone.startswith(sms.allowed_prefixes())


def _send_sms(phone, text, tenant_row, location_id=None, kind="booking", fallback=None):
    """Sends one SMS and counts it (finance parts, and one of the restaurant's
    smsPerMonth allowance). Returns "sms", or "email" / "dropped" when the
    month's allowance is used up: then nothing is texted, ``fallback()`` (the
    caller's way to give the guest the same message by e-mail, returning True
    when the guest has it) is tried, and the miss is recorded
    (shared/sms_quota.py). Without a fallback, or when it returns False, the
    message is dropped (logged without contents). The SMS is written in the GSM
    alphabet when it can be (sms.to_gsm); e-mails keep the exact spelling."""
    text = sms.to_gsm(text)
    parts = sms.parts(text)
    attributes = {"AWS.SNS.SMS.SMSType": {"DataType": "String", "StringValue": "Transactional"}}
    sender = (tenant_row.get("senderName") or "").strip()
    # Alphanumeric sender id: 1-11 letters/digits, at least one letter.
    if _SENDER_ID.fullmatch(sender) and re.search(r"[A-Za-z]", sender):
        attributes["AWS.SNS.SMS.SenderID"] = {"DataType": "String", "StringValue": sender.replace(" ", "")}
    bucket = _outbox_bucket()
    held = bool(bucket) and not dev_mail.deliver_sms(phone)  # dev: only fiction numbers are held back
    tenant_id = tenant_row.get("tenantId")
    month = None
    if not held:  # a held message is texted to nobody, so it uses none of the allowance
        allowed, month = sms_quota.claim(tenant_id, sms_quota.limit_of(tenant_row))
        if not allowed:
            return _over_allowance(tenant_id, kind, month, fallback)
        allowed, platform_month = sms_quota.claim_platform(parts)
        if not allowed:
            sms_quota.release(tenant_id, month)
            return _over_allowance(tenant_id, kind, month, fallback, reason="platform_limit")
        try:
            _client("sns").publish(PhoneNumber=phone, Message=text, MessageAttributes=attributes)
        except Exception:
            sms_quota.release(tenant_id, month)  # a retried record must not use the slot twice
            sms_quota.release_platform(parts, platform_month)
            raise
    # Counted in parts (what the restaurant is invoiced for) and by type, on
    # the Swedish day: the invoice's period runs from the 25th to the 24th.
    finance.count(tenant_id, location_id=location_id, day=finance.billing_day(),
                  **finance.sms_counters(parts, kind))
    if bucket:
        entry = {"channel": "sms", "to": phone, "from": sender or None, "text": text}
        if held:
            # A fiction number (dev twin data): the outbox is the only record. A failure is
            # retryable like a failed publish.
            _to_outbox(bucket, entry)
            return "sms"
        # A copy for the outbox - best effort, the SMS itself already went out.
        try:
            _to_outbox(bucket, entry)
        except (BotoCoreError, ClientError):
            logger.warning("could not copy the SMS to the dev mail outbox", exc_info=True)
    return "sms"


def _over_allowance(tenant_id, kind, month, fallback, reason="used_up"):
    """The month's SMS allowance is used up (or Booqy's own at AWS, reason
    platform_limit, which an alarm looks for in the log): the guest gets the message by
    e-mail when the caller can (fallback() is True), else it is dropped.
    A failing fallback raises like any send, so the record is retried."""
    by_email = bool(fallback()) if fallback else False
    sms_quota.record_fallback(tenant_id, month)
    outcome = "email" if by_email else "dropped"
    logger.info(json.dumps({"smsAllowance": reason, "outcome": outcome, "kind": kind, "tenantId": tenant_id,
                            "month": month}))
    return outcome


def _settings(tenant_row):
    raw = tenant_row.get("notifications")
    raw = raw if isinstance(raw, dict) else {}
    return {"sms": raw.get("sms") is True, "staffEmails": raw.get("staffEmails") is not False}


def _tenant_context(new, kind, optional_location=False):
    """(tenant row, location) of a notice's record, or None (logged once) when
    the tenant is not active or the location is gone. A retryable AWS error
    retries the record. With ``optional_location`` a notice without a
    locationId is fine and its location is None."""
    tenant_id, location_id = new.get("tenantId"), new.get("locationId")
    try:
        tenant_row = tenant.get_tenant(tenant_id) if tenant_id else None
        location = tenant.get_location(tenant_id, location_id) if tenant_row and (
            location_id or not optional_location) else None
    except (BotoCoreError, ClientError) as exc:
        if _retryable(exc):
            raise Retry from exc
        raise
    if not tenant_row or tenant_row.get("status") != "active" or (not location and not (
            optional_location and not location_id)):
        logger.warning(json.dumps({"skipped": "notice", "reason": "inactive", "kind": kind, "tenantId": tenant_id,
                                   "locationId": location_id, "tenantFound": bool(tenant_row),
                                   "locationFound": bool(location)}))
        return None
    return tenant_row, location


# --- one reservation record -----------------------------------------------------------------

def _sms_links(item, base, slug):
    """The addresses of the SMS's one link, "Avboka" (the manage page opened on
    its cancel step), best first: a short link on the restaurant's own site when
    it is live, then on SHORT_LINK_BASE. The long link when there is no short one."""
    long_url = manage_link.url(base, item, slug=slug, cancel=True)
    own = f"{base}/api/k" if base and not slug else ""
    bases = [b for b in (own if short_link.PLAIN_URL.fullmatch(own) else None, short_link.base()) if b]
    if not long_url or not bases or not item.get("endsAt"):
        return [long_url]
    try:
        code = manage_link.short_code(item)
        short_link.put_manage(code, table=reservations.reservation_table(),
                              target=manage_link.page(base, item, slug=slug, cancel=True), item=item,
                              link_version=manage_link.version(item), ends_at=reservations.parse_iso(item["endsAt"]))
    except (BotoCoreError, ClientError, ValueError) as exc:
        logger.warning(json.dumps({"shortLink": "not_written", "reservationId": item.get("reservationId"),
                                   "code": _error_code(exc)}))
        return [long_url]
    return [short_link.url(code, b) for b in bases]


def _reservation(record):
    new = _image(record["dynamodb"].get("NewImage"))
    old = _image(record["dynamodb"].get("OldImage"))
    notice, skipped = _fresh_notice(new, old, messages.GUEST_NOTICES + messages.STAFF_ONLY_NOTICES)
    if not notice:
        return skipped

    kind = notice["type"]
    tenant_id, location_id = new.get("tenantId"), new.get("locationId")
    context = _tenant_context(new, kind)
    if not context:
        return "inactive"
    tenant_row, location = context
    settings = _settings(tenant_row)
    base, slug = _site(tenant_id, tenant_row)
    link = manage_link.url(base, new, slug=slug)
    source = _from_address(tenant_row, location)
    reply_to = _reply_to(tenant_row, location)
    sent = []

    staff_only = kind in messages.STAFF_ONLY_NOTICES
    email = None if staff_only else new.get("customerEmail")
    if email:
        subject, text, html_body = messages.guest_email(kind, new, tenant_row, location, link)
        attachments = None
        if kind == "confirmed":
            try:
                attachments = [(calendar_invite.FILENAME, calendar_invite.CONTENT_TYPE,
                                calendar_invite.booking_ics(new, tenant_row, location, link, now=_now()))]
            except Exception:  # noqa: BLE001 - the confirmation goes out with or without the .ics
                logger.exception("no .ics for %s", new.get("reservationId"))
        try:
            _send_email(email, subject, text, html_body, source=source, reply_to=reply_to, tenant_id=tenant_id,
                        location_id=location_id, attachments=attachments)
            sent.append("guest_email")
        except (BotoCoreError, ClientError) as exc:
            if _retryable(exc):
                raise Retry from exc
            logger.error(json.dumps({"failed": "guest_email", "reservationId": new.get("reservationId"),
                                     "kind": kind, "code": _error_code(exc)}))

    phone = None if staff_only else new.get("customerPhone")
    # A booking made with a card link by SMS (guaranteeLink): the guest was
    # told the confirmation comes by SMS once the card is saved, so it does,
    # whatever the tenant's SMS setting. Still Nordic numbers only.
    # A cancellation by the restaurant is always texted too: the guest must hear
    # it at once, possibly hours before the slot, whatever the SMS setting.
    # In dev every booking notice but the reminder is texted whatever the setting
    # (a developer's test booking must never end in a silent skip); reminders
    # still follow it so seeded bookings with fake numbers are not texted.
    dev_test = os.environ.get("ENVIRONMENT") == "dev" and kind != "reminder"
    # The card of a link Booqy texted (cardLink): the guest hears it the same way.
    sms_on = (settings["sms"] or kind == "cancelled_by_restaurant" or dev_test
              or reservations.always_texted(new, kind)
              or (kind == "confirmed" and isinstance(new.get("guaranteeLink"), dict))
              or (kind == "card_added" and isinstance(new.get("cardLink"), dict)))
    if phone and new["notice"].get("smsBy") == "card_link":
        # Staff changed the booking and the card link SMS (mark-arrived) says
        # the new time and party: one SMS, not two. The email still goes.
        logger.info(json.dumps({"skipped": "guest_sms", "reason": "card_link",
                                "reservationId": new.get("reservationId")}))
        phone = None
    if phone and sms_on and not sms_allowed(phone):
        logger.info(json.dumps({"skipped": "guest_sms", "reason": "country",
                                "reservationId": new.get("reservationId")}))
        phone = None
    if phone and not sms_on:
        logger.info(json.dumps({"skipped": "guest_sms", "reason": "sms_off", "kind": kind,
                                "reservationId": new.get("reservationId")}))
    if phone and sms_on:
        try:
            links = _sms_links(new, base, slug) if kind in messages.WITH_LINK else [None]
            # The restaurant's own address, unless Booqy's shorter one saves a (paid) part.
            text = min((messages.guest_sms(kind, new, tenant_row, location, sms_link) for sms_link in links),
                       key=lambda t: sms.parts(sms.to_gsm(t)))
            # Over the month's allowance the guest has the same message by e-mail: the guest e-mail
            # above (when there is an address) is that message.
            if _send_sms(phone, text, tenant_row, location_id, kind="reminder" if kind == "reminder" else "booking",
                         fallback=lambda: "guest_email" in sent) == "sms":
                sent.append("guest_sms")
        except (BotoCoreError, ClientError) as exc:
            if not sent and _retryable(exc):
                raise Retry from exc
            logger.error(json.dumps({"failed": "guest_sms", "reservationId": new.get("reservationId"),
                                     "code": _error_code(exc)}))
        except Exception:  # noqa: BLE001 - never resend the email over an SMS bug
            if not sent:
                raise
            logger.exception("guest_sms failed for %s", new.get("reservationId"))

    staff_to = location.get("email") or tenant_row.get("replyToEmail")
    # A guest's own change is news to the restaurant whoever made the booking.
    staff_wanted = staff_only or (settings["staffEmails"] and (
        (kind in _STAFF_NOTICES and new.get("source") == "online") or kind == "changed_by_guest"))
    if staff_wanted and staff_to:
        try:
            subject, text = messages.staff_email(kind, new, tenant_row, location,
                                                 os.environ.get("ADMIN_DASHBOARD_URL"))
            # No guest address in Reply-To either: contact details are in admin.
            _send_email(staff_to, subject, text, None, source=source,
                        reply_to=[], tenant_id=tenant_id, location_id=location_id)
            sent.append("staff_email")
        except Exception as exc:  # noqa: BLE001 - when the guest part is done: log, don't retry
            if not sent and _retryable(exc):
                raise Retry from exc
            logger.error(json.dumps({"failed": "staff_email", "reservationId": new.get("reservationId"),
                                     "code": _error_code(exc)}))
    elif staff_only:
        logger.error(json.dumps({"failed": "staff_email", "reason": "no_address",
                                 "reservationId": new.get("reservationId")}))

    logger.info(json.dumps({"notice": kind, "reservationId": new.get("reservationId"),
                            "tenantId": tenant_id, "sent": sent}))
    return "sent"


# --- one order record --------------------------------------------------------------------

def _fresh_notice(new, old, types):
    """The record's notice when it is new, current and of one of ``types``,
    else (None, reason)."""
    notice = new.get("notice")
    if not isinstance(notice, dict) or notice.get("type") not in types:
        return None, "no_notice"
    if isinstance(old.get("notice"), dict) and old["notice"].get("id") == notice.get("id"):
        return None, "same_notice"
    try:
        noticed_at = datetime.fromisoformat(str(notice.get("at")).replace("Z", "+00:00"))
    except ValueError:
        return None, "bad_notice"
    if _now() - noticed_at > _STALE_AFTER:
        logger.warning(json.dumps({"skip": "stale_notice", "notice": notice.get("type"), "id": notice.get("id"),
                                   "tenantId": new.get("tenantId")}))
        return None, "stale"
    return notice, None


_ORDER_STAFF_MAILS = {orders.NOTICE_REFUND_FAILED: order_messages.staff_refund_failed,
                      orders.NOTICE_GIFT_CARD_UNRETURNED: order_messages.staff_gift_card_unreturned}


def _order_staff_mail(kind, new, tenant_row, location, source):
    """The restaurant's e-mail about money it has to pay back by hand. A retryable
    SES error retries the record (nothing else was sent for it)."""
    staff_to = location.get("email") or tenant_row.get("replyToEmail")
    if not staff_to:
        logger.error(json.dumps({"failed": "staff_email", "reason": "no_address", "orderId": new.get("orderId")}))
        return "no_address"
    subject, text = _ORDER_STAFF_MAILS[kind](new, tenant_row, location, os.environ.get("ADMIN_DASHBOARD_URL"))
    try:
        _send_email(staff_to, subject, text, None, source=source, reply_to=[],
                    tenant_id=tenant_row.get("tenantId"), location_id=new.get("locationId"))
    except (BotoCoreError, ClientError) as exc:
        if _retryable(exc):
            raise Retry from exc
        raise
    logger.info(json.dumps({"notice": kind, "orderId": new.get("orderId"),
                            "sent": ["staff_email"]}))
    return "sent"


def _order(record):
    new = _image(record["dynamodb"].get("NewImage"))
    old = _image(record["dynamodb"].get("OldImage"))
    notice, skipped = _fresh_notice(new, old, orders.NOTICE_TYPES)
    if not notice:
        return skipped
    kind = notice["type"]
    tenant_id, location_id = new.get("tenantId"), new.get("locationId")
    context = _tenant_context(new, kind)
    if not context:
        return "inactive"
    tenant_row, location = context
    source = _from_address(tenant_row, location)
    if kind in _ORDER_STAFF_MAILS:
        return _order_staff_mail(kind, new, tenant_row, location, source)
    base, slug = _site(tenant_id, tenant_row)
    link = orders.status_url(base, new, slug=slug)
    reply_to = _reply_to(tenant_row, location)
    sent = []

    phone = new.get("customerPhone")
    if phone and not sms_allowed(phone):
        logger.info(json.dumps({"skipped": "guest_sms", "reason": "country", "orderId": new.get("orderId")}))
        phone = None
    if kind == orders.NOTICE_CONFIRMED:
        # Paid: the receipt. The confirmation SMS waits until the kitchen
        # presses "Påbörja" (order_started).
        wants_sms, wants_email = False, True
    elif kind in (orders.NOTICE_STARTED, orders.NOTICE_READY):
        wants_sms = kind == orders.NOTICE_STARTED or new.get("mode") == orders.PICKUP
        wants_email = not phone  # e-mail only when no SMS can be sent
    else:
        # Declined (cancelled) or refunded by the restaurant: the e-mail with
        # the amounts, and a short SMS so a guest who only gave a phone number
        # (or does not read mail) still hears about it.
        wants_sms, wants_email = True, True

    def order_email():
        """The order e-mail, once: the SMS fallback when the month's allowance is used up (True
        when the guest has it)."""
        if "guest_email" in sent:
            return True
        if not new.get("customerEmail"):
            return False
        subject, text, html_body = order_messages.email(kind, new, tenant_row, location, link)
        _send_email(new["customerEmail"], subject, text, html_body, source=source, reply_to=reply_to,
                    tenant_id=tenant_row.get("tenantId"), location_id=location_id)
        sent.append("guest_email")
        return True

    steps = []
    if wants_email and new.get("customerEmail"):
        steps.append("email")
    if wants_sms and phone:
        steps.append("sms")
    if kind in (orders.NOTICE_STARTED, orders.NOTICE_READY):
        steps.reverse()  # the SMS is the point; it goes first

    for step in steps:
        try:
            if step == "email":
                subject, text, html_body = order_messages.email(kind, new, tenant_row, location, link)
                _send_email(new["customerEmail"], subject, text, html_body, source=source, reply_to=reply_to,
                            tenant_id=tenant_row.get("tenantId"), location_id=location_id)
                sent.append("guest_email")
            else:
                if _send_sms(phone, order_messages.sms(kind, new, tenant_row, location, link), tenant_row,
                             location_id, kind="order", fallback=order_email) == "sms":
                    sent.append("guest_sms")
        except (BotoCoreError, ClientError) as exc:
            if not sent and _retryable(exc):
                raise Retry from exc
            logger.error(json.dumps({"failed": f"guest_{step}", "orderId": new.get("orderId"), "kind": kind,
                                     "code": _error_code(exc)}))
        except Exception:  # noqa: BLE001 - never resend what already went out
            if not sent:
                raise
            logger.exception("guest_%s failed for order %s", step, new.get("orderId"))

    logger.info(json.dumps({"notice": kind, "orderId": new.get("orderId"), "tenantId": tenant_id,
                            "sent": sent}))
    return "sent"


# --- one catering record -----------------------------------------------------------------

def _owner_contacts(tenant_row, location):
    settings = catering.settings_of(location)
    email = settings.get("notifyEmail") or location.get("email") or tenant_row.get("replyToEmail") \
        or tenant_row.get("contactEmail")
    # The first number that can get an SMS: a foreign or landline notifyPhone
    # falls through to the location's number instead of dropping the SMS.
    phone = next((p for p in (settings.get("notifyPhone"), location.get("phoneNumber"))
                  if sms_allowed(p) and sms.textable(p)), None)
    return email, phone


def _owner_not_notified(kind, new, tenant_id, reason):
    """The alert term: the owner had to be told and no owner channel worked."""
    logger.error(json.dumps({"alert": "CATERING_OWNER_NOT_NOTIFIED", "notice": kind,
                             "requestId": new.get("requestId"), "tenantId": tenant_id, "reason": reason}))


def _marker(key, state):
    return {"PK": key, "state": state, "ttl": int((_now() + _SENT_MARKER_TTL).timestamp())}


def _put_marker(table_name, key):
    """True when the marker was claimed (new, or left behind by a run that was
    killed), False when the message already went out. Raises Retry while
    another run holds it. Any other AWS error propagates."""
    try:
        dynamo.table(table_name).put_item(
            Item={**_marker(key, _SENDING), "leaseUntil": _run["leaseUntil"]},
            ConditionExpression="attribute_not_exists(PK) OR (#state = :sending AND leaseUntil < :now)",
            ExpressionAttributeNames={"#state": "state"},
            ExpressionAttributeValues={":sending": _SENDING, ":now": int(_now().timestamp())},
            ReturnValuesOnConditionCheckFailure="ALL_OLD",
        )
    except ClientError as exc:
        if not dynamo.conditional_failed(exc):
            raise
        # The row in an error is not deserialized: {"state": {"S": "sending"}}.
        row = _image(exc.response.get("Item"))
        if row.get("state") == _SENDING:
            raise Retry(lease_until=int(row.get("leaseUntil") or 0)) from exc
        return False
    return True


def _mark_sent(key):
    """The claimed message went out. Best effort: a marker left on "sending" can
    at worst give a duplicate when the record is replayed."""
    if not key:
        return
    try:
        dynamo.table(os.environ["REQUEST_GUARD_TABLE_NAME"]).put_item(Item=_marker(key, _SENT))
    except (BotoCoreError, ClientError) as exc:
        logger.warning(json.dumps({"sentMarker": "sent_not_written", "code": _error_code(exc)}))


def _claim_step(record_marker, name):
    """Per-step sent marker under the record's: the key when claimed (send
    it), False when this step went out on an earlier try, None when there is
    no guard (then a step after the first is never retried)."""
    if not record_marker:
        return None
    key = f"{record_marker}#{name}"
    try:
        return key if _put_marker(os.environ["REQUEST_GUARD_TABLE_NAME"], key) else False
    except (ClientError, BotoCoreError):
        pass
    logger.error(json.dumps({"sentMarker": "step_unavailable", "step": name}))
    return None


def _catering(record):
    new = _image(record["dynamodb"].get("NewImage"))
    old = _image(record["dynamodb"].get("OldImage"))
    if not str(new.get("SK", "")).startswith("REQUEST#"):
        return "skip"
    notice, skipped = _fresh_notice(new, old, catering.NOTICE_TYPES)
    if not notice:
        return skipped
    kind = notice["type"]
    tenant_id, location_id = new.get("tenantId"), new.get("locationId")
    context = _tenant_context(new, kind)
    if not context:
        return "inactive"
    tenant_row, location = context
    guest_mail, guest_sms, owner_mail, owner_sms = catering_messages.ROUTING[kind]
    base, slug = _site(tenant_id, tenant_row)
    guest_link = catering.guest_url(base, new, slug=slug)
    admin_link = catering.admin_url(os.environ.get("ADMIN_DASHBOARD_URL"), new)
    source = _from_address(tenant_row, location)
    owner_email, owner_phone = _owner_contacts(tenant_row, location)
    # The guest's SMS is the second channel (the e-mail may land in spam): Nordic mobile numbers
    # only. A landline or a foreign number gets the e-mail alone.
    phone = new.get("customerPhone") if sms.textable(new.get("customerPhone")) else None
    if guest_sms and new.get("customerPhone") and not phone:
        logger.info(json.dumps({"guestChannel": "guest_sms", "reason": "not_textable",
                                "requestId": new.get("requestId"), "notice": kind}))
    steps = []
    sent, done_before, unguarded = [], [], False  # the SMS fallbacks below read sent and done_before
    # Owner steps first: the owner has to act on these notices, so a transient
    # failure there retries the whole record while nothing has gone out yet.
    if owner_mail and owner_email:
        steps.append(("owner_email", lambda: _send_email(
            owner_email, *catering_messages.owner_email(kind, new, tenant_row, location, admin_link),
            source=source, reply_to=[new["customerEmail"]] if new.get("customerEmail") else [], tenant_id=tenant_id,
            location_id=location_id)))
    elif owner_mail:
        logger.warning(json.dumps({"ownerChannel": "owner_email", "reason": "no_contact",
                                   "requestId": new.get("requestId"), "tenantId": tenant_id}))
    if owner_sms and owner_phone:
        steps.append(("owner_sms", lambda: _send_sms(
            owner_phone, catering_messages.owner_sms(kind, new, tenant_row, location, admin_link), tenant_row, location_id, kind="catering",
            # the owner e-mail step carries the message, when it actually went out (now or on an earlier try)
            fallback=lambda: "owner_email" in sent or "owner_email" in done_before)))
    elif owner_sms:
        # A landline or no phone: normal for e-mail-only owners, not an alert.
        logger.info(json.dumps({"ownerChannel": "owner_sms", "reason": "no_contact",
                                "requestId": new.get("requestId"), "tenantId": tenant_id}))
    if guest_mail and new.get("customerEmail"):
        steps.append(("guest_email", lambda: _send_email(
            new["customerEmail"], *catering_messages.guest_email(kind, new, tenant_row, location, guest_link),
            source=source, reply_to=_reply_to(tenant_row, location), tenant_id=tenant_id, location_id=location_id)))
    if guest_sms and phone:
        steps.append(("guest_sms", lambda: _send_sms(
            phone, catering_messages.guest_sms(kind, new, tenant_row, location, guest_link), tenant_row, location_id, kind="catering",
            # the guest e-mail step carries it, when it actually went out (now or on an earlier try)
            fallback=lambda: "guest_email" in sent or "guest_email" in done_before)))
    # Each step has its own sent marker (with the guard table), so a retryable
    # failure after another step went out retries the record and the retry
    # skips what was already sent: neither side's message is lost or doubled.
    record_marker = _marker_key(_table_name_of(record.get("eventSourceARN")), record) \
        if os.environ.get("REQUEST_GUARD_TABLE_NAME") else None
    for name, send in steps:
        step = _claim_step(record_marker, name)
        if step is False:
            done_before.append(name)
            continue
        try:
            # An SMS over the allowance with no e-mail that went out reaches nobody: not "sent",
            # so the owner alert below still fires.
            if send() != "dropped":
                sent.append(name)
            _mark_sent(step)
            unguarded = unguarded or step is None
        except (BotoCoreError, ClientError) as exc:
            _release(step)
            if _retryable(exc) and not unguarded and (step or not (sent or done_before)):
                raise Retry from exc
            logger.error(json.dumps({"failed": name, "requestId": new.get("requestId"), "code": _error_code(exc)}))
        except Exception:  # noqa: BLE001 - never resend what already went out
            _release(step)
            if not (sent or done_before):
                raise
            logger.exception("%s failed for catering %s", name, new.get("requestId"))
    if (owner_mail or owner_sms) and not any(n.startswith("owner_") for n in sent + done_before):
        _owner_not_notified(kind, new, tenant_id, "send_failed" if any(
            n.startswith("owner_") for n, _ in steps) else "no_contact")
    logger.info(json.dumps({"notice": kind, "requestId": new.get("requestId"), "tenantId": tenant_id,
                            "sent": sent, **({"sentBefore": done_before} if done_before else {})}))
    return "sent"


# --- once per notice (sent markers) -------------------------------------------------------

def _marker_key(table_name, record):
    """``sent#<hash>`` of the table, the item's key and its notice id, or
    None when the record carries no notice id. Only a hash: no guest or
    tenant data in the guard table."""
    data = record.get("dynamodb") or {}
    new = _image(data.get("NewImage"))
    notice = new.get("notice")
    notice_id = notice.get("id") if isinstance(notice, dict) else None
    if not notice_id:
        return None
    keys = _image(data.get("Keys")) or {k: new[k] for k in ("PK", "SK") if k in new}
    raw = json.dumps([table_name, sorted((k, str(v)) for k, v in keys.items()), str(notice_id)])
    return "sent#" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _claim(table_name, record):
    """Claims the record's notice before anything is sent: the key when
    claimed, False when it was already sent (a stream retry or a DLQ replay
    of a range that partly went out), Retry while another run is sending it, None when there is nothing to guard
    with (no REQUEST_GUARD_TABLE_NAME, no notice id, or the table can't be
    reached: then it is sent, as before the markers)."""
    name = os.environ.get("REQUEST_GUARD_TABLE_NAME")
    key = _marker_key(table_name, record) if name else None
    if not key:
        return None
    try:
        return key if _put_marker(name, key) else False
    except ClientError as exc:
        logger.error(json.dumps({"sentMarker": "unavailable", "code": exc.response.get("Error", {}).get("Code")}))
    except BotoCoreError:
        logger.error(json.dumps({"sentMarker": "unavailable"}))
    return None


def _release(key):
    """Gives back a claim whose record sent nothing, so its retry can send."""
    if not key:
        return
    try:
        dynamo.table(os.environ["REQUEST_GUARD_TABLE_NAME"]).delete_item(Key={"PK": key})
    except (BotoCoreError, ClientError):
        # The retry will skip this notice as sent: say so loudly.
        logger.error(json.dumps({"sentMarker": "release_failed"}))


# --- feature notices (direct invoke) ----------------------------------------------------

_NOTICE_KIND = re.compile(r"([a-z][a-z-]*)\.([a-z][a-z-]*)")
_NOTICE_FIELDS = {"version", "kind", "tenantId", "locationId", "channel", "to", "subject", "text", "html",
                  "replyTo", "fallbackEmail"}


def _notice_payload(notice):
    """The checked notice, or raises ValueError (the reason, never the contents)."""
    if not isinstance(notice, dict) or set(notice) - _NOTICE_FIELDS or notice.get("version") != 1:
        raise ValueError("bad_envelope")
    match = _NOTICE_KIND.fullmatch(str(notice.get("kind") or ""))
    if not match or match.group(1) not in contracts.FEATURE_IDS.values():
        raise ValueError("bad_kind")
    if not isinstance(notice.get("tenantId"), str) or not notice["tenantId"]:
        raise ValueError("bad_tenant")
    if notice.get("locationId") is not None and not isinstance(notice["locationId"], str):
        raise ValueError("bad_location")
    if notice.get("replyTo") not in ("location", "tenant", None):
        raise ValueError("bad_reply_to")
    if not isinstance(notice.get("text"), str) or not notice["text"].strip():
        raise ValueError("bad_text")
    channel, to = notice.get("channel"), notice.get("to")
    if channel == "email":
        if not marketing.valid_email(to) or not isinstance(notice.get("subject"), str) or not notice["subject"]:
            raise ValueError("bad_email")
        if notice.get("html") is not None and not isinstance(notice["html"], str):
            raise ValueError("bad_html")
    elif channel == "sms":
        if not sms_allowed(to):
            raise ValueError("bad_phone")
    else:
        raise ValueError("bad_channel")
    return notice


def _direct_notice(notice):
    try:
        notice = _notice_payload(notice)
    except ValueError as exc:
        logger.warning(json.dumps({"directNotice": "dropped", "reason": str(exc)}))
        return {"status": "dropped", "reason": str(exc)}
    kind, tenant_id, location_id = notice["kind"], notice["tenantId"], notice.get("locationId")
    context = _tenant_context(notice, kind, optional_location=True)
    if not context:
        return {"status": "dropped", "reason": "inactive"}
    tenant_row, location = context
    if notice["channel"] == "email":
        reply_to = [] if notice.get("replyTo") is None else \
            _reply_to(tenant_row, location if notice["replyTo"] == "location" else None)
        _send_email(notice["to"], notice["subject"], notice["text"], notice.get("html"),
                    source=_from_address(tenant_row, location), reply_to=reply_to, tenant_id=tenant_id,
                    location_id=location_id)
    else:
        fallback = None
        if marketing.valid_email(notice.get("fallbackEmail")):  # a bad address never stops the SMS
            # The month's SMS allowance is used up: the same text goes to the guest by e-mail.
            def fallback():
                _send_email(notice["fallbackEmail"], f"Meddelande från {messages.restaurant_name(tenant_row, location)}",
                            notice["text"], None, source=_from_address(tenant_row, location),
                            reply_to=[] if notice.get("replyTo") is None else
                            _reply_to(tenant_row, location if notice["replyTo"] == "location" else None),
                            tenant_id=tenant_id, location_id=location_id)
                return True
        outcome = _send_sms(notice["to"], notice["text"], tenant_row, location_id, kind=kind, fallback=fallback)
        if outcome == "dropped":
            logger.info(json.dumps({"directNotice": "dropped", "reason": "sms_limit", "kind": kind,
                                    "tenantId": tenant_id}))
            return {"status": "dropped", "reason": "sms_limit"}
        if outcome == "email":
            logger.info(json.dumps({"directNotice": "sent", "kind": kind, "channel": "email",
                                    "reason": "sms_limit", "tenantId": tenant_id}))
            return {"status": "sent", "via": "email"}
    logger.info(json.dumps({"directNotice": "sent", "kind": kind, "channel": notice["channel"],
                            "tenantId": tenant_id}))
    return {"status": "sent"}


def _seconds_left(context):
    remaining = getattr(context, "get_remaining_time_in_millis", None)
    return remaining() / 1000 if callable(remaining) else _FULL_RUN_SECONDS


def _wait_for_lease(lease_until, context):
    """Returning at once would use up the stream's retries while the lease of a
    killed run still runs, and the message would end in the DLQ."""
    left = min(lease_until + 1 - _now().timestamp(), _seconds_left(context) - _END_SECONDS)
    if left > 0:
        time.sleep(left)


def _redeliver_from(sequence):
    return {"batchItemFailures": [{"itemIdentifier": sequence}] if sequence else []}


def handler(event, context):
    if isinstance(event, dict) and "notice" in event:
        return _direct_notice(event["notice"])
    reservation_table = os.environ.get("RESERVATION_TABLE_NAME")
    catering_table = os.environ.get("CATERING_REQUESTS_TABLE_NAME")
    order_table = os.environ.get("ORDER_TABLE_NAME")
    _run["leaseUntil"] = math.ceil(_now().timestamp() + _seconds_left(context)) + 1
    started = False
    for record in event.get("Records") or []:
        sequence = (record.get("dynamodb") or {}).get("SequenceNumber")
        table_name = _table_name_of(record.get("eventSourceARN"))
        if record.get("eventName") not in ("INSERT", "MODIFY"):
            continue
        if table_name == reservation_table:
            send = _reservation
        elif order_table and table_name == order_table:
            send = _order
        elif catering_table and table_name == catering_table:
            send = _catering
        else:
            continue
        # The first record always starts, whatever the Lambda timeout is set to.
        if started and _seconds_left(context) < _START_SECONDS:
            logger.info(json.dumps({"retry": sequence, "reason": "time"}))
            return _redeliver_from(sequence)
        started = True
        try:
            marker = _claim(table_name, record)
        except Retry as exc:
            logger.warning(json.dumps({"retry": sequence, "reason": "in_progress"}))
            _wait_for_lease(exc.lease_until, context)
            return _redeliver_from(sequence)
        if marker is False:
            logger.info(json.dumps({"skip": "already_sent", "sequence": sequence}))
            continue
        try:
            send(record)
        except Exception as exc:  # noqa: BLE001 - Retry or a bug: nothing went out for this record
            # Every path that raises does so before anything was sent (catering:
            # or after steps that hold their own markers), so the marker is
            # given back and the redelivery sends what did not go out.
            _release(marker)
            if isinstance(exc, Retry):
                logger.warning(json.dumps({"retry": sequence}))
            else:
                # An AWS error (a refused address in an SES message, say) can
                # carry guest data in its text: log the code only.
                if isinstance(exc, (BotoCoreError, ClientError)):
                    logger.error(json.dumps({"failed": "record", "sequence": sequence, "code": _error_code(exc)}))
                else:
                    logger.exception("notification failed for record %s", sequence)
            # Stop here: Lambda redelivers the batch from the first reported
            # sequence number, so every later record comes again. Sending them
            # now would send them twice.
            return _redeliver_from(sequence)
        _mark_sent(marker)
    return {"batchItemFailures": []}
