"""A card link SMS sent through notification:live and waited for
(RequestResponse), for callers that must know whether it went out.

The same contract as create-pending-reservation's staff phone booking
(docs/RESERVATIONS.md "Phone bookings"): one invoke of the notification
function's live alias with the feature notice kind
reservations.guarantee-link, botocore retries off (a retry could text the
guest twice), connect 2 s and an answer within 8 s (less when the Lambda is
short of time). Any error, a FunctionError or a dropped notice is a
failure. Logged without the phone, the text or the link.

Used by mark-arrived: the card link of a booking that grew past the card
threshold (shared/card_link.py). The waitlist sends its own kinds through it.

ENV_VARS:
    NOTIFICATION_FUNCTION_NAME   the notification:live alias ARN (unset: no SMS)
"""

import json
import logging
import os

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError, ConnectionClosedError, ReadTimeoutError

logger = logging.getLogger(__name__)

KIND = "reservations.guarantee-link"
CONNECT_SECONDS = 2
READ_SECONDS = 8
# Below connect + 1 s + this much time left, nothing is sent.
SPARE_SECONDS = 3
# The invoke reached notification but no answer came back: the SMS may have gone out.
_MAYBE_SENT = (ReadTimeoutError, ConnectionClosedError)
_clients = {}


def configured():
    return bool(os.environ.get("NOTIFICATION_FUNCTION_NAME"))


def _client(read_timeout=READ_SECONDS):
    """One cached client per read timeout; botocore never retries."""
    client = _clients.get(read_timeout)
    if client is None:
        client = boto3.client("lambda", config=Config(
            connect_timeout=CONNECT_SECONDS, read_timeout=read_timeout, retries={"total_max_attempts": 1}))
        _clients[read_timeout] = client
    return client


def _invoke(tenant_id, location_id, phone, text, read_timeout, email=None, kind=KIND, reply_to=None):
    notice = {"version": 1, "kind": kind, "tenantId": tenant_id, "locationId": location_id,
              "channel": "sms", "to": phone, "text": text, "replyTo": reply_to}
    if email:
        notice["fallbackEmail"] = email  # the restaurant's SMS allowance is used up: the link goes by e-mail
    try:
        answer = _client(read_timeout).invoke(
            FunctionName=os.environ["NOTIFICATION_FUNCTION_NAME"], InvocationType="RequestResponse",
            Payload=json.dumps({"notice": notice}).encode("utf-8"))
        if answer.get("FunctionError"):
            return "failed", "function_error", False
        out = json.loads(answer["Payload"].read() or b"{}")
    except ClientError as exc:
        return "failed", exc.response.get("Error", {}).get("Code") or "ClientError", False
    except (BotoCoreError, ValueError, KeyError) as exc:
        return "failed", type(exc).__name__, isinstance(exc, _MAYBE_SENT)
    if not isinstance(out, dict):
        return "failed", "dropped", False
    if out.get("status") == "sent":
        return "sent", None, False
    return "failed", str(out.get("reason") or "dropped"), False


def send(tenant_id, location_id, phone, text, *, reservation_id, lambda_context=None, email=None, kind=KIND,
         reply_to=None):
    """Texts `text` to `phone`. Returns (result, reason, maybe_sent):
    ("sent", None, False) or ("failed", reason, maybe_sent)."""
    if not configured():
        return "failed", "sms_unavailable", False
    remaining = getattr(lambda_context, "get_remaining_time_in_millis", None)
    seconds = remaining() / 1000 if callable(remaining) else None
    if seconds is not None and seconds < CONNECT_SECONDS + 1 + SPARE_SECONDS:
        result, reason, maybe_sent = "failed", "no_time", False
    else:
        read_timeout = READ_SECONDS if seconds is None else max(1, min(READ_SECONDS, int(seconds - 4)))
        result, reason, maybe_sent = _invoke(tenant_id, location_id, phone, text, read_timeout, email, kind, reply_to)
    (logger.info if result == "sent" else logger.warning)(json.dumps({
        "cardLinkSms" if kind == KIND else "noticeSms": result, "kind": kind, "reservationId": reservation_id, "reason": reason, "maybeSent": maybe_sent}))
    return result, reason, maybe_sent
