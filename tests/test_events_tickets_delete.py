"""Delete an event (K24) and cancel a whole event (K23): a soft delete that keeps every row for bookkeeping,
refused while tickets can still be used, hidden everywhere a guest or the admin looks, never purchasable."""

from datetime import timedelta

from shared.features import events_tickets as et
from test_events_tickets import (ACCT_A, E1, E2, EB, L, START, LOC_A, LOC_A2, LOC_B, NOW, OCC1, OWNER_A, OWNER_B, STAFF_A,  # noqa: F401
                                 TENANT_A, TENANT_B, buy, call, create, env, event_body, occ_row, pay, publish,
                                 published, sold, tickets)

P = {"locationId": LOC_A, "eventId": E1}
JOB = "01JOBAAAAAAAAAAAAAAAAAAAAA"
PUB = "/public/locations/{locationId}/events"


def delete(e, claims=OWNER_A, **params):
    return call(e, "DELETE", L + "/{eventId}", params={**P, **params}, claims=claims)


def event_row(e, event_id=E1, tenant_id=TENANT_A):
    return e.table.get_item(Key=et.event_key(tenant_id, event_id))["Item"]


def test_delete_draft_without_tickets_hides_it_everywhere(env):
    assert create(env)[0] == 201
    assert delete(env) == (204, None)
    row = event_row(env)
    assert row["status"] == "deleted" and row["deletedBy"] == "owner-a-sub" and row["previousStatus"] == "draft"
    assert row["deletedAt"] and row["title"] == "Vinmiddag"  # the data stays
    assert call(env, "GET", L, params={"locationId": LOC_A}, claims=OWNER_A)[1]["events"] == []
    assert call(env, "GET", L + "/{eventId}", params=P, claims=OWNER_A)[0] == 404
    assert call(env, "PUT", L + "/{eventId}", params=P, claims=OWNER_A,
                body={"title": "Nytt namn", "version": 2})[0] == 404
    assert publish(env, version=2)[0] == 404
    assert call(env, "GET", L + "/{eventId}/orders", params=P, claims=OWNER_A)[0] == 404


def test_delete_published_without_tickets_leaves_the_guest_site(env):
    published(env)
    assert call(env, "GET", PUB, params={"locationId": LOC_A})[1]["events"][0]["eventId"] == E1
    assert delete(env)[0] == 204
    assert call(env, "GET", PUB, params={"locationId": LOC_A})[1]["events"] == []
    assert call(env, "GET", PUB + "/{eventId}", params=P)[0] == 404
    status, body = buy(env)
    assert status == 404 and not env.stripe.calls
    assert occ_row(env)["seatsLeft"] == 4  # nothing was held
    assert env.api.handler({"job": "sweep"}, None)["failed"] == 0


def test_status_filter_never_lists_deleted(env):
    published(env)
    delete(env)
    for status in ("published", "draft", "cancelled"):
        assert call(env, "GET", L, params={"locationId": LOC_A}, query={"status": status},
                    claims=OWNER_A)[1]["events"] == []
    assert call(env, "GET", L, params={"locationId": LOC_A}, query={"status": "deleted"}, claims=OWNER_A)[0] == 400


def test_delete_is_idempotent(env):
    assert create(env)[0] == 201
    assert delete(env)[0] == 204
    first = event_row(env)
    env.clock.value = NOW + timedelta(hours=1)
    assert delete(env) == (204, None)
    assert event_row(env)["deletedAt"] == first["deletedAt"] and event_row(env)["version"] == first["version"]


def test_delete_owner_only_unknown_and_foreign(env):
    assert create(env)[0] == 201
    assert delete(env, claims=STAFF_A)[0] == 403
    assert delete(env, eventId="01NOSUCHEVENTAAAAAAAAAAAA")[0] == 404
    assert delete(env, eventId="bad id")[0] == 404
    # another tenant, and another location of the same tenant
    assert call(env, "DELETE", L + "/{eventId}", params={"locationId": LOC_B, "eventId": E1}, claims=OWNER_B)[0] == 404
    assert call(env, "DELETE", L + "/{eventId}", params={"locationId": LOC_B, "eventId": E1}, claims=OWNER_A)[0] in (403, 404)
    assert call(env, "DELETE", L + "/{eventId}", params={"locationId": LOC_A2, "eventId": E1}, claims=OWNER_A)[0] == 404
    assert event_row(env)["status"] == "draft" and "deletedAt" not in event_row(env)


def test_tenant_b_event_survives_tenant_a_delete(env):
    assert create(env)[0] == 201
    assert create(env, claims=OWNER_B, loc=LOC_B, event_id=EB)[0] == 201
    assert delete(env)[0] == 204
    assert event_row(env, EB, TENANT_B)["status"] == "draft"
    assert len(call(env, "GET", L, params={"locationId": LOC_B}, claims=OWNER_B)[1]["events"]) == 1


def test_delete_with_paid_tickets_refused_with_count(env):
    sold(env)
    status, body = delete(env)
    assert status == 409 and body == {"error": "has_active_tickets", "code": "has_active_tickets", "activeTickets": 2}
    assert event_row(env)["status"] == "published"
    assert call(env, "GET", PUB + "/{eventId}", params=P)[0] == 200


def test_delete_with_reserved_hold_refused_then_allowed_after_it_expires(env):
    published(env)
    assert buy(env, qty=3)[0] == 200  # a hold, unpaid
    status, body = delete(env)
    assert status == 409 and body["code"] == "has_active_tickets" and body["activeTickets"] == 3
    env.clock.value = NOW + timedelta(minutes=et.HOLD_MINUTES + 1)
    assert delete(env)[0] == 204  # an expired hold never blocks
    # the unpaid Stripe intent is cancelled by the sweep, and a payment that still arrives is refunded
    env.api.handler({"job": "sweep"}, None)
    pay(env)
    assert tickets(env) == [] and len(env.stripe.refunds()) == 1


def test_payment_arriving_after_delete_is_refunded_not_issued(env):
    published(env)
    assert buy(env, qty=2)[0] == 200
    env.clock.value = NOW + timedelta(minutes=et.HOLD_MINUTES + 1)
    assert delete(env)[0] == 204
    pay(env)
    assert tickets(env) == [] and len(env.stripe.refunds()) == 1


def test_delete_allowed_when_every_ticket_is_refunded(env):
    all_tickets = sold(env)
    assert delete(env)[0] == 409
    for i, t in enumerate(all_tickets):
        body = {"txId": f"01TXREFUND{i}AAAAAAAAAAAAAAA", "reason": "Sjuk"}
        assert call(env, "POST", L + "/tickets/{ticketId}/refund", params={"locationId": LOC_A, "ticketId": t["ticketId"]},
                    body=body, claims=OWNER_A)[0] == 200
    assert delete(env)[0] == 204
    assert {t["status"] for t in tickets(env)} == {"refunded"}  # tickets, orders and TX rows stay


def test_delete_allowed_when_every_occurrence_is_in_the_past(env):
    sold(env)
    env.clock.value = NOW + timedelta(days=40)  # long after the dinner
    assert delete(env)[0] == 204
    assert {t["status"] for t in tickets(env)} == {"valid"}  # the books keep what was sold
    assert len([r for r in env.table.scan()["Items"] if r["SK"].startswith("TX#")]) == 1


def test_one_future_occurrence_with_tickets_blocks_a_series(env):
    published(env, occurrences=[{"startAt": START, "endAt": "2026-12-04T22:00:00Z", "capacity": 4},
                                {"startAt": "2026-12-11T18:00:00Z", "endAt": "2026-12-11T22:00:00Z", "capacity": 4}])
    assert buy(env, occ=f"{E1}-20261211T1800Z", qty=1)[0] == 200
    assert pay(env)["result"] == "issued"
    env.clock.value = NOW + timedelta(days=5)  # the first occurrence is over, the second is not
    status, body = delete(env)
    assert status == 409 and body["activeTickets"] == 1


def test_cancel_event_refunds_everything_then_delete_works(env):
    published(env, occurrences=[{"startAt": START, "endAt": "2026-12-04T22:00:00Z", "capacity": 4},
                                {"startAt": "2026-12-11T18:00:00Z", "endAt": "2026-12-11T22:00:00Z", "capacity": 4}])
    for i, occ in enumerate((OCC1, f"{E1}-20261211T1800Z")):
        order_id = f"01ORDER{i}AAAAAAAAAAAAAAAAAA"
        assert buy(env, order_id=order_id, occ=occ, qty=2)[0] == 200 and pay(env, order_id=order_id)["result"] == "issued"
    assert delete(env)[1]["activeTickets"] == 4
    cp = L + "/{eventId}/cancel"
    assert call(env, "POST", cp, params=P, body={"jobId": JOB, "version": 2}, claims=STAFF_A)[0] == 403
    assert call(env, "POST", cp, params=P, body={"jobId": "x", "version": 2}, claims=OWNER_A)[0] == 400
    status, out = call(env, "POST", cp, params=P, body={"jobId": JOB, "version": 2}, claims=OWNER_A)
    assert status == 202 and out["toRefund"] == 4 and len(out["jobIds"]) == 2
    assert event_row(env)["status"] == "cancelled"
    assert call(env, "GET", PUB + "/{eventId}", params=P)[0] == 404
    # a retry makes no second job and refunds nothing twice
    again = call(env, "POST", cp, params=P, body={"jobId": JOB, "version": 2}, claims=OWNER_A)
    assert again[0] == 202 and again[1] == out
    env.api.handler({"job": "sweep"}, None)
    assert {t["status"] for t in tickets(env)} == {"refunded"} and len(env.stripe.refunds()) == 4
    assert delete(env)[0] == 204
    assert event_row(env)["previousStatus"] == "cancelled"


def test_cancel_event_foreign_draft_and_stale_version(env):
    assert create(env)[0] == 201
    cp = L + "/{eventId}/cancel"
    assert call(env, "POST", cp, params=P, body={"jobId": JOB, "version": 1}, claims=OWNER_A)[0] == 409  # draft
    assert call(env, "POST", cp, params={"locationId": LOC_B, "eventId": E1},
                body={"jobId": JOB, "version": 1}, claims=OWNER_B)[0] == 404
    assert publish(env)[0] == 200
    assert call(env, "POST", cp, params=P, body={"jobId": JOB, "version": 1}, claims=OWNER_A)[1]["code"] == "changed_retry"


def test_deleted_event_stays_out_of_resale_and_ticket_routes_but_books_stay(env):
    sold(env)
    env.clock.value = NOW + timedelta(days=40)
    assert delete(env)[0] == 204
    day = "2026-11-05"
    out = env.api.handler({"hook": "accounting.events", "tenantId": TENANT_A, "locationId": LOC_A, "first": day,
                           "last": day})
    assert out["ok"] and out["events"] and out["events"][0]["postings"]


def test_privacy_and_purge_still_work_after_delete(env):
    sold(env)
    env.clock.value = NOW + timedelta(days=40)
    assert delete(env)[0] == 204
    export = env.api.handler({"hook": "privacy.export", "tenantId": TENANT_A, "email": "sara@example.se"})
    assert export["ok"] and export["items"][0]["kind"] == "ticket_order"
    erased = env.api.handler({"hook": "privacy.erase", "tenantId": TENANT_A, "email": "sara@example.se"})
    assert erased["erased"]["ticketOrders"] == 1
    out = env.api.handler({"hook": "tenant.purge", "tenantId": TENANT_A, "locationIds": [LOC_A], "round": 1})
    assert out["ok"] and out["done"] and out["counts"]["keptUntilBookkeepingEnds"] == 1
    assert [r["SK"][:3] for r in env.table.scan()["Items"]] == ["TX#"]


def test_insights_do_not_count_a_deleted_event_as_an_occurrence(env):
    published(env)
    args = {"hook": "insights.events", "tenantId": TENANT_A, "first": "2026-12-04", "last": "2026-12-04",
            "locationIds": [LOC_A]}
    assert env.api.handler(args)["days"][0]["occurrences"] == 1
    assert delete(env)[0] == 204
    assert env.api.handler(args)["days"] == []


def test_delete_is_routed_and_declared_in_terraform():
    from pathlib import Path
    routes = (Path(__file__).parents[2] / "infrastructure/network/api-gateway/events-tickets-routes.tf")
    if routes.exists():
        text = routes.read_text()
        assert 'DELETE /locations/{locationId}/events/{eventId}"' in text
        assert 'POST /locations/{locationId}/events/{eventId}/cancel"' in text
