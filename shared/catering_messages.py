"""Catering messages (Swedish) for the guest and the restaurant.

    notice                      guest                        restaurant
    catering_request_received   e-mail (link)                SMS + e-mail (admin link)
    catering_offer_sent         e-mail + SMS (link)          -
    catering_change_requested   -                            SMS + e-mail
    catering_rejected           -                            SMS + e-mail
    catering_declined           e-mail + SMS                 -
    catering_signed             e-mail (pay / invoice next)  SMS + e-mail
    catering_confirmed          e-mail                       e-mail
    catering_cancelled          e-mail + SMS                 -
    catering_expired            e-mail                       e-mail
    catering_owner_reminder     -                            SMS + e-mail
    catering_sign_reminder      e-mail + SMS (link)          -
    catering_day_before         e-mail                       -
    catering_customer_signed    e-mail (signed, wait)        SMS + e-mail (sign now)
    catering_countersign_reminder -                          SMS + e-mail

Customer-first versions (shared/catering_signing.py) get their own texts:
the customer signs first and the restaurant after. The three dates keep
their labels: Leverans, Sista dag att signera, Fakturan ska vara betald senast.

Pure functions: request + tenant + location in, (subject, text, html) /
SMS text out. Everything the guest typed is escaped in HTML.
"""

import html

from datetime import date

from shared.catering import COMPANY, customer_first, money
from shared.messages import _brand_color, contact_line, restaurant_name

# (guest email, guest sms, owner email, owner sms)
ROUTING = {
    "catering_request_received": (True, False, True, True),
    "catering_offer_sent": (True, True, False, False),
    "catering_change_requested": (False, False, True, True),
    "catering_rejected": (False, False, True, True),
    "catering_declined": (True, True, False, False),
    "catering_signed": (True, False, True, True),
    "catering_confirmed": (True, False, True, False),
    "catering_cancelled": (True, True, False, False),
    "catering_expired": (True, False, True, False),
    "catering_owner_reminder": (False, False, True, True),
    "catering_sign_reminder": (True, True, False, False),
    "catering_day_before": (True, False, False, False),
    "catering_refunded": (True, True, False, False),
    "catering_customer_signed": (True, False, True, True),
    "catering_countersign_reminder": (False, False, True, True),
}

_MONTHS = ("januari", "februari", "mars", "april", "maj", "juni", "juli", "augusti", "september", "oktober",
           "november", "december")


def _date(value):
    """2026-12-08 -> 8 december 2026 (as typed when it is not a date)."""
    try:
        d = date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return str(value or "")
    return f"{d.day} {_MONTHS[d.month - 1]} {d.year}"


def _valid_until(item):
    return _date((item.get("offer") or {}).get("validUntil") or item.get("validUntil"))


def _countersign_by(item):
    return _date(item.get("countersignBy") or item.get("validUntil"))


def _invoice_due(item):
    return _date(item.get("invoiceDueDate") or (item.get("offer") or {}).get("invoiceDueDate"))


def _signed_how(item):
    return "godkänd" if (item.get("signature") or {}).get("method") == "simple_acceptance" else "signerad"


def _guests(item):
    guests = item.get("guests") or (item.get("request") or {}).get("guests")
    if guests:
        return f"{guests} gäster"
    return f"{(item.get('request') or {}).get('portions')} portioner"


def _who(item):
    if item.get("customerType") == COMPANY and item.get("companyName"):
        return f"{item['companyName']} ({item.get('customerName')})"
    return item.get("customerName") or "Gästen"


def _when(item):
    return f"{item.get('deliveryDate')} kl {item.get('deliveryTime')}"


def _total(item):
    offer = item.get("offer") or {}
    total = (offer.get("totals") or {}).get("total") or (item.get("request") or {}).get("total") or 0
    return money(total)


def _first(item):
    name = (item.get("customerName") or "").strip()
    return name.split()[0] if name else ""


# The cancellation text per refund outcome (refundNote, set by the cancel
# action); "none" or a missing note says nothing about money.
_REFUND_EMAIL = {
    "refunded": " Betalningen återbetalas till samma betalsätt.",
    "invoice_voided": " Fakturan är makulerad och ska inte betalas.",
    "refund_manually": " Restaurangen betalar tillbaka det du har betalat.",
}
_REFUND_SMS = {
    "refunded": "Betalningen återbetalas. ",
    "invoice_voided": "Fakturan är makulerad. ",
    "refund_manually": "Restaurangen betalar tillbaka. ",
}


def _refunded_lead(item, name):
    notice = item.get("notice") or {}
    amount = money(notice.get("amount") or 0)
    if notice.get("manual"):
        lead = f"{name} betalar tillbaka {amount} för din catering {_when(item)} till samma konto som du betalade från."
    elif (item.get("paidWith") or {}).get("method") == "swish":
        lead = (f"{name} har betalat tillbaka {amount} för din catering {_when(item)}. Pengarna kommer via "
                "Swish, oftast inom några minuter.")
    elif (item.get("paidWith") or {}).get("method") == "klarna":
        lead = (f"{name} har betalat tillbaka {amount} för din catering {_when(item)}. Klarna justerar din "
                "betalning inom några bankdagar.")
    else:
        lead = (f"{name} har betalat tillbaka {amount} för din catering {_when(item)}. Pengarna syns på "
                "samma betalsätt inom 5-10 bankdagar.")
    if notice.get("reason"):
        lead += f" Meddelande från restaurangen: {notice['reason']}"
    return lead + " Kontakta restaurangen om du har frågor."


def guest_email(kind, item, tenant_row, location, link):
    name = restaurant_name(tenant_row, location)
    when, total = _when(item), _total(item)
    signed_company = item.get("customerType") == COMPANY
    cf = customer_first(item)
    revised = _revised(item)
    texts = {
        "catering_request_received": (
            f"Vi har tagit emot din cateringförfrågan - {name}",
            f"Tack för din förfrågan om catering {when}. Restaurangen går igenom den och skickar en offert "
            f"till dig. Du kan följa förfrågan via länken nedan.",
            "Visa din förfrågan"),
        "catering_offer_sent": (
            f"Uppdaterad cateringoffert från {name}" if revised else f"Din cateringoffert från {name}",
            _revised_lead(item, name) + (
                (f"Här är offerten för catering {when}, totalt {total} inkl. moms. Läs den och signera med "
                 f"BankID via Booqy, eller be om ändringar, via länken nedan. Sista dag att signera är "
                 f"{_valid_until(item)}. Restaurangen signerar efter dig. Avtalet blir bindande när båda har "
                 "signerat.") if cf else
                (f"Här är offerten för catering {when}, totalt {total} inkl. moms. Restaurangen har signerat den. "
             f"Du godkänner den genom att signera med BankID via Booqy - eller ber om ändringar - via länken nedan. "
             f"Sista dag att signera är {_valid_until(item)}. "
             "Priset är bindande först när du har signerat.")),
            "Visa och signera offerten"),
        "catering_customer_signed": (
            f"Du har {_customer_did(item)} offerten, {name}",
            f"Tack! Du har {_customer_did(item)} offerten för catering {when}, totalt {total} inkl. moms. Nu signerar "
            f"restaurangen, senast {_countersign_by(item)}. Avtalet blir bindande när båda har signerat. "
            "Du får ett mejl när det är klart.",
            "Visa offerten"),
        "catering_sign_reminder": (
            f"Påminnelse: din cateringoffert från {name}",
            f"Offerten för catering {when} ({total} inkl. moms) väntar på din signatur. Sista dag att signera är "
            f"{_valid_until(item)}.",
            "Visa och signera offerten"),
        "catering_day_before": (
            f"I morgon: din catering från {name}",
            f"Påminnelse: din catering {'levereras' if item.get('fulfilment') == 'delivery' else 'hämtas'} "
            f"i morgon, {when}. Kontakta restaurangen om något har ändrats.",
            "Visa beställningen"),
        "catering_declined": (
            f"Din cateringförfrågan - {name}",
            "Tyvärr kan restaurangen inte ta emot din cateringbeställning den här gången."
            + (f" Meddelande från restaurangen: {item.get('declineReason')}" if item.get("declineReason") else ""),
            None),
        "catering_signed": (
            f"Offerten är {_signed_how(item)} - {name}",
            _guest_signed(item, signed_company, cf),
            "Visa beställningen" if signed_company else "Betala beställningen"),
        "catering_confirmed": (
            f"Din catering är bekräftad - {name}",
            f"Din cateringbeställning {when} är bekräftad. Totalt {total} inkl. moms."
            + (" Fakturan har skickats till din e-post." if signed_company else " Kvittot har skickats till din e-post."),
            "Visa beställningen"),
        "catering_cancelled": (
            f"Din catering är avbokad - {name}",
            "Tyvärr har restaurangen behövt avboka din cateringbeställning."
            + (f" Meddelande: {item.get('cancelReason')}" if item.get("cancelReason") else "")
            + _REFUND_EMAIL.get(item.get("refundNote"), "") + " Kontakta restaurangen om du har frågor.",
            None),
        "catering_refunded": (
            f"Återbetalning för din catering - {name}",
            _refunded_lead(item, name),
            "Visa beställningen"),
        "catering_expired": (
            (f"Din cateringoffert - {name}",
             f"Restaurangen hann inte signera offerten för catering {when}. Inget är bokat och du betalar inget. "
             "Kontakta restaurangen om du vill ha en ny offert.",
             None) if _expired_what(item) == "countersign" else
            (f"Din cateringförfrågan har gått ut - {name}",
             "Förfrågan eller offerten gick ut innan den blev klar. Skicka gärna en ny förfrågan om du "
             "fortfarande vill beställa catering.",
             None)),
    }
    subject, lead, button = texts[kind]
    return _render(subject, f"Hej {_first(item)}!".replace("Hej !", "Hej!"), lead, link if button else None,
                   button, tenant_row, location, footer=f"Du får det här mejlet för att du har kontaktat {name} "
                   "om catering.")


def _offer_version(item):
    """The version a catering_offer_sent notice is about (1 when not given)."""
    try:
        return int((item.get("notice") or {}).get("version") or 1)
    except (TypeError, ValueError):
        return 1


def _customer_did(item):
    """"godkänt" when the guest accepted without BankID (simple acceptance), else "signerat"."""
    customer = ((item.get("signing") or {}).get("signatures") or {}).get("customer") or {}
    return "godkänt" if customer.get("method") == "simple_acceptance" else "signerat"


def _revised(item):
    """An earlier version reached the guest (notice.revised, set by
    catering.offer_sent_notice), not merely version > 1."""
    return bool((item.get("notice") or {}).get("revised"))


def _revised_lead(item, name):
    """Opening sentences for a revised offer ("" for the guest's first offer)."""
    if not _revised(item):
        return ""
    lead = f"{name} har ändrat offerten (version {_offer_version(item)}). "
    if (item.get("notice") or {}).get("resign"):
        lead += "Din tidigare signatur gäller inte längre, signera den nya versionen. "
    return lead


def _last_day(item):
    return bool((item.get("notice") or {}).get("lastDay"))


def _expired_what(item):
    return (item.get("notice") or {}).get("what")


def _guest_signed(item, company, cf):
    if cf and company:
        return ("Tack! Både du och restaurangen har signerat och avtalet är bindande. Fakturan ska vara betald "
                f"senast {_invoice_due(item)}. Den skickas till din e-post. Den signerade offerten kan du ladda "
                "ner via länken nedan.")
    if cf:
        return ("Tack! Både du och restaurangen har signerat och avtalet är bindande. Sista steget är "
                "betalningen. Betala via länken nedan så är beställningen bekräftad.")
    if company:
        return (f"Tack! Offerten är {_signed_how(item)} av er och restaurangen och avtalet är bindande. Fakturan "
                "skickas till dig via e-post från restaurangens betalsystem (Stripe). Den signerade offerten "
                "kan du ladda ner via länken nedan.")
    return (f"Tack! Offerten är {_signed_how(item)} av dig och restaurangen och avtalet är bindande. Sista "
            "steget är betalningen - betala via länken nedan så är beställningen bekräftad. Där kan du också "
            "ladda ner den signerade offerten.")


def guest_sms(kind, item, tenant_row, location, link):
    name = restaurant_name(tenant_row, location)
    texts = {
        "catering_offer_sent": (
            f"{name}: Din cateringoffert ({_when(item)}, {_total(item)}) är uppdaterad (version "
            f"{_offer_version(item)})."
            + (" Din tidigare signatur gäller inte längre." if (item.get("notice") or {}).get("resign") else "")
            + f" Signera med BankID via Booqy: {link}"
            if _revised(item) else
            f"{name}: Din cateringoffert ({_when(item)}, {_total(item)}) är klar. Signera med BankID via Booqy: {link}"),
        "catering_sign_reminder": f"{name}: Påminnelse - din cateringoffert ({_when(item)}) väntar på din "
                                  f"signatur: {link}",
        "catering_declined": f"{name}: Tyvärr kan vi inte ta emot din cateringbeställning {_when(item)}. "
                             "Se mejlet för mer information.",
        "catering_cancelled": f"{name}: Tyvärr har vi behövt avboka din catering {_when(item)}. "
                              + _REFUND_SMS.get(item.get("refundNote"), "") + "Se mejlet.",
        "catering_refunded": _refunded_sms(item, name),
    }
    return texts[kind]


def _refunded_sms(item, name):
    notice = item.get("notice") or {}
    verb = "betalar" if notice.get("manual") else "har betalat"
    return f"{name}: Vi {verb} tillbaka {money(notice.get('amount') or 0)} för din catering {_when(item)}. Se mejlet."


def owner_email(kind, item, tenant_row, location, admin_link):
    name = restaurant_name(tenant_row, location)
    who, when, total = _who(item), _when(item), _total(item)
    texts = {
        "catering_request_received": (
            f"Ny cateringförfrågan {item.get('deliveryDate')} - {who}",
            f"{who} har skickat en cateringförfrågan: {_guests(item)}, {when}, "
            f"{'leverans' if item.get('fulfilment') == 'delivery' else 'avhämtning'}, enligt kalkylen {total}. "
            "Öppna förfrågan för att skicka en offert eller tacka nej."),
        "catering_change_requested": (
            f"Ändringar önskas i cateringofferten - {who}",
            # The guest's own words stay in admin, not in a forwardable e-mail.
            f"{who} vill ändra offerten för {when}. "
            "Läs önskemålen i förfrågan och skicka en ny version."),
        "catering_rejected": (
            f"Cateringofferten avböjdes - {who}",
            f"{who} har avböjt offerten för {when}."
            + (" Anledningen finns i förfrågan i admin." if item.get("rejectReason") else "")),
        "catering_owner_reminder": (
            f"Obesvarad cateringförfrågan - {who}",
            f"Cateringförfrågan från {who} ({_guests(item)}, {when}) väntar fortfarande på en offert. "
            "Den går ut om ni inte svarar."),
        "catering_signed": (
            f"Cateringofferten är {_signed_how(item)} - {who}",
            (f"Avtalet med {who} för catering {when} är bindande. " if customer_first(item) else
             f"{who} har {_signed_how(item)} offerten för {when} ({total}). Avtalet är bindande. ")
            + ("Fakturan skapas och skickas automatiskt." if item.get("customerType") == COMPANY
               else "Gästen betalar nu online; du får besked när betalningen är klar.")),
        "catering_customer_signed": (
            f"Kunden har {_customer_did(item)}, signera nu - {who}",
            f"{who} har {_customer_did(item)} offerten för catering {when}, totalt {total} inkl. moms. Signera med BankID i "
            f"Booqy senast {_countersign_by(item)}. Avtalet blir bindande när ni har signerat."),
        "catering_countersign_reminder": (
            (f"Sista dagen: signera cateringofferten - {who}",
             f"Kunden har signerat offerten för catering {when}. I dag är sista dagen att signera, annars går "
             "den ut.") if _last_day(item) else
            (f"Påminnelse: signera cateringofferten - {who}",
             f"Kunden har signerat offerten för catering {when}. Signera senast {_countersign_by(item)}, annars "
             "går den ut.")),
        "catering_confirmed": (
            f"Catering bekräftad {item.get('deliveryDate')} - {who}",
            f"Cateringen {when} för {who} är bekräftad ({total}). "
            + ("Fakturan är skickad." if item.get("customerType") == COMPANY else "Betalningen är klar.")),
        "catering_expired": (
            (f"Cateringofferten gick ut - {who}",
             f"Offerten för {when} från {who} gick ut: kunden hade signerat men ni signerade inte i tid. "
             "Inget är bokat.") if _expired_what(item) == "countersign" else
            (f"Cateringförfrågan gick ut - {who}",
             f"Förfrågan/offerten för {when} från {who} gick ut utan att bli klar.")),
    }
    subject, lead = texts[kind]
    button = "Signera i Booqy" if kind in ("catering_customer_signed", "catering_countersign_reminder") \
        else "Öppna i admin"
    return _render(subject, "Hej!", lead, admin_link, button, tenant_row, location,
                   footer=f"Skickat från {name}s bokningssystem.")


def owner_sms(kind, item, tenant_row, location, admin_link):
    who, when = _who(item), _when(item)
    texts = {
        "catering_request_received": f"Ny cateringförfrågan från {who} ({when}). Öppna: {admin_link}",
        "catering_change_requested": f"{who} vill ändra cateringofferten ({when}). Öppna: {admin_link}",
        "catering_rejected": f"{who} avböjde cateringofferten ({when}). {admin_link}",
        "catering_signed": (f"Booqy: avtalet med {who} för catering {when} ({_total(item)}) är signerat av båda "
                            f"och bindande: {admin_link}" if customer_first(item) else
                            f"{who} har {'godkänt' if _signed_how(item) == 'godkänd' else 'signerat'} "
                            f"cateringofferten ({when}, {_total(item)}). {admin_link}"),
        "catering_owner_reminder": f"Påminnelse: cateringförfrågan från {who} ({when}) är obesvarad. {admin_link}",
        "catering_customer_signed": f"Booqy: {who} har {_customer_did(item)} cateringofferten för {when}. Signera senast "
                                    f"{_countersign_by(item)}: {admin_link}",
        "catering_countersign_reminder": (f"Booqy: i dag är sista dagen att signera cateringofferten för {when}: "
                                          f"{admin_link}" if _last_day(item) else
                                          f"Booqy: påminnelse, signera cateringofferten för {when} senast "
                                          f"{_countersign_by(item)}: {admin_link}"),
    }
    return texts[kind]


def _render(subject, hello, lead, link, button, tenant_row, location, *, footer):
    name = restaurant_name(tenant_row, location)
    contact = contact_line(tenant_row, location)
    text = [hello, "", lead]
    if link and button:
        text += ["", f"{button}:", link]
    if contact:
        text += ["", f"Frågor? Kontakta {name}: {contact}"]
    text += ["", footer]
    e = html.escape
    color = _brand_color(tenant_row)
    button_html = (
        f'<p style="margin:24px 0 8px"><a href="{e(link, quote=True)}" style="background:{color};color:#fdfaf6;'
        f'text-decoration:none;padding:12px 22px;border-radius:6px;display:inline-block;font-weight:600">'
        f'{e(button)}</a></p>' if link and button else "")
    html_body = (
        '<!doctype html><html><body style="margin:0;background:#f4f2ee">'
        '<div style="max-width:560px;margin:0 auto;padding:32px 20px;'
        'font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;font-size:15px;line-height:1.5">'
        f'<div style="background:#fdfaf6;border-radius:10px;padding:28px;border-top:4px solid {color}">'
        f'<h1 style="margin:0 0 4px;font-size:20px;color:#1a1a1a">{e(name)}</h1>'
        f'<p style="margin:16px 0 4px">{e(hello)}</p><p style="margin:0 0 8px">{e(lead)}</p>{button_html}'
        + (f'<p style="margin:24px 0 0;color:#6b6b6b">Frågor? Kontakta {e(name)}: {e(contact)}</p>' if contact else "")
        + f'</div><p style="margin:16px 4px 0;color:#8a8a8a;font-size:12px">{e(footer)}</p></div></body></html>'
    )
    return subject, "\n".join(text), html_body
