"""Guest and restaurant messages for table bookings (email + SMS), Swedish
with English for guests who booked in English.

Pure functions: booking + tenant + location in, text out. Everything a
guest typed is escaped in HTML; nothing here sends anything.
"""

import html
import re
from datetime import date as _date
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from shared import sms, table_names

_WEEKDAYS = {
    "sv": ("måndag", "tisdag", "onsdag", "torsdag", "fredag", "lördag", "söndag"),
    "en": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
}
_MONTHS = {
    "sv": ("januari", "februari", "mars", "april", "maj", "juni", "juli", "augusti",
           "september", "oktober", "november", "december"),
    "en": ("January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December"),
}
_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
_DEFAULT_COLOR = "#1f2a24"

_TEXT = {
    "sv": {
        "hello": "Hej {name}!",
        "confirmed.subject": "Bokningsbekräftelse - {restaurant}",
        "confirmed.lead": "Ditt bord är bokat. Välkommen!",
        "changed.subject": "Din bokning är ändrad - {restaurant}",
        "changed.lead": "Restaurangen har ändrat din bokning. Så här ser den ut nu:",
        "changed_by_guest.subject": "Din bokning är ändrad - {restaurant}",
        "changed_by_guest.lead": "Din ändring är sparad. Så här ser bokningen ut nu:",
        "card_added.subject": "Kortet är tillagt - {restaurant}",
        "card_added.lead": "Kortet är sparat som garanti för din bokning. Inget har dragits.",
        "cancelled_by_guest.subject": "Avbokning bekräftad - {restaurant}",
        "cancelled_by_guest.lead": "Din bokning är avbokad. Hoppas vi ses en annan gång!",
        "cancelled_by_restaurant.subject": "Din bokning är avbokad - {restaurant}",
        "cancelled_by_restaurant.lead": ("Vi är verkligen ledsna, men vi kan tyvärr inte ta emot dig vid den här tiden "
                                         "och har därför avbokat din bokning. Du debiteras ingenting. "
                                         "Hör gärna av dig om du har frågor eller vill boka en ny tid, vi hoppas få se dig snart."),
        "reminder.subject": "Påminnelse: bord {when} - {restaurant}",
        "reminder.lead": "En påminnelse om din bokning. Vi ser fram emot ditt besök!",
        "fee_charged.subject": "Kvitto: {fee_label} - {restaurant}",
        "fee_charged.lead": ("Enligt villkoren du godkände vid bokningen har vi debiterat ditt kort "
                             "{amount} ({fee_label_lower}). Kontakta restaurangen om du har frågor."),
        "fee_refunded.subject": "Återbetalning: {fee_label} - {restaurant}",
        "fee_refunded.lead": "{restaurant} har betalat tillbaka {refund} av {fee_label_lower} till ditt kort.",
        "fee_refunded.when": "Pengarna syns på kortet inom 5-10 bankdagar.",
        "refund.reason": "Meddelande från restaurangen",
        "refunded": "Återbetalt",
        "fee.no_show": "Avgift för utebliven gäst",
        "fee.late_cancel": "Avgift för sen avbokning",
        "amount": "Belopp",
        "restaurant": "Restaurang",
        "date": "Datum",
        "time": "Tid",
        "guests": "Antal",
        "guests.value": "{n} personer",
        "guests.one": "1 person",
        "address": "Adress",
        "manage": "Ändra eller avboka din bokning",
        "manage.reminder": "Kan du inte komma? Avboka här, så kan någon annan få bordet",
        "contact": "Frågor? Kontakta {restaurant}: {contact}",
        "footer": "Du får det här mejlet för att du har bokat bord hos {restaurant}.",
        "withdraw": "Vill du inte längre få erbjudanden från {restaurant}? Ta tillbaka ditt samtycke här: {link}",
        "sms.confirmed": "{restaurant}: {greeting}Ditt bord är bokat {when}, {guests}.",
        "sms.changed": "{restaurant}: {greeting}Din bokning är ändrad till {when}, {guests}.",
        "sms.changed_by_guest": "{restaurant}: {greeting}Din ändring är sparad: {when}, {guests}.",
        "sms.card_added": ("{restaurant}: {greeting}Kort tillagt för {when}, {guests}. "
                           "Inget dras nu."),
        # A booking that grew past the card threshold keeps its table: the card is the only step.
        "sms.card_link": ("{restaurant}: {greeting}Din bokning {when} gäller nu {guests}. "
                          "Lägg till kort som garanti: {link} Inget dras nu.{fees}"),
        "sms.cancelled_by_guest": "{restaurant}: {greeting}Din bokning {when} är avbokad.",
        "sms.cancelled_by_restaurant": ("{restaurant}: {greeting}Vi är ledsna men måste avboka ditt bord {when}. "
                                        "Du debiteras ingenting. Frågor? {contact}"),
        "sms.reminder": "{restaurant}: {greeting}Påminnelse om ditt bord {when}, {guests}.",
        "sms.fee_charged": "{restaurant}: {greeting}{fee_label} {amount} har debiterats för bokningen {when}.",
        "sms.fee_refunded": "{restaurant}: {greeting}Vi har betalat tillbaka {refund} av avgiften för bokningen {when}.",
        "sms.manage": "Avboka: {link}",
        "fee.sentence": "Avgift vid uteblivet besök: {amount}.",
        "sms.greeting": "Hej {first}! ",
        # The link is short and plain (shared/short_link.py); two SMS parts with the fees.
        "sms.guarantee_link": ("{restaurant}: Ditt bord {when}, {guests}, hålls i {minutes} minuter. "
                               "Lägg till kort för din bokning: {link} Bokat när kortet är tillagt. Inget dras nu."
                               "{fees}"),
        "sms.fee": " Avgift: {items}.",
        "sms.fees": " Avgifter: {items}.",
        "sms.fee_no_show": "{amount} vid uteblivet besök",
        "sms.fee_late": "{amount} vid avbokning senare än {hours} före besöket",
        "when": "{weekday} {day} {month} kl {time}",
        "g.heading": "Kortgaranti (inget har dragits från kortet)",
        "g.no_show": "Uteblivet besök: {fee}.",
        "g.late_cancel": "Avbokning senare än {hours} före: {fee}.",
        "g.free_until": "Kostnadsfri avbokning senast {when}.",
        "g.free_until_start": "Kostnadsfri avbokning fram till bokad tid.",
        "g.waiver": "Restaurangen kan efterskänka avgiften vid sjukdom eller liknande.",
        "g.per_person": "{amount}/person",
        "g.total": "{amount} för {guests}",
        "g.hour": "1 timme",
        "g.hours": "{n} timmar",
    },
    "en": {
        "hello": "Hi {name},",
        "confirmed.subject": "Booking confirmation - {restaurant}",
        "confirmed.lead": "Your table is booked. See you soon!",
        "changed.subject": "Your booking has changed - {restaurant}",
        "changed.lead": "The restaurant has changed your booking. This is how it looks now:",
        "changed_by_guest.subject": "Your booking has changed - {restaurant}",
        "changed_by_guest.lead": "Your change is saved. This is how your booking looks now:",
        "card_added.subject": "Card added - {restaurant}",
        "card_added.lead": "Your card is saved as the guarantee for your booking. Nothing has been charged.",
        "cancelled_by_guest.subject": "Cancellation confirmed - {restaurant}",
        "cancelled_by_guest.lead": "Your booking is cancelled. We hope to see you another time!",
        "cancelled_by_restaurant.subject": "Your booking is cancelled - {restaurant}",
        "cancelled_by_restaurant.lead": ("We are truly sorry, but we are unable to host you at this time and have "
                                         "cancelled your booking. You will not be charged. Get in touch if you have "
                                         "questions or want a new time, we hope to see you soon."),
        "reminder.subject": "Reminder: table {when} - {restaurant}",
        "reminder.lead": "A reminder about your booking. We look forward to your visit!",
        "fee_charged.subject": "Receipt: {fee_label} - {restaurant}",
        "fee_charged.lead": ("As agreed in the terms you accepted when booking, your card has been "
                             "charged {amount} ({fee_label_lower}). Contact the restaurant with any questions."),
        "fee_refunded.subject": "Refund: {fee_label} - {restaurant}",
        "fee_refunded.lead": "{restaurant} has refunded {refund} of the {fee_label_lower} to your card.",
        "fee_refunded.when": "It shows on your card within 5-10 business days.",
        "refund.reason": "Message from the restaurant",
        "refunded": "Refunded",
        "fee.no_show": "No-show fee",
        "fee.late_cancel": "Late cancellation fee",
        "amount": "Amount",
        "restaurant": "Restaurant",
        "date": "Date",
        "time": "Time",
        "guests": "Guests",
        "guests.value": "{n} people",
        "guests.one": "1 person",
        "address": "Address",
        "manage": "View or cancel your booking",
        "manage.reminder": "Can't make it? Cancel here so someone else can have the table",
        "contact": "Questions? Contact {restaurant}: {contact}",
        "footer": "You are receiving this email because you booked a table at {restaurant}.",
        "withdraw": "No longer want offers from {restaurant}? Withdraw your consent here: {link}",
        "sms.confirmed": "{restaurant}: {greeting}Your table is booked {when}, {guests}.",
        "sms.changed": "{restaurant}: {greeting}Your booking is now {when}, {guests}.",
        "sms.changed_by_guest": "{restaurant}: {greeting}Your change is saved: {when}, {guests}.",
        "sms.card_added": ("{restaurant}: {greeting}Card added for {when}, {guests}. "
                           "No charge now."),
        "sms.card_link": ("{restaurant}: {greeting}Your booking {when} is now for {guests}. "
                          "Add a card as guarantee: {link} Nothing is charged now.{fees}"),
        "sms.cancelled_by_guest": "{restaurant}: {greeting}Your booking {when} is cancelled.",
        "sms.cancelled_by_restaurant": ("{restaurant}: {greeting}We are sorry but must cancel your table {when}. "
                                        "You will not be charged. Questions? {contact}"),
        "sms.reminder": "{restaurant}: {greeting}Reminder of your table {when}, {guests}.",
        "sms.fee_charged": "{restaurant}: {greeting}{fee_label} {amount} has been charged for your booking {when}.",
        "sms.fee_refunded": "{restaurant}: {greeting}We have refunded {refund} of the fee for your booking {when}.",
        "sms.manage": "Cancel: {link}",
        "fee.sentence": "No-show fee: {amount}.",
        "sms.greeting": "Hi {first}! ",
        "sms.guarantee_link": ("{restaurant}: Your table {when}, {guests}, is held for {minutes} minutes. "
                               "Add a card for your booking: {link} Booked once the card is added. "
                               "Nothing is charged now.{fees}"),
        "sms.fee": " Fee: {items}.",
        "sms.fees": " Fees: {items}.",
        "sms.fee_no_show": "{amount} for a no-show",
        "sms.fee_late": "{amount} if you cancel less than {hours} before the visit",
        "when": "{weekday} {day} {month} at {time}",
        "g.heading": "Card guarantee (nothing has been charged)",
        "g.no_show": "No-show: {fee}.",
        "g.late_cancel": "Cancelling later than {hours} before: {fee}.",
        "g.free_until": "Free cancellation until {when}.",
        "g.free_until_start": "Free cancellation until the booked time.",
        "g.waiver": "The restaurant may waive the fee in case of illness or similar.",
        "g.per_person": "{amount}/person",
        "g.total": "{amount} for {guests}",
        "g.hour": "1 hour",
        "g.hours": "{n} hours",
    },
}

GUEST_NOTICES = ("confirmed", "changed", "cancelled_by_guest", "cancelled_by_restaurant", "reminder",
                 "fee_charged", "fee_refunded", "changed_by_guest", "card_added")
STAFF_ONLY_NOTICES = ("fee_failed", "fee_refund_failed")


def money(ore):
    kronor = int(ore) / 100
    text = f"{kronor:,.2f}".replace(",", " ").replace(".", ",")
    return (text[:-3] if text.endswith(",00") else text) + " kr"


def _fee(item, lang):
    payment = item.get("payment") or {}
    label = _t(lang, f"fee.{payment.get('kind', 'no_show')}")
    return label, money(payment.get("amount") or 0)


def _refund(item):
    """(amount text, reason) of the refund the guest is told about."""
    notice = (item.get("payment") or {}).get("refundNotice") or {}
    return money(notice.get("amount") or 0), notice.get("reason")
WITH_LINK = ("confirmed", "changed", "reminder", "changed_by_guest", "card_added")
# Notices that say the booking changed: the fee sentence follows the lead.
_CHANGED = ("changed", "changed_by_guest")


def fee_sentence(item, lang=None):
    """One sentence with the no-show fee that applies to the booking now (the
    snapshot of a booking whose card is on file), for the notice that the
    booking changed. "" = no fee. A booking that still needs a card
    (item.cardNeeded) has no fee that could be charged, so none is stated."""
    lang = lang or _lang(item)
    snap = item.get("guarantee")
    if not (item.get("stripePaymentMethodId") and isinstance(snap, dict)):
        return ""
    fee = int(snap.get("noShowFee") or 0)
    return _t(lang, "fee.sentence", amount=money(fee)) if fee else ""


def _lang(item):
    return "en" if item.get("language") == "en" else "sv"


def _t(lang, key, **values):
    return _TEXT[lang][key].format(**values)


def when(item, lang=None):
    lang = lang or _lang(item)
    day = _date.fromisoformat(item["date"])
    return _t(lang, "when", weekday=_WEEKDAYS[lang][day.weekday()], day=day.day,
              month=_MONTHS[lang][day.month - 1], time=item["startTime"])


def _times(item):
    """"22:30-00:30"; a booking to midnight is stored as ending 23:59."""
    end = item["endTime"]
    return f"{item['startTime']}-{'00:00' if end == '23:59' else end}"


def _long_date(item, lang):
    day = _date.fromisoformat(item["date"])
    text = f"{_WEEKDAYS[lang][day.weekday()]} {day.day} {_MONTHS[lang][day.month - 1]} {day.year}"
    return text[:1].upper() + text[1:]


def _guests(item, lang):
    n = int(item.get("partySize") or 0)
    return _t(lang, "guests.one") if n == 1 else _t(lang, "guests.value", n=n)


def _guarantee_fee(per_person_kr, total_ore, n, lang):
    text = _t(lang, "g.per_person", amount=money(per_person_kr * 100))
    if n > 1:
        text += f" ({_t(lang, 'g.total', amount=money(total_ore), guests=_t(lang, 'guests.value', n=n))})"
    return text


def guarantee_lines(item, lang=None):
    """The card-guarantee fees and free-cancellation deadline the guest
    accepted (the reservation's snapshot), in the same wording as the
    booking site's terms (site-kit src/shared/bookingTerms.ts).
    [] = no card on file."""
    if not item.get("stripePaymentMethodId"):
        return []
    return guarantee_terms(item, lang)


def guarantee_terms(item, lang=None):
    """guarantee_lines before the card is added (the phone guest's Checkout
    page shows what adding the card accepts). [] = no snapshot."""
    lang = lang or _lang(item)
    snap = item.get("guarantee")
    if not isinstance(snap, dict):
        return []
    n = int(item.get("partySize") or 0)
    no_show = int(snap.get("noShowFee") or 0)
    late = int(snap.get("lateCancelFee") or 0)
    hours = int(snap.get("cancelCutoffHours") or 0)
    lines = []
    if no_show:
        lines.append(_t(lang, "g.no_show", fee=_guarantee_fee(
            int(snap.get("noShowFeePerPerson") or no_show // 100 // max(n, 1)), no_show, n, lang)))
    if late and hours:
        hours_text = _t(lang, "g.hour") if hours == 1 else _t(lang, "g.hours", n=hours)
        lines.append(_t(lang, "g.late_cancel", hours=hours_text, fee=_guarantee_fee(
            int(snap.get("lateCancelFeePerPerson") or late // 100 // max(n, 1)), late, n, lang)))
        until = datetime.fromisoformat(item["bookedFor"].replace("Z", "+00:00")) - timedelta(hours=hours)
        until = until.astimezone(ZoneInfo(item.get("timezone") or "Europe/Stockholm"))
        lines.append(_t(lang, "g.free_until", when=_t(
            lang, "when", weekday=_WEEKDAYS[lang][until.weekday()], day=until.day,
            month=_MONTHS[lang][until.month - 1], time=until.strftime("%H:%M"))))
    else:
        lines.append(_t(lang, "g.free_until_start"))
    lines.append(_t(lang, "g.waiver"))
    return lines


# Company forms: a tenant name ending in one is the legal company ("RADIN DJ AB"),
# never shown to guests (owner 2026-11-19).
_LEGAL_FORMS = frozenset((
    "ab", "hb", "kb", "ef", "aktiebolag", "handelsbolag", "kommanditbolag", "publ", "ekonomisk förening",
    "ek för", "enskild firma", "ltd", "limited", "oy", "oyj", "as", "asa", "aps", "a/s", "gmbh", "inc", "llc", "plc",
))
_PUNCT = re.compile(r"[.,()]")


def _legal_form_at_end(name):
    """The words before a trailing company form ("Bistro Nord AB" -> "Bistro
    Nord"), or None when the name does not end in one."""
    words = _PUNCT.sub(" ", name).split()
    for size in (2, 1):
        if len(words) > size and " ".join(words[-size:]).casefold() in _LEGAL_FORMS:
            rest = words[:-size]
            while rest and rest[-1].casefold() in _LEGAL_FORMS:      # "Bistro AB (publ)"
                rest = rest[:-1]
            return " ".join(rest)
    return None


def brand_name(tenant_row):
    """The tenant's own name as guests know it, or "" when it is the legal
    company name (ends in AB, HB, Oy, Ltd ...)."""
    name = " ".join(str((tenant_row or {}).get("name") or "").split())
    return "" if not name or _legal_form_at_end(name) is not None else name


def restaurant_name(tenant_row, location):
    """The restaurant as guests know it: the brand plus the location when that
    adds something ("Bistro Södermalm"), the location alone when the tenant's
    name is its company name ("Restaurant 1", never "RADIN DJ AB Restaurant 1").
    Read from each restaurant's own rows, never set by hand."""
    tenant_name = brand_name(tenant_row)
    location_name = " ".join(str((location or {}).get("name") or "").split())
    if tenant_name and location_name and location_name.lower() not in tenant_name.lower():
        if tenant_name.lower() in location_name.lower():                # "Anar" + "Anar Södermalm"
            return location_name
        return f"{tenant_name} {location_name}"
    if tenant_name or location_name:
        return tenant_name or location_name
    stripped = _legal_form_at_end(" ".join(str((tenant_row or {}).get("name") or "").split()))
    return stripped or "Restaurangen"


def contact_line(tenant_row, location):
    location = location or {}
    tenant_row = tenant_row or {}
    parts = [location.get("phoneNumber") or tenant_row.get("contactPhone"),
             location.get("email") or tenant_row.get("replyToEmail") or tenant_row.get("contactEmail")]
    return ", ".join(p for p in parts if p)


def _brand_color(tenant_row):
    color = ((tenant_row or {}).get("branding") or {}).get("primaryColor")
    return color if isinstance(color, str) and _COLOR.fullmatch(color) else _DEFAULT_COLOR


def _withdraw_link(item):
    """The guest's own withdrawal link (shared/consent.py) on the booking
    confirmation of a guest who ticked "offers". None when the function has
    no marketing link key (MARKETING_LINK_BASE unset) or signing fails: the
    confirmation is always sent, with or without the link."""
    import os
    base = os.environ.get("MARKETING_LINK_BASE")
    if not base or not item.get("marketingOptIn") or not item.get("tenantId"):
        return None
    try:
        from shared import consent
        return consent.withdraw_link(base, item["tenantId"], email=item.get("customerEmail"),
                                     phone=item.get("customerPhone"))
    except Exception:  # noqa: BLE001 - never block a confirmation
        return None


def guest_email(kind, item, tenant_row, location, link):
    """(subject, text, html) for a guest notice."""
    lang = _lang(item)
    name = restaurant_name(tenant_row, location)
    contact = contact_line(tenant_row, location)
    first_name = (item.get("customerName") or "").split(" ")[0] or ("there" if lang == "en" else "")
    rows = [
        (_t(lang, "restaurant"), name),
        (_t(lang, "date"), _long_date(item, lang)),
        (_t(lang, "time"), _times(item)),
        (_t(lang, "guests"), _guests(item, lang)),
    ]
    if (location or {}).get("address"):
        rows.append((_t(lang, "address"), location["address"]))
    fee_label, amount = _fee(item, lang)
    refund_text, refund_reason = _refund(item)
    subject = _t(lang, f"{kind}.subject", restaurant=name, when=when(item, lang), fee_label=fee_label)
    lead = _t(lang, f"{kind}.lead", amount=amount, fee_label_lower=fee_label.lower(), restaurant=name,
              refund=refund_text)
    if kind in _CHANGED and fee_sentence(item, lang):
        lead += " " + fee_sentence(item, lang)
    if kind == "fee_charged":
        rows.append((_t(lang, "amount"), amount))
    if kind == "fee_refunded":
        lead += " " + _t(lang, "fee_refunded.when")
        rows.append((_t(lang, "amount"), amount))
        rows.append((_t(lang, "refunded"), refund_text))
        if refund_reason:
            rows.append((_t(lang, "refund.reason"), refund_reason))
    hello = _t(lang, "hello", name=first_name).replace(" !", "!").replace(" ,", ",")
    manage_label = _t(lang, "manage.reminder" if kind == "reminder" else "manage")
    show_link = bool(link) and kind in WITH_LINK
    contact_text = _t(lang, "contact", restaurant=name, contact=contact) if contact else ""
    footer = _t(lang, "footer", restaurant=name)
    terms = guarantee_lines(item, lang) if kind in WITH_LINK else []
    withdraw = _withdraw_link(item) if kind == "confirmed" else None
    if withdraw:
        footer += " " + _t(lang, "withdraw", restaurant=name, link=withdraw)

    text_lines = [hello, "", lead, ""]
    text_lines += [f"{label}: {value}" for label, value in rows]
    if terms:
        text_lines += ["", _t(lang, "g.heading")] + [f"- {line}" for line in terms]
    if show_link:
        text_lines += ["", f"{manage_label}:", link]
    if contact_text:
        text_lines += ["", contact_text]
    text_lines += ["", footer]
    text = "\n".join(text_lines)

    e = html.escape
    color = _brand_color(tenant_row)
    table_rows = "".join(
        f'<tr><td style="padding:6px 16px 6px 0;color:#6b6b6b;white-space:nowrap">{e(label)}</td>'
        f'<td style="padding:6px 0;color:#1a1a1a">{e(str(value))}</td></tr>'
        for label, value in rows
    )
    button = (
        f'<p style="margin:28px 0 8px"><a href="{e(link, quote=True)}" '
        f'style="background:{color};color:#fdfaf6;text-decoration:none;padding:12px 22px;'
        f'border-radius:6px;display:inline-block;font-weight:600">{e(manage_label)}</a></p>'
        if show_link else ""
    )
    html_body = (
        '<!doctype html><html><body style="margin:0;background:#f4f2ee">'
        '<div style="max-width:560px;margin:0 auto;padding:32px 20px;'
        'font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;font-size:15px;line-height:1.5">'
        f'<div style="background:#fdfaf6;border-radius:10px;padding:28px;border-top:4px solid {color}">'
        f'<h1 style="margin:0 0 4px;font-size:20px;color:#1a1a1a">{e(name)}</h1>'
        f'<p style="margin:16px 0 4px">{e(hello)}</p><p style="margin:0 0 20px">{e(lead)}</p>'
        f'<table role="presentation" style="border-collapse:collapse">{table_rows}</table>'
        + (f'<p style="margin:24px 0 6px;font-weight:600;color:#1a1a1a">{e(_t(lang, "g.heading"))}</p>'
           '<ul style="margin:0;padding-left:20px;color:#1a1a1a">'
           + "".join(f'<li style="margin:2px 0">{e(line)}</li>' for line in terms) + '</ul>'
           if terms else "")
        + f'{button}'
        + (f'<p style="margin:24px 0 0;color:#6b6b6b">{e(contact_text)}</p>' if contact_text else "")
        + '</div>'
        f'<p style="margin:16px 4px 0;color:#8a8a8a;font-size:12px">{e(footer)}</p>'
        '</div></body></html>'
    )
    return subject, text, html_body


def _first_name(full):
    """First word of the guest's name, kept short for an SMS (None if missing)."""
    if not isinstance(full, str) or not full.strip():
        return None
    first = full.strip().split()[0]
    return first[:20]


def guarantee_link_sms(item, tenant_row, location, link, minutes):
    """The phone guest's SMS with the card link, sent by the AI agent or by
    Booqy for a staff booking (create-pending-reservation, also a resend with
    the minutes left): restaurant, day and time, guests, the link, how long
    the table is held and the fees of the booking's snapshot."""
    lang = _lang(item)
    snap = item.get("guarantee") if isinstance(item.get("guarantee"), dict) else {}
    return _t(lang, "sms.guarantee_link", restaurant=restaurant_name(tenant_row, location), when=when(item, lang),
              guests=_guests(item, lang), link=link, minutes=minutes, fees=_sms_fees(snap, lang))


def _sms_fees(snap, lang):
    """" Avgifter: 800 kr vid uteblivet besök, ..." of a fee snapshot ("" = none)."""
    fees = []
    if int(snap.get("noShowFee") or 0):
        fees.append(_t(lang, "sms.fee_no_show", amount=money(snap["noShowFee"])))
    hours = int(snap.get("cancelCutoffHours") or 0)
    if int(snap.get("lateCancelFee") or 0) and hours:
        fees.append(_t(lang, "sms.fee_late", amount=money(snap["lateCancelFee"]),
                       hours=_t(lang, "g.hour") if hours == 1 else _t(lang, "g.hours", n=hours)))
    return _t(lang, "sms.fees" if len(fees) > 1 else "sms.fee", items=", ".join(fees)) if fees else ""


def card_link_sms(item, tenant_row, location, link, snap):
    """The SMS with the card link of a booking that grew past the card
    threshold (shared/card_link.py): the table stays booked, the fees are
    the ones the card will carry (`snap`, öre)."""
    lang = _lang(item)
    first = _first_name(item.get("customerName"))
    return _t(lang, "sms.card_link", restaurant=restaurant_name(tenant_row, location),
              greeting=_t(lang, "sms.greeting", first=first) if first else "", when=when(item, lang),
              guests=_guests(item, lang), link=link, fees=_sms_fees(snap or {}, lang))


def guest_sms(kind, item, tenant_row, location, link):
    """The SMS of a guest notice. The greeting is left out when it alone would
    make the message one more (paid) part."""
    first = _first_name(item.get("customerName"))
    plain = _guest_sms(kind, item, tenant_row, location, link, "")
    if not first:
        return plain
    greeted = _guest_sms(kind, item, tenant_row, location, link, _t(_lang(item), "sms.greeting", first=first))
    return plain if sms.parts(sms.to_gsm(greeted)) > sms.parts(sms.to_gsm(plain)) else greeted


def _guest_sms(kind, item, tenant_row, location, link, greeting):
    lang = _lang(item)
    name = restaurant_name(tenant_row, location)
    fee_label, amount = _fee(item, lang)
    phone = (location or {}).get("phoneNumber") or (tenant_row or {}).get("contactPhone")
    text = _t(lang, f"sms.{kind}", restaurant=name, greeting=greeting, when=when(item, lang),
              guests=_guests(item, lang),
              contact=phone or contact_line(tenant_row, location) or name, fee_label=fee_label, amount=amount,
              refund=_refund(item)[0])
    if kind in _CHANGED and fee_sentence(item, lang):
        text += " " + fee_sentence(item, lang)
    if link and kind in WITH_LINK:
        text += " " + _t(lang, "sms.manage", link=link)
    return text


# --- restaurant ---------------------------------------------------------------

def _before_guest_change(item):
    """"2026-09-20 18:00, 3 personer" of the booking before the guest's last
    change (its guest_changed history entry), or None."""
    for entry in reversed(item.get("history") or []):
        if isinstance(entry, dict) and entry.get("action") == "guest_changed":
            day = entry.get("previousDate") or item.get("date")
            start = entry.get("previousStartTime") or item.get("startTime")
            n = int(entry.get("previousPartySize") or item.get("partySize") or 0)
            return f"{day} {start}, {_guests({'partySize': n}, 'sv')}"
    return None


def staff_email(kind, item, tenant_row, location, admin_url):
    """(subject, text) for the restaurant: a new online booking or a guest
    cancellation. Swedish - the admin is Swedish.

    Data minimisation: a shared restaurant inbox gets the name and the slot,
    never the guest's phone, e-mail or free text (allergies can be health
    data). Those stay behind the login in admin."""
    name = restaurant_name(tenant_row, location)
    labels = table_names.stored_labels(item)
    if labels:
        tables = ", ".join(labels)
    elif not item.get("tableIds"):
        tables = "-"
    else:
        tables = "se bokningen i admin"  # never the raw table id
    lines = [
        f"Namn: {item.get('customerName') or '-'}",
        f"Datum: {_long_date(item, 'sv')}",
        f"Tid: {_times(item)}",
        f"Antal: {_guests(item, 'sv')}",
        f"Bord: {tables}",
    ]
    if item.get("notes"):
        lines.append("Gästen har lämnat ett meddelande. Läs det i bokningen i admin.")
    if kind == "fee_failed":
        fee_label, amount = _fee(item, "sv")
        error = (item.get("payment") or {}).get("error") or "okänt fel"
        subject = f"Avgiften kunde inte dras: {fee_label.lower()} {amount} - {name}"
        lead = (f"{fee_label} på {amount} kunde inte dras från gästens kort ({error}). "
                "Försök igen från bokningen i admin, eller kontakta gästen.")
    elif kind == "fee_refund_failed":
        failed = [e for e in item.get("refundFailed") or [] if isinstance(e, dict)]
        amount = money((failed[-1] if failed else {}).get("amount") or 0)
        subject = f"Återbetalningen kom inte fram: bokning {item['date']} {item['startTime']} - {name}"
        lead = (f"Återbetalningen på {amount} av avgiften kom inte fram till gästen. "
                "Pengarna är tillbaka på ert Stripe-saldo. Betala tillbaka till gästen på annat sätt, "
                "till exempel med Swish eller kontant.")
    elif kind == "confirmed":
        subject = f"Ny bokning {item['date']} {item['startTime']}, {_guests(item, 'sv')} - {name}"
        lead = "En gäst har bokat bord via er webbplats."
    elif kind == "changed_by_guest":
        subject = f"Ändrad bokning {item['date']} {item['startTime']}, {_guests(item, 'sv')} - {name}"
        lead = "En gäst har ändrat sin bokning."
        before = _before_guest_change(item)
        if before:
            lines.append(f"Tidigare: {before}")
    else:
        subject = f"Avbokning {item['date']} {item['startTime']}, {_guests(item, 'sv')} - {name}"
        lead = "En gäst har avbokat sin bokning. Bordet är frigjort."
    body = [lead, ""] + lines
    if admin_url:
        # Admin looks the booking up in the location picked there, which a link
        # cannot change: with several locations it opens the day only.
        url = f"{admin_url.rstrip('/')}/bokningar?datum={item['date']}"
        count = int(tenant_row.get("locationCount") or 0)
        if count == 1:
            body += ["", f"Öppna bokningen: {url}&bokning={item['reservationId']}"]
        else:
            place = (location or {}).get("name") if count > 1 else None
            body += ["", f"Se bokningarna den dagen{f' (välj {place} i admin)' if place else ''}: {url}"]
    return subject, "\n".join(body)
