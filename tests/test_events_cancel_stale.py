"""A stale event version refuses before any occurrence is cancelled or refunded."""

from test_events_tickets import L, OCC1, OWNER_A, buy, call, env, pay, published, tickets  # noqa: F401
from test_events_tickets_delete import JOB, P, event_row


def test_stale_version_cancels_and_refunds_nothing(env):
    published(env)
    assert buy(env, occ=OCC1, qty=2)[0] == 200 and pay(env)["result"] == "issued"
    version = int(event_row(env)["version"])

    status, body = call(env, "POST", L + "/{eventId}/cancel", params=P,
                        body={"jobId": JOB, "version": version - 1}, claims=OWNER_A)

    assert status == 409 and body["code"] == "changed_retry"
    assert env.stripe.refunds() == [] and {t["status"] for t in tickets(env)} == {"valid"}
    assert not [r for r in env.table.scan()["Items"] if r["PK"].startswith("JOB#") or r["SK"].startswith("JOB#")]
    assert {r.get("status") for r in env.table.scan()["Items"] if "occurrenceId" in r and "startAt" in r} == {"scheduled"}
