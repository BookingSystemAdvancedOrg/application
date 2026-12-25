"""get-order

TRIGGER:
    API Gateway -- Auth: NONE (guests)
    GET /locations/{locationId}/ordering[?table=<QR code>]
        Can the guest order right now: {open, reason, pickup, prepMinutes,
        lastOrderAt, pausedUntil, pickupTimes}. pickupTimes: the times
        later today the guest can choose (UTC), also while closed or
        paused. QR ordering at the table is off (owner
        decision 2026-11-17): ?table= from an old printed QR code answers
        410 table_ordering_off with a guest text that sends them to the till.
    GET /locations/{locationId}/order-status/{orderId}
        Header X-Order-Token (the status token from POST /order or the
        link in the guest's SMS/e-mail). The order as the guest sees it.
        While it is still pending_payment the Checkout Session is checked
        with Stripe, so the page right after payment shows "confirmed"
        even if the webhook is a few seconds behind. A payment the guest
        left (a cancelled Swish payment) is still open: `payment` carries
        what the site needs to show it again (clientSecret: never logged).

PURPOSE:
    The guest's side of ordering: open/closed before ordering, and the
    order's progress (confirmed -> preparing -> ready) afterwards. A wrong
    or missing token answers 404 like an order that doesn't exist.

ENV_VARS:
    ENVIRONMENT, TENANT_TABLE_NAME, LOCATION_TABLE_NAME, LOCATION_ID_INDEX_NAME,
    ORDER_TABLE_NAME, RESERVATION_LINK_KEY_SECRET_ARN,
    STRIPE_SECRET_ARN, STRIPE_API_VERSION (pending orders)
"""

import logging

from botocore.exceptions import BotoCoreError, ClientError

from shared import http, manage_link, order_payments, payment_methods, tenant
from shared import orders as o
from shared import stripe_client as stripe

logger = logging.getLogger()
logger.setLevel(logging.INFO)

_ORDERING = "/locations/{locationId}/ordering"
_STATUS = "/locations/{locationId}/order-status/{orderId}"


def _ordering(event):
    location_id = http.path_id(event, "locationId")
    ctx = tenant.for_public(location_id, feature="ordering")
    params = http.query(event)
    unknown = sorted(set(params) - {"table"})
    if unknown:
        raise ValueError(f"unsupported query parameters: {', '.join(unknown)}")
    if "table" in params:
        return o.table_ordering_off()
    now = o.now_utc()
    return http.respond(200, {
        **o.availability(ctx.location, ctx.tenant, now),
        "pickupTimes": [o.iso(at) for at in o.pickup_times(ctx.location, ctx.tenant, now)],
    })


def _status(event):
    location_id = http.path_id(event, "locationId")
    ctx = tenant.for_public(location_id, feature="ordering")
    item = o.load(location_id, http.path_id(event, "orderId"))
    if item.get("tenantId") != ctx.tenant_id or \
            not o.token_matches(item, http.header(event, "x-order-token")):
        raise o.NotFound
    session = None
    if item.get("status") == o.PENDING_PAYMENT:
        try:
            item, session = order_payments.sync_from_stripe(item, o.now_utc(), "guest")
        except (stripe.StripeError, stripe.StripeUnavailable):
            logger.warning("checkout session lookup failed for %s", item["orderId"])
    view = o.guest_view(item, ctx.location)
    if session and session.get("client_secret"):
        view["payment"] = {"clientSecret": session["client_secret"], "stripeAccount": item["stripeAccountId"],
                           "chargedAmount": order_payments.charged_amount(item)}
        methods = payment_methods.offered(session)
        if methods is not None:
            view["payment"]["methods"] = methods
    return http.respond(200, view)


def handler(event, context):
    method, path = http.route(event)
    if path not in (_ORDERING, _STATUS):
        return http.error(404, "not found")
    if method != "GET":
        return http.respond(405, {"error": "method not allowed"}, {"Allow": "GET"})
    try:
        return _ordering(event) if path == _ORDERING else _status(event)
    except tenant.TenantError as exc:
        return exc.response()
    except o.NotFound:
        return http.error(404, "not found")
    except ValueError as exc:
        return http.error(400, str(exc))
    except (BotoCoreError, ClientError, manage_link.LinkKeyUnavailable):
        logger.exception("order service unavailable")
        return http.error(503, "order service unavailable")
