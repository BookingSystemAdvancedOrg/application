"""phone-agent-jobs

TRIGGER:
    EventBridge Scheduler, every 5 minutes      {"job": "sweep"}
    EventBridge Scheduler, nightly 03:00 Stockholm {"job": "nightly"}

PURPOSE:
    ADR-L decision 5 and "Privacy and GDPR". The sweep ends calls that ran
    past their location's max length (+60 s) and processes ended calls
    older than 2 minutes that no end webhook processed (metering is
    idempotent, so a call processed twice is metered once), and e-mails the
    restaurant the callbacks of the calls it processes. The nightly job
    closes callbacks open for 30 days, removes caller numbers and names from
    call rows and callbacks after 24 months (the contact rule; turns expire
    by TTL) and releases numbers whose 30-day grace after disable is over.

    The sweep queries the calls not processed yet (GSI byNumber, GSI1PK =
    OPENCALL). Calls written before those keys are found by a Scan in the
    first sweep of each hour (remove once no such call is left), and the
    nightly job gives them the keys. The nightly job reads the table with a
    Scan filtered on the row kind.

ENV_VARS:
    ENVIRONMENT, PHONE_AGENT_TABLE_NAME, TENANT_TABLE_NAME, EVENT_BUS_NAME, TELEPHONY_CLIENT, VOICE_CLIENT,
    NOTIFICATION_FUNCTION_NAME, ADMIN_DASHBOARD_URL (the callback e-mail)
"""

import json
import logging
import os
from datetime import timedelta

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from shared import dynamo, telephony, tenant, voice_provider
from shared.features import phone_agent as pa
from shared.features.phone_agent import calls

logger = logging.getLogger()
logger.setLevel(logging.INFO)
_clients = {}
CONTACT_DAYS = 730
CALLBACK_AUTO_CLOSE_DAYS = 30
STUCK_ENDED = timedelta(minutes=2)
MAX_SLACK = timedelta(seconds=60)


def client(name):
    if name not in _clients:
        _clients[name] = {"voice": voice_provider.client, "telephony": telephony.client}[name]()
    return _clients[name]


def _scan(filter_expression):
    items, args = [], {"FilterExpression": filter_expression}
    while True:
        page = pa.table().scan(**args)
        items.extend(page.get("Items") or [])
        if "LastEvaluatedKey" not in page:
            return items
        args["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _unprocessed_calls():
    return _scan(Attr("SK").begins_with("CALL#") & Attr("status").is_in(list(calls.OPEN) + ["ended"]))


def _indexed_calls():
    items, args = [], {"IndexName": os.environ.get("NUMBER_INDEX_NAME", "byNumber"),
                       "KeyConditionExpression": Key("GSI1PK").eq(calls.OPEN_INDEX_PK)}
    while True:
        page = pa.table().query(**args)
        items.extend(page.get("Items") or [])
        if "LastEvaluatedKey" not in page:
            return items
        args["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _index_calls():
    """The index keys on calls not processed yet that lack them."""
    for call in _unprocessed_calls():
        if "#T#" in call["SK"] or call.get("GSI1PK"):
            continue
        try:
            pa.table().update_item(Key={"PK": call["PK"], "SK": call["SK"]},
                                   UpdateExpression="SET GSI1PK = :p, GSI1SK = :s",
                                   ConditionExpression="attribute_exists(PK) AND #st <> :done",
                                   ExpressionAttributeNames={"#st": "status"},
                                   ExpressionAttributeValues={":p": calls.OPEN_INDEX_PK, ":s": call["startedAt"],
                                                              ":done": "processed"})
        except ClientError as exc:
            if not dynamo.conditional_failed(exc):
                raise


def _check_cap(tenant_id, end):
    """CapReached for minutes only the sweep metered. No 80 % e-mail from
    here: phone-agent-call sends it after its next call."""
    row = {**(tenant.get_tenant(tenant_id, fresh=True) or {}), "tenantId": tenant_id}
    calls.check_cap(row, pa.get_config(tenant_id), end, warn=None)


def _lambda():
    if "lambda" not in _clients:
        _clients["lambda"] = boto3.client("lambda")
    return _clients["lambda"]


def sweep(at=None):
    at = at or pa.now()
    rows = {(c["PK"], c["SK"]): c for c in _indexed_calls()}
    if at.minute < 5:     # one sweep an hour: calls written before they had the index keys
        for call in _unprocessed_calls():
            rows.setdefault((call["PK"], call["SK"]), call)
    ended = processed = 0
    for call in rows.values():
        if "#T#" in call["SK"]:
            continue
        if call["status"] in calls.OPEN:
            loc = pa.get_loc(call["tenantId"], call["locationId"])
            started = pa.parse_iso(call.get("answeredAt") or call.get("startedAt")) or at
            limit = timedelta(seconds=int(loc.get("maxCallSeconds") or pa.MAX_CALL_DEFAULT)) + MAX_SLACK
            if at - started <= limit:
                continue
            if call.get("callRef"):
                try:
                    client("voice").end(call["callRef"], "max_length")
                except voice_provider.VoiceProviderError as exc:
                    logger.warning(json.dumps({"voice": "end_failed", "code": exc.code}))
            call = calls.end(call, at, "max_length")
            ended += 1
        elif call["status"] != "ended" or at - (pa.parse_iso(call.get("endedAt")) or at) < STUCK_ENDED:
            continue
        state = json.loads(call.get("toolState") or "{}")
        calls.process(call, state=state, at=at, notify_cap=_check_cap,
                      notify_callback=lambda c: calls.email_callbacks(c, _lambda))
        processed += 1
    return {"ended": ended, "processed": processed}


def nightly(at=None):
    at = at or pa.now()
    closed = scrubbed = released = 0
    _index_calls()
    for cb in _scan(Attr("SK").begins_with("CALLBACK#") & Attr("status").eq("open")):
        created = pa.parse_iso(cb.get("createdAt")) or at
        if at - created >= timedelta(days=CALLBACK_AUTO_CLOSE_DAYS):
            pa.table().update_item(Key={"PK": cb["PK"], "SK": cb["SK"]},
                                   UpdateExpression="SET #s = :c, closedAt = :at, closedBy = :by, #t = :ttl",
                                   ConditionExpression="#s = :o",
                                   ExpressionAttributeNames={"#s": "status", "#t": "ttl"},
                                   ExpressionAttributeValues={":c": "closed", ":o": "open", ":at": pa.iso(at),
                                                              ":by": "system", ":ttl": int((at + timedelta(
                                                                  days=pa.CALLBACK_TTL_DAYS)).timestamp())})
            closed += 1
    cutoff = pa.iso(at - timedelta(days=CONTACT_DAYS))
    for row in _scan((Attr("SK").begins_with("CALL#") | Attr("SK").begins_with("CALLBACK#"))
                     & (Attr("from").exists() | Attr("phone").exists())):
        if "#T#" in row["SK"] or (row.get("startedAt") or row.get("createdAt") or "") > cutoff:
            continue
        pa.table().update_item(Key={"PK": row["PK"], "SK": row["SK"]}, UpdateExpression="REMOVE #f, phone, #n",
                               ExpressionAttributeNames={"#f": "from", "#n": "name"})
        scrubbed += 1
    for loc in _scan(Attr("SK").begins_with("LOC#") & Attr("number.releaseAfter").exists()):
        number = pa.plain(loc.get("number") or {})
        due = pa.parse_iso(number.get("releaseAfter"))
        if not due or due > at or loc.get("enabled"):
            continue
        try:
            client("telephony").release_number(number["providerId"])
            if loc.get("providerAgentId"):
                client("voice").delete_agent(loc["providerAgentId"])
        except (telephony.TelephonyError, voice_provider.VoiceProviderError) as exc:
            logger.warning(json.dumps({"release": "failed", "code": exc.code}))
            continue
        pa.table().delete_item(Key=pa.number_key(loc["tenantId"], number["e164"]))
        pa.table().update_item(Key={"PK": loc["PK"], "SK": loc["SK"]}, UpdateExpression="REMOVE #n, providerAgentId",
                               ExpressionAttributeNames={"#n": "number"})
        calls.publish("PhoneNumber.Released", {"tenantId": loc["tenantId"], "locationId": loc["locationId"]})
        released += 1
    tenant.reset_caches()
    return {"callbacksClosed": closed, "contactsRemoved": scrubbed, "numbersReleased": released}


def handler(event, context=None):
    job = (event or {}).get("job")
    if job == "sweep":
        return sweep()
    if job == "nightly":
        return nightly()
    return {"ok": False, "code": "unknown_job"}
