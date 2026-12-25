"""phone-agent-call

TRIGGER:
    Lambda Function URL -- Auth: NONE (provider signature)
    POST /public/phone-agent/telephony/webhook   L13 SIP provider events (inbound, ended)
    POST /public/phone-agent/voice/webhook       L14 voice provider events (call_started, transcript,
                                                     language_detected, interrupted, transfer_result, call_ended)
        (CONTRACTS.md lists L13/L14 as API Gateway routes; feature-routes.tf sends a feature's
        routes to its API Lambda only, so until that hotspot allows a second integration the
        providers call these paths on this function's URL; reported in STATUS.md.)
    Direct invoke {"connectGreeting": {"dialedNumber"}} from the same relay (the Connect flow's
                                                     first prompt): {"ok", "greeting" (SSML)}
    Direct invoke {"lexV2": <Lex V2 code hook event>} from the relay Lambda next to
                                                     the Amazon Connect test line (Frankfurt): one caller
                                                     utterance -> the Lex response with the reply
    Lambda Function URL -- POST /v1/chat/completions (OpenAI-compatible; header x-booqy-agent-key =
                                                     the `${prefix}phone-agent/llm-endpoint-key` secret)
                                                     the agent turn endpoint: one caller utterance -> reply

PURPOSE:
    The real-time side of the AI phone agent (ADR-L decisions 3, 5, 6, 8, 9,
    10): call rows and their state machine, the art. 50 disclosure (said by
    Booqy before the model's first turn, repeated on interruption and once
    per new language), the guards (entitlement, location, tenant pause, kill
    switches, agent hours, minutes cap), the agent loop with its tools, and
    metering at call end, when the restaurant also gets one e-mail per callback
    asked for in the call. A Booqy outage never means a dead number: the SIP
    provider rings the restaurant's own phone when our side fails.

    After call_started the voice provider echoes `tenantId` and `callId`
    (dynamic variables returned by L14 at call start) in every event and turn
    request inside its signed body; both are checked against the call row.

ENV_VARS:
    ENVIRONMENT, PHONE_AGENT_TABLE_NAME, NUMBER_INDEX_NAME, TENANT_TABLE_NAME,
    LOCATION_TABLE_NAME, LOCATION_ID_INDEX_NAME, USER_TABLE_NAME, USER_TENANT_INDEX_NAME,
    EVENT_BUS_NAME, NOTIFICATION_FUNCTION_NAME, LLM_ENDPOINT_KEY_SECRET_ARN,
    VOICE_CLIENT, TELEPHONY_CLIENT, AGENT_MODEL_CLIENT, PHONE_AGENT_MODEL_ID, ADMIN_DASHBOARD_URL
"""

import base64
import hashlib
import hmac
import time
import json
import logging
import os
import re
import secrets
from datetime import timedelta
from xml.sax.saxutils import escape

import boto3
from boto3.dynamodb.conditions import Key
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from shared import agent_model, http, telephony, tenant, voice_provider
from shared import dynamo
from shared.features import phone_agent as pa
from shared.features.phone_agent import agent, calls, copy, hesitation, language, session
from shared.features.phone_agent import locations as locations_mod
from shared.features.phone_agent.tools import lambda_invoker

logger = logging.getLogger()
logger.setLevel(logging.INFO)

_clients = {}
_secret = {}


def _notice_client():
    """The Lambda client for the card link SMS, which waits for the answer: botocore
    never retries (a retry could text the caller twice) and a slow answer cannot hold a call turn."""
    return boto3.client("lambda", config=Config(connect_timeout=2, read_timeout=8, retries={"total_max_attempts": 1}))


def client(name):
    """External ports and AWS clients, one per container (tests replace them)."""
    if name not in _clients:
        _clients[name] = {"voice": voice_provider.client, "telephony": telephony.client,
                          "model": agent_model.client, "noticeLambda": _notice_client}.get(
                              name, lambda: boto3.client(name))()
    return _clients[name]


def invoker():
    if "invoke" not in _clients:
        _clients["invoke"] = lambda_invoker(client("lambda"))
    return _clients["invoke"]


def _ok(body=None):
    return http.respond(200, body or {})


def _not_found():
    return http.respond(404, {"error": "not found", "code": "not_found"})


# --- lookups -----------------------------------------------------------------------------

def number_row(e164):
    """The NUMBER# pointer of a Booqy number (GSI byNumber), else None."""
    if not isinstance(e164, str) or not e164:
        return None
    items = pa.table().query(IndexName=os.environ.get("NUMBER_INDEX_NAME", "byNumber"),
                             KeyConditionExpression=Key("GSI1PK").eq(f"NUMBER#{e164}")).get("Items") or []
    return items[0] if len(items) == 1 else None


def by_number(e164):
    """(tenant_id, location_id) of a Booqy number (GSI byNumber), else (None, None).
    location_id is the location the number belongs to (on a shared number, its owner)."""
    row = number_row(e164)
    return (row.get("tenantId"), row.get("locationId")) if row else (None, None)


def _context(tenant_id, location_id):
    tenant_row = tenant.get_tenant(tenant_id, fresh=True) or {}
    location = tenant.get_location(tenant_id, location_id) or {}
    return tenant_row, location, pa.get_config(tenant_id), pa.get_loc(tenant_id, location_id)


def _call_of(data, call_ref=None, at=None):
    """The call an event belongs to: by the echoed tenantId/callId, else by
    the called number and the provider's call reference."""
    tenant_id, call_id = data.get("tenantId"), data.get("callId")
    if isinstance(tenant_id, str) and isinstance(call_id, str):
        call = calls.get_call(tenant_id, call_id)
        return call if call and (call_ref is None or call.get("callRef") == call_ref) else None
    tenant_id, _ = by_number(data.get("to"))
    if not tenant_id or not call_ref:
        return None
    at = at or pa.now()
    for when in (at, at - timedelta(days=1)):  # a call that started before midnight
        call = calls.get_call(tenant_id, pa.call_id_for(call_ref, when))
        if call and call.get("callRef") == call_ref:
            return call
    return None


def add_callback_for(call):
    def add(*, name, phone, topic, preferred=None, explicit=True):
        """One open callback per call: a second request corrects or adds to it
        (the number only when the caller said one, `explicit`). A closed one
        is left alone and a new one is made. Returns the id, else None."""
        at = pa.now()
        for suffix in calls.CALLBACK_SUFFIXES:
            callback_id = call["callId"] + suffix
            item = {**pa.callback_key(call["tenantId"], callback_id), "tenantId": call["tenantId"],
                    "callbackId": callback_id, "locationId": call["locationId"], "callId": call["callId"],
                    "name": name or None, "phone": phone or None,
                    "phoneHash": pa.phone_hash(call["tenantId"], phone) if phone else None, "topic": topic,
                    "preferredTime": preferred, "status": "open", "createdAt": pa.iso(at), "version": 1}
            try:
                pa.table().put_item(Item={k: v for k, v in item.items() if v is not None},
                                    ConditionExpression="attribute_not_exists(PK)")
            except ClientError as exc:
                if not dynamo.conditional_failed(exc):
                    raise
                row = pa.table().get_item(Key=pa.callback_key(call["tenantId"], callback_id),
                                          ConsistentRead=True).get("Item") or {}
                if _update_callback(row, item, explicit):
                    _mail_if_over(call)
                    return callback_id
                if not explicit:   # closed: the new one keeps the number given earlier in this call
                    phone = row.get("phone") or phone
                continue
            calls.publish("PhoneCallback.Requested", {"tenantId": call["tenantId"], "locationId": call["locationId"],
                                                      "callbackId": callback_id, "callId": call["callId"]})
            _mail_if_over(call)
            return callback_id
        return None
    return add


def _email_callbacks(call):
    calls.email_callbacks(call, lambda: client("lambda"))


def _mail_if_over(call):
    """The caller hung up while the assistant noted the callback: the end of
    the call was handled before the callback was there."""
    current = calls.get_call(call["tenantId"], call["callId"])
    if current and current.get("status") == "processed":
        _email_callbacks(current)


def _update_callback(row, item, explicit):
    """The call's open callback row with what this request added; False when
    it is no longer open."""
    fields = {"name": item["name"], "preferredTime": item["preferredTime"]}
    if explicit or not row.get("phone"):
        fields.update({"phone": item["phone"], "phoneHash": item["phoneHash"]})
    old = row.get("topic") or ""
    if item["topic"] not in old:
        fields["topic"] = f"{old}; {item['topic']}"[:200] if old else item["topic"]
    fields = {k: v for k, v in fields.items() if v}
    try:
        pa.table().update_item(
            Key={"PK": item["PK"], "SK": item["SK"]},
            UpdateExpression="SET " + ", ".join([f"#{k} = :{k}" for k in fields] + ["#v = #v + :one"]),
            ConditionExpression="#s = :open",
            ExpressionAttributeNames={"#s": "status", "#v": "version", **{f"#{k}": k for k in fields}},
            ExpressionAttributeValues={":open": "open", ":one": 1, **{f":{k}": v for k, v in fields.items()}})
    except ClientError as exc:
        if dynamo.conditional_failed(exc):
            return False
        raise
    return True


# --- call start and end ------------------------------------------------------------------

def _candidates(tenant_row, config, row, at):
    """The locations a call on this number may be about: every location on
    the number that would answer now, in the number's order. Returns
    (candidates[(location, loc)], refusal reason of the owner location)."""
    tenant_id = row["tenantId"]
    ids = list(row.get("locationIds") or [row["locationId"]])
    if row["locationId"] not in ids:
        ids.insert(0, row["locationId"])
    found, reason = [], None
    for location_id in ids:
        location = {**(tenant.get_location(tenant_id, location_id) or {}), "locationId": location_id}
        loc = pa.get_loc(tenant_id, location_id)
        why = pa.refusal({**tenant_row, "tenantId": tenant_id}, config, loc, at,
                         timezone_name=location.get("timezone") or "Europe/Stockholm")
        if why is None:
            found.append((location, loc))
        elif location_id == row["locationId"] or reason is None:
            reason = why
    return found, reason or "entitlement"


def _greeting_for(tenant_row, config, candidates, lang="sv"):
    """(greeting, restaurant): the first sentence of a call that is answered,
    with the guest-facing name from the restaurant's own data
    (locations.public_name); on a shared number it asks which location."""
    recording = bool((config.get("recording") or {}).get("enabled"))
    if len(candidates) == 1:
        location, loc = candidates[0]
        restaurant = locations_mod.public_name(tenant_row, location)
        extra = loc.get("greetingExtraSv")
    else:
        restaurant = locations_mod.public_name(tenant_row)
        extra = copy.which_location(lang, [locations_mod.label(x) for x, _ in candidates])
    return copy.greeting(lang, config.get("agentName"), restaurant, extra, recording=recording), restaurant


def connect_greeting(params, at=None):
    """The Connect test line's first prompt (the flow's InvokeLambdaFunction
    through the relay, before the Lex bot starts): the same greeting the
    call row will store as the disclosure at the first utterance, as SSML
    for Polly. {"ok": "false"} (the flow then plays its fixed greeting
    without a name) when the number is unknown or the call would be
    refused. A flat string map: what Connect accepts from a Lambda."""
    at = at or pa.now()
    row = number_row(str((params or {}).get("dialedNumber") or ""))
    if not row:
        return {"ok": "false"}
    tenant_row = tenant.get_tenant(row["tenantId"], fresh=True) or {}
    config = pa.get_config(row["tenantId"])
    candidates, _ = _candidates(tenant_row, config, row, at)
    if not candidates:
        return {"ok": "false"}
    greeting, _ = _greeting_for(tenant_row, config, candidates)
    return {"ok": "true", "greeting": _ssml(greeting)}


def start_call(*, call_ref, caller, to, at):
    """A new call on a Booqy number: the row, then the guards; refused calls
    hear the refusal sentence and end (0 minutes, counted in the list). On a
    number several locations share, the greeting asks which one."""
    row = number_row(to)
    if not row:
        return None
    tenant_id = row["tenantId"]
    call, created = calls.start(tenant_id=tenant_id, location_id=row["locationId"], call_ref=call_ref,
                                caller=caller, at=at)
    if not created or call.get("status") != "ringing":
        return call
    tenant_row = tenant.get_tenant(tenant_id, fresh=True) or {}
    config = pa.get_config(tenant_id)
    candidates, reason = _candidates(tenant_row, config, row, at)
    voice = client("voice")
    if not candidates:
        call = calls.refuse(call, reason, at)
        session.metric("CallsRefused", 1)
        if not voice.inline_speech:   # an inline provider says it as the call's first message
            try:
                voice.say(call_ref, copy.REFUSED["sv"])
                voice.end(call_ref, "refused")
            except voice_provider.VoiceProviderError as exc:
                logger.warning(json.dumps({"voice": "refuse_failed", "code": exc.code}))
        return calls.process(calls.end(call, at, "refused"), at=at)
    lang = "sv"
    greeting, restaurant = _greeting_for(tenant_row, config, candidates, lang)
    if len(candidates) == 1:
        location, _ = candidates[0]
        if location["locationId"] != call["locationId"]:
            call = calls.set_status(call, "ringing", ["ringing"], locationId=location["locationId"]) or call
    else:
        call = calls.set_status(call, "ringing", ["ringing"], locationPending=True,
                                candidateLocations=[x["locationId"] for x, _ in candidates]) or call
    call, _ = calls.answer(call, greeting=greeting, lang=lang, at=at, restaurant=restaurant)
    session.metric("CallsAnswered", 1)
    if not voice.inline_speech:
        try:
            voice.say(call_ref, greeting)
        except voice_provider.VoiceProviderError as exc:
            session.metric("ProviderErrors", 1)
            logger.warning(json.dumps({"voice": "say_failed", "code": exc.code}))
    return call


def _warn(tenant_id, minutes, cap):
    """phone-agent.cap-warning to every active owner (notification:live, Event)."""
    table_name, index = os.environ.get("USER_TABLE_NAME"), os.environ.get("USER_TENANT_INDEX_NAME")
    if not table_name or not index:
        return
    owners = boto3.resource("dynamodb").Table(table_name).query(
        IndexName=index, KeyConditionExpression=Key("tenantId").eq(tenant_id)).get("Items") or []
    for owner in owners:
        if owner.get("role") != "owner_user" or owner.get("status") != "active" or not owner.get("email"):
            continue
        notice = {"version": 1, "kind": "phone-agent.cap-warning", "tenantId": tenant_id, "channel": "email",
                  "to": owner["email"], "subject": "Telefonassistenten: 80 % av minuterna använda",
                  "text": f"Telefonassistenten har använt {minutes} av {cap} minuter den här perioden. "
                          "När taket nås svarar den inte längre i telefon.", "replyTo": None}
        try:
            client("lambda").invoke(FunctionName=os.environ["NOTIFICATION_FUNCTION_NAME"], InvocationType="Event",
                                    Payload=json.dumps({"notice": notice}).encode("utf-8"))
        except (BotoCoreError, ClientError, KeyError) as exc:
            logger.warning(json.dumps({"notice": "cap-warning", "invoke": "failed", "type": type(exc).__name__}))


def finish(call, at, reason="hangup"):
    """ended -> processed (metered once)."""
    if call.get("status") == "processed":
        return call
    ended = calls.end(call, at, reason) if call.get("status") in calls.OPEN else call
    state = json.loads(ended.get("toolState") or "{}")
    tenant_row = {**(tenant.get_tenant(ended["tenantId"], fresh=True) or {}), "tenantId": ended["tenantId"]}
    config = pa.get_config(ended["tenantId"])
    return calls.process(ended, state=state, at=at,
                         notify_cap=lambda t, end: calls.check_cap(tenant_row, config, end, warn=_warn),
                         notify_callback=_email_callbacks)


# --- webhooks ----------------------------------------------------------------------------

def _raw_body(event):
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")
    return body


def _request(event):
    """What a provider adapter may check besides headers and body."""
    return {"source_ip": ((event.get("requestContext") or {}).get("http") or {}).get("sourceIp"),
            "query": event.get("queryStringParameters") or {}}


def telephony_webhook(event):
    try:
        raw = _raw_body(event)
    except ValueError:      # binary bytes from a scanner: not a provider
        return _not_found()
    try:
        found = client("telephony").parse_webhook(event.get("headers") or {}, raw, **_request(event))
    except telephony.TelephonyError:
        return _not_found()
    for item in found:
        at = pa.parse_iso(item.data.get("at")) or pa.now()
        if item.kind == "inbound":
            if start_call(call_ref=item.call_ref, caller=item.data.get("from"), to=item.data.get("to"), at=at) is None:
                return _not_found()
        elif item.kind == "ended":
            call = _call_of(item.data, item.call_ref, at)
            if call:
                finish(call, at, item.data.get("cause") or "hangup")
    return _ok()


def _first_message(call):
    """What the caller hears first: the greeting with the disclosure, or the refusal."""
    if call.get("outcome") == "refused":
        return copy.spoken_plain(copy.REFUSED["sv"])
    return copy.spoken_plain((call.get("disclosure") or {}).get("text") or "")


def voice_webhook(event):
    voice = client("voice")
    try:
        raw = _raw_body(event)
    except ValueError:
        return _not_found()
    try:
        found = voice.parse_webhook(event.get("headers") or {}, raw, **_request(event))
    except voice_provider.VoiceProviderError:
        return _not_found()
    answer = {}
    for item in found:
        at = pa.parse_iso(item.data.get("at")) or pa.now()
        if item.kind == "call_started":
            call = start_call(call_ref=item.call_ref, caller=item.data.get("from"), to=item.data.get("to"), at=at)
            if call is None:
                return _not_found()
            answer = {"dynamicVariables": {"tenantId": call["tenantId"], "callId": call["callId"]},
                      "firstMessage": _first_message(call), "language": "sv"}
            continue
        call = _call_of(item.data, item.call_ref, at)
        if not call:
            continue
        if item.kind == "transcript":
            # Art. 50 evidence: the first final agent transcript of the call is
            # the greeting Booqy played before the model's first turn. The
            # provider's own text is stored as it came (calls.disclosed marks
            # whether it matches the greeting once normalised); it is never
            # required to match exactly, since a transcript of played speech
            # rarely does. A provider that reports transcripts after the call
            # (ElevenLabs' post-call webhook) records the same evidence then.
            if item.data.get("role") == "agent" and item.data.get("final") and \
                    not (call.get("disclosure") or {}).get("playedAt") and call.get("outcome") != "refused":
                calls.disclosed(call, at, spoken=item.data.get("text"))
        elif item.kind == "interrupted" and call.get("status") == "answered":
            call, said = calls.repeat_disclosure(call, call.get("language") or "sv", at)
            if said and not voice.inline_speech:
                voice.say(item.call_ref, said)
        elif item.kind == "language_detected" and item.data.get("lang") in pa.LANGUAGES:
            lang = item.data["lang"]
            call, said = calls.repeat_disclosure(call, lang, at, new_language=True)
            calls.set_status(call, call["status"], [call["status"]], language=lang)
            if said and not voice.inline_speech:
                voice.say(item.call_ref, said)
        elif item.kind == "transfer_result":
            transfer = {"answered": bool(item.data.get("answered")), "at": pa.iso(at)}
            calls.set_status(call, "talking", ["transferring", "talking"], transfer=transfer)
        elif item.kind == "call_ended":
            finish(call, at, item.data.get("reason") or "hangup")
    return _ok(voice.webhook_response(answer))


# --- the agent turn endpoint (Function URL) -----------------------------------------------

def _endpoint_key():
    if "key" not in _secret:
        _secret["key"] = boto3.client("secretsmanager").get_secret_value(
            SecretId=os.environ["LLM_ENDPOINT_KEY_SECRET_ARN"])["SecretString"]
    return _secret["key"]


def _content(m):
    content = m.get("content")
    if isinstance(content, list):
        content = " ".join(b.get("text", "") for b in content if isinstance(b, dict))
    return " ".join(str(content or "").split())


def _last_caller_text(messages):
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role") == "user":
            return _content(m)
    return ""


def _call_ids(body):
    """tenantId and callId of a turn request: Booqy's own field, the custom
    LLM extra body ElevenLabs forwards, else the call marker in the agent
    prompt (dynamic variables substituted by the provider)."""
    for meta in (body.get("booqy"), (body.get("elevenlabs_extra_body") or {}).get("booqy"), body.get("extra_body")):
        if isinstance(meta, dict) and meta.get("tenantId") and meta.get("callId"):
            return {"tenantId": meta["tenantId"], "callId": meta["callId"]}
    from shared.voice_provider_real import call_ids_from_prompt
    for m in body.get("messages") or []:
        if isinstance(m, dict) and m.get("role") == "system":
            tenant_id, call_id = call_ids_from_prompt(_content(m))
            if tenant_id:
                return {"tenantId": tenant_id, "callId": call_id}
    return {}


def _offered_tools(body):
    names = set()
    for t in body.get("tools") or []:
        if isinstance(t, dict):
            names.add((t.get("function") or {}).get("name") or t.get("name"))
    return names


def _sse(text, status=200, tool_calls=()):
    """An OpenAI chat-completions stream: the reply, then any system tool calls
    (ElevenLabs: language_detection, transfer_to_number, end_call)."""
    base = {"id": "booqy-" + str(int(time.time() * 1000)), "object": "chat.completion.chunk",
            "created": int(time.time()), "model": "booqy-phone-agent"}
    chunks = []
    if text or not tool_calls:
        chunks.append({**base, "choices": [{"index": 0, "delta": {"role": "assistant",
                                                                   "content": copy.spoken_plain(text)},
                                            "finish_reason": None if tool_calls else "stop"}]})
    for i, use in enumerate(tool_calls):
        chunks.append({**base, "choices": [{"index": 0, "delta": {"tool_calls": [{
            "index": i, "id": f"call_{i}", "type": "function",
            "function": {"name": use["name"], "arguments": json.dumps(use.get("arguments") or {},
                                                                      ensure_ascii=False)}}]},
            "finish_reason": None}]})
    if tool_calls:
        chunks.append({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
    body = "".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return {"statusCode": status, "headers": {"Content-Type": "text/event-stream", "Cache-Control": "no-store"},
            "body": body}


def _supplied_key(event):
    supplied = http.header(event, "x-booqy-agent-key") or ""
    if not supplied:
        auth = http.header(event, "authorization") or ""
        supplied = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    return supplied


def turn_endpoint(event):
    supplied = _supplied_key(event)
    if not supplied or not hmac.compare_digest(supplied.encode(), _endpoint_key().encode()):
        return {"statusCode": 401, "body": ""}
    try:
        body = json.loads(_raw_body(event) or "{}")
    except ValueError:
        return {"statusCode": 400, "body": ""}
    if not isinstance(body, dict):
        return {"statusCode": 400, "body": ""}
    call = _call_of(_call_ids(body))
    offered = _offered_tools(body)
    if call and call.get("status") in ("ended", "processed") and "end_call" in offered:
        return _sse("", tool_calls=[{"name": "end_call", "arguments": {"reason": "call_ended"}}])
    if not call or call.get("status") not in ("answered", "disclosed", "talking", "transferring"):
        return {"statusCode": 404, "body": ""}  # unknown or ended call
    text = _last_caller_text(body.get("messages"))
    if not text:
        return _sse("")
    at = pa.now()
    key = _turn_key(call, body.get("messages"), text)
    last = pa.plain(call.get("lastTurn") or {})
    seen = pa.parse_iso(last.get("at"))
    if key and last.get("key") == key and seen and (at - seen).total_seconds() <= REPEAT_WINDOW_S:
        # The provider sent the same turn again (a retry): the same answer, no tool runs twice.
        actions = list(last.get("actions") or [])
        return _sse(last.get("reply") or "", tool_calls=[a for a in actions if a["name"] in offered])
    owner = _lease_turn(call)
    if not owner:   # another turn of this call still runs: no tools, nothing written
        lang = call.get("language") or "sv"
        return _sse(copy.text(copy.STILL_CHECKING, lang))
    try:
        # What the turn that held the lease stored: its state, and its reply when this is its retry.
        call = calls.get_call(call["tenantId"], call["callId"]) or call
        last = pa.plain(call.get("lastTurn") or {})
        seen = pa.parse_iso(last.get("at"))
        if key and last.get("key") == key and seen and (at - seen).total_seconds() <= REPEAT_WINDOW_S:
            actions = list(last.get("actions") or [])
            return _sse(last.get("reply") or "", tool_calls=[a for a in actions if a["name"] in offered])
        if call.get("status") in ("ended", "processed"):
            return _sse("", tool_calls=[{"name": "end_call", "arguments": {"reason": "call_ended"}}]
                        if "end_call" in offered else [])
        reply, actions = run_call_turn(call, text, at, offered=offered)
        current = calls.get_call(call["tenantId"], call["callId"])
        if key and current and current.get("status") in calls.OPEN:
            calls.remember_turn(current, key, reply, actions, at)
        return _sse(reply, tool_calls=[a for a in actions if a["name"] in offered])
    finally:
        _release_turn(call, owner)


REPEAT_WINDOW_S = 30
# One turn of a call at a time: the lease outlives the function's 30 s timeout.
TURN_LEASE_S = 35
TURN_WAIT_S = 6.0
TURN_POLL_S = 0.25


def _lease_turn(call):
    """An owner token once no other turn of this call is running (waited for
    briefly), else None."""
    owner = secrets.token_hex(8)
    give_up = time.monotonic() + TURN_WAIT_S
    while True:
        now = int(time.time())
        try:
            pa.table().update_item(
                Key={"PK": call["PK"], "SK": call["SK"]},
                UpdateExpression="SET turnLockedUntil = :until, turnOwner = :me",
                ConditionExpression="attribute_exists(PK) AND (attribute_not_exists(turnLockedUntil) "
                                    "OR turnLockedUntil < :now)",
                ExpressionAttributeValues={":until": now + TURN_LEASE_S, ":me": owner, ":now": now})
            return owner
        except ClientError as exc:
            if not dynamo.conditional_failed(exc):
                raise
        if time.monotonic() >= give_up:
            return None
        time.sleep(TURN_POLL_S)


def _release_turn(call, owner):
    try:
        pa.table().update_item(Key={"PK": call["PK"], "SK": call["SK"]},
                               UpdateExpression="REMOVE turnLockedUntil, turnOwner",
                               ConditionExpression="turnOwner = :me", ExpressionAttributeValues={":me": owner})
    except ClientError as exc:
        if not dynamo.conditional_failed(exc):
            raise


def _turn_key(call, messages, text):
    """The same conversation history at the same call (a hash, never the
    text), or None when the request carries no history to tell a retry from
    a caller who says the same thing twice."""
    history = [m for m in messages or [] if isinstance(m, dict) and m.get("role") in ("user", "assistant")]
    if len(history) < 2:
        return None
    digest = hashlib.sha256(call["callId"].encode("utf-8"))
    for m in history:
        digest.update(f"|{m.get('role')}:{_content(m)}".encode("utf-8"))
    return digest.hexdigest()[:32]


def _held(call, text, at):
    """The hesitation guard (shared/features/phone_agent/hesitation.py), no
    model call: (backchannel, None) when the utterance ends unfinished (the
    fragment is kept on the call row, `heldFragment`), else (None, the text
    to answer: a kept fragment joined with this utterance, and how many
    fragments were joined)."""
    lang = call.get("language") or "sv"
    kept = call.get("heldFragment") if isinstance(call.get("heldFragment"), dict) else None
    if kept and (at - (pa.parse_iso(kept.get("at")) or at)).total_seconds() > hesitation.MAX_AGE_S:
        kept = None
    joined = hesitation.joined((kept or {}).get("text"), text)
    count = int((kept or {}).get("count") or 0)
    langs = (lang, language.hint(text))
    if count < hesitation.MAX_HOLDS and hesitation.unfinished(joined, langs):
        holds = int(call.get("heldTotal") or 0)
        calls.set_status(call, call["status"], [call["status"]], heldTotal=holds + 1,
                         heldFragment={"text": joined[-500:], "at": pa.iso(at), "count": count + 1})
        session.metric("HesitationHold", 1)
        return hesitation.backchannel(lang, holds), None
    if call.get("heldFragment") is not None:
        current = calls.get_call(call["tenantId"], call["callId"]) or call
        calls.set_status(current, current["status"], [current["status"]], heldFragment=None)
    return None, (joined, count)


def _set_transfer(call, at, *, pending, state):
    """The transfer on the call row: `pending` while the provider still tries
    it (status transferring; calls.process counts it as answered), else
    unanswered and the call goes on."""
    state["transfer"] = {"answered": False}
    calls.set_status(call, "transferring" if pending else "talking", ["talking", "transferring"],
                     transfer={"answered": False, "at": pa.iso(at), **({"pending": True} if pending else {})},
                     toolState=json.dumps(state, default=str))


def _transfer_unanswered(call, at, lang, caller_text=None):
    """The fixed sentence with the callback offer, in the transcript and the
    model's history (so the caller's yes is understood). `caller_text`: the
    utterance that showed the transfer had failed."""
    reply = copy.text(copy.TRANSFER_UNANSWERED, lang)
    messages = agent.loads(call.get("agentMessages"))
    if caller_text:
        calls.append_turn(call, "caller", caller_text, at)
        messages += [{"role": "user", "content": caller_text}, {"role": "assistant", "content": reply}]
    else:
        agent.replace_last_reply(messages, reply)
    calls.append_turn(call, "agent", reply, at, lang=lang)
    current = calls.get_call(call["tenantId"], call["callId"]) or call
    calls.set_status(current, current["status"], [current["status"]], agentMessages=agent.dumps(messages))
    return reply


def run_call_turn(call, text, at, asr_locale=None, offered=None):
    """One caller utterance -> (reply, provider actions). `asr_locale`: the
    recognizer's locale (the Connect line), stored on the caller's turn. An
    utterance that ends unfinished ("för, ehm") gets only a backchannel and
    is joined with the next one (_held). `offered`: the provider actions this
    channel can carry out (None: not told)."""
    lang = call.get("language") or "sv"
    if call.get("status") == "transferring" and client("voice").deferred_tools:
        # The caller is still talking to us: the provider's transfer did not go through.
        _set_transfer(call, at, pending=False, state=json.loads(call.get("toolState") or "{}"))
        current = calls.get_call(call["tenantId"], call["callId"]) or call
        return _transfer_unanswered(current, at, lang, caller_text=text), []
    if call.get("status") in ("answered", "disclosed", "talking"):
        backchannel, kept = _held(call, text, at)
        if backchannel:
            return backchannel, []
        text, held = kept
        call = calls.get_call(call["tenantId"], call["callId"]) or call
    else:
        held = 0
    if call.get("locationPending"):
        options = [{**(tenant.get_location(call["tenantId"], x) or {}), "locationId": x}
                   for x in call.get("candidateLocations") or []]
        call, reply = session.choose_location(call, text, locations=options, at=at, lang=lang)
        if reply is not None:
            return reply, []
    tenant_row, location, config, loc = _context(call["tenantId"], call["locationId"])
    location = {**location, "locationId": call["locationId"]}
    started = pa.parse_iso(call.get("answeredAt")) or at
    max_seconds = int(loc.get("maxCallSeconds") or pa.MAX_CALL_DEFAULT)
    if at - started > timedelta(seconds=max_seconds):
        finish(call, at, "max_length")
        return copy.text(copy.MAX_LENGTH, lang), [{"name": "end_call", "arguments": {"reason": "max_length"}}]
    result, updated, state, actions = session.call_turn(
        call, text, model=client("model"), invoke=invoker(), voice=client("voice"), tenant_row=tenant_row,
        location=location, loc=loc, config=config, at=at, add_callback=add_callback_for(updated_or(call)),
        send_sms=sms_sender(), asr_locale=asr_locale, held=held)
    if result.error:
        session.metric("ProviderErrors", 1)
    reply = result.reply
    if (state.get("transfer") or {}).get("answered"):
        if not client("voice").deferred_tools:
            finish(updated, at, "transferred")
        else:
            # Only asked for so far (transfer_to_number goes out with this reply): no outcome yet.
            before = json.loads(call.get("toolState") or "{}").get("outcome")
            state.pop("outcome", None)
            if before:
                state["outcome"] = before
            current = calls.get_call(call["tenantId"], call["callId"]) or updated
            if offered is None or "transfer_to_number" in offered:
                _set_transfer(current, at, pending=True, state=state)
            else:
                _set_transfer(current, at, pending=False, state=state)
                current = calls.get_call(call["tenantId"], call["callId"]) or current
                actions = [a for a in actions if a["name"] != "transfer_to_number"]
                reply = _transfer_unanswered(current, at, current.get("language") or lang)
    return reply, actions


class LinkNotSent(Exception):
    """The card link SMS did not go out (error, timeout, or the month's SMS
    allowance used up: the caller has no e-mail to fall back to)."""


def sms_sender():
    """send_sms for the tools: one SMS to the caller (the card guarantee
    link) as a phone-agent feature notice through notification:live, waited
    for (RequestResponse): the Nordic-prefix rule, the restaurant's sender
    name and the smsPerMonth allowance apply there. A send that did not go
    out (over the allowance, a dropped notice, an error) raises LinkNotSent:
    the tools then release the tables and set needsCallback = "guarantee".
    None without NOTIFICATION_FUNCTION_NAME: the tools fall back to a callback."""
    name = os.environ.get("NOTIFICATION_FUNCTION_NAME")
    if not name:
        return None

    def send(*, tenant_id, location_id, to, text):
        notice = {"version": 1, "kind": "phone-agent.guarantee-link", "tenantId": tenant_id,
                  "locationId": location_id, "channel": "sms", "to": to, "text": text, "replyTo": None}
        try:
            answer = client("noticeLambda").invoke(FunctionName=name, InvocationType="RequestResponse",
                                                   Payload=json.dumps({"notice": notice}).encode("utf-8"))
            if answer.get("FunctionError"):
                raise LinkNotSent("function_error")
            out = json.loads(answer["Payload"].read() or b"{}")
        except LinkNotSent:
            raise
        except (BotoCoreError, ClientError, ValueError, KeyError) as exc:
            raise LinkNotSent(type(exc).__name__) from exc
        if not isinstance(out, dict) or out.get("status") != "sent":
            raise LinkNotSent(str((out or {}).get("reason") if isinstance(out, dict) else None) or "dropped")
    return send


def updated_or(call):
    return calls.get_call(call["tenantId"], call["callId"]) or call


# --- Amazon Connect + Lex V2 (the AWS-only test line, owner 2026-11-13) -----------------------

LEX_CALL_PREFIX = language.CONNECT_PREFIX
# Session attributes the relay sets for the Connect flow; dropped again on an ordinary turn.
_FLOW_ATTRIBUTES = ("next", "say", "connectLanguage", "voice", "engine")


def _lex_answer(event, text, *, close=False, attributes=None, nxt=None, speak=True):
    """A Lex V2 code hook response: say `text`, then listen again (ElicitIntent)
    or end the conversation (Close, intent Fulfilled; the Connect flow hangs
    up unless `next` is "switch"). `nxt` sets the `next` session attribute
    ("end", "switch"); speak=False sends no message (a language switch: the
    flow speaks the reply in the new voice from the `say` attribute)."""
    attrs = dict((event.get("sessionState") or {}).get("sessionAttributes") or {})
    for key in _FLOW_ATTRIBUTES:
        attrs.pop(key, None)
    state = {"sessionAttributes": {**attrs, **(attributes or {}), **({"next": nxt} if nxt else {})}}
    if close:
        intent = dict((event.get("sessionState") or {}).get("intent") or {"name": "FallbackIntent"})
        intent["state"] = "Fulfilled"
        state.update({"dialogAction": {"type": "Close"}, "intent": intent})
    else:
        state["dialogAction"] = {"type": "ElicitIntent"}
    messages = [{"contentType": "SSML", "content": _ssml(text or "...")}] if speak else []
    return {"sessionState": state, "messages": messages}


# Polly on the Connect test line at its own pace (voice ASSESSMENT stage 1: 92% sounded slow and even; A/B test it).
LEX_SPEECH_RATE = "100%"


def _ssml(text):
    """The reply as SSML for Polly: the text XML-escaped, spoken at LEX_SPEECH_RATE,
    Booqy said "Bookie" (copy.ssml_names)."""
    said = copy.ssml_names(escape(str(text), {'"': "&quot;", "'": "&apos;"}))
    return f'<speak><prosody rate="{LEX_SPEECH_RATE}">{said}</prosody></speak>'


def _lex_switch(event, reply, lang, ids, *, end=False):
    """The handshake to the Connect flow on a language switch: Close (intent
    Fulfilled) with no message, next=switch and what the flow needs to set
    the language and voice and start the bot again in that locale; `say` is
    the reply (with the short disclosure in the new language) that the new
    voice speaks first. end=True (the same turn also ended the call) sends
    next=switchEnd: the flow sets the voice, speaks `say` and hangs up.
    `engine` is Connect's spelling (Neural, Standard); the JSON keeps Lex's
    lowercase for the bot template."""
    spec = language.AWS_LANGUAGES[lang]
    attrs = (event.get("sessionState") or {}).get("sessionAttributes") or {}
    switch = {**ids, "say": _ssml(reply or "..."), "connectLanguage": spec["connectLanguage"],
              "voice": spec["voice"], "engine": spec["engine"].capitalize(),
              **{k: attrs[k] for k in ("callerNumber", "dialedNumber") if attrs.get(k)}}
    return _lex_answer(event, "", close=True, attributes=switch, nxt="switchEnd" if end else "switch",
                       speak=False)


# The Swedish recognizer's confidence below which an utterance counts as not made out (Lex V2
# `transcriptions[].transcriptionConfidence`) [VERIFY ON A REAL CALL: the threshold].
GARBLED_CONFIDENCE = 0.4


def _confidence(event):
    """The best transcription confidence Lex reports for the utterance, else None."""
    found = [t.get("transcriptionConfidence") for t in event.get("transcriptions") or [] if isinstance(t, dict)]
    found = [float(x) for x in found if isinstance(x, (int, float))]
    return max(found) if found else None


def _garbled(call, event, text):
    """A caller the Swedish recognizer could not make out, in a Swedish call
    that never switched, and no language could be told from the words: the
    call asks once (Swedish, then English) which language they speak."""
    if call.get("language", "sv") != "sv" or call.get("languageAsked") or call.get("languageSwitches"):
        return False
    if (event.get("bot") or {}).get("localeId", "sv_SE") != "sv_SE":
        return False
    confidence = _confidence(event)
    return confidence is not None and confidence < GARBLED_CONFIDENCE and language.words(text) >= 3 and \
        language.hint(text) is None and not language.asked_for_language(text)


def _ask_language(call, text, at, locale):
    calls.append_turn(call, "caller", text, at, asr_locale=locale)
    reply = copy.ask_language()
    calls.append_turn(call, "agent", reply, at, lang="sv")
    current = calls.get_call(call["tenantId"], call["callId"]) or call
    calls.set_status(current, "talking", ["answered", "disclosed", "talking"], languageAsked=True)
    return reply


def _sync_locale(call, locale):
    """The bot runs in another locale than the call's language (the flow fell
    back to Swedish after a failed switch): the call follows the locale, so
    the voice and the language the agent answers in agree."""
    found = language.locale_language(locale)
    if found and found != (call.get("language") or "sv"):
        return calls.set_status(call, call["status"], [call["status"]], language=found) or call
    return call


# A first utterance that is only a hello ("Hej", "Hallå", "Hello"): the greeting is the whole answer.
_HELLO = re.compile(r"^(?:(?:hej|hejsan|hallå|hallå där|goddag|god dag|god morgon|god kväll|tjena|tja|hello|hi|hey|"
                    r"good (?:morning|afternoon|evening))[\s,.!?]*)+$", re.I)


def _only_hello(text):
    return bool(_HELLO.match(" ".join(str(text or "").split())))


def _greeting_played(event, attrs):
    """The caller heard Booqy's greeting before this utterance. The flow can
    say so in the session attribute `greeted` ("true" or "false"); without
    it, a spoken turn came through the Connect flow, which always plays a
    greeting before it starts the bot (Booqy's from connect_greeting, else
    its fixed one), while a typed turn (Lex recognize-text) has no flow and
    heard nothing."""
    flag = str(attrs.get("greeted") or "").strip().lower()
    if flag in ("true", "1", "yes"):
        return True
    if flag in ("false", "0", "no"):
        return False
    return str(event.get("inputMode") or "").lower() in ("speech", "dtmf")


def _opening(greeting):
    """The greeting without its closing question ("Vad kan jag hjälpa dig
    med?"), said before the answer to a first utterance that asked something."""
    parts = re.split(r"(?<=[.?!])\s+", str(greeting).strip())
    if len(parts) > 1 and parts[-1].endswith("?"):
        parts = parts[:-1]
    return " ".join(parts)


def _greeted(call, text, greeting, at, locale):
    """The caller's hello and the greeting as its answer, in the transcript and the model's history."""
    calls.append_turn(call, "caller", text, at, asr_locale=locale)
    history = agent.loads(call.get("agentMessages")) + [{"role": "user", "content": text},
                                                        {"role": "assistant", "content": greeting}]
    calls.set_status(call, "talking", ["answered", "disclosed", "talking"], agentMessages=agent.dumps(history))
    return greeting


def lex_turn(event):
    """One caller utterance from the Lex V2 bot on the Connect test number.

    Amazon Connect plays the greeting with the art. 50 disclosure (the flow's
    first prompt) and starts the Lex bot with the called and calling numbers
    as session attributes; Lex transcribes in the locale of the call's
    language, this answers with the agent's reply, which Connect speaks with
    that language's Polly voice. The first utterance starts the call row like
    a provider's call_started; the greeting the flow played is the
    disclosure evidence.

    The responses (the handshake with the flow):
      * an ordinary turn: ElicitIntent with the reply;
      * a language switch: Close with no message, next=switch, say (the
        reply as SSML), connectLanguage, voice, engine, tenantId, callId,
        lang, callerNumber, dialedNumber; the flow sets the language and
        voice and starts the bot again in the new locale (at most
        language.MAX_CONNECT_SWITCHES per call);
      * the end: Close with the goodbye and next=end; a switch in the
        same turn sends the switch attributes with next=switchEnd instead."""
    attrs = (event.get("sessionState") or {}).get("sessionAttributes") or {}
    session_id = event.get("sessionId") or ""
    text = " ".join(str(event.get("inputTranscript") or "").split())
    locale = (event.get("bot") or {}).get("localeId")
    at = pa.now()
    call_ref = LEX_CALL_PREFIX + session_id
    call = None
    fresh = False
    if attrs.get("tenantId") and attrs.get("callId"):
        call = calls.get_call(attrs["tenantId"], attrs["callId"])
    if call is None:
        call = start_call(call_ref=call_ref, caller=attrs.get("callerNumber"), to=attrs.get("dialedNumber"), at=at)
        if call is None:
            return _lex_answer(event, copy.REFUSED["sv"], close=True, nxt="end")
        fresh = True
        if call.get("status") == "answered":
            calls.disclosed(call, at, spoken=(call.get("disclosure") or {}).get("text"))
            call = calls.get_call(call["tenantId"], call["callId"]) or call
    ids = {"tenantId": call["tenantId"], "callId": call["callId"]}
    if call.get("status") not in ("answered", "disclosed", "talking", "transferring"):
        return _lex_answer(event, copy.REFUSED["sv"] if call.get("outcome") == "refused" else "", close=True,
                           attributes=ids, nxt="end")
    call = _sync_locale(call, locale)
    lang = call.get("language") or "sv"
    if not text:
        return _lex_answer(event, copy.text(copy.STILL_THERE, lang), attributes={**ids, "lang": lang})
    if _garbled(call, event, text):
        return _lex_answer(event, _ask_language(call, text, at, locale), attributes={**ids, "lang": lang})
    greeting = (call.get("disclosure") or {}).get("text") if fresh and not _greeting_played(event, attrs) else None
    if greeting and _only_hello(text):
        # No flow played the greeting (Lex recognize-text): the caller's "Hej" is answered with the
        # owner's greeting itself, word for word, never another greeting by the model.
        return _lex_answer(event, _greeted(call, text, greeting, at, locale), attributes={**ids, "lang": lang})
    # Connect has no transfer system tool.
    reply, actions = run_call_turn(call, text, at, asr_locale=locale, offered={"end_call", "language_detection"})
    if fresh and reply:
        reply = agent.without_welcome(reply, lang) or copy.text(copy.DEFAULT_EXTRA, lang)   # never a second welcome
    names = {a["name"] for a in actions}
    current = calls.get_call(call["tenantId"], call["callId"]) or call
    done = "end_call" in names or current.get("status") in ("ended", "processed")
    if done and current.get("status") != "processed":
        # Lex Close makes the Connect flow hang up: the call ends here, not at the sweep.
        finish(current, at, "agent_end")
    now_lang = current.get("language") or lang
    ids["lang"] = now_lang
    switched = now_lang != lang and now_lang in language.AWS_LANGUAGES
    if greeting and reply and not switched:
        reply = f"{_opening(greeting)} {reply}"   # no greeting was played: the owner's greeting comes first
    if switched:
        # also when the turn ended the call: the goodbye is in the new language, so the new voice says it
        session.metric("LanguageSwitches", 1)
        return _lex_switch(event, reply, now_lang, ids, end=done)
    if done:
        return _lex_answer(event, reply, close=True, attributes=ids, nxt="end")
    return _lex_answer(event, reply, attributes=ids)


# --- dispatch ----------------------------------------------------------------------------

ROUTES = {
    "POST /public/phone-agent/telephony/webhook": telephony_webhook,
    "POST /public/phone-agent/voice/webhook": voice_webhook,
}


def handler(event, context=None):
    if isinstance(event, dict) and isinstance(event.get("connectGreeting"), dict):   # the flow's first prompt
        try:
            return connect_greeting(event["connectGreeting"])
        except (BotoCoreError, ClientError) as exc:
            logger.error(json.dumps({"route": "connect-greeting", "aws": type(exc).__name__}))
            return {"ok": "false"}
    if isinstance(event, dict) and isinstance(event.get("lexV2"), dict):  # the relay in Connect's region
        try:
            return lex_turn(event["lexV2"])
        except (BotoCoreError, ClientError) as exc:
            logger.error(json.dumps({"route": "lex", "aws": type(exc).__name__}))
            return _lex_answer(event["lexV2"], "Förlåt, något gick fel. Ring gärna igen om en stund.", close=True,
                               nxt="end")
    method, path = http.route(event)
    try:
        if event.get("routeKey") in (None, "$default"):  # the Function URL: route by path
            path = event.get("rawPath") or ""
            if path.rstrip("/") in ("", "/v1", "/chat/completions", "/v1/chat/completions"):
                return turn_endpoint(event) if method == "POST" else _not_found()
        fn = ROUTES.get(f"{method} {path}")
        if fn is None:
            return _not_found()
        return fn(event)
    except (BotoCoreError, ClientError) as exc:
        logger.error(json.dumps({"route": path, "aws": type(exc).__name__}))
        return http.respond(503, {"error": "service_unavailable", "code": "service_unavailable"})
