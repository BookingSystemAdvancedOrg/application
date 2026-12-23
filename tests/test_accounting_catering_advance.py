"""A private catering paid in advance and refunded before the delivery,
without cancelling: only what is left of the advance becomes sales, and the
advance account (2420) ends at zero. Amounts in öre."""

from zoneinfo import ZoneInfo

import pytest

from shared import accounting as acc

TZ = ZoneInfo("Europe/Stockholm")
ROW12 = {"rate": 12, "gross": 1120000, "net": 1000000, "vat": 120000}
ROW25 = {"rate": 25, "gross": 500000, "net": 400000, "vat": 100000}


def request(rows, *refunds, delivery="2026-12-20", **item):
    if refunds:
        item = {"refundCount": len(refunds), "refundedAmount": sum(a for _, a in refunds),
                "refunds": [{"at": f"{day}T10:00:00Z", "amount": amount} for day, amount in refunds], **item}
    return ({"paid": True, "paidAt": "2026-12-01T10:00:00Z", "deliveryDate": delivery, **item},
            {"totals": {"vatBreakdown": rows}}, [])


def book(req, first="2026-12-01", last="2026-12-31"):
    """Role totals (debit positive); every event balances on its own."""
    events = acc.catering_events([req], first, last, TZ)
    totals = {}
    for event in events:
        assert sum(p.amount for p in event.postings) == 0
        for p in event.postings:
            totals[p.role] = totals.get(p.role, 0) + p.amount
    return {role: amount for role, amount in totals.items() if amount}


def test_partial_refund_before_delivery():
    # 11 200 kr paid, 1 120 kr back: 10 080 kr kept = 9 000 kr sales + 1 080 kr VAT
    assert book(request([ROW12], ("2026-12-05", 112000))) == {
        "stripe": 1008000, "sales12": -900000, "vat12": -108000}


def test_full_refund_before_delivery_leaves_no_sale():
    req = request([ROW12], ("2026-12-05", 1120000))
    assert book(req) == {}
    assert acc.catering_events([req], "2026-12-20", "2026-12-20", TZ) == []


def test_refund_on_the_delivery_day_or_later_is_taken_from_sales():
    for day in ("2026-12-20", "2026-12-22"):
        assert book(request([ROW12], ("2026-12-05", 112000), (day, 112000))) == {
            "stripe": 896000, "sales12": -800000, "vat12": -96000}


def test_refund_in_the_month_before_the_delivery_month():
    req = request([ROW12], ("2026-12-05", 112000), delivery="2027-01-10")
    assert book(req) == {"stripe": 1008000, "advances": -900000, "vat12": -108000}
    assert book(req, "2027-01-01", "2027-01-31") == {"advances": 900000, "sales12": -900000}


@pytest.mark.parametrize("amounts", [[162000], [33333, 33333, 33334], [1, 1, 1], [540001, 539999, 540000]])
def test_several_rates_and_uneven_refunds_clear_the_advance_to_the_ore(amounts):
    req = request([ROW12, ROW25], *((f"2026-12-0{i + 3}", a) for i, a in enumerate(amounts)))
    totals = book(req)
    assert "advances" not in totals and sum(totals.values()) == 0
    assert totals.get("stripe", 0) == 1620000 - sum(amounts)
    if amounts == [162000]:  # a tenth of each rate
        assert totals == {"stripe": 1458000, "sales12": -900000, "vat12": -108000, "sales25": -360000,
                          "vat25": -90000}


def test_a_total_without_the_refund_list_is_not_booked_and_not_subtracted():
    assert book(request([ROW12], refundedAmount=112000)) == {
        "stripe": 1120000, "sales12": -1000000, "vat12": -120000}


def test_a_manual_refund_is_taken_from_sales_and_not_from_the_advance():
    req = request([ROW12], ("2026-12-05", 112000))
    req[0]["refunds"][0]["manual"] = True
    assert book(req) == {"stripe": 1120000, "refundsOwed": -112000, "sales12": -900000, "vat12": -108000}
