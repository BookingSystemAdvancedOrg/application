"""Where a tenant's public site lives - for every link the platform sends
guests to (booking, order and catering links, signing and Stripe return
pages, QR codes, marketing mail).

In order:
  1. the restaurant's own domain once it is attached and its certificate
     issued (an active DOMAIN# row that is not kind platform; primaryDomain
     first), so links switch to it as soon as domain-attach finishes. An
     own-domain order (Booqy Console, own_domains.py) makes its canonical
     host the primary domain: example.se (www.example.se and the slug
     address answer with a 301 to it), or www.example.se when the
     restaurant keeps its DNS; in dev dev.example.se;
  2. its slug address <slug>.<platform domain> (<slug>.booqy.se in prod,
     <slug>.dev.booqy.se in dev): the active kind-platform row onboarding
     writes in the same step that creates the slug's CloudFront
     distribution tenant. Never built from the slug alone: a tenant set up
     before that row existed has no distribution tenant, so the host fails
     the TLS handshake and every link to it leads nowhere. A dev test
     customer has two (main <slug>.test.booqy.se, dev
     <slug>.test-dev.booqy.se, stage on the row): main first;
  3. outside prod, CUSTOMER_SITE_URL with ?restaurang=<slug> (dev sites on
     *.cloudfront.net can't tell the restaurant from their host).
Otherwise there is no site: (None, None).

ENV_VARS:
    TENANT_TABLE_NAME, ENVIRONMENT, CUSTOMER_SITE_URL (optional)
"""

import os
from urllib.parse import urlparse

from boto3.dynamodb.conditions import Key

from shared import dynamo, tenant

def _active(tenant_id):
    rows = dynamo.table(os.environ["TENANT_TABLE_NAME"]).query(
        KeyConditionExpression=Key("PK").eq(tenant.tenant_pk(tenant_id))
        & Key("SK").begins_with("DOMAIN#")
    ).get("Items") or []
    return [r for r in rows if r.get("status") == "active" and isinstance(r.get("domain"), str)]


def _own(active, tenant_row):
    rows = sorted((r for r in active if r.get("kind") != "platform"),
                  key=lambda r: (r["domain"] != tenant_row.get("primaryDomain"), r.get("stage") == "dev", r["domain"]))
    return [r["domain"] for r in rows]


def _slug_host(active):
    # A dev test customer has two: <slug>.test.booqy.se (stage main) and
    # <slug>.test-dev.booqy.se (stage dev); links go to main.
    rows = sorted((r for r in active if r.get("kind") == "platform"),
                  key=lambda r: (r.get("stage") == "dev", r["domain"]))
    return rows[0]["domain"] if rows else None


def _dev_site(tenant_row):
    url = os.environ.get("CUSTOMER_SITE_URL")
    if url and os.environ.get("ENVIRONMENT") != "prod" and tenant_row.get("slug"):
        return url.rstrip("/")
    return None


def base(tenant_id, tenant_row):
    """(base_url, slug) - slug only when the site needs ?restaurang=."""
    active = _active(tenant_id)
    host = next(iter(_own(active, tenant_row)), None) or _slug_host(active)
    if host:
        return f"https://{host}", None
    url = _dev_site(tenant_row)
    if url:
        return url, tenant_row["slug"]
    return None, None


def canonical_host(tenant_id, tenant_row):
    """The host guests are sent to (base() without the scheme), or None."""
    url, slug = base(tenant_id, tenant_row)
    return url.removeprefix("https://") if url and not slug else None


def hosts(tenant_id, tenant_row):
    """Every host the tenant's site is served on: its own domains and its
    slug address, or outside prod the shared dev site's host."""
    active = _active(tenant_id)
    found = set(_own(active, tenant_row)) | {r["domain"] for r in active if r.get("kind") == "platform"}
    if found:
        return sorted(found)
    url = _dev_site(tenant_row)
    host = urlparse(url).hostname if url else None
    return [host] if host else []


def page(base_url, slug, path):
    query = f"?restaurang={slug}" if slug else ""
    return f"{base_url.rstrip('/')}{path}{query}"
