"""meta-ads-jobs

TRIGGER:
    Step Functions `<prefix>meta-ads-publish` tasks:
        {"task": "CheckGuards" | "UploadImage" | "CreateCampaign" | "CreateAdSet"
                 | "CreateCreative" | "CreateAd" | "MarkPaused" | "MarkFailed",
         "tenantId", "campaignId", "error"?}
    EventBridge Scheduler (04:00 Europe/Stockholm): {"job": "insights", "day"?}
    meta-ads API (async, kill switch turned on) and Scheduler (every 15 min):
        {"job": "sweep"} - kill switch, plus publishes stuck in `publishing`
        without an executionArn for 10 minutes are started (or marked
        failed with `start_failed`), plus cap pauses the nightly run could
        not finish

PURPOSE:
    The Meta side of ADR-A. Every publish task is idempotent and resumable:
    it skips a step whose Meta id is already stored, and before creating an
    object it looks it up by its name (`booqy-<campaignId>-<step>`), so a
    call that succeeded but whose write was lost never creates a duplicate.
    Every ad set gets a lifetime budget, an end date and the DSA fields.

    Nightly insights store one INSIGHT row per campaign and day (a rerun
    overwrites, never double-counts), recompute the month's spend from those
    rows, mail the owner once at 80 % of the monthly cap and pause every
    active campaign at 100 %. The platform metric `Booqy/MetaAds
    PlatformSpendSek` feeds the spend alarm.

    One tenant's failure never stops the others, so it never raises: the
    alarms on Booqy/MetaAds KillSwitchPauseFailed, CapPauseFailed,
    InsightsFailed, PublishStartFailed and PublishRestartFailed report it
    (names must match infrastructure/meta-ads). A revoked or expired token is
    not a fault: the connection becomes `needs_reauth` and the owner is asked
    to connect again.

ENV_VARS:
    ENVIRONMENT, META_ADS_TABLE_NAME, TENANT_TABLE_NAME, USER_TABLE_NAME,
    USER_TENANT_INDEX_NAME, MARKETING_TABLE_NAME, MENU_IMAGES_BUCKET_NAME,
    EVENT_BUS_NAME, NOTIFICATION_FUNCTION_NAME, META_CLIENT,
    PUBLISH_STATE_MACHINE_ARN
"""

import json
import logging
import os
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from shared import dynamo, events, tenant
from shared.features import meta_ads as ads
from shared.meta_graph import TOKEN_ERRORS, MetaGraphError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

MENU_PREFIX = "menu-images/{tenant}/locations/{location}/"


GUARD_CODES = ("kill_switch", "not_connected", "assets_missing", "unknown_image", "invalid_status",
               "feature_not_in_plan", "not_found")
# Refusals that are normal (someone switched ads off): the execution ends in
# `Refused`, not `Failed`, so nobody is alarmed. Every other code is a fault.
EXPECTED_CODES = ("kill_switch", "not_connected", "feature_not_in_plan")


class GuardFailed(Exception):
    """Not retried by the state machine: goes to MarkFailed."""


def _metric(**counts):
    """Booqy/MetaAds counters in Embedded Metric Format (a log line)."""
    print(json.dumps({"_aws": {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": [{
        "Namespace": "Booqy/MetaAds", "Dimensions": [[]],
        "Metrics": [{"Name": name, "Unit": "Count"} for name in counts]}]}, **counts}))


def _token_refused(exc):
    return isinstance(exc, MetaGraphError) and exc.code in TOKEN_ERRORS


def _publish(detail_type, detail):
    try:
        events.publish(ads.FEATURE_ID, detail_type, detail)
    except Exception as exc:
        logger.warning(json.dumps({"event": detail_type, "publish": "failed", "type": type(exc).__name__}))


def _name(campaign_id, step):
    return f"booqy-{campaign_id}-{step}"


def _store(tenant_id, campaign_id, field, value):
    """meta.<field> = value, only if not set yet (a retried task keeps the first)."""
    try:
        ads.table().update_item(Key=ads.campaign_key(tenant_id, campaign_id),
                                UpdateExpression="SET meta.#f = :v",
                                ConditionExpression="attribute_not_exists(meta.#f)",
                                ExpressionAttributeNames={"#f": field}, ExpressionAttributeValues={":v": value})
    except ClientError as exc:
        if not dynamo.conditional_failed(exc):
            raise


def _context(job):
    tenant_id, campaign_id = job.get("tenantId"), job.get("campaignId")
    item = ads.get_campaign(tenant_id, campaign_id) if tenant_id and campaign_id else None
    if not item:
        raise GuardFailed("not_found")
    return tenant_id, campaign_id, item


def _token(tenant_id):
    token = ads.get_token(tenant_id)
    if token is None:
        raise GuardFailed("not_connected")
    return token


def _ensure(tenant_id, item, field, kind, create):
    """The Meta object's id: stored, found by name, or created now."""
    meta = item.get("meta") or {}
    if meta.get(field):
        return meta[field]
    connection = ads.get_connection(tenant_id) or {}
    token = _token(tenant_id)
    name = _name(item["campaignId"], kind)
    object_id = ads.graph().find_by_name(token, connection.get("adAccountId"), kind, name) \
        or create(token, connection, name)
    _store(tenant_id, item["campaignId"], field, object_id)
    return object_id


def check_guards(tenant_id, campaign_id, item):
    if item.get("status") != "publishing":
        raise GuardFailed("invalid_status")
    connection = ads.get_connection(tenant_id)
    if not connection or connection.get("status") != "connected":
        raise GuardFailed("not_connected")
    if ads.blocked_by(tenant_id, connection):
        raise GuardFailed("kill_switch")
    tenant_row = tenant.get_tenant(tenant_id) or {}
    if not ((tenant_row.get("entitlements") or {}).get("features") or {}).get(ads.FEATURE_KEY):
        raise GuardFailed("feature_not_in_plan")


def upload_image(tenant_id, campaign_id, item):
    if (item.get("meta") or {}).get("imageHash"):
        return
    key = item["creative"]["imageKey"]
    prefix = MENU_PREFIX.format(tenant=tenant_id, location=item["locationId"])
    if not key.startswith(prefix) or ".." in key:
        raise GuardFailed("unknown_image")  # never upload another tenant's picture
    data = boto3.client("s3").get_object(Bucket=os.environ["MENU_IMAGES_BUCKET_NAME"], Key=key)["Body"].read()
    connection = ads.get_connection(tenant_id) or {}
    image_hash = ads.graph().upload_image(_token(tenant_id), connection.get("adAccountId"), data,
                                          _name(campaign_id, "image"))
    _store(tenant_id, campaign_id, "imageHash", image_hash)


def create_campaign(tenant_id, campaign_id, item):
    _ensure(tenant_id, item, "campaignId", "campaign", lambda token, conn, name: ads.graph().create_campaign(
        token, conn["adAccountId"], name, ads.OBJECTIVES[item["goal"]]))


def create_ad_set(tenant_id, campaign_id, item):
    connection = ads.get_connection(tenant_id) or {}
    dsa = connection.get("dsa") or {}
    if not dsa.get("beneficiary") or not dsa.get("payor"):
        raise GuardFailed("assets_missing")
    geo = {"lat": float(item["geo"]["lat"]), "lon": float(item["geo"]["lon"]), "radiusKm": int(item["radiusKm"])}

    def create(token, conn, name):
        return ads.graph().create_ad_set(
            token, conn["adAccountId"], item["meta"]["campaignId"], name,
            lifetime_budget_ore=int(item["budgetSek"]) * 100, start=item["startDate"], end=item["endDate"],
            geo=geo, age_min=18, dsa_beneficiary=dsa["beneficiary"], dsa_payor=dsa["payor"])
    _ensure(tenant_id, item, "adSetId", "adset", create)


def create_creative(tenant_id, campaign_id, item):
    creative = item["creative"]
    _ensure(tenant_id, item, "creativeId", "creative", lambda token, conn, name: ads.graph().create_creative(
        token, conn["adAccountId"], name, conn["pageId"], conn.get("instagramId"), item["meta"]["imageHash"],
        creative["headline"], creative["primaryText"], item["link"], creative["cta"]))


def create_ad(tenant_id, campaign_id, item):
    _ensure(tenant_id, item, "adId", "ad", lambda token, conn, name: ads.graph().create_ad(
        token, conn["adAccountId"], name, item["meta"]["adSetId"], item["meta"]["creativeId"]))


def mark_paused(tenant_id, campaign_id, item):
    try:
        ads.table().update_item(Key=ads.campaign_key(tenant_id, campaign_id),
                                UpdateExpression="SET #s = :p, version = version + :one",
                                ConditionExpression="#s = :publishing", ExpressionAttributeNames={"#s": "status"},
                                ExpressionAttributeValues={":p": "paused", ":publishing": "publishing", ":one": 1})
    except ClientError as exc:
        if not dynamo.conditional_failed(exc):
            raise
        return  # already marked: a retried task
    _publish("MetaCampaign.Created", {"tenantId": tenant_id, "campaignId": campaign_id,
                                      "locationId": item["locationId"], "goal": item["goal"],
                                      "budgetSek": int(item["budgetSek"]), "endDate": item["endDate"]})


def _guard_code(error):
    """The GuardFailed code in a Step Functions error, else None. Only the
    exception's own message counts: a Meta error or a stack trace can contain
    the same words."""
    if not isinstance(error, dict) or error.get("Error") != "GuardFailed":
        return None
    cause = error.get("Cause")
    try:  # Lambda's cause is JSON: {"errorMessage", "errorType", "stackTrace"}
        cause = json.loads(cause)["errorMessage"]
    except (TypeError, ValueError, KeyError):
        pass
    return cause if cause in GUARD_CODES else None


def mark_failed(tenant_id, campaign_id, item, error):
    """Returns True when the publish was refused as designed (EXPECTED_CODES)."""
    code = _guard_code(error) or "meta_unavailable"
    try:
        ads.table().update_item(Key=ads.campaign_key(tenant_id, campaign_id),
                                UpdateExpression="SET #s = :f, #e = :e, version = version + :one",
                                ConditionExpression="#s = :publishing",
                                ExpressionAttributeNames={"#s": "status", "#e": "error"},
                                ExpressionAttributeValues={":f": "failed", ":e": {"code": code},
                                                           ":publishing": "publishing", ":one": 1})
    except ClientError as exc:
        if not dynamo.conditional_failed(exc):
            raise
    return code in EXPECTED_CODES


TASKS = {"CheckGuards": check_guards, "UploadImage": upload_image, "CreateCampaign": create_campaign,
         "CreateAdSet": create_ad_set, "CreateCreative": create_creative, "CreateAd": create_ad,
         "MarkPaused": mark_paused}


def run_task(job):
    name = job.get("task")
    if name == "MarkFailed":
        try:
            tenant_id, campaign_id, item = _context(job)
        except GuardFailed:
            return {"status": "failed"}
        expected = mark_failed(tenant_id, campaign_id, item, job.get("error"))
        return {"status": "failed", "expected": expected}  # read by the state machine's PublishRefused choice
    fn = TASKS.get(name)
    if fn is None:
        raise GuardFailed("unknown_task")
    tenant_id, campaign_id, item = _context(job)
    try:
        fn(tenant_id, campaign_id, item)
    except MetaGraphError as exc:
        if not _token_refused(exc):
            raise
        ads.mark_needs_reauth(tenant_id)  # a retry cannot help, connecting again can
        raise GuardFailed("not_connected") from exc
    return {"tenantId": tenant_id, "campaignId": campaign_id}


# --- nightly insights -----------------------------------------------------------------

def connected_tenants():
    tbl, out, kwargs = ads.table(), [], {"IndexName": "byConnected",
                                         "KeyConditionExpression": Key("GSI1PK").eq("CONNECTED")}
    while True:
        page = tbl.query(**kwargs)
        out.extend(i["GSI1SK"] for i in page.get("Items") or [])
        if "LastEvaluatedKey" not in page:
            return out
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _put_metric(spend_sek):
    boto3.client("cloudwatch").put_metric_data(Namespace="Booqy/MetaAds", MetricData=[
        {"MetricName": "PlatformSpendSek", "Value": float(spend_sek), "Unit": "None"}])


def _owner_emails(tenant_id):
    name, index = os.environ.get("USER_TABLE_NAME"), os.environ.get("USER_TENANT_INDEX_NAME")
    if not name or not index:
        return []
    items = dynamo.table(name).query(IndexName=index, KeyConditionExpression=Key("tenantId").eq(tenant_id)).get(
        "Items") or []
    return [i["email"] for i in items if i.get("role") == "owner_user" and i.get("status") == "active"
            and i.get("email")]


def _notify(notice):
    name = os.environ.get("NOTIFICATION_FUNCTION_NAME")
    if name:
        boto3.client("lambda").invoke(FunctionName=name, InvocationType="Event",
                                      Payload=json.dumps({"notice": notice}).encode())


def _warn_owner(tenant_id, spend_sek, cap_sek):
    for email in _owner_emails(tenant_id):
        _notify({"version": 1, "kind": "meta-ads.cap-warning", "tenantId": tenant_id, "channel": "email",
                 "to": email, "subject": "Era annonser har använt 80 % av månadens budget",
                 "text": (f"Era annonser på Facebook och Instagram har kostat {spend_sek} kr den här månaden. "
                          f"Taket är {cap_sek} kr. När taket nås pausar Booqy alla annonser automatiskt. "
                          "Du kan ändra taket under Marknadsföring > Annonser."),
                 "replyTo": None})


def complete_finished(tenant_id):
    """Marks campaigns past their end date completed. Meta has stopped them, so
    it needs no Meta call and a broken connection cannot keep them `active`."""
    for item in ads.campaigns(tenant_id):
        if item.get("status") not in ("active", "paused") or item["endDate"] >= ads.now().date().isoformat():
            continue
        try:
            ads.table().update_item(Key=ads.campaign_key(tenant_id, item["campaignId"]),
                                    UpdateExpression="SET #s = :c", ConditionExpression="#s IN (:a, :p)",
                                    ExpressionAttributeNames={"#s": "status"},
                                    ExpressionAttributeValues={":c": "completed", ":a": "active", ":p": "paused"})
        except ClientError as exc:
            if not dynamo.conditional_failed(exc):
                raise


def enforce_cap(tenant_id) -> int:
    """Pauses everything while a cap pause is pending (`capPausePending` = the
    month that reached its cap, and when we saw it). Cleared only when every
    pause held, or when the owner has raised the cap above the spend since.
    Once that month is over, campaigns activated after the cap was reached
    belong to a later month's cap and keep running."""
    connection = ads.get_connection(tenant_id) or {}
    pending = connection.get("capPausePending")
    if not pending:
        return 0
    paused, month = 0, pending["month"]
    over = month != ads.month_of(ads.now().date())
    if ads.spend_this_month_ore(tenant_id, month) >= ads.monthly_cap_sek(connection) * 100:
        paused = ads.pause_all(tenant_id, "cap", activated_until=pending["at"] if over else None)
    ads.table().update_item(Key=ads.connection_key(tenant_id), UpdateExpression="REMOVE capPausePending")
    return paused


def _cap_pause_failed(tenant_id, exc):
    logger.error(json.dumps({"cap": "pause_failed", "tenantId": tenant_id, "type": type(exc).__name__}))


def sync_tenant(tenant_id, day: date) -> int:
    """One tenant's insights for `day`. Returns the day's spend in öre."""
    tenant_row = tenant.get_tenant(tenant_id) or {}
    if not tenant.ever_on(tenant_row, ads.FEATURE_KEY):
        return 0
    complete_finished(tenant_id)
    token = ads.get_token(tenant_id)
    connection = ads.get_connection(tenant_id) or {}
    if token is None or not connection.get("adAccountId"):
        return 0
    day_s = day.isoformat()
    live = [c for c in ads.campaigns(tenant_id) if (c.get("meta") or {}).get("campaignId")
            and c.get("status") in ("active", "paused", "completed") and c["startDate"] <= day_s <= c["endDate"]]
    by_meta = {c["meta"]["campaignId"]: c for c in live}
    rows = ads.graph().insights(token, connection["adAccountId"], list(by_meta), day_s) if by_meta else []
    day_ore = 0
    ttl = int((ads.now() + timedelta(days=ads.INSIGHT_TTL_DAYS)).timestamp())
    for row in rows:
        item = by_meta.get(row.get("campaign_id"))
        if not item:
            continue
        got = ads.attribution(tenant_id, item["locationId"], item["utmCampaign"], day_s)
        ads.table().put_item(Item={  # overwrite: a rerun for the same day never double-counts
            **ads.insight_key(tenant_id, item["campaignId"], day_s), "tenantId": tenant_id,
            "impressions": int(row.get("impressions") or 0), "reach": int(row.get("reach") or row.get("impressions")
                                                                          or 0),
            "clicks": int(row.get("clicks") or 0), "spendOre": int(row.get("spend_ore") or 0), **got, "ttl": ttl})
        day_ore += int(row.get("spend_ore") or 0)
    month = ads.month_of(day_s)
    month_ore = sum(int(i.get("spendOre") or 0) for c in ads.campaigns(tenant_id)
                    for i in ads.insights(tenant_id, c["campaignId"], f"{month}-01", f"{month}-31"))
    spend = ads.table().update_item(Key=ads.spend_key(tenant_id, month), UpdateExpression="SET spendOre = :s, "
                                    "tenantId = :t", ExpressionAttributeValues={":s": month_ore, ":t": tenant_id},
                                    ReturnValues="ALL_NEW")["Attributes"]
    cap_sek = ads.monthly_cap_sek(connection)
    if month_ore >= cap_sek * 100:
        if not spend.get("cappedAt"):
            ads.table().update_item(Key=ads.spend_key(tenant_id, month), UpdateExpression="SET cappedAt = :at",
                                    ExpressionAttributeValues={":at": ads.iso(ads.now())})
            _publish("MetaSpend.CapReached", {"tenantId": tenant_id, "month": month, "spendSek": month_ore // 100,
                                              "capSek": cap_sek})
        # Stored first: whatever happens to this run, the sweep pauses what is left.
        ads.table().update_item(Key=ads.connection_key(tenant_id), UpdateExpression="SET capPausePending = :m",
                                ExpressionAttributeValues={":m": {"month": month, "at": ads.iso(ads.now())}})
        try:
            enforce_cap(tenant_id)
        except Exception as exc:  # the day's numbers are saved; the sweep tries again within 15 minutes
            _cap_pause_failed(tenant_id, exc)
            _metric(CapPauseFailed=1)
    elif month_ore >= Decimal(cap_sek * 100) * ads.WARN_SHARE and not spend.get("warnedAt"):
        # Marked after the send: a failed mail is tried again and counted, never hidden.
        _warn_owner(tenant_id, month_ore // 100, cap_sek)
        ads.table().update_item(Key=ads.spend_key(tenant_id, month), UpdateExpression="SET warnedAt = :at",
                                ExpressionAttributeValues={":at": ads.iso(ads.now())})
    return day_ore


INSIGHTS_RETRY_SECONDS = 10


def run_insights(job):
    day = job.get("day")
    day = date.fromisoformat(day) if isinstance(day, str) else datetime.now(timezone.utc).date() - timedelta(days=1)
    total_ore, reauth, todo = 0, [], connected_tenants()
    for attempt in (1, 2):  # a second pass, so one Meta hiccup is not an alarm
        failed = []
        for tenant_id in todo:
            try:
                total_ore += sync_tenant(tenant_id, day)
            except Exception as exc:  # one tenant must not stop the caps of the rest
                refused = _token_refused(exc)
                (reauth if refused else failed).append(tenant_id)
                logger.log(logging.WARNING if refused or attempt == 1 else logging.ERROR, json.dumps(
                    {"insights": "needs_reauth" if refused else "failed", "tenantId": tenant_id,
                     "type": type(exc).__name__, "attempt": attempt}))
        todo = failed
        if not todo:
            break
        if attempt == 1:
            time.sleep(INSIGHTS_RETRY_SECONDS)
    _metric(InsightsFailed=len(failed))
    for tenant_id in reauth:
        ads.mark_needs_reauth(tenant_id)
    _put_metric(total_ore // 100)
    return {"day": day.isoformat(), "spendSek": total_ore // 100, "failed": failed, "needsReauth": reauth}


STRANDED_AFTER = timedelta(minutes=10)


def _start_execution(campaign_id, payload):
    """Same execution name as A8 (the campaign id): a start the API already
    made is a no-op (ExecutionAlreadyExists).

    Known limit: if that existing execution has already finished (e.g. it
    failed before its MarkFailed task ran), the campaign keeps `publishing`
    with this ARN and the sweep skips it from then on; the owner must retry.
    DescribeExecution is deliberately not granted to this function, so the
    sweep cannot tell a running execution from a finished one."""
    arn = os.environ["PUBLISH_STATE_MACHINE_ARN"]
    try:
        return boto3.client("stepfunctions").start_execution(
            stateMachineArn=arn, name=campaign_id, input=json.dumps(payload))["executionArn"]
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ExecutionAlreadyExists":
            raise
        return arn.replace(":stateMachine:", ":execution:") + f":{campaign_id}"


def restart_stranded(tenant_id) -> dict:
    """A campaign still `publishing` without an executionArn 10 minutes after
    it was created lost its StartExecution (the API died or Step Functions
    refused) and the owner did not retry. Start it now; if that fails too,
    mark it failed with `start_failed` so it never sits in `publishing`."""
    started = failed = 0
    cutoff = ads.iso(ads.now() - STRANDED_AFTER)
    for item in ads.campaigns(tenant_id):
        if item.get("status") != "publishing" or item.get("executionArn") or (item.get("createdAt") or "") > cutoff:
            continue
        key = ads.campaign_key(tenant_id, item["campaignId"])
        try:
            arn = _start_execution(item["campaignId"], {"tenantId": tenant_id, "campaignId": item["campaignId"]})
        except ClientError as exc:
            logger.error(json.dumps({"sweep": "start_failed", "tenantId": tenant_id,
                                     "campaignId": item["campaignId"], "type": type(exc).__name__}))
            try:
                ads.table().update_item(Key=key, UpdateExpression="SET #s = :f, #e = :e, version = version + :one",
                                        ConditionExpression="#s = :publishing AND attribute_not_exists(executionArn)",
                                        ExpressionAttributeNames={"#s": "status", "#e": "error"},
                                        ExpressionAttributeValues={":f": "failed", ":e": {"code": "start_failed"},
                                                                   ":publishing": "publishing", ":one": 1})
                failed += 1
                _metric(PublishStartFailed=1)
            except ClientError as cond:
                if not dynamo.conditional_failed(cond):
                    raise
            continue
        try:
            ads.table().update_item(Key=key, UpdateExpression="SET executionArn = :a",
                                    ConditionExpression="attribute_not_exists(executionArn)",
                                    ExpressionAttributeValues={":a": arn})
        except ClientError as cond:
            if not dynamo.conditional_failed(cond):
                raise
        started += 1
    return {"started": started, "failed": failed}


def run_sweep(job):
    """Every 15 minutes: pause every active campaign of every blocked tenant
    (kill switch), finish pending cap pauses and restart publishes whose
    workflow never started. `failed` counts failed pauses and failed starts."""
    paused = started = failed = kill_switch_failed = cap_failed = restart_failed = 0
    for tenant_id in connected_tenants():
        try:
            if ads.blocked_by(tenant_id):
                paused += ads.pause_all(tenant_id, "kill_switch")
        except Exception as exc:  # one tenant's Meta error must not leave the rest running
            kill_switch_failed += 1  # counted, so a kill switch that did not hold is never hidden
            logger.error(json.dumps({"sweep": "pause_failed", "tenantId": tenant_id,
                                     "type": type(exc).__name__}))
        try:
            paused += enforce_cap(tenant_id)
        except Exception as exc:
            cap_failed += 1
            _cap_pause_failed(tenant_id, exc)
        try:
            stranded = restart_stranded(tenant_id)
        except Exception as exc:  # one tenant must not stop the kill-switch pause of the rest
            restart_failed += 1
            logger.error(json.dumps({"sweep": "restart_failed", "tenantId": tenant_id,
                                     "type": type(exc).__name__}))
            continue
        started, failed = started + stranded["started"], failed + stranded["failed"]
    # Zeros too: the alarms look at 2 of the last 3 sweeps.
    _metric(KillSwitchPauseFailed=kill_switch_failed, CapPauseFailed=cap_failed, PublishRestartFailed=restart_failed)
    return {"paused": paused, "started": started, "failed": failed + kill_switch_failed + cap_failed}


def handler(event, context=None):
    event = event or {}
    if "task" in event:
        return run_task(event)
    if event.get("job") == "insights":
        return run_insights(event)
    if event.get("job") == "sweep":
        return run_sweep(event)
    raise ValueError("unknown job")
