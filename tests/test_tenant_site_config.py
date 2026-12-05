"""GET /site-config: hostname (or dev slug) -> the restaurant's public site
configuration. Only active domains of active tenants; only public fields."""

import importlib.util
import json
from decimal import Decimal
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from shared import dynamo as shared_dynamo
from shared import tenant as shared_tenant
from tenant_support import (LOC_A, LOC_A2, REGION, TENANT_A, TENANT_B, TENANT_TABLE,
                            LOCATION_TABLE_DEFAULT, seed_tenancy, tenant_row, location_row)

APP = Path(__file__).parents[1] / "functions" / "tenant-site-config" / "app.py"


@pytest.fixture
def site(monkeypatch):
    for key, value in {
        "ENVIRONMENT": "dev", "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_SESSION_TOKEN": "testing", "AWS_DEFAULT_REGION": REGION,
        "STRIPE_PUBLISHABLE_KEY": "pk_test_123", "WAF_INTEGRATION_URL": "https://abc.edge.sdk.awswaf.com/abc/def/",
    }.items():
        monkeypatch.setenv(key, value)
    with mock_aws():
        shared_dynamo._resource = None
        shared_dynamo._client = None
        seed_tenancy(
            monkeypatch,
            tenant_a=tenant_row(
                TENANT_A, name="Roma", slug="roma", legalName="Roma AB", orgNumber="556677-8899",
                contactEmail="info@roma.se",
                address={"street": "Drottninggatan 1", "postalCode": "11151", "city": "Stockholm",
                         "country": "SE"},
                ownerEmail="owner-private@roma.se", ownerPhone="+46700000000",
                lastError="boom", stripe={"accountId": "acct_A", "chargesEnabled": True,
                                          "taxRates": {"food": "txr_1"}},
                branding={"primaryColor": "#AA3300", "logoUrl": "https://cdn.roma.se/logo.png",
                          "tagline": "Pizza", "accentColor": "red", "heroImageUrl": "javascript:alert(1)"},
            ),
            tenant_b=tenant_row(TENANT_B, slug="other"),
            locations_a=[
                location_row(TENANT_A, LOC_A2, name="Södermalm", createdAt="2026-10-02T00:00:00Z",
                             stripeAccountId="acct_LOC", bookingDurationHours=Decimal("2")),
                location_row(TENANT_A, LOC_A, name="Hagastan", createdAt="2026-10-01T00:00:00Z",
                             address="Gatan 1", timezone="Europe/Stockholm", phoneNumber="+46812345678",
                             bookingDurationHours=Decimal("1.5"), businessHours={"monday": []}),
            ],
        )
        tenants = boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE)
        for host, tenant_id, status in (("www.roma.se", TENANT_A, "active"),
                                        ("new.roma.se", TENANT_A, "pending_dns"),
                                        ("www.other.se", TENANT_B, "active")):
            tenants.put_item(Item={"PK": f"DOMAIN#{host}", "SK": "TENANT", "tenantId": tenant_id})
            tenants.put_item(Item={"PK": f"TENANT#{tenant_id}", "SK": f"DOMAIN#{host}",
                                   "domain": host, "status": status, "tenantId": tenant_id})
        for slug, tenant_id in (("roma", TENANT_A), ("other", TENANT_B)):
            tenants.put_item(Item={"PK": f"SLUG#{slug}", "SK": "TENANT", "tenantId": tenant_id})
        spec = importlib.util.spec_from_file_location("tenant_site_config_app", APP)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module, tenants
        shared_dynamo._resource = None
        shared_dynamo._client = None
        shared_tenant.reset_caches()


def call(module, query, method="GET"):
    return module.handler({"routeKey": f"{method} /site-config", "queryStringParameters": query}, None)


def test_host_resolves_to_the_restaurant_with_public_fields_only(site):
    module, _ = site

    response = call(module, {"host": "WWW.Roma.se:443"})

    assert response["statusCode"] == 200
    assert response["headers"]["Cache-Control"] == "public, max-age=300"
    body = json.loads(response["body"])
    assert body["tenant"]["name"] == "Roma" and body["tenant"]["slug"] == "roma"
    assert body["tenant"]["features"] == {"reservations": True, "ordering": True,
                                          "catering": True, "marketing": False,
                                          "giftCards": False, "waitlist": False,
                                          "events": False}
    assert body["tenant"]["branding"] == {"primaryColor": "#aa3300",
                                          "logoUrl": "https://cdn.roma.se/logo.png", "tagline": "Pizza"}
    assert body["legal"]["legalName"] == "Roma AB" and body["legal"]["orgNumber"] == "556677-8899"
    assert body["legal"]["address"] == "Drottninggatan 1, 11151 Stockholm"
    assert [loc["name"] for loc in body["locations"]] == ["Hagastan", "Södermalm"]
    assert body["locations"][0]["bookingDurationHours"] == 1.5
    assert body["stripe"] == {"publishableKey": "pk_test_123", "accountId": "acct_A"}
    assert body["botCheck"] == {"integrationUrl": "https://abc.edge.sdk.awswaf.com/abc/def/"}
    assert "turnstile" not in body
    for secret in ("owner-private", "+46700000000", "boom", "txr_1", "acct_LOC", "chargesEnabled"):
        assert secret not in response["body"]


def test_dev_slug_works_but_not_in_prod(site, monkeypatch):
    module, _ = site
    assert json.loads(call(module, {"slug": "roma"})["body"])["tenant"]["tenantId"] == TENANT_A
    monkeypatch.setenv("ENVIRONMENT", "prod")
    assert call(module, {"slug": "roma"})["statusCode"] == 400


@pytest.mark.parametrize("query", [{"host": "new.roma.se"}, {"host": "unknown.se"}, {"slug": "nope"}])
def test_pending_or_unknown_domains_are_not_found(site, query):
    module, _ = site
    response = call(module, query)
    assert response["statusCode"] == 404 and response["headers"]["Cache-Control"] == "no-store"


def test_suspended_tenant_is_not_found(site):
    module, tenants = site
    tenants.put_item(Item=tenant_row(TENANT_A, status="suspended", slug="roma"))
    assert call(module, {"host": "www.roma.se"})["statusCode"] == 404


@pytest.mark.parametrize("query", [{}, {"host": "a b"}, {"host": "x" * 300}, {"host": "a.se", "slug": "a"},
                                   {"slug": "Bad_Slug"}, {"other": "1"}, {"tenantId": "a/b"},
                                   {"tenantId": "x" * 65}, {"tenantId": TENANT_A, "host": "www.roma.se"}])
def test_bad_requests(site, query):
    module, _ = site
    assert call(module, query)["statusCode"] == 400


def test_another_tenants_domain_never_returns_this_tenant(site):
    module, _ = site
    body = json.loads(call(module, {"host": "www.other.se"})["body"])
    assert body["tenant"]["tenantId"] == TENANT_B and "Roma" not in json.dumps(body)


def test_method_and_path(site):
    module, _ = site
    assert call(module, {"host": "www.roma.se"}, method="POST")["statusCode"] == 405
    assert module.handler({"routeKey": "GET /other"}, None)["statusCode"] == 404


@pytest.mark.parametrize("raw, shown", [
    ("Gatan 1, Stockholm", "Gatan 1, Stockholm"),
    ({"street": "Main St 1", "city": "Oslo", "country": "NO"}, "Main St 1, Oslo, NO"),
    ({}, None), (None, None), (42, None),
])
def test_address_is_always_one_line_of_text(site, raw, shown):
    module, _ = site
    assert module._address(raw) == shown


def test_card_guarantee_terms_are_public_only_when_stripe_can_charge(site):
    module, tenants = site
    locations = boto3.resource("dynamodb", region_name=REGION).Table(LOCATION_TABLE_DEFAULT)
    locations.update_item(
        Key={"PK": f"TENANT#{TENANT_A}", "SK": f"LOCATION#{LOC_A}"},
        UpdateExpression="SET guarantee = :g",
        ExpressionAttributeValues={":g": {"enabled": True, "minPartySize": Decimal(4),
                                          "noShowFeePerPerson": Decimal(200),
                                          "lateCancelFeePerPerson": Decimal(0),
                                          "cancelCutoffHours": Decimal(12)}})
    shared_tenant.reset_caches()
    body = json.loads(call(module, {"host": "www.roma.se"})["body"])
    haga = next(loc for loc in body["locations"] if loc["locationId"] == LOC_A)
    assert haga["guarantee"] == {"minPartySize": 4, "noShowFeePerPerson": 200,
                                 "lateCancelFeePerPerson": 0, "cancelCutoffHours": 12}
    assert next(loc for loc in body["locations"] if loc["locationId"] == LOC_A2)["guarantee"] is None


def test_ordering_is_public_only_when_stripe_can_charge(site):
    module, tenants = site
    locations = boto3.resource("dynamodb", region_name=REGION).Table(LOCATION_TABLE_DEFAULT)
    for loc in (LOC_A, LOC_A2):
        locations.update_item(
            Key={"PK": f"TENANT#{TENANT_A}", "SK": f"LOCATION#{loc}"},
            UpdateExpression="SET ordering = :o",
            ExpressionAttributeValues={":o": {"enabled": loc == LOC_A, "pickup": True, "table": True,
                                              "prepMinutes": Decimal(15), "lastOrderMinutes": Decimal(0)}})
    shared_tenant.reset_caches()
    body = json.loads(call(module, {"host": "www.roma.se"})["body"])
    by_id = {loc["locationId"]: loc for loc in body["locations"]}
    assert by_id[LOC_A]["ordering"] == {"pickup": True, "prepMinutes": 15}
    assert by_id[LOC_A2]["ordering"] is None


def test_upcoming_special_days_are_public(site, monkeypatch):
    from datetime import datetime as _dt, timedelta
    from zoneinfo import ZoneInfo
    module, _ = site
    today = _dt.now(ZoneInfo("Europe/Stockholm")).date()
    boto3.resource("dynamodb", region_name=REGION).Table(LOCATION_TABLE_DEFAULT).update_item(
        Key={"PK": f"TENANT#{TENANT_A}", "SK": f"LOCATION#{LOC_A}"},
        UpdateExpression="SET specialDays = :d",
        ExpressionAttributeValues={":d": [
            {"date": (today - timedelta(days=1)).isoformat(), "kind": "closed"},
            {"date": (today + timedelta(days=2)).isoformat(), "kind": "closed", "note": "Privat fest"},
            {"date": (today + timedelta(days=90)).isoformat(), "kind": "closed"},
        ]})
    shared_tenant.reset_caches()

    body = json.loads(call(module, {"host": "www.roma.se"})["body"])

    hagastan = next(loc for loc in body["locations"] if loc["name"] == "Hagastan")
    assert hagastan["specialDays"] == [
        {"date": (today + timedelta(days=2)).isoformat(), "kind": "closed", "note": "Privat fest"}]
    other = next(loc for loc in body["locations"] if loc["name"] == "Södermalm")
    assert other["specialDays"] == []


def test_closed_periods_are_published_as_remaining_hours(site):
    from datetime import datetime as _dt, timedelta
    from zoneinfo import ZoneInfo
    module, _ = site
    day = _dt.now(ZoneInfo("Europe/Stockholm")).date() + timedelta(days=2)
    week = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    periods = [{"opensAt": "17:00", "closesAt": "22:00"}]
    boto3.resource("dynamodb", region_name=REGION).Table(LOCATION_TABLE_DEFAULT).update_item(
        Key={"PK": f"TENANT#{TENANT_A}", "SK": f"LOCATION#{LOC_A}"},
        UpdateExpression="SET specialDays = :d, businessHours = :h",
        ExpressionAttributeValues={
            ":d": [{"date": day.isoformat(), "kind": "closed_hours", "intervals": periods}],
            ":h": {d: [{"opensAt": "11:00", "closesAt": "22:00"}] for d in week}})
    shared_tenant.reset_caches()

    body = json.loads(call(module, {"host": "www.roma.se"})["body"])

    hagastan = next(loc for loc in body["locations"] if loc["name"] == "Hagastan")
    assert hagastan["specialDays"] == [{
        "date": day.isoformat(), "kind": "hours", "intervals": [{"opensAt": "11:00", "closesAt": "17:00"}],
        "closedIntervals": periods}]


def test_a_malformed_special_day_never_breaks_the_site(site):
    module, _ = site
    boto3.resource("dynamodb", region_name=REGION).Table(LOCATION_TABLE_DEFAULT).update_item(
        Key={"PK": f"TENANT#{TENANT_A}", "SK": f"LOCATION#{LOC_A}"},
        UpdateExpression="SET specialDays = :d", ExpressionAttributeValues={":d": "broken"})
    shared_tenant.reset_caches()
    response = call(module, {"host": "www.roma.se"})
    assert response["statusCode"] == 200
    assert all(loc["specialDays"] == [] for loc in json.loads(response["body"])["locations"])


def test_grace_period_is_public_in_minutes(site):
    module, _ = site
    locations = boto3.resource("dynamodb", region_name=REGION).Table(LOCATION_TABLE_DEFAULT)
    locations.update_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": f"LOCATION#{LOC_A}"},
                          UpdateExpression="SET gracePeriodHours = :g",
                          ExpressionAttributeValues={":g": Decimal("0.25")})
    shared_tenant.reset_caches()
    body = json.loads(call(module, {"host": "www.roma.se"})["body"])
    by_id = {loc["locationId"]: loc for loc in body["locations"]}
    assert by_id[LOC_A]["gracePeriodMinutes"] == 15
    assert by_id[LOC_A2]["gracePeriodMinutes"] is None


def test_a_site_repo_asks_by_tenant_id_in_every_environment(site, monkeypatch):
    module, _ = site
    monkeypatch.setenv("ENVIRONMENT", "prod")
    body = json.loads(call(module, {"tenantId": TENANT_A})["body"])
    assert body["tenant"]["tenantId"] == TENANT_A and body["tenant"]["name"] == "Roma"
    assert call(module, {"tenantId": "t-unknown"})["statusCode"] == 404


def test_own_domain_only_once_attached_and_verified(site):
    """The prod deploy gate of a site repo: tenant.domain is the
    restaurant's own domain only when it is a custom domain whose
    certificate is issued (status active)."""
    module, tenants = site
    profile = tenants.get_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": "PROFILE"})["Item"]
    assert json.loads(call(module, {"tenantId": TENANT_A})["body"])["tenant"]["domain"] is None
    tenants.put_item(Item={**profile, "primaryDomain": "new.roma.se"})
    tenants.update_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": "DOMAIN#new.roma.se"},
                        UpdateExpression="SET kind = :k", ExpressionAttributeValues={":k": "custom"})
    assert json.loads(call(module, {"tenantId": TENANT_A})["body"])["tenant"]["domain"] is None  # pending_dns
    tenants.put_item(Item={**profile, "primaryDomain": "roma.dev.booqy.se"})
    tenants.put_item(Item={"PK": f"TENANT#{TENANT_A}", "SK": "DOMAIN#roma.dev.booqy.se", "status": "active",
                           "kind": "platform"})
    assert json.loads(call(module, {"tenantId": TENANT_A})["body"])["tenant"]["domain"] is None  # not its own
    tenants.put_item(Item={**profile, "primaryDomain": "www.roma.se"})
    tenants.update_item(Key={"PK": f"TENANT#{TENANT_A}", "SK": "DOMAIN#www.roma.se"},
                        UpdateExpression="SET kind = :k", ExpressionAttributeValues={":k": "custom"})
    assert json.loads(call(module, {"tenantId": TENANT_A})["body"])["tenant"]["domain"] == "www.roma.se"


@pytest.mark.parametrize("host", ["roma.test.booqy.se", "roma.test-dev.booqy.se"])
def test_a_dev_test_customers_sandbox_hosts_resolve_like_any_other(site, host):
    module, tenants = site
    stage = "dev" if ".test-dev." in host else "main"
    tenants.put_item(Item={"PK": f"DOMAIN#{host}", "SK": "TENANT", "tenantId": TENANT_A})
    tenants.put_item(Item={"PK": f"TENANT#{TENANT_A}", "SK": f"DOMAIN#{host}", "domain": host, "kind": "platform",
                           "stage": stage, "status": "active", "tenantId": TENANT_A})
    response = call(module, {"host": host})
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["tenant"]["slug"] == "roma"


@pytest.mark.parametrize("environment,key,served", [
    ("dev", "pk_test_123", "pk_test_123"), ("dev", "pk_live_123", None),
    ("prod", "pk_live_123", "pk_live_123"), ("prod", "pk_test_123", None),
])
def test_the_sites_only_get_this_environments_stripe_mode(site, monkeypatch, environment, key, served):
    """Dev sites take sandbox payments only, prod sites live only: a key of
    the other mode is never served (shared/stripe_mode.py)."""
    module, _ = site
    monkeypatch.setenv("ENVIRONMENT", environment)
    monkeypatch.setenv("STRIPE_PUBLISHABLE_KEY", key)
    body = json.loads(call(module, {"host": "www.roma.se"})["body"])
    assert body["stripe"]["publishableKey"] == served
