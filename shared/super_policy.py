"""What a Booqy super user may do, route by route (docs/SUPER-ACCESS.md).

Default deny: a route that is not in RULES is refused, and so is a proxy
sub-path that no pattern matches. A new route therefore stays closed until
someone decides here that it is not about money, accounts or the law.

Rule fields:
  sub     proxy routes only: patterns for the sub-path ("{}" = one segment).
  keep    money words the response (and the request body) of this route may
          carry: list prices of what the restaurant sells, or a count.
  drop    extra response keys removed here (free text that can carry money).
  only    the only top-level body keys accepted.
  deny    body keys refused ("a.b" = nested).
  echo    money keys the handler accepts and replaces with the stored value.
  check   extra rule: (body, sub-path segments) -> True when refused.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional


@dataclass(frozen=True)
class Rule:
    sub: Optional[tuple] = None
    keep: frozenset = frozenset()
    drop: frozenset = frozenset()
    only: Optional[frozenset] = None
    deny: tuple = ()
    echo: frozenset = frozenset()
    check: Optional[Callable] = None


def rule(*, sub=None, keep=(), drop=(), only=None, deny=(), echo=(), check=None) -> Rule:
    return Rule(tuple(sub) if sub is not None else None, frozenset(keep), frozenset(drop),
                frozenset(only) if only is not None else None, tuple(deny), frozenset(echo), check)


ALLOW = rule()

# List prices of what the restaurant sells (public on its own site).
PRICES = ("price", "vat", "ore", "sek")


def _status_without_charge(body, _sub) -> bool:
    status = body.get("status")
    if status == "no_show":
        return body.get("chargeFee") is not False        # absent means "charge"
    return status not in ("arrived", "left", "reserved", "cancelled")


def _order_write(body, sub) -> bool:
    if sub == ["pause"]:
        return False
    # cancelling an order refunds the guest
    return body.get("status") not in ("preparing", "ready", "completed")


def _tenant_edit(body, _sub) -> bool:
    notifications = body.get("notifications")
    if notifications is None:
        return False
    return not isinstance(notifications, dict) or bool(set(notifications) - {"sms", "reminderHours"})


def _setup_skip(body, _sub) -> bool:
    return str(body.get("step") or "") in ("stripe", "dpa", "staff")


_RESERVATION = rule(keep=(), drop=("history", "guarantee", "payment"))
_EVENT_HIDDEN = ("history",)
_CATERING = ("history", "offers", "offer", "draft", "signing", "signature", "documents", "document")
_ORDER = ("history", "lines.price")
_CALLS = ("transcript", "recording", "recordingUrl", "recordingUrls", "turns", "summary")
_GUEST_LIST = ("scanKey",)

L = "/locations/{locationId}"
E = L + "/events/{eventId}"
C = L + "/catering"
R = C + "/requests/{requestId}"

RULES: dict = {
    # --- restaurant and locations ------------------------------------------------
    "GET /locations": ALLOW,
    f"GET {L}": ALLOW,
    f"PUT {L}": rule(deny=("email", "phoneNumber", "guarantee")),
    "GET /tenant": rule(keep=("stripe", "billing", "charge", "payout")),   # the handler sends neutral values
    "PATCH /tenant": rule(only=("senderName", "branding", "notifications"), check=_tenant_edit),
    "GET /tenant/booqy-access": ALLOW,
    "GET /tenant/setup": rule(keep=("total", "stripe")),
    "PUT /tenant/setup/skips": rule(check=_setup_skip),
    "GET /tenant/help-assistant": ALLOW,
    "POST /tenant/help-assistant/answers": ALLOW,
    "POST /tenant/support/reports": ALLOW,
    "GET /me/backdrops": ALLOW,
    "GET /me/avatar": ALLOW,
    "GET /list-users": ALLOW,                      # who works there; every user write is refused
    "GET /insights": rule(keep=("total",)),
    # --- menu and layout ----------------------------------------------------------
    f"GET {L}/menu/{{proxy+}}": rule(sub=("**",), keep=PRICES),
    f"POST {L}/menu/{{proxy+}}": rule(sub=("**",), keep=PRICES),
    f"PUT {L}/menu/{{proxy+}}": rule(sub=("**",), keep=PRICES),
    f"DELETE {L}/menu/{{proxy+}}": rule(sub=("**",), keep=PRICES),
    "GET /menu-images/presigned-url": ALLOW,
    f"GET {L}/layout-elements/{{proxy+}}": rule(sub=("**",)),
    f"POST {L}/layout-elements/{{proxy+}}": rule(sub=("**",)),
    f"PUT {L}/layout-elements/{{proxy+}}": rule(sub=("**",)),
    f"DELETE {L}/layout-elements/{{proxy+}}": rule(sub=("**",)),
    f"POST {L}/layout/publish": ALLOW,
    f"GET {L}/layout/versions": ALLOW,
    f"DELETE {L}/layout/versions/{{versionId}}": ALLOW,
    f"POST {L}/layout/versions/{{versionId}}/activate": ALLOW,
    f"PUT {L}/layout/pending-activation": ALLOW,
    f"DELETE {L}/layout/pending-activation": ALLOW,
    f"POST {L}/tables/{{tableId}}/block": ALLOW,
    # --- bookings and waitlist ------------------------------------------------------
    f"POST {L}/reservations/manual": rule(drop=("history",), deny=("guarantee",)),
    f"GET {L}/reservations": _RESERVATION,
    f"GET {L}/reservations/{{reservationId}}": _RESERVATION,
    f"POST {L}/reservations/{{reservationId}}/status": rule(drop=("history",), keep=(), echo=("chargeFee",),
                                                          check=_status_without_charge),
    f"PATCH {L}/reservations/{{reservationId}}": rule(drop=("history",), deny=("sendCardLink", "waiveCard")),
    f"GET {L}/waitlist": ALLOW,
    f"POST {L}/waitlist": ALLOW,
    f"POST {L}/waitlist/{{entryId}}/offer": ALLOW,
    f"POST {L}/waitlist/{{entryId}}/seat": ALLOW,
    f"POST {L}/waitlist/{{entryId}}/remove": ALLOW,
    f"PUT {L}/waitlist/settings": ALLOW,
    # --- orders (no amounts, no cancel, no refund) -----------------------------------
    f"GET {L}/orders": rule(drop=("history",)),
    f"GET {L}/orders/{{proxy+}}": rule(sub=("{}",), drop=("history",)),
    f"PUT {L}/orders/{{proxy+}}": rule(sub=("pause", "{}/status"), drop=("history",), check=_order_write),
    f"GET {L}/table-orders": rule(drop=("history",)),
    f"POST {L}/table-orders": rule(drop=("history",)),
    f"GET {L}/table-orders/{{proxy+}}": rule(sub=("menu",), keep=PRICES),
    f"POST {L}/table-orders/{{proxy+}}": rule(sub=("{}/items", "{}/send", "{}/void", "{}/move", "{}/close",
                                                   "{}/reopen", "guests/{}/left", "guests/{}/returned",
                                                   "guests/{}/move",
                                                   "{}/rounds/{}/dispatch"), drop=("history",)),
    f"PATCH {L}/table-orders/{{proxy+}}": rule(sub=("**",), drop=("history",)),
    # --- printing (no new device secrets) --------------------------------------------
    f"GET {L}/print": ALLOW,
    f"GET {L}/print/{{proxy+}}": rule(sub=("status", "devices/{}/simulated", "routing", "tickets")),
    f"POST {L}/print/{{proxy+}}": rule(sub=("devices/{}/test", "setup", "jobs", "tickets/{}/{}/print")),
    f"PUT {L}/print/{{proxy+}}": rule(sub=("settings", "devices/{}", "routing", "routing/categories",
                                           "tickets/{}/{}")),
    f"DELETE {L}/print/{{proxy+}}": rule(sub=("devices/{}",)),
    # --- catering: the catalogue and the requests, never offers or money ------------
    f"PUT {C}/settings": rule(deny=("notifyEmail", "notifyPhone"),
                             echo=("cleaningFee", "cleaningFeePerTray", "paymentTermsDays", "deliveryBands",
                                   "priceWithinLimit", "priceBeyondLimit")),
    f"GET {C}/menu/dishes": rule(keep=PRICES),
    f"POST {C}/menu/dishes": rule(keep=PRICES),
    f"PUT {C}/menu/dishes/{{dishId}}": rule(keep=PRICES),
    f"DELETE {C}/menu/dishes/{{dishId}}": rule(keep=PRICES),
    f"GET {C}/menu/packages": rule(keep=PRICES),
    f"POST {C}/menu/packages": rule(keep=PRICES),
    f"PUT {C}/menu/packages/{{packageId}}": rule(keep=PRICES),
    f"DELETE {C}/menu/packages/{{packageId}}": rule(keep=PRICES),
    f"POST {C}/discount-tiers": rule(keep=("discount",) + PRICES),
    f"PUT {C}/discount-tiers/{{tierId}}": rule(keep=("discount",) + PRICES),
    f"DELETE {C}/discount-tiers/{{tierId}}": rule(keep=("discount",) + PRICES),
    f"GET {C}/requests": rule(drop=_CATERING),
    f"GET {R}": rule(drop=_CATERING),
    f"POST {R}/decline": rule(drop=_CATERING),
    f"POST {R}/delivered": rule(drop=_CATERING),
    # --- statistics are covered by GET /insights; marketing -------------------------
    "GET /marketing/{proxy+}": rule(sub=("overview", "starters", "templates", "templates/{}", "campaigns",
                                         "campaigns/{}", "audience", "offer", "subscribers"),
                                    keep=("total",)),
    # no send / resume: mass mail in the restaurant's name stays the restaurant's
    "POST /marketing/{proxy+}": rule(sub=("templates", "preview", "campaigns", "campaigns/{}/test",
                                          "campaigns/{}/cancel")),
    "PUT /marketing/{proxy+}": rule(sub=("templates/{}", "campaigns/{}")),
    "DELETE /marketing/{proxy+}": rule(sub=("templates/{}", "campaigns/{}")),
    # --- guests ----------------------------------------------------------------------
    "GET /tenant/guests": ALLOW,
    "POST /tenant/guests/search": ALLOW,
    "GET /tenant/guests/{guestId}": rule(drop=("history",)),
    "PATCH /tenant/guests/{guestId}": rule(drop=("history",)),
    f"POST {L}/guests/lookup": ALLOW,
    "GET /tenant/guest-segments": ALLOW,
    "PUT /tenant/guest-segments/{segmentId}": ALLOW,
    "DELETE /tenant/guest-segments/{segmentId}": ALLOW,
    "GET /tenant/guest-segments/{segmentId}/preview": ALLOW,
    "POST /tenant/guests/rebuild": ALLOW,
    "GET /privacy/notice": ALLOW,
    "GET /privacy/consents": ALLOW,
    "POST /privacy/consents/withdraw": ALLOW,
    # --- Google, social, ads ----------------------------------------------------------
    "GET /tenant/google-business/connection": ALLOW,
    "GET /tenant/google-business/locations": ALLOW,
    f"GET {L}/google-business": ALLOW,
    f"PUT {L}/google-business/link": ALLOW,
    f"DELETE {L}/google-business/link": ALLOW,
    f"POST {L}/google-business/sync": ALLOW,
    f"PUT {L}/google-business/review-settings": ALLOW,
    "GET /tenant/social-posts": ALLOW,
    "POST /tenant/social-posts": ALLOW,
    "POST /tenant/social-posts/drafts": ALLOW,
    "GET /tenant/social-posts/{postId}": ALLOW,
    "PUT /tenant/social-posts/{postId}": ALLOW,
    "POST /tenant/social-posts/{postId}/schedule": ALLOW,
    "POST /tenant/social-posts/{postId}/cancel": ALLOW,
    "DELETE /tenant/social-posts/{postId}": ALLOW,
    "GET /tenant/meta-ads/connection": ALLOW,
    f"POST {L}/meta-ads/copy": ALLOW,
    f"GET {L}/meta-ads/campaigns": ALLOW,
    f"GET {L}/meta-ads/campaigns/{{campaignId}}": ALLOW,
    # --- phone assistant ---------------------------------------------------------------
    "GET /tenant/phone-agent": ALLOW,
    "PUT /tenant/phone-agent/config": rule(deny=("minutesCapPerMonth", "recording")),
    f"GET {L}/phone-agent": ALLOW,
    f"PUT {L}/phone-agent": ALLOW,                                  # the handler pins redirects
    f"POST {L}/phone-agent/kill-switch": ALLOW,
    f"POST {L}/phone-agent/simulate": ALLOW,
    f"GET {L}/phone-agent/calls": rule(drop=_CALLS),
    f"GET {L}/phone-agent/calls/{{callId}}": rule(drop=_CALLS),
    f"DELETE {L}/phone-agent/calls/{{callId}}/recording": ALLOW,
    f"GET {L}/phone-agent/callbacks": ALLOW,
    f"POST {L}/phone-agent/callbacks/{{callbackId}}/close": ALLOW,
    f"GET {L}/phone-agent/reservations/{{reservationId}}/call": rule(drop=_CALLS),
    # --- events (list prices yes; sales money, cancellations, refunds no) --------------
    f"GET {L}/events": rule(keep=PRICES),
    f"POST {L}/events": rule(keep=PRICES, echo=("refundPolicy",)),
    f"GET {E}": rule(keep=PRICES),
    f"PUT {E}": rule(keep=PRICES, echo=("refundPolicy",)),
    f"DELETE {E}": ALLOW,
    f"POST {E}/publish": rule(keep=PRICES),
    f"PUT {E}/ticket-types/{{typeId}}": rule(keep=PRICES),
    f"DELETE {E}/ticket-types/{{typeId}}": rule(keep=PRICES),
    f"PUT {E}/occurrences/{{occurrenceId}}": rule(keep=PRICES),
    f"GET {E}/occurrences/{{occurrenceId}}/guest-list": rule(drop=_GUEST_LIST),
    f"POST {E}/occurrences/{{occurrenceId}}/check-ins": ALLOW,
}
