"""finance-rollup

TRIGGER:
    EventBridge Scheduler (finance_rollup_schedule, nightly after AWS has
    yesterday's cost ready). Input {} = the nightly run. Booqy Console's
    Rebuild invokes it with {"from": "yyyy-mm-dd", "to": "yyyy-mm-dd"} for a
    date range (platform-tenants). The function invokes itself with the
    days it did not reach before its timeout ({"from", "to", "round"}).

PURPOSE:
    Writes the figures behind the Finance page: for every day in the window,
    what the platform cost and how that cost splits between the customers.

      1. Cost Explorer: the account's UnblendedCost per service and day, in
         USD, every record type (usage, tax, credits, refunds, other), so a
         month adds up to exactly what AWS Billing and Cost Explorer show.
         Stored as PLATFORM / COST#<day> with the day's USD/SEK rate
         (Riksbank's mid rate, series SEKUSDPMI, of that day or the banking
         day before), which Booqy Console uses only to put cost next to the
         SEK revenue in the margin. Cost itself is never converted.
         Every night the last COST_DAYS days and the whole current month are
         re-pulled (until COST_CLOSE_DAY also the previous month): AWS
         restates recent days and books the month's tax on its 1st, growing
         until the bill closes. A day whose cost or rate changed is
         allocated again.
      2. Usage per customer and day (USAGE_DAYS days back, or the range):
           requests  - one CloudWatch Logs Insights query over the tenant-
                       aware Lambdas' log groups counting the
                       "TENANT_REQUEST tenant=<id>" line shared/tenant.py
                       logs per request;
           bookings  - RESERVATION#<day># rows per location (holds, pending
                       guarantees and expired holds excluded);
           orders    - ORDER#<day># rows per location (unpaid, failed and
                       cancelled excluded);
           emails, sms, marketingEmails - already on the day row, bumped by
                       notification and marketing-send (shared/finance.py).
      3. Allocation: each service's cost goes to a bucket (COST_ALLOCATION:
         baseline, email, sms; everything else = requests). The baseline is
         split equally over the customers active that day, email by emails
         sent, sms by SMS sent and the rest by requests. A bucket nobody
         used that day falls back to an equal split, so cost never
         disappears.
      4. Per customer and day: TENANT#<id> / DAY#<day> gets requests,
         bookings, orders, costUsd (+ the split per bucket), mrrSek (the
         subscription that day, from PROFILE.billing), planId and active.
         Per location and day: TENANT#<id> / LOC#<locationId>#DAY#<day> gets
         that location's requests (the log line carries loc=), bookings,
         orders and its share of the customer's cost in USD (by requests, else by
         bookings and orders, else equally); the Finance page's location
         filter reads these. The customer row also gets mrrSek = the
         monthly price of a running agreement (own price or the plan's; 0
         on the Free plan). SMS are included in the monthly price: they are
         counted (smsParts) and their AWS cost is split by them, but they
         earn nothing of their own (smsRevenueSek from before is removed).
         The counters and the revenue fields other writers own are never
         touched. PLATFORM / DAY#<day> gets the
         totals and PLATFORM / JOB#latest the run (warnings included: e.g.
         Cost Explorer not enabled yet).
      5. AWS invoices (Invoicing API, us-east-1): every run stores the
         invoices of the current month and the INVOICE_MONTHS_BACK months
         before it as PLATFORM / AWSINVOICE#<yyyy-mm>#<InvoiceId>: what the
         whole AWS Organization is billed, in USD and in AWS's own SEK
         (the tax or payment currency; sek is left out when the invoice
         has none), with AWS's rate, and paid (AWS gave a payment
         currency amount, i.e. the card is charged). An AWS Inc invoice
         listed twice (commercial invoice and its tax document) is stored
         once, as the tax document with commercialInvoiceId set. A credit
         memo's amounts are stored negative. An invoice AWS no longer
         lists for its month (or a dropped commercial copy) is deleted, so
         a reissued one never counts twice. Booqy Console's AWS costs page
         books these exact amounts. The invoices go to
         AWS_INVOICE_ACCOUNT_ID, the management account (which lists every
         invoice of the organization); AWS_INVOICE_ROLE_ARN is a role in
         that account, assumed per run. Without the account id the step is
         skipped; a failure is a warning and never stops the rest.

    A customer is "active on a day" from its createdAt until the day it was
    offboarded (suspended customers count: the platform still serves them).

    A day the Lambda logs no longer cover (older than LOG_RETENTION_DAYS)
    keeps the request counts an earlier run stored, so allocating it again
    never loses them.

    Every step is idempotent and recomputed fields are simply overwritten:
    a run that stops halfway is finished by the next one. Every warning is
    kept on the job row; the alert topic gets an email only for what does not
    heal (an unreadable AWS invoice, once; a day a Rebuild stored without
    cost) and for what the nightly run also warned about the day before
    (PLATFORM / JOB#warnings).

    One-time migration (PLATFORM / MIGRATION#cost-usd): the first nightly
    run that finds no marker recomputes every day since the first month in
    the table from Cost Explorer (cost in SEK at a fixed rate before
    2026-11-18), then writes the marker.

ENV_VARS:
    ENVIRONMENT, FINANCE_TABLE_NAME, TENANT_TABLE_NAME, TENANT_LIST_INDEX_NAME,
    LOCATION_TABLE_NAME, RESERVATION_TABLE_NAME, ORDER_TABLE_NAME,
    LAMBDA_LOG_GROUPS (JSON list of log group names), LOG_RETENTION_DAYS
    (their retention, default 30: older days are not queried), COST_DAYS, USAGE_DAYS,
    COST_CLOSE_DAY (default 10), COST_ALLOCATION (JSON {baseline, email, sms}: service lists),
    ALERT_TOPIC_ARN, AWS_INVOICE_ACCOUNT_ID (the account that receives the
    AWS invoices: the management account), AWS_INVOICE_ROLE_ARN (optional
    role in that account)

AWS RESOURCE ACCESS:
    ce:GetCostAndUsage; logs:StartQuery/StopQuery on the listed log groups
    and logs:GetQueryResults; Query/GetItem on the tenant table (GSI1),
    Query on the location, reservation and order tables; GetItem/Query/
    PutItem/UpdateItem/DeleteItem on the finance table; sns:Publish on the alert
    topic; lambda:InvokeFunction on itself (continuation);
    invoicing:ListInvoiceSummaries, and sts:AssumeRole on AWS_INVOICE_ROLE_ARN
    when set (that role: invoicing:ListInvoiceSummaries). HTTPS to
    api.riksbank.se (public, no key) for the USD/SEK rate.
"""

import json
import logging
import os
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

import boto3
from boto3.dynamodb.conditions import Key
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from shared import dynamo, finance, orders, reservations

logger = logging.getLogger()
logger.setLevel(logging.INFO)

MAX_RANGE_DAYS = 92
HANDOVER_MS = 90_000            # re-invoke when less than this remains
LOGS_CHUNK = 20                 # log groups per Logs Insights query
LOGS_WAIT_SECONDS = 90
REQUESTS_QUERY = ('parse @message "TENANT_REQUEST tenant=* loc=* kind=*" as tenant, loc, kind '
                  '| filter ispresent(tenant) | stats count(*) as n by tenant, loc')
NOT_A_BOOKING = (reservations.HELD, reservations.PENDING, reservations.EXPIRED)
NOT_AN_ORDER = (orders.PENDING_PAYMENT, orders.FAILED, orders.CANCELLED)
CENTS = Decimal("0.01")
FREE_PLAN_ID = "free"     # Booqy Console's Free plan: no monthly charge
MICRO = Decimal("0.000001")     # allocated USD per customer, location and day
NANO = Decimal("0.0000000001")  # Cost Explorer's own precision
FX_SERIES = "SEKUSDPMI"         # Riksbank: SEK per 1 USD, daily mid rate
FX_ATTEMPTS = 3
FX_URL = "https://api.riksbank.se/swea/v1/Observations/{series}/{start}/{end}"
FX_SOURCE = "Riksbank SEKUSDPMI"
MIGRATION_SK = "MIGRATION#cost-usd"
INVOICE_MONTHS_BACK = 3         # AWS invoices: the current month and the 3 before

_clients = {}


class Note(str):
    """A run warning. `key` is the stable kind that must be there two days in a
    row before it is mailed (None: never); `now` mails at once."""

    def __new__(cls, key, text, now=False):
        note = super().__new__(cls, text)
        note.key, note.now = key, now
        return note

    def __getnewargs__(self):      # boto3 copies the job row
        return self.key, str(self), self.now


def _client(service, region=None):
    key = (service, region)
    if key not in _clients:
        kwargs = {"region_name": region} if region else {}
        if service == "ce":
            kwargs["config"] = Config(retries={"mode": "standard", "max_attempts": 5})
        _clients[key] = boto3.client(service, **kwargs)
    return _clients[key]


def now_utc():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def _env_int(name, default):
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


def _allocation():
    raw = os.environ.get("COST_ALLOCATION") or "{}"
    try:
        conf = json.loads(raw)
    except ValueError:
        conf = {}
    return {bucket: set(conf.get(bucket) or []) for bucket in ("baseline", "email", "sms")}


def _q(value, places=CENTS):
    return Decimal(value).quantize(places, rounding=ROUND_HALF_UP)


# --- days ---------------------------------------------------------------------------------

def _parse_day(value):
    return date.fromisoformat(str(value)[:10])


def _days(first, last):
    out, d = [], first
    while d <= last:
        out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def window(event, today):
    """The usage days and the cost days this run covers."""
    if event.get("from") or event.get("to"):
        first = _parse_day(event.get("from") or event.get("to"))
        last = _parse_day(event.get("to") or event.get("from"))
        if last > today - timedelta(days=1):
            last = today - timedelta(days=1)
        if first > last:
            first = last
        if (last - first).days >= MAX_RANGE_DAYS:
            first = last - timedelta(days=MAX_RANGE_DAYS - 1)
        days = _days(first, last)
        return days, days
    yesterday = today - timedelta(days=1)
    usage = _days(yesterday - timedelta(days=_env_int("USAGE_DAYS", 3) - 1), yesterday)
    # The whole month so far (and the month before until it closes): its tax
    # sits on the 1st and AWS keeps updating it.
    month = date(today.year, today.month, 1)
    if today.day <= _env_int("COST_CLOSE_DAY", 10):
        month = (month - timedelta(days=1)).replace(day=1)
    first = min(yesterday - timedelta(days=_env_int("COST_DAYS", 7) - 1), month)
    cost = _days(first, yesterday)
    return usage, cost


# --- tenants -------------------------------------------------------------------------------

def list_tenants():
    table = dynamo.table(os.environ["TENANT_TABLE_NAME"])
    items, start = [], None
    while True:
        kwargs = {"IndexName": os.environ.get("TENANT_LIST_INDEX_NAME", "GSI1"),
                  "KeyConditionExpression": Key("GSI1PK").eq("TENANT")}
        if start:
            kwargs["ExclusiveStartKey"] = start
        page = table.query(**kwargs)
        items.extend(page.get("Items", []))
        start = page.get("LastEvaluatedKey")
        if not start:
            return items


def active_on(tenant, day):
    created = (tenant.get("createdAt") or "")[:10]
    if created and created > day:
        return False
    status = tenant.get("status")
    if status in ("provisioning", "provisioning_failed"):
        return False
    if status in ("offboarding", "offboarded", "purged"):
        gone = (tenant.get("offboardedAt") or tenant.get("purgedAt") or tenant.get("updatedAt") or "")[:10]
        return bool(gone) and day < gone
    return True


def list_plans():
    """{planId: priceSek} from the PLAN# rows."""
    table = dynamo.table(os.environ["TENANT_TABLE_NAME"])
    page = table.query(IndexName=os.environ.get("TENANT_LIST_INDEX_NAME", "GSI1"),
                       KeyConditionExpression=Key("GSI1PK").eq("PLAN"))
    return {p["planId"]: Decimal(p.get("priceSek") or 0) for p in page.get("Items", []) if p.get("planId")}


def mrr_on(tenant, plans, day=None):
    """The monthly price of a customer whose agreement runs on `day`: their
    own price or the plan's (PROFILE.billing: status, startsAt, endsAt,
    priceSek), as invoiced in arrears for the period the day falls in. The
    Free plan pays nothing."""
    billing = tenant.get("billing") if isinstance(tenant.get("billing"), dict) else {}
    if billing.get("status") not in ("active", "ending") or tenant.get("planId") == FREE_PLAN_ID:
        return Decimal(0)
    if day:
        if (billing.get("startsAt") or "")[:10] > day or (billing.get("endsAt") and (billing.get("endsAt") or "")[:10] < day):
            return Decimal(0)
    try:
        if billing.get("priceSek") is not None:
            return _q(billing["priceSek"])
        return _q(plans.get(tenant.get("planId") or "", Decimal(0)))
    except ArithmeticError:
        return Decimal(0)


def list_locations(tenant_id):
    table = dynamo.table(os.environ["LOCATION_TABLE_NAME"])
    out, start = [], None
    while True:
        kwargs = {"KeyConditionExpression": Key("PK").eq(f"TENANT#{tenant_id}") & Key("SK").begins_with("LOCATION#"),
                  "ProjectionExpression": "locationId"}
        if start:
            kwargs["ExclusiveStartKey"] = start
        page = table.query(**kwargs)
        out.extend(i["locationId"] for i in page.get("Items", []) if i.get("locationId"))
        start = page.get("LastEvaluatedKey")
        if not start:
            return out


def _count_rows(table_name, location_id, prefix, excluded):
    table = dynamo.table(table_name)
    n, start = 0, None
    while True:
        kwargs = {"KeyConditionExpression": Key("PK").eq(f"LOCATION#{location_id}") & Key("SK").begins_with(prefix),
                  "ProjectionExpression": "#s", "ExpressionAttributeNames": {"#s": "status"}}
        if start:
            kwargs["ExclusiveStartKey"] = start
        page = table.query(**kwargs)
        n += sum(1 for i in page.get("Items", []) if i.get("status") not in excluded)
        start = page.get("LastEvaluatedKey")
        if not start:
            return n


def count_bookings_and_orders(location_ids, day):
    """{location_id: (bookings, orders)} for the day."""
    out = {}
    for location_id in location_ids:
        out[location_id] = (
            _count_rows(os.environ["RESERVATION_TABLE_NAME"], location_id, f"RESERVATION#{day}#", NOT_A_BOOKING),
            _count_rows(os.environ["ORDER_TABLE_NAME"], location_id, f"ORDER#{day}#", NOT_AN_ORDER))
    return out


# --- requests (Logs Insights) -----------------------------------------------------------

def _log_groups():
    try:
        groups = json.loads(os.environ.get("LAMBDA_LOG_GROUPS") or "[]")
    except ValueError:
        groups = []
    return [g for g in groups if isinstance(g, str) and g]


def _run_query(groups, start, end, warnings):
    logs = _client("logs")
    try:
        query_id = logs.start_query(logGroupNames=groups, startTime=start, endTime=end,
                                    queryString=REQUESTS_QUERY, limit=10000)["queryId"]
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code == "ResourceNotFoundException" and len(groups) > 1:
            # A function that was never invoked has no log group yet: query
            # the rest one by one and skip the missing ones.
            counts = {}
            for group in groups:
                part = _run_query([group], start, end, warnings)
                if part is None:
                    return None
                for tenant_id, n in part.items():
                    counts[tenant_id] = counts.get(tenant_id, 0) + n
            return counts
        if code == "ResourceNotFoundException":
            return {}
        raise
    deadline = time.monotonic() + LOGS_WAIT_SECONDS
    while True:
        result = logs.get_query_results(queryId=query_id)
        status = result.get("status")
        if status == "Complete":
            break
        if status in ("Failed", "Cancelled", "Timeout", "Unknown"):
            warnings.append(Note("requests", f"request count query {status.lower()} for {len(groups)} log groups"))
            return None
        if time.monotonic() > deadline:
            try:
                logs.stop_query(queryId=query_id)
            except ClientError:
                pass
            warnings.append(Note("requests", f"request count query took too long for {len(groups)} log groups"))
            return None
        time.sleep(1)
    counts = {}
    for row in result.get("results", []):
        fields = {f.get("field"): f.get("value") for f in row}
        tenant_id, n = fields.get("tenant"), fields.get("n")
        loc = (fields.get("loc") or "-").strip()
        if tenant_id and n:
            try:
                key = (tenant_id, loc if loc and loc != "-" else None)
                counts[key] = counts.get(key, 0) + int(float(n))
            except ValueError:
                continue
    return counts


def logs_cover(day, today=None):
    """Whether the Lambda logs still hold this day: they keep
    LOG_RETENTION_DAYS (30) days, so an older day (a Rebuild of last month)
    has nothing to count and Logs Insights refuses the query."""
    today = today or now_utc().date()
    return _parse_day(day) > today - timedelta(days=_env_int("LOG_RETENTION_DAYS", 30))


def _logs_unavailable(exc):
    """Logs Insights' answer for a time range before the log groups existed
    or past their retention: not an error, just nothing to count."""
    error = exc.response.get("Error", {}) if isinstance(exc, ClientError) else {}
    message = str(error.get("Message") or "")
    return error.get("Code") == "MalformedQueryException" and (
        "creation time" in message or "retention" in message)


def count_requests(day, warnings, skipped=None):
    """{(tenant_id, location_id or None): requests} for the day, or None
    when the logs no longer cover it (process_day then keeps the counts an
    earlier run stored); such a day goes into `skipped`, which the run
    reports once instead of one warning per day. A failed query raises
    ClientError, so the day is not stored and the next run counts it again."""
    groups = _log_groups()
    if not groups:
        return {}
    if not logs_cover(day):
        if skipped is not None:
            skipped.append(day)
        return None
    start = int(datetime.combine(_parse_day(day), datetime.min.time(), tzinfo=timezone.utc).timestamp())
    end = start + 86_400
    counts = {}
    for i in range(0, len(groups), LOGS_CHUNK):
        try:
            part = _run_query(groups[i:i + LOGS_CHUNK], start, end, warnings)
        except (BotoCoreError, ClientError) as exc:
            if _logs_unavailable(exc):
                if skipped is not None:
                    skipped.append(day)
                return None
            raise ClientError({"Error": {"Code": "RequestCountFailed", "Message": str(exc)}},
                              "count_requests") from exc
        if part is None:     # a failed chunk: never store a partial count
            raise ClientError({"Error": {"Code": "RequestCountFailed",
                                         "Message": "request count query failed"}}, "count_requests")
        for key, n in part.items():
            counts[key] = counts.get(key, 0) + n
    return counts


# --- cost (Cost Explorer) --------------------------------------------------------------

def fetch_cost(days, warnings):
    """{day: {"services": {service: usd}, "recordTypes": {type: usd}}} for the
    days, from Cost Explorer (us-east-1). Every record type counts (no
    filter), as in AWS Billing and Cost Explorer's own views, so a service's
    amount is net of its credits and refunds."""
    if not days:
        return {}
    start, end = days[0], (_parse_day(days[-1]) + timedelta(days=1)).isoformat()
    ce = _client("ce", "us-east-1")
    out = {d: {"services": {}, "recordTypes": {}} for d in days}
    token = None
    try:
        while True:
            kwargs = {"TimePeriod": {"Start": start, "End": end}, "Granularity": "DAILY",
                      "Metrics": ["UnblendedCost"],
                      "GroupBy": [{"Type": "DIMENSION", "Key": "SERVICE"}, {"Type": "DIMENSION", "Key": "RECORD_TYPE"}]}
            if token:
                kwargs["NextPageToken"] = token
            page = ce.get_cost_and_usage(**kwargs)
            for result in page.get("ResultsByTime", []):
                day = (result.get("TimePeriod") or {}).get("Start")
                if day not in out:
                    continue
                for group in result.get("Groups", []):
                    keys = group.get("Keys") or ["?"]
                    service, record_type = keys[0], (keys[1] if len(keys) > 1 else "Usage")
                    amount = Decimal(((group.get("Metrics") or {}).get("UnblendedCost") or {}).get("Amount") or "0")
                    services, types = out[day]["services"], out[day]["recordTypes"]
                    services[service] = services.get(service, Decimal(0)) + amount
                    types[record_type] = types.get(record_type, Decimal(0)) + amount
            token = page.get("NextPageToken")
            if not token:
                break
    except (BotoCoreError, ClientError) as exc:
        warnings.append(Note("cost-explorer", f"Cost Explorer: {exc}"))
        return None
    return out


def _http_json(url):
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "booqy-finance-rollup"})
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 - fixed https URL
        return json.loads(response.read().decode("utf-8"))


def fetch_rates(days, warnings):
    """{day: (usd_sek, rate_day)}: Riksbank's USD/SEK mid rate of each day, or
    of the last banking day before it (weekends and holidays have none)."""
    if not days:
        return {}
    first, last = min(days), max(days)
    start = (_parse_day(first) - timedelta(days=10)).isoformat()
    for attempt in range(FX_ATTEMPTS):
        try:
            rows = _http_json(FX_URL.format(series=FX_SERIES, start=start, end=last))
            break
        except (urllib.error.URLError, OSError, ValueError) as exc:
            if attempt == FX_ATTEMPTS - 1:
                warnings.append(Note("fx", "USD/SEK rate (Riksbank) unavailable, the margin uses the last "
                                           f"stored rate: {exc}"))
                return {}
            time.sleep(2 ** attempt)
    observed = []
    for row in rows if isinstance(rows, list) else []:
        try:
            observed.append((str(row["date"])[:10], Decimal(str(row["value"]))))
        except (KeyError, TypeError, ArithmeticError):
            continue
    observed.sort()
    out = {}
    for day in days:
        before = [o for o in observed if o[0] <= day]
        if before:
            out[day] = (before[-1][1], before[-1][0])
    return out


def store_cost(day, cost, fx):
    """Writes PLATFORM / COST#<day>; returns whether the amount or the rate
    differs from what was stored (the day is then allocated again). Without
    a new rate (`fx` None) the rate already stored for the day is kept."""
    table = dynamo.table(os.environ["FINANCE_TABLE_NAME"])
    services = cost.get("services") or {}
    usd = _q(sum(services.values(), Decimal(0)), NANO)
    item = {"PK": "PLATFORM", "SK": f"COST#{day}", "day": day, "usd": usd,
            "byServiceUsd": {s: _q(v, NANO) for s, v in services.items() if v},
            "byRecordTypeUsd": {t: _q(v, NANO) for t, v in (cost.get("recordTypes") or {}).items() if v},
            "updatedAt": _iso(now_utc())}
    if fx:
        item.update({"usdSek": fx[0], "usdSekDate": fx[1], "usdSekSource": FX_SOURCE})
    else:       # put_item replaces the row: carry the stored rate over
        stored = table.get_item(Key={"PK": item["PK"], "SK": item["SK"]}, ConsistentRead=True).get("Item") or {}
        item.update({k: stored[k] for k in ("usdSek", "usdSekDate", "usdSekSource") if k in stored})
    old = table.put_item(Item=item, ReturnValues="ALL_OLD").get("Attributes") or {}
    return (not old or "usdToSek" in old or Decimal(old.get("usd") or 0) != usd
            or (fx and Decimal(old.get("usdSek") or 0) != fx[0]))


def stored_cost(day):
    """(by_service_usd, fx) as stored, or (None, None)."""
    item = dynamo.table(os.environ["FINANCE_TABLE_NAME"]).get_item(
        Key={"PK": "PLATFORM", "SK": f"COST#{day}"}).get("Item")
    if not item:
        return None, None
    fx = (Decimal(item["usdSek"]), item.get("usdSekDate") or day) if item.get("usdSek") else None
    return {s: Decimal(v) for s, v in (item.get("byServiceUsd") or {}).items()}, fx


def latest_rate():
    """The newest stored USD/SEK rate, for a night Riksbank does not answer."""
    items = dynamo.table(os.environ["FINANCE_TABLE_NAME"]).query(
        KeyConditionExpression=Key("PK").eq("PLATFORM") & Key("SK").begins_with("COST#"),
        ScanIndexForward=False, Limit=40).get("Items", [])
    for item in items:
        if item.get("usdSek"):
            return Decimal(item["usdSek"]), item.get("usdSekDate") or item["SK"][5:]
    return None


# --- allocation -------------------------------------------------------------------------

def bucket_totals(by_service_usd, allocation):
    totals = {"baseline": Decimal(0), "requests": Decimal(0), "email": Decimal(0), "sms": Decimal(0)}
    for service, usd in (by_service_usd or {}).items():
        bucket = "requests"
        for name in ("baseline", "email", "sms"):
            if service in allocation[name]:
                bucket = name
                break
        totals[bucket] += Decimal(usd)
    return totals


def allocate(totals, usage):
    """usage: {tenant_id: {"requests", "emails", "sms"}} of the customers
    active that day -> {tenant_id: {bucket: usd, "total": usd}}."""
    tenants = list(usage)
    out = {t: {} for t in tenants}
    if not tenants:
        return out
    weights = {"baseline": {t: Decimal(1) for t in tenants},
               "requests": {t: Decimal(usage[t].get("requests") or 0) for t in tenants},
               "email": {t: Decimal(usage[t].get("emails") or 0) for t in tenants},
               "sms": {t: Decimal(usage[t].get("sms") or 0) for t in tenants}}
    for bucket, total in totals.items():
        w = weights[bucket]
        denominator = sum(w.values(), Decimal(0))
        if denominator <= 0:
            w = weights["baseline"]
            denominator = Decimal(len(tenants))
        for t in tenants:
            out[t][bucket] = _q(total * w[t] / denominator, MICRO)
    for t in tenants:
        out[t]["total"] = _q(sum((out[t][b] for b in totals), Decimal(0)), MICRO)
    return out


# --- rows --------------------------------------------------------------------------------

def _day_rows(tenant_ids, day):
    """The existing DAY rows (counters) of the tenants, by tenant id."""
    table = dynamo.table(os.environ["FINANCE_TABLE_NAME"])
    rows = {}
    for tenant_id in tenant_ids:
        item = table.get_item(Key={"PK": finance.tenant_pk(tenant_id), "SK": finance.day_sk(day)}).get("Item")
        rows[tenant_id] = item or {}
    return rows


def split_by_location(total, usage_by_location):
    """A tenant's cost over its locations: by requests, else by bookings and
    orders, else equally. {location_id: usd}."""
    ids = list(usage_by_location)
    if not ids:
        return {}
    for keys in (("requests",), ("bookings", "orders")):
        weights = {loc: Decimal(sum(int(usage_by_location[loc].get(k) or 0) for k in keys)) for loc in ids}
        denominator = sum(weights.values(), Decimal(0))
        if denominator > 0:
            break
    else:
        weights = {loc: Decimal(1) for loc in ids}
        denominator = Decimal(len(ids))
    return {loc: _q(Decimal(total) * weights[loc] / denominator, MICRO) for loc in ids}


def write_location_day(tenant_id, location_id, day, usage, cost):
    dynamo.table(os.environ["FINANCE_TABLE_NAME"]).update_item(
        Key={"PK": finance.tenant_pk(tenant_id), "SK": finance.location_sk(location_id, day)},
        UpdateExpression="SET #r = :r, bookings = :b, orders = :o, costUsd = :c, locationId = :l, "
                         "#d = :d, computedAt = :now REMOVE smsRevenueSek, costSek",
        ExpressionAttributeNames={"#r": "requests", "#d": "day"},
        ExpressionAttributeValues={":r": Decimal(usage.get("requests") or 0), ":b": Decimal(usage.get("bookings") or 0),
                                   ":o": Decimal(usage.get("orders") or 0), ":c": _q(cost, MICRO),
                                   ":l": location_id, ":d": day, ":now": _iso(now_utc())})


def write_tenant_day(tenant, day, usage, cost, mrr, active):
    table = dynamo.table(os.environ["FINANCE_TABLE_NAME"])
    table.update_item(
        Key={"PK": finance.tenant_pk(tenant["tenantId"]), "SK": finance.day_sk(day)},
        UpdateExpression="SET #r = :r, bookings = :b, orders = :o, costUsd = :c, costSplitUsd = :s, "
                         "mrrSek = :m, planId = :p, active = :a, computedAt = :now, #d = :d "
                         "REMOVE smsRevenueSek, costSek, costSplitSek",
        ExpressionAttributeNames={"#r": "requests", "#d": "day"},
        ExpressionAttributeValues={
            ":r": Decimal(usage.get("requests") or 0), ":b": Decimal(usage.get("bookings") or 0),
            ":o": Decimal(usage.get("orders") or 0),
            ":c": cost.get("total", Decimal(0)),
            ":s": {k: v for k, v in cost.items() if k != "total"},
            ":m": mrr, ":p": tenant.get("planId") or "-", ":a": active, ":now": _iso(now_utc()), ":d": day})


def write_platform_day(day, totals):
    dynamo.table(os.environ["FINANCE_TABLE_NAME"]).put_item(Item={
        "PK": "PLATFORM", "SK": finance.day_sk(day), "day": day, **totals, "computedAt": _iso(now_utc())})


def write_job(started, days, warnings, done):
    table = dynamo.table(os.environ["FINANCE_TABLE_NAME"])
    item = {"startedAt": _iso(started), "finishedAt": _iso(now_utc()), "days": days,
            "warnings": warnings[:20], "done": done}
    table.put_item(Item={"PK": "PLATFORM", "SK": "JOB#latest", **item})
    table.put_item(Item={"PK": "PLATFORM", "SK": f"JOB#{_iso(started)}", **item})


# --- one day --------------------------------------------------------------------------------

def _location_requests(tenant_id, location_ids, day):
    """The request counts an earlier run stored on the location rows."""
    table = dynamo.table(os.environ["FINANCE_TABLE_NAME"])
    out = {}
    for loc in location_ids:
        item = table.get_item(Key={"PK": finance.tenant_pk(tenant_id), "SK": finance.location_sk(loc, day)}).get("Item") or {}
        out[loc] = int(item.get("requests") or 0)
    return out


def process_day(day, tenants, cost_by_service, fx, allocation, warnings, skipped=None, plans=None, locations=None):
    """Usage, allocation and the day rows for one day. Amounts are USD as
    Cost Explorer reports them; `fx` (usd_sek, rate_day) is only recorded.
    `locations` caches each tenant's location ids across the days of a run.
    A tenant whose locations or counts cannot be read raises, so the day is
    not written with zeros and the next run computes it again."""
    locations = locations if locations is not None else {}
    plans = plans if plans is not None else list_plans()
    active = [t for t in tenants if active_on(t, day)]
    ids = [t["tenantId"] for t in active]
    requests = count_requests(day, warnings, skipped)
    rows = _day_rows(ids, day)
    usage, by_location = {}, {}
    for t in active:
        tenant_id = t["tenantId"]
        if tenant_id not in locations:
            locations[tenant_id] = list_locations(tenant_id)
        per_location = count_bookings_and_orders(locations[tenant_id], day)
        row = rows.get(tenant_id) or {}
        if requests is None:     # logs no longer cover the day: keep the stored count
            tenant_requests = int(row.get("requests") or 0)
            loc_requests = _location_requests(tenant_id, list(per_location), day)
        else:
            tenant_requests = sum(n for (tid, _loc), n in requests.items() if tid == tenant_id)
            loc_requests = {loc: int(requests.get((tenant_id, loc), 0)) for loc in per_location}
        usage[tenant_id] = {
            "requests": int(tenant_requests),
            "bookings": sum(b for b, _o in per_location.values()), "orders": sum(o for _b, o in per_location.values()),
            "emails": int(row.get("emails") or 0), "sms": int(row.get("sms") or 0),
            "smsParts": int(row.get("smsParts") or 0),
            "marketingEmails": int(row.get("marketingEmails") or 0),
        }
        by_location[tenant_id] = {
            loc: {"requests": loc_requests.get(loc, 0), "bookings": b, "orders": o}
            for loc, (b, o) in per_location.items()}
    totals = bucket_totals(cost_by_service, allocation)
    split = allocate(totals, usage)
    platform = {"activeTenants": len(active),
                "newTenants": sum(1 for t in tenants if (t.get("createdAt") or "")[:10] == day),
                "churnedTenants": sum(1 for t in tenants if (t.get("offboardedAt") or "")[:10] == day),
                "mrrSek": Decimal(0), "costUsd": _q(sum(totals.values(), Decimal(0)), NANO),
                "costSplitUsd": {k: _q(v, NANO) for k, v in totals.items()},
                "unallocatedUsd": Decimal(0),
                "requests": 0, "bookings": 0, "orders": 0, "emails": 0, "sms": 0, "smsParts": 0, "marketingEmails": 0,
                "invoicedSek": Decimal(0), "paidSek": Decimal(0), "creditedSek": Decimal(0),
                "refundedSek": Decimal(0)}
    if fx:
        platform.update({"usdSek": fx[0], "usdSekDate": fx[1], "usdSekSource": FX_SOURCE})
    if not active:
        platform["unallocatedUsd"] = platform["costUsd"]
    for t in active:
        tenant_id = t["tenantId"]
        mrr = mrr_on(t, plans, day)
        write_tenant_day(t, day, usage[tenant_id], split[tenant_id], mrr, True)
        location_cost = split_by_location(split[tenant_id].get("total", Decimal(0)), by_location[tenant_id])
        for loc, loc_usage in by_location[tenant_id].items():
            write_location_day(tenant_id, loc, day, loc_usage, location_cost.get(loc, Decimal(0)))
        platform["mrrSek"] += mrr
        for k in ("requests", "bookings", "orders", "emails", "sms", "smsParts", "marketingEmails"):
            platform[k] += usage[tenant_id][k]
        row = rows.get(tenant_id) or {}
        for k in ("invoicedSek", "paidSek", "creditedSek", "refundedSek"):
            platform[k] += Decimal(row.get(k) or 0)
    write_platform_day(day, platform)
    return platform


# --- AWS invoices (Invoicing API) ------------------------------------------------------------

def invoice_months(today, back=INVOICE_MONTHS_BACK):
    """(year, month) of the current month and the `back` months before it."""
    out, year, month = [], today.year, today.month
    for _ in range(back + 1):
        out.append((year, month))
        year, month = (year, month - 1) if month > 1 else (year - 1, 12)
    return out


def invoicing_client():
    """The Invoicing API client (us-east-1): with AWS_INVOICE_ROLE_ARN the
    role in the account that receives the invoices (assumed per run, the
    credentials are short lived), else the function's own role."""
    role_arn = os.environ.get("AWS_INVOICE_ROLE_ARN") or ""
    if not role_arn:
        return _client("invoicing", "us-east-1")
    creds = _client("sts").assume_role(RoleArn=role_arn, RoleSessionName="finance-rollup")["Credentials"]
    return boto3.client("invoicing", region_name="us-east-1", aws_access_key_id=creds["AccessKeyId"],
                        aws_secret_access_key=creds["SecretAccessKey"], aws_session_token=creds["SessionToken"])


def _amount(value):
    """An AWS decimal string as Decimal; None stays None."""
    return None if value is None or value == "" else Decimal(str(value))


def _date_str(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)[:10]


def _money(block, sign):
    """{beforeTax, discounts, tax, total} as decimal strings from an
    InvoiceCurrencyAmount, times `sign` (-1 on a credit memo)."""
    breakdown = block.get("AmountBreakdown") or {}
    total = _amount(block.get("TotalAmount"))
    before = _amount(block.get("TotalAmountBeforeTax"))
    tax = _amount((breakdown.get("Taxes") or {}).get("TotalAmount"))
    discounts = _amount((breakdown.get("Discounts") or {}).get("TotalAmount"))
    if total is None:
        raise ValueError("no TotalAmount")
    if tax is None:
        tax = total - before if before is not None else Decimal(0)
    if before is None:
        before = total - tax
    signed = {k: v * sign for k, v in (("beforeTax", before), ("discounts", discounts or Decimal(0)),
                                       ("tax", tax), ("total", total))}
    return {k: str(v.copy_abs() if v == 0 else v) for k, v in signed.items()}     # never "-0"


def _sek_block(summary):
    """The invoice's own SEK amount: the tax currency when it is SEK, else
    the payment currency when it is SEK, else None (the Console then keeps
    its estimate)."""
    for key in ("TaxCurrencyAmount", "PaymentCurrencyAmount"):
        block = summary.get(key) or {}
        if block.get("CurrencyCode") == "SEK" and block.get("TotalAmount") not in (None, ""):
            return block
    return None


def invoice_row(summary, month, pulled_at):
    """The PLATFORM / AWSINVOICE#<month>#<InvoiceId> row of one invoice
    summary. A credit memo's amounts are stored negative (AWS may send them
    positive), so the Console simply sums the rows of a month."""
    invoice_type = summary.get("InvoiceType") or "INVOICE"
    base = summary.get("BaseCurrencyAmount") or {}
    base_total = _amount(base.get("TotalAmount")) or Decimal(0)
    sek = _sek_block(summary)
    sek_total = _amount(sek.get("TotalAmount")) if sek else None
    reference = sek_total if sek_total else base_total
    sign = -1 if invoice_type == "CREDIT_MEMO" and reference > 0 else 1
    entity = summary.get("Entity") or {}
    item = {"PK": "PLATFORM", "SK": f"AWSINVOICE#{month}#{summary['InvoiceId']}", "month": month,
            "invoiceId": summary["InvoiceId"], "invoiceType": invoice_type,
            "issuedDate": _date_str(summary.get("IssuedDate")), "dueDate": _date_str(summary.get("DueDate")),
            "commercialInvoiceId": summary.get("CommercialInvoiceId"),
            "invoicingEntity": entity.get("InvoicingEntity"), "billingEntity": entity.get("BillingEntity"),
            "accountId": summary.get("AccountId"), "usd": _money(base, sign),
            "paymentCurrency": (summary.get("PaymentCurrencyAmount") or {}).get("CurrencyCode"),
            "paid": bool(summary.get("PaymentCurrencyAmount")), "pulledAt": pulled_at}
    if sek:
        item["sek"] = _money(sek, sign)
        rate = (sek.get("CurrencyExchangeDetails") or {}).get("Rate")
        if rate not in (None, ""):
            item["sekRate"] = str(rate)
        taxes = (((sek.get("AmountBreakdown") or {}).get("Taxes") or {}).get("Breakdown") or [])
        rates = {str(t.get("Rate")) for t in taxes if t.get("Rate") not in (None, "")}
        if len(rates) == 1:
            item["vatRate"] = rates.pop()
    return {k: v for k, v in item.items() if v is not None}


def merge_invoice_copies(summaries):
    """One summary per invoice. The management account lists an AWS Inc
    invoice twice: the commercial invoice (InvoiceId = a number) and its
    tax document (CommercialInvoiceId = that number, InvoiceId = the
    Swedish VAT invoice number, e.g. IINSE26-19197). When both are in the
    month the tax document is kept, filled from the commercial invoice
    where it lacks something (the SEK amount, the payment currency, the
    due date), and the commercial invoice is dropped. A copy whose partner
    is not listed is kept as it is."""
    by_id = {s.get("InvoiceId"): s for s in summaries if s.get("InvoiceId")}
    dropped, merged = set(), []
    for summary in summaries:
        commercial_id = summary.get("CommercialInvoiceId")
        commercial = by_id.get(commercial_id) if commercial_id and commercial_id != summary.get("InvoiceId") else None
        if commercial is None:
            merged.append(summary)
            continue
        dropped.add(commercial_id)
        summary = dict(summary)
        if _sek_block(summary) is None and _sek_block(commercial) is not None:
            summary["TaxCurrencyAmount"] = _sek_block(commercial)
        for key in ("PaymentCurrencyAmount", "DueDate"):
            if not summary.get(key) and commercial.get(key):
                summary[key] = commercial[key]
        merged.append(summary)
    return [s for s in merged if s.get("InvoiceId") not in dropped]


def _list_invoices(client, account_id, year, month):
    out, token = [], None
    while True:
        kwargs = {"Selector": {"ResourceType": "ACCOUNT_ID", "Value": account_id},
                  "Filter": {"BillingPeriod": {"Month": month, "Year": year}}}
        if token:
            kwargs["NextToken"] = token
        page = client.list_invoice_summaries(**kwargs)
        out.extend(page.get("InvoiceSummaries") or [])
        token = page.get("NextToken")
        if not token:
            return out


def _stored_invoice_keys(month):
    table = dynamo.table(os.environ["FINANCE_TABLE_NAME"])
    keys, start = [], None
    while True:
        kwargs = {"KeyConditionExpression": Key("PK").eq("PLATFORM") & Key("SK").begins_with(f"AWSINVOICE#{month}#"),
                  "ProjectionExpression": "PK, SK"}
        if start:
            kwargs["ExclusiveStartKey"] = start
        page = table.query(**kwargs)
        keys.extend(i["SK"] for i in page.get("Items", []))
        start = page.get("LastEvaluatedKey")
        if not start:
            return keys


def pull_invoices(today, warnings):
    """Writes the AWS invoices of the current month and the INVOICE_MONTHS_BACK
    months before it (an invoice arrives around the 2nd of the next month
    and can be corrected) and deletes the rows of an invoice AWS no longer
    lists for its month (a reissued invoice, or the commercial copy of a
    tax document), so an invoice never counts twice. Skipped
    without AWS_INVOICE_ACCOUNT_ID. Returns the number of invoices stored."""
    account_id = os.environ.get("AWS_INVOICE_ACCOUNT_ID") or ""
    if not account_id:
        return 0
    try:
        client = invoicing_client()
    except (BotoCoreError, ClientError) as exc:
        warnings.append(Note("invoicing", f"AWS invoices: could not reach the Invoicing API: {exc}"))
        return 0
    table = dynamo.table(os.environ["FINANCE_TABLE_NAME"])
    pulled_at, stored = _iso(now_utc()), 0
    for year, month in invoice_months(today):
        key = f"{year:04d}-{month:02d}"
        try:
            summaries = _list_invoices(client, account_id, year, month)
        except (BotoCoreError, ClientError) as exc:
            warnings.append(Note("invoicing", f"AWS invoices for {key}: {exc}"))
            continue
        seen = set()
        charges = [s for s in summaries                                  # a receipt is no charge
                   if s.get("InvoiceId") and s.get("InvoiceType") != "PAYMENT_RECEIPT"]
        for summary in merge_invoice_copies(charges):
            invoice_id = summary["InvoiceId"]
            seen.add(f"AWSINVOICE#{key}#{invoice_id}")
            try:
                table.put_item(Item=invoice_row(summary, key, pulled_at))
                stored += 1
            except (ArithmeticError, KeyError, TypeError, ValueError, AttributeError) as exc:
                # keep what an earlier run stored for it
                warnings.append(Note(f"invoice-unreadable:{invoice_id}",
                                     f"AWS invoice {invoice_id} ({key}) could not be read: {exc}", now=True))
            except (BotoCoreError, ClientError) as exc:
                warnings.append(Note("invoicing", f"AWS invoice {invoice_id} ({key}) could not be stored: {exc}"))
        try:
            for sk in _stored_invoice_keys(key):
                if sk not in seen:
                    table.delete_item(Key={"PK": "PLATFORM", "SK": sk})
        except (BotoCoreError, ClientError) as exc:
            warnings.append(Note("invoicing", f"AWS invoices for {key}: could not remove stale rows: {exc}"))
    return stored


# --- one-time migration to USD ------------------------------------------------------------

def migration_done():
    return bool(dynamo.table(os.environ["FINANCE_TABLE_NAME"]).get_item(
        Key={"PK": "PLATFORM", "SK": MIGRATION_SK}).get("Item"))


def first_stored_day():
    """The first day of the month of the oldest COST# or DAY# row, or None."""
    table = dynamo.table(os.environ["FINANCE_TABLE_NAME"])
    days = []
    for prefix in ("COST#", "DAY#"):
        items = table.query(KeyConditionExpression=Key("PK").eq("PLATFORM") & Key("SK").begins_with(prefix),
                            Limit=1).get("Items", [])
        if items:
            days.append(items[0]["SK"][len(prefix):len(prefix) + 10])
    return _parse_day(min(days)).replace(day=1).isoformat() if days else None


def mark_migrated(first, last):
    dynamo.table(os.environ["FINANCE_TABLE_NAME"]).put_item(Item={
        "PK": "PLATFORM", "SK": MIGRATION_SK, "from": first, "to": last, "doneAt": _iso(now_utc())})


# --- entry point ----------------------------------------------------------------------------

def _remaining_ms(context):
    try:
        return context.get_remaining_time_in_millis()
    except Exception:  # noqa: BLE001 - tests and local runs
        return 10 ** 9


def _continue(context, days, round_no, migration=False, scheduled=False, warnings=()):
    payload = {"from": days[0], "to": days[-1], "round": round_no + 1, "scheduled": scheduled,
               # mailed-at-once ones first: the cap (async payload size) must not drop them
               "warnings": [[w.key, w[:500], w.now] for w in sorted(warnings, key=lambda w: not w.now)][:200]}
    if migration:
        payload["migration"] = True
    _client("lambda").invoke(
        FunctionName=context.invoked_function_arn, InvocationType="Event",
        Payload=json.dumps(payload).encode())


def _notify(subject, lines):
    """False when the email could not be sent."""
    topic = os.environ.get("ALERT_TOPIC_ARN")
    if not topic:
        return True
    try:
        _client("sns").publish(TopicArn=topic, Subject=subject[:100], Message="\n".join(lines))
    except (BotoCoreError, ClientError):
        logger.warning("could not publish the finance-rollup summary", exc_info=True)
        return False
    return True


def _claim_invoice_alert(key):
    """One mail per unreadable invoice: it stays unreadable every night."""
    try:
        dynamo.table(os.environ["FINANCE_TABLE_NAME"]).put_item(
            Item={"PK": "PLATFORM", "SK": f"JOB#alerted#{key}", "at": _iso(now_utc())},
            ConditionExpression="attribute_not_exists(PK)")
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        logger.warning("could not mark the invoice alert", exc_info=True)
    return True


def _release_invoice_alerts(mail):
    for w in mail:
        if w.now and w.key:
            try:
                dynamo.table(os.environ["FINANCE_TABLE_NAME"]).delete_item(
                    Key={"PK": "PLATFORM", "SK": f"JOB#alerted#{w.key}"})
            except (BotoCoreError, ClientError):
                logger.warning("could not release the invoice alert", exc_info=True)


def _seen_yesterday(today, keys):
    """Stores today's warning keys of a scheduled run; returns yesterday's.
    When the row cannot be read or written, every key counts as seen."""
    table = dynamo.table(os.environ["FINANCE_TABLE_NAME"])
    key = {"PK": "PLATFORM", "SK": "JOB#warnings"}
    yesterday, today = (today - timedelta(days=1)).isoformat(), today.isoformat()
    try:
        days = (table.get_item(Key=key, ConsistentRead=True).get("Item") or {}).get("days") or {}
        table.put_item(Item={**key, "days": {yesterday: days.get(yesterday) or [],
                                             today: sorted(set(days.get(today) or []) | keys)}})
    except (BotoCoreError, ClientError):
        logger.warning("could not keep the warning keys", exc_info=True)
        return keys
    return set(days.get(yesterday) or [])


def _to_mail(warnings, today, scheduled):
    """The warnings a person has to act on: what does not heal, and on the
    nightly run what was already there the day before."""
    keys = {w.key for w in warnings if w.key and not w.now}
    repeated = _seen_yesterday(today, keys) if scheduled and keys else set()
    return [w for w in warnings
            if (w.now and (not w.key or _claim_invoice_alert(w.key))) or (not w.now and w.key in repeated)]


def handler(event, context):
    event = event if isinstance(event, dict) else {}
    started = now_utc()
    migration = bool(event.get("migration"))
    # The nightly run, also as its continuations (they carry from/to).
    scheduled = bool(event.get("scheduled")) or not (event.get("from") or event.get("to"))
    if not event.get("from") and not event.get("to") and not migration_done():
        first = first_stored_day()
        if first:
            event, migration = {"from": first, "to": (started.date() - timedelta(days=1)).isoformat()}, True
        else:                    # a new table: nothing in SEK to migrate
            mark_migrated(None, None)
    usage_days, cost_days = window(event, started.date())
    round_no = int(event.get("round") or 0)
    warnings, done, skipped = [Note(*w) for w in event.get("warnings") or []], [], []
    allocation = _allocation()

    rates = fetch_rates(sorted(set(usage_days) | set(cost_days)), warnings)
    fallback_rate = None
    cost = fetch_cost(cost_days, warnings)
    changed = set()
    if cost is not None:
        for day in cost_days:
            if store_cost(day, cost[day], rates.get(day)):
                changed.add(day)

    invoices = 0
    try:
        invoices = pull_invoices(started.date(), warnings)
    except Exception as exc:  # noqa: BLE001 - the invoices never stop the rollup
        warnings.append(Note("invoicing", f"AWS invoices: {exc}"))
        logger.exception("finance-rollup could not store the AWS invoices")

    tenants = list_tenants()
    plans = list_plans()
    days = sorted(set(usage_days) | (changed if not event.get("from") else set()))
    handed_over = None
    locations = {}
    for i, day in enumerate(days):
        if i and _remaining_ms(context) < HANDOVER_MS:
            handed_over = days[i:]
            _continue(context, handed_over, round_no, migration, scheduled, warnings)
            logger.info(json.dumps({"continued": [handed_over[0], handed_over[-1]]}))
            break
        fx = rates.get(day)
        if cost is not None and day in cost:
            by_service = cost[day]["services"]
        else:
            by_service, stored_fx = stored_cost(day)
            fx = fx or stored_fx
            if by_service is None:
                # The nightly run pulls the day again; a Rebuild does not.
                warnings.append(Note(None, f"no cost known for {day} (Cost Explorer unavailable); cost set to 0",
                                     now=not scheduled))
                by_service = {}
        if fx is None:
            if fallback_rate is None:
                fallback_rate = latest_rate() or False
            fx = fallback_rate or None
        try:
            process_day(day, tenants, by_service, fx, allocation, warnings, skipped, plans, locations)
            done.append(day)
        except (BotoCoreError, ClientError) as exc:
            warnings.append(Note("day-failed", f"{day}: {exc} (not stored, the next run computes it again)"))
            logger.exception("finance-rollup failed on %s", day)

    if skipped:
        skipped = sorted(set(skipped))
        span = skipped[0] if len(skipped) == 1 else f"{skipped[0]} to {skipped[-1]}"
        warnings.append(Note(None, f"request counts not available for {span} ({len(skipped)} day(s)): older than "
                                   f"the {_env_int('LOG_RETENTION_DAYS', 30)}-day log retention or before the logs "
                                   "existed; the counts an earlier run stored are kept, cost, bookings and orders "
                                   "are complete"))
    warnings = list({str(w): w for w in warnings}.values())     # a continuation repeats some
    if migration and not handed_over and cost is not None and done:
        mark_migrated(event.get("from") or done[0], done[-1])
    write_job(started, days, warnings, done)
    summary = {"days": done, "warnings": warnings, "round": round_no, "handedOver": handed_over,
               "migration": migration, "invoices": invoices}
    logger.info(json.dumps(summary, default=str))
    mail = [] if handed_over else _to_mail(warnings, started.date(), scheduled)
    if mail and not _notify(f"[{os.environ.get('ENVIRONMENT', 'dev')}] finance-rollup: {len(mail)} warning(s)",
                            [f"Days done: {', '.join(done) or '-'}", ""] + [f"- {w}" for w in mail]):
        _release_invoice_alerts(mail)
    return summary
