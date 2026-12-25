"""Audit #52: receipt and cancellation e-mails name the gift card part and
the card part of an order separately, and a 0 kr card refund stays 0 kr."""

from shared import order_messages as om

LINE = {"name": "Pizza", "quantity": 1, "unitPrice": 30000, "total": 30000, "vatRate": 12}
BASE = {"orderId": "o-1", "number": 7, "mode": "pickup", "customerName": "Anna Svensson", "lines": [LINE],
        "totalAmount": 30000, "vat": [{"rate": 12, "vat": 3214, "net": 26786}],
        "createdAt": "2026-11-16T12:00:00Z"}
TENANT = {"name": "Krogen"}


def _mail(kind, item):
    subject, text, html_body = om.email(kind, item, TENANT, {}, None)
    return text, html_body


def test_card_only_cancellation_is_unchanged():
    text, _ = _mail("order_cancelled", {**BASE, "refund": {"amount": 30000}})
    assert "Hela beloppet, 300 kr, betalas tillbaka till ditt kort" in text


def test_gift_card_only_cancellation_goes_back_to_the_gift_card():
    item = {**BASE, "refund": {"amount": 0}, "giftCard": {"last4": "4321", "debitedOre": 30000,
                                                         "refundedOre": 30000}}
    text, html_body = _mail("order_cancelled", item)
    assert "300 kr" in text and "presentkort ****4321" in text
    assert "kort inom" not in text and "till ditt kort" not in text
    assert "presentkort ****4321" in html_body


def test_split_cancellation_names_both_parts():
    item = {**BASE, "refund": {"amount": 10000}, "giftCard": {"last4": "4321", "debitedOre": 20000}}
    text, _ = _mail("order_cancelled", item)
    assert "100 kr till ditt kort" in text and "200 kr till ditt presentkort ****4321" in text
    assert "Hela beloppet, 100 kr" not in text


def test_split_receipt_shows_the_gift_card_and_the_card_part():
    item = {**BASE, "giftCard": {"last4": "4321", "debitedOre": 20000}}
    text, html_body = _mail("order_confirmed", item)
    assert "Totalt: 300 kr" in text
    assert "Presentkort ****4321: -200 kr" in text
    assert "Kort (Stripe): 100 kr" in text
    assert "Presentkort ****4321" in html_body and "-200 kr" in html_body


def test_card_only_receipt_still_says_card():
    text, _ = _mail("order_confirmed", BASE)
    assert "Betalning: Kort (Stripe)" in text and "Presentkort" not in text


def test_english_split_cancellation():
    item = {**BASE, "language": "en", "refund": {"amount": 10000},
            "giftCard": {"last4": "4321", "debitedOre": 20000}}
    text, _ = _mail("order_cancelled", item)
    assert "100 kr to your card" in text and "200 kr to your gift card ****4321" in text


def test_a_table_order_without_a_label_is_served_to_your_table():
    item = {**BASE, "mode": "table", "readyEstimate": "2026-11-16T12:20:00Z"}
    for kind in ("order_confirmed", "order_started"):
        text, _ = _mail(kind, item)
        assert "serveras till ditt bord." in text and "till ." not in text
        text, _ = _mail(kind, {**item, "language": "en"})
        assert "served at your table." in text
    assert "Serveras till ditt bord." in om.sms("order_started", item, TENANT, {})
    assert "Served at your table." in om.sms("order_started", {**item, "language": "en"}, TENANT, {})
    text, _ = _mail("order_confirmed", {**item, "tableLabel": "7"})
    assert "serveras till bord 7." in text


# --- a gift card that took nothing back ----------------------------------------------------------

def test_nothing_returned_to_the_card_is_never_told_as_returned():
    item = {**BASE, "refund": {"amount": 10000}, "giftCard": {"last4": "4321", "debitedOre": 20000, "refundedOre": 0}}
    text, _ = _mail("order_cancelled", item)
    assert "100 kr" in text and "200 kr" not in text and "presentkort" not in text


VOID = {"last4": "4321", "debitedOre": 20000, "refundedOre": 0, "unreturnedOre": 20000}


def test_a_void_cards_part_is_paid_back_by_the_restaurant():
    split = {**BASE, "refund": {"amount": 10000}, "giftCard": VOID}
    text, html_body = _mail("order_cancelled", split)
    assert "100 kr till ditt kort" in text and "200 kr av restaurangen direkt till dig" in text
    assert "till ditt presentkort" not in text and "till ditt presentkort" not in html_body
    english, _ = _mail("order_cancelled", {**split, "language": "en"})
    assert "100 kr to your card" in english and "200 kr by the restaurant directly" in english
    assert "to your gift card" not in english

    whole = {**BASE, "giftCard": {**VOID, "debitedOre": 30000, "unreturnedOre": 30000}}
    text, _ = _mail("order_cancelled", whole)
    assert "Hela beloppet, 300 kr, betalas tillbaka av restaurangen direkt till dig" in text
    assert "till ditt" not in text
    assert "bankdagar" not in om.sms("order_cancelled", whole, TENANT, {})
    assert "bankdagar" in om.sms("order_cancelled", BASE, TENANT, {})
