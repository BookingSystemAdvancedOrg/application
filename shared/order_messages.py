"""Guest messages for food orders (SMS + e-mail), Swedish with English for
guests who ordered in English.

    order_confirmed  the receipt e-mail (paid) - no SMS
    order_started    SMS "the restaurant has started on your order, ready
                     around HH:MM" (pickup) or "... served at table X";
                     e-mail when no SMS can be sent
    order_ready      SMS "ready to collect" (pickup orders only); e-mail when
                     no SMS can be sent
    order_cancelled  SMS + e-mail: cancelled by the restaurant, refunded
    order_refunded   SMS + e-mail: the restaurant refunded (part of) the order
                     without cancelling it (amount, its message)

The receipt shows the seller (legal name, organisation number, address),
each line, VAT per rate and the total. Pure functions; nothing here sends.
Everything the guest typed is escaped in HTML.
"""

import html
from datetime import datetime
from zoneinfo import ZoneInfo

from shared import orders as o
from shared import payment_methods
from shared.messages import _brand_color, contact_line, money, restaurant_name

_TEXT = {
    "sv": {
        # SMS: short and plain - one SMS part (max 160 characters), no links.
        "sms.started.pickup": "{restaurant}: Beställning #{number} bekräftad.{ready_at}{where}",
        "sms.started.table": "{restaurant}: Beställning #{number} bekräftad. Serveras till {table}.",
        "sms.ready_at": " Klar ca {ready}.",
        "sms.where": " Adress: {address}",
        "started.subject": "Vi har börjat laga din beställning #{number} - {restaurant}",
        "started.lead.pickup": "Vi har börjat laga din beställning. Beräknat klar att hämta ca {ready}.",
        "started.lead.table": "Vi har börjat laga din beställning. Den serveras till {table}.",
        "sms.ready": "{restaurant}: Beställning #{number} är klar att hämta.{where}",
        "sms.cancelled": ("{restaurant}: Tyvärr kan vi inte ta emot din beställning #{number}. "
                          "Pengarna betalas tillbaka inom några bankdagar."),
        "sms.refunded": "{restaurant}: {amount} har betalats tillbaka för din beställning #{number}.",
        "sms.refunded.direct": "{restaurant}: Vi betalar tillbaka {amount} för din beställning #{number}.",
        "receipt.subject": "Kvitto beställning #{number} - {restaurant}",
        "receipt.lead.pickup": ("Tack för din beställning! Du får ett sms när restaurangen har börjat laga den "
                                "och ett när den är klar att hämta."),
        "receipt.lead.later": ("Tack för din beställning! Den är klar att hämta kl. {ready}. Du får ett sms när "
                               "restaurangen har börjat laga den och ett när den är klar."),
        "receipt.lead.table": ("Tack för din beställning! Den serveras till {table}. Du får ett sms när "
                               "restaurangen har börjat laga den."),
        "ready.subject": "Din beställning #{number} är klar att hämta - {restaurant}",
        "ready.lead": "Din beställning är klar att hämta!",
        "sms.cancelled.direct": ("{restaurant}: Tyvärr kan vi inte ta emot din beställning #{number}. "
                                 "Vi betalar tillbaka hela beloppet."),
        "cancelled.subject": "Din beställning #{number} är avbruten - {restaurant}",
        "cancelled.lead": ("Tyvärr har restaurangen behövt avbryta din beställning. Hela beloppet, {amount}, "
                           "betalas tillbaka {back}."),
        "cancelled.lead.gift": ("Tyvärr har restaurangen behövt avbryta din beställning. Hela beloppet, {amount}, "
                                "förs tillbaka till ditt presentkort ****{last4}."),
        "cancelled.lead.split": ("Tyvärr har restaurangen behövt avbryta din beställning. Hela beloppet betalas "
                                 "tillbaka: {gift} till ditt presentkort ****{last4} och {card} {back}."),
        # The gift card is void and takes nothing back: the restaurant pays that part by hand.
        "cancelled.lead.void": ("Tyvärr har restaurangen behövt avbryta din beställning. Hela beloppet, {gift}, "
                                "betalas tillbaka av restaurangen direkt till dig, eftersom presentkortet du "
                                "betalade med är spärrat."),
        "cancelled.lead.void.split": ("Tyvärr har restaurangen behövt avbryta din beställning. Hela beloppet betalas "
                                      "tillbaka: {card} {back} och {gift} av restaurangen direkt till dig, eftersom "
                                      "presentkortet du betalade med är spärrat."),
        "refunded.subject": "Återbetalning för beställning #{number} - {restaurant}",
        "refunded.lead": "{restaurant} har betalat tillbaka {amount} för din beställning #{number}. {when}",
        "refunded.lead.gift": ("{restaurant} har betalat tillbaka {amount} för din beställning #{number} till ditt "
                               "presentkort ****{last4}."),
        "refunded.lead.split": ("{restaurant} har betalat tillbaka {amount} för din beställning #{number}: {gift} "
                                "till ditt presentkort ****{last4} och {card} {back}."),
        # The gift card is void: the restaurant pays that part by hand.
        "refunded.lead.void": ("{restaurant} betalar tillbaka {amount} för din beställning #{number} direkt till dig, "
                               "eftersom presentkortet du betalade med är spärrat."),
        "refunded.lead.void.split": ("{restaurant} betalar tillbaka {amount} för din beställning #{number}: {card} "
                                     "{back} och {gift} av restaurangen direkt till dig, eftersom presentkortet du "
                                     "betalade med är spärrat."),
        # How the money goes back, by how the guest paid (shared/payment_methods.py).
        "back.card": "till ditt kort inom några bankdagar",
        "back.swish": "via Swish, oftast inom några minuter",
        "back.klarna": "via Klarna inom några bankdagar",
        "back.paypal": "till ditt PayPal-konto inom några bankdagar",
        "back.other": "på samma sätt som du betalade, inom några bankdagar",
        "when.card": "Pengarna syns på ditt kort inom 5-10 bankdagar.",
        "when.swish": "Pengarna kommer via Swish, oftast inom några minuter.",
        "when.klarna": "Klarna justerar din betalning inom några bankdagar.",
        "when.paypal": "Pengarna syns på ditt PayPal-konto inom några bankdagar.",
        "when.other": "Pengarna kommer tillbaka på samma sätt som du betalade, inom några bankdagar.",
        "refunded.reason": "Meddelande från restaurangen: {reason}",
        "hello": "Hej {name}!",
        "receipt": "Kvitto",
        "order": "Beställning",
        "date": "Datum",
        "item": "Artikel",
        "qty": "Antal",
        "amount": "Belopp",
        "total": "Totalt",
        "discount": "Rabatt {percent} % med kod {code} (ingår i priserna)",
        "vat": "Moms {rate} %",
        "net": "Netto",
        "payment": "Betalning",
        "payment.card": "Kort (Stripe)",
        "payment.gift": "Presentkort ****{last4}",
        "reference": "Referens",
        "seller": "Säljare",
        "org": "Org.nr",
        "follow": "Följ din beställning",
        "contact": "Frågor? Kontakta {restaurant}: {contact}",
        "footer": "Du får det här mejlet för att du har beställt hos {restaurant}.",
        "pickup.at": " Hämtas på {address}.",
    },
    "en": {
        "sms.started.pickup": "{restaurant}: Order #{number} confirmed.{ready_at}{where}",
        "sms.started.table": "{restaurant}: Order #{number} confirmed. Served at {table}.",
        "sms.ready_at": " Ready around {ready}.",
        "sms.where": " Address: {address}",
        "started.subject": "We've started on your order #{number} - {restaurant}",
        "started.lead.pickup": "We've started on your order. Ready to collect around {ready}.",
        "started.lead.table": "We've started on your order. It will be served at {table}.",
        "sms.ready": "{restaurant}: Order #{number} is ready for pickup.{where}",
        "sms.cancelled": ("{restaurant}: Sorry, we can't take your order #{number}. "
                          "You will be refunded within a few business days."),
        "sms.refunded": "{restaurant}: {amount} has been refunded for your order #{number}.",
        "sms.refunded.direct": "{restaurant}: We will refund {amount} for your order #{number}.",
        "receipt.subject": "Receipt order #{number} - {restaurant}",
        "receipt.lead.pickup": ("Thanks for your order! We'll text you when the restaurant starts on it "
                                "and when it's ready to collect."),
        "receipt.lead.later": ("Thanks for your order! It will be ready to collect at {ready}. We'll text you when "
                               "the restaurant starts on it and when it's ready."),
        "receipt.lead.table": ("Thanks for your order! It will be served at {table}. We'll text you when "
                               "the restaurant starts on it."),
        "ready.subject": "Your order #{number} is ready to collect - {restaurant}",
        "ready.lead": "Your order is ready to collect!",
        "sms.cancelled.direct": ("{restaurant}: Sorry, we can't take your order #{number}. "
                                 "We will pay back the full amount."),
        "cancelled.subject": "Your order #{number} is cancelled - {restaurant}",
        "cancelled.lead": ("Unfortunately the restaurant has had to cancel your order. The full amount, {amount}, "
                           "will be refunded {back}."),
        "cancelled.lead.gift": ("Unfortunately the restaurant has had to cancel your order. The full amount, "
                                "{amount}, goes back to your gift card ****{last4}."),
        "cancelled.lead.split": ("Unfortunately the restaurant has had to cancel your order. The full amount is "
                                 "refunded: {gift} to your gift card ****{last4} and {card} {back}."),
        "cancelled.lead.void": ("Unfortunately the restaurant has had to cancel your order. The full amount, {gift}, "
                                "is paid back by the restaurant directly to you, because the gift card you paid "
                                "with has been blocked."),
        "cancelled.lead.void.split": ("Unfortunately the restaurant has had to cancel your order. The full amount is "
                                      "refunded: {card} {back} and {gift} by the restaurant directly to you, because "
                                      "the gift card you paid with has been blocked."),
        "refunded.subject": "Refund for order #{number} - {restaurant}",
        "refunded.lead": "{restaurant} has refunded {amount} for your order #{number}. {when}",
        "refunded.lead.gift": ("{restaurant} has refunded {amount} for your order #{number} to your gift card "
                               "****{last4}."),
        "refunded.lead.split": ("{restaurant} has refunded {amount} for your order #{number}: {gift} to your gift "
                                "card ****{last4} and {card} {back}."),
        "refunded.lead.void": ("{restaurant} will refund {amount} for your order #{number} directly to you, because "
                               "the gift card you paid with has been blocked."),
        "refunded.lead.void.split": ("{restaurant} will refund {amount} for your order #{number}: {card} {back} and "
                                     "{gift} by the restaurant directly to you, because the gift card you paid with "
                                     "has been blocked."),
        "back.card": "to your card within a few business days",
        "back.swish": "via Swish, usually within minutes",
        "back.klarna": "via Klarna within a few business days",
        "back.paypal": "to your PayPal account within a few business days",
        "back.other": "the way you paid, within a few business days",
        "when.card": "It shows on your card within 5-10 business days.",
        "when.swish": "It comes back via Swish, usually within minutes.",
        "when.klarna": "Klarna adjusts your payment within a few business days.",
        "when.paypal": "It shows on your PayPal account within a few business days.",
        "when.other": "It comes back the way you paid, within a few business days.",
        "refunded.reason": "Message from the restaurant: {reason}",
        "hello": "Hi {name},",
        "receipt": "Receipt",
        "order": "Order",
        "date": "Date",
        "item": "Item",
        "qty": "Qty",
        "amount": "Amount",
        "total": "Total",
        "discount": "Discount {percent} % with code {code} (included in the prices)",
        "vat": "VAT {rate} %",
        "net": "Net",
        "payment": "Payment",
        "payment.card": "Card (Stripe)",
        "payment.gift": "Gift card ****{last4}",
        "reference": "Reference",
        "seller": "Seller",
        "org": "Org. no.",
        "follow": "Track your order",
        "contact": "Questions? Contact {restaurant}: {contact}",
        "footer": "You are receiving this email because you ordered from {restaurant}.",
        "pickup.at": " Collect at {address}.",
    },
}

# Food orders get an SMS when the kitchen started (confirmation), when the
# order is ready to collect, and when the restaurant declines (cancels) it or
# refunds part of it. The cancelled and refunded notices also go by e-mail
# (the e-mail carries the amounts).
SMS_NOTICES = ("order_started", "order_ready", "order_cancelled", "order_refunded")
SMS_MAX = 160  # one SMS part (GSM-7) - a second part doubles the price


def _lang(item):
    return "en" if item.get("language") == "en" else "sv"


def _t(lang, key, **values):
    return _TEXT[lang][key].format(**values)


def _first(item):
    name = (item.get("customerName") or "").strip()
    return name.split()[0][:20] if name else ""


def _local(item, value, fmt):
    if not value:
        return ""
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return moment.astimezone(ZoneInfo(item.get("timezone") or "Europe/Stockholm")).strftime(fmt)
    except (ValueError, KeyError):
        return ""


def _table(item, lang):
    # "bord 7" for a number; a named table ("Terrassen") as it is; no label: "ditt bord".
    label = str(item.get("tableLabel") or "").strip()
    if not label:
        return "ditt bord" if lang == "sv" else "your table"
    if label[:1].isdigit():
        return f"bord {label}" if lang == "sv" else f"table {label}"
    return label


def _seller(tenant_row, location):
    tenant_row = tenant_row or {}
    address = tenant_row.get("address")
    if isinstance(address, dict):
        street = str(address.get("street") or "").strip()
        town = " ".join(str(address.get(k) or "").strip() for k in ("postalCode", "city")).strip()
        address = ", ".join(p for p in (street, town) if p)
    return {
        "name": tenant_row.get("legalName") or tenant_row.get("name") or restaurant_name(tenant_row, location),
        "org": tenant_row.get("orgNumber"),
        "address": address or (location or {}).get("address"),
    }


def _clip(value, limit):
    value = " ".join(str(value or "").split())
    return value if len(value) <= limit else value[:limit - 1].rstrip() + "."


def _parts(item):
    """(gift card dict or None, gift card part, card part) in öre. The card
    part of a cancelled order is what was refunded (0 when the gift card
    covered it all), never the total."""
    gift = item.get("giftCard") if isinstance(item.get("giftCard"), dict) else None
    total = int(item.get("totalAmount") or 0)
    gift_ore = 0
    if gift:
        gift_ore = int(gift.get("refundedOre", gift.get("debitedOre")) or 0)
    refund = item.get("refund") if isinstance(item.get("refund"), dict) else {}
    if "amount" in refund:
        card_ore = int(refund.get("amount") or 0)
    else:
        card_ore = total - int((gift or {}).get("debitedOre") or 0)
    return gift, gift_ore, max(card_ore, 0)


def _way(item):
    """card | swish | klarna | paypal | other: how the Stripe part goes back.
    No paidWith: an order from before it was stored (card), or one Stripe
    could not name the method of at payment (card, the usual case)."""
    paid_with = item.get("paidWith") if isinstance(item.get("paidWith"), dict) else None
    method = (paid_with or {}).get("method")
    if method in (None, payment_methods.CARD, payment_methods.APPLE_PAY, payment_methods.GOOGLE_PAY,
                  payment_methods.LINK):
        return "card"
    return method if method in (payment_methods.SWISH, payment_methods.KLARNA, payment_methods.PAYPAL) else "other"


def _cancelled_lead(item, lang):
    gift, gift_ore, card_ore = _parts(item)
    back = _t(lang, f"back.{_way(item)}")
    unreturned = int((gift or {}).get("unreturnedOre") or 0)
    if unreturned:
        return _t(lang, "cancelled.lead.void.split" if card_ore else "cancelled.lead.void", card=money(card_ore),
                  gift=money(unreturned), back=back)
    if not gift or gift_ore <= 0:
        return _t(lang, "cancelled.lead", amount=money(card_ore), back=back)
    last4 = str(gift.get("last4") or "")
    if card_ore <= 0:
        return _t(lang, "cancelled.lead.gift", amount=money(gift_ore), last4=last4)
    return _t(lang, "cancelled.lead.split", card=money(card_ore), gift=money(gift_ore), last4=last4, back=back)


def _refunded(item):
    """(card, gift, by hand, reason) of the refund the notice is about, in
    öre. A refund of the card part alone keeps its amount in refund.notice."""
    notice = item.get("notice") or {}
    card, gift, by_hand = (int(notice.get(k) or 0) for k in ("card", "gift", "byHand"))
    if card or gift or by_hand:
        return card, gift, by_hand, notice.get("reason")
    stored = (item.get("refund") or {}).get("notice") or {}
    return int(stored.get("amount") or 0), 0, 0, stored.get("reason")


def _refunded_lead(item, lang, name, number):
    card, gift, by_hand, reason = _refunded(item)
    way = _way(item)
    key = ".void" if by_hand else ".gift" if gift else ""
    if card and key:
        key = ".void.split" if by_hand else ".split"
    lead = _t(lang, f"refunded.lead{key}", restaurant=name, amount=money(card + gift + by_hand), number=number,
              card=money(card), gift=money(gift or by_hand), last4=str((item.get("giftCard") or {}).get("last4") or ""),
              back=_t(lang, f"back.{way}"), when=_t(lang, f"when.{way}"))
    return lead + (" " + _t(lang, "refunded.reason", reason=_clip(reason, 200)) if reason else "")


def _stripe_label(item, lang):
    """The receipt's payment row: "Swish", "Apple Pay", "Visa ****4242", or
    Kort (Stripe) without paidWith (as _way)."""
    paid_with = item.get("paidWith") if isinstance(item.get("paidWith"), dict) else None
    return (payment_methods.label(paid_with, lang) if paid_with else None) or _t(lang, "payment.card")


def _payment_rows(item, lang):
    """[(label, amount text or None)]: the Stripe payment alone, or the gift
    card's part (as a deduction) and the Stripe part when one was used."""
    gift, _, _ = _parts(item)
    debited = int((gift or {}).get("debitedOre") or 0)
    if not gift or debited <= 0:
        return [(_stripe_label(item, lang), None)]
    rows = [(_t(lang, "payment.gift", last4=str(gift.get("last4") or "")), f"-{money(debited)}")]
    card = int(item.get("totalAmount") or 0) - debited
    if card > 0:
        rows.append((_stripe_label(item, lang), money(card)))
    return rows


def staff_refund_failed(item, tenant_row, location, admin_url=None):
    """(subject, text): the restaurant's e-mail when a refund came back
    (refund.failed). No guest contact details: they are in admin."""
    name = restaurant_name(tenant_row, location)
    failed = [e for e in item.get("refundFailed") or [] if isinstance(e, dict)]
    last = failed[-1] if failed else {}
    amount = money(int(last.get("amount") or 0))
    method = {"card": "kort", "apple_pay": "kort (Apple Pay)", "google_pay": "kort (Google Pay)",
              "link": "kort"}.get(last.get("method")) or (
        payment_methods.label({"method": last["method"]}) if last.get("method") else None)
    number = item.get("number")
    subject = f"Återbetalningen kom inte fram: beställning #{number} {item.get('date')} - {name}"
    lines = [
        f"Återbetalningen på {amount} för beställning #{number} ({item.get('date')})"
        + (f" kom inte fram till gästens {method}." if method else " kom inte fram till gästen."),
        "Pengarna är tillbaka på ert Stripe-saldo. Betala tillbaka till gästen på annat sätt, "
        "till exempel med Swish eller kontant.",
    ]
    if admin_url:
        lines += ["", f"Beställningar i admin: {admin_url.rstrip('/')}/bestallningar"]
    return subject, "\n".join(lines)


def staff_gift_card_unreturned(item, tenant_row, location, admin_url=None):
    """(subject, text): the restaurant's e-mail when an order that is refunded
    or cancelled was paid with a gift card that is void: nothing goes back to
    the card, so the restaurant pays that part. No guest contact details: they
    are in admin."""
    gift = item.get("giftCard") or {}
    void = [e for e in gift.get("refundItems") or [] if e.get("void")]
    amount = money(int(void[-1]["amount"] if void else gift.get("unreturnedOre") or 0))
    number, name = item.get("number"), restaurant_name(tenant_row, location)
    subject = f"Betala tillbaka {amount}: beställning #{number} {item.get('date')} - {name}"
    lines = [
        f"Beställning #{number} ({item.get('date')}) betalas tillbaka. {amount} var betalt med presentkort "
        f"****{gift.get('last4') or ''}, som är spärrat, så pengarna kan inte läggas tillbaka på det.",
        f"Betala tillbaka {amount} till gästen på annat sätt, till exempel med Swish eller kontant.",
    ]
    if admin_url:
        lines += ["", f"Beställningar i admin: {admin_url.rstrip('/')}/bestallningar"]
    return subject, "\n".join(lines)


def sms(kind, item, tenant_row, location, link=None):
    """The order SMS: confirmation (kitchen started), ready to collect, declined
    (cancelled and refunded) or refunded.
    Short and plain, one SMS part: restaurant, order number, ready time /
    table, pickup address. `link` is accepted for the caller's convenience
    and not used - the guest has it in the receipt e-mail."""
    if kind not in SMS_NOTICES:
        raise ValueError(f"no SMS for {kind}")
    lang = _lang(item)
    ready = _local(item, item.get("readyEstimate"), "%H:%M")
    address = _clip((location or {}).get("address"), 60)
    values = {
        "restaurant": _clip(restaurant_name(tenant_row, location), 30),
        "number": item.get("number") or "",
        "table": _clip(_table(item, lang), 20),
        "ready_at": _t(lang, "sms.ready_at", ready=ready) if ready else "",
        "where": _t(lang, "sms.where", address=address) if address else "",
    }
    if kind in ("order_cancelled", "order_refunded"):
        card, gift, by_hand, _ = _refunded(item)
        values["amount"] = money(card + gift + by_hand)
        direct = by_hand if kind == "order_refunded" else (item.get("giftCard") or {}).get("unreturnedOre")
        key = f"sms.{'refunded' if kind == 'order_refunded' else 'cancelled'}{'.direct' if direct else ''}"
        return _t(lang, key, **values)[:SMS_MAX]
    if kind == "order_started":
        text = _t(lang, f"sms.started.{'table' if item.get('mode') == 'table' else 'pickup'}", **values)
    else:
        text = _t(lang, "sms.ready", **values)
    if len(text) > SMS_MAX:  # very long names: drop the address rather than pay for two parts
        text = _t(lang, f"sms.started.{'table' if item.get('mode') == 'table' else 'pickup'}"
                  if kind == "order_started" else "sms.ready", **{**values, "where": ""})
    return text[:SMS_MAX]


def email(kind, item, tenant_row, location, link):
    """(subject, text, html)."""
    lang = _lang(item)
    name = restaurant_name(tenant_row, location)
    number = item.get("number") or ""
    ready = _local(item, item.get("readyEstimate"), "%H:%M")
    if kind == "order_confirmed":
        subject = _t(lang, "receipt.subject", number=number, restaurant=name)
        lead = _t(lang, "receipt.lead.later" if item.get("pickupAt") and ready
                  else f"receipt.lead.{item.get('mode', 'pickup')}", ready=ready, table=_table(item, lang))
    elif kind == "order_started":
        subject = _t(lang, "started.subject", number=number, restaurant=name)
        lead = _t(lang, f"started.lead.{item.get('mode', 'pickup')}", ready=ready, table=_table(item, lang))
    elif kind == "order_ready":
        subject = _t(lang, "ready.subject", number=number, restaurant=name)
        lead = _t(lang, "ready.lead") + (_t(lang, "pickup.at", address=location["address"])
                                         if (location or {}).get("address") else "")
    elif kind == "order_refunded":
        subject = _t(lang, "refunded.subject", number=number, restaurant=name)
        lead = _refunded_lead(item, lang, name, number)
    else:
        subject = _t(lang, "cancelled.subject", number=number, restaurant=name)
        lead = _cancelled_lead(item, lang)
    first = _first(item)
    hello = _t(lang, "hello", name=first).replace(" !", "!").replace(" ,", ",")
    contact = contact_line(tenant_row, location)
    contact_text = _t(lang, "contact", restaurant=name, contact=contact) if contact else ""
    footer = _t(lang, "footer", restaurant=name)
    show_receipt = kind == "order_confirmed"
    seller = _seller(tenant_row, location)
    when = _local(item, item.get("confirmedAt") or item.get("createdAt"), "%Y-%m-%d %H:%M")
    lines = item.get("lines") or []
    vat = item.get("vat") or []

    text = [hello, "", lead, ""]
    if show_receipt:
        text += [f"{_t(lang, 'receipt')} - {_t(lang, 'order')} #{number}", f"{_t(lang, 'date')}: {when}", ""]
        text += [f"{line['quantity']} x {o.line_label(line)}  {money(line['total'])}" for line in lines]
        discount = item.get("discount") or {}
        if discount.get("code"):
            text += ["", f"{_t(lang, 'discount', percent=discount.get('percent'), code=discount['code'])}: "
                         f"-{money(discount.get('amount') or 0)}"]
        text += ["", f"{_t(lang, 'total')}: {money(item.get('totalAmount') or 0)}"]
        text += [f"{_t(lang, 'vat', rate=v['rate'])}: {money(v['vat'])} ({_t(lang, 'net')} {money(v['net'])})"
                 for v in vat]
        payment_rows = _payment_rows(item, lang)
        if len(payment_rows) == 1 and payment_rows[0][1] is None:
            text.append(f"{_t(lang, 'payment')}: {payment_rows[0][0]}")
        else:
            text += [f"{_t(lang, 'payment')}:"] + [f"{label}: {value}" for label, value in payment_rows]
        text += [f"{_t(lang, 'reference')}: {item.get('orderId')}", "",
                 f"{_t(lang, 'seller')}: {seller['name']}"]
        if seller["org"]:
            text.append(f"{_t(lang, 'org')}: {seller['org']}")
        if seller["address"]:
            text.append(seller["address"])
    if link and kind not in ("order_cancelled", "order_refunded"):
        text += ["", f"{_t(lang, 'follow')}:", link]
    if contact_text:
        text += ["", contact_text]
    text += ["", footer]

    e = html.escape
    color = _brand_color(tenant_row)
    receipt_html = ""
    if show_receipt:
        rows = "".join(
            f'<tr><td style="padding:4px 12px 4px 0">{e(str(line["quantity"]))} &times; {e(o.line_label(line))}</td>'
            f'<td style="padding:4px 0;text-align:right;white-space:nowrap">{e(money(line["total"]))}</td></tr>'
            for line in lines)
        discount = item.get("discount") or {}
        if discount.get("code"):
            label = _t(lang, "discount", percent=discount.get("percent"), code=discount["code"])
            rows += (f'<tr><td style="padding:4px 12px 4px 0;color:#2c6a3f">{e(label)}</td>'
                     f'<td style="padding:4px 0;text-align:right;white-space:nowrap;color:#2c6a3f">'
                     f'-{e(money(discount.get("amount") or 0))}</td></tr>')
        vat_rows = "".join(
            f'<tr><td style="padding:2px 12px 2px 0;color:#6b6b6b">{e(_t(lang, "vat", rate=v["rate"]))} '
            f'({e(_t(lang, "net"))} {e(money(v["net"]))})</td>'
            f'<td style="padding:2px 0;text-align:right;color:#6b6b6b">{e(money(v["vat"]))}</td></tr>'
            for v in vat)
        seller_lines = [seller["name"]] + ([f"{_t(lang, 'org')} {seller['org']}"] if seller["org"] else []) \
            + ([seller["address"]] if seller["address"] else [])
        receipt_html = (
            f'<h2 style="margin:24px 0 4px;font-size:16px">{e(_t(lang, "receipt"))} &middot; '
            f'{e(_t(lang, "order"))} #{e(str(number))}</h2>'
            f'<p style="margin:0 0 12px;color:#6b6b6b">{e(when)}</p>'
            f'<table role="presentation" style="border-collapse:collapse;width:100%">{rows}'
            f'<tr><td style="padding:10px 12px 4px 0;border-top:1px solid #e5e5e5;font-weight:600">'
            f'{e(_t(lang, "total"))}</td><td style="padding:10px 0 4px;border-top:1px solid #e5e5e5;'
            f'text-align:right;font-weight:600">{e(money(item.get("totalAmount") or 0))}</td></tr>'
            f'{vat_rows}</table>'
            f'<p style="margin:12px 0 0;color:#6b6b6b;font-size:13px">{e(_t(lang, "payment"))}: '
            + " &middot; ".join(e(label + (f" {value}" if value else "")) for label, value in _payment_rows(item, lang))
            + f' &middot; {e(_t(lang, "reference"))}: {e(item.get("orderId") or "")}</p>'
            f'<p style="margin:12px 0 0;color:#6b6b6b;font-size:13px">{e(_t(lang, "seller"))}: '
            f'{"<br>".join(e(s) for s in seller_lines)}</p>'
        )
    button = (
        f'<p style="margin:24px 0 8px"><a href="{e(link, quote=True)}" style="background:{color};'
        f'color:#fdfaf6;text-decoration:none;padding:12px 22px;border-radius:6px;display:inline-block;'
        f'font-weight:600">{e(_t(lang, "follow"))}</a></p>' if link and kind not in ("order_cancelled", "order_refunded")
        else "")
    html_body = (
        '<!doctype html><html><body style="margin:0;background:#f4f2ee">'
        '<div style="max-width:560px;margin:0 auto;padding:32px 20px;'
        'font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;font-size:15px;line-height:1.5">'
        f'<div style="background:#fdfaf6;border-radius:10px;padding:28px;border-top:4px solid {color}">'
        f'<h1 style="margin:0 0 4px;font-size:20px;color:#1a1a1a">{e(name)}</h1>'
        f'<p style="margin:16px 0 4px">{e(hello)}</p><p style="margin:0 0 8px">{e(lead)}</p>'
        f'{receipt_html}{button}'
        + (f'<p style="margin:24px 0 0;color:#6b6b6b">{e(contact_text)}</p>' if contact_text else "")
        + '</div>'
        f'<p style="margin:16px 4px 0;color:#8a8a8a;font-size:12px">{e(footer)}</p>'
        '</div></body></html>'
    )
    return subject, "\n".join(text), html_body
