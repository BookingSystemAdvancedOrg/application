"""catering-document

TRIGGER:
    Lambda invoke (RequestResponse) from catering-offer only; no API route.
    {"tenantId", "requestId", "version", "document": <offer_document>,
     "restaurant": {"name", "address", "phone", "email"}}

PURPOSE:
    Renders one offer version as a PDF (WeasyPrint, PDF/A-3b) in Swedish:
    seller and customer, delivery, the lines, totals with the VAT, the
    dates, terms, and that both parties sign it. The customer signs this
    PDF, so a v2 document (priceView "totals", every version locked since
    catering v2) never prints a per-dish price: dishes with portions, the
    fee lines, "Pris exkl. moms", "Moms" and "Totalt inkl. moms", and the
    three dates in a "Datum" block (Leverans, Sista dag att signera,
    Fakturan ska vara betald senast / Betalning). Older documents render
    as they were signed (unit prices, "Giltig till och med"). Writes
    it to <tenantId>/offers/<requestId>/v<NNNN>.pdf, tagged retention=offer
    (the bucket's lifecycle expires unsigned offers after 13 months; a signed
    one is copied to signed/ with its lock by shared/catering_signing.py).
    Answers {"key", "versionId", "sha256", "size", "pdf": base64}: the SHA-256
    of these exact bytes (that S3 version) is what the parties sign.

    {"mode": "signed_appendix", "requestId", "pdf": base64 of the signed offer,
     "appendix": {"offerVersion", "pdfSha256", "signatures": [{"role", "name",
     "method", "signedAt", "bankidOrderRef"?}]}}
        (shared/catering_signing.py, once the contract is binding): the signed offer's
        pages unchanged plus one "Signaturer" page (who signed, when, how, the
        document hash and BankID's orderRef; never a personal number, the guest
        is served this PDF and the evidence holds the identity). Stores nothing; answers
        {"appendix": true, "pdf": base64, "sha256"}.

ENV_VARS:
    ENVIRONMENT, CATERING_DOCUMENTS_BUCKET_NAME

AWS RESOURCE ACCESS:
    S3 catering-documents: PutObject, PutObjectTagging on */offers/*
"""

import base64
import hashlib
import html
import json
import logging
import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

_MONTHS = ("januari", "februari", "mars", "april", "maj", "juni", "juli", "augusti", "september", "oktober",
           "november", "december")


def money(ore):
    text = f"{int(ore) / 100:,.2f}".replace(",", " ").replace(".", ",")
    return (text[:-3] if text.endswith(",00") else text) + " kr"


def day(value):
    try:
        d = date.fromisoformat(str(value))
    except ValueError:
        return html.escape(str(value or ""))
    return f"{d.day} {_MONTHS[d.month - 1]} {d.year}"


def _e(value):
    return html.escape(str(value or ""))


_SHORT_MONTHS = ("jan", "feb", "mar", "apr", "maj", "jun", "jul", "aug", "sep", "okt", "nov", "dec")
_WEEKDAYS = ("mån", "tis", "ons", "tors", "fre", "lör", "sön")


def short_day(value, weekday=False):
    """2026-12-20 -> 20 dec 2026 (weekday: fre 20 dec 2026)."""
    try:
        d = date.fromisoformat(str(value))
    except ValueError:
        return html.escape(str(value or ""))
    text = f"{d.day} {_SHORT_MONTHS[d.month - 1]} {d.year}"
    return f"{_WEEKDAYS[d.weekday()]} {text}" if weekday else text


PAGE_CSS = "@page { size: A4; margin: 22mm 18mm 20mm; }\n"
# The offer counts its pages; the signature appendix is one more page of the same PDF and does not.
PAGE_NUMBER_CSS = """@page { @bottom-right { content: "Sida " counter(page) " av " counter(pages);
  font-size: 8pt; color: #6b625c; } }
"""
BASE_CSS = """
body { font-family: "DejaVu Sans", sans-serif; font-size: 9.5pt; color: #1d1a18; line-height: 1.45; }
h1 { font-size: 20pt; margin: 0 0 2mm; color: #350001; letter-spacing: -0.01em; }
h2 { font-size: 11pt; margin: 8mm 0 2mm; color: #350001; }
.muted { color: #6b625c; }
.parties { display: flex; gap: 10mm; margin-top: 6mm; }
.parties div { flex: 1; border-top: 0.6pt solid #b9aea6; padding-top: 2mm; }
table { width: 100%; border-collapse: collapse; margin-top: 2mm; }
th { text-align: left; font-size: 8pt; text-transform: uppercase; letter-spacing: 0.04em; color: #6b625c;
  border-bottom: 0.6pt solid #b9aea6; padding: 1.5mm 0; }
td { padding: 1.6mm 0; border-bottom: 0.3pt solid #e4ddd6; vertical-align: top; }
.num { text-align: right; white-space: nowrap; }
.total td { border-bottom: 0; font-weight: bold; font-size: 11pt; padding-top: 3mm; }
.box { border: 0.6pt solid #b9aea6; padding: 3mm 4mm; margin-top: 4mm; }
.sign { display: flex; gap: 10mm; margin-top: 10mm; }
.sign div { flex: 1; border-top: 0.6pt solid #1d1a18; padding-top: 2mm; font-size: 8.5pt; }
.dates { display: flex; gap: 6mm; margin-top: 2mm; }
.dates div { flex: 1; border: 0.6pt solid #b9aea6; padding: 2.5mm 3mm; }
.dates strong { display: block; font-size: 8pt; text-transform: uppercase; letter-spacing: 0.04em; color: #6b625c; }
"""
CSS = PAGE_CSS + PAGE_NUMBER_CSS + BASE_CSS


def render_html(doc, restaurant):
    if doc.get("priceView") == "totals":
        return render_v2(doc, restaurant)
    seller, customer, delivery = doc.get("seller") or {}, doc.get("customer") or {}, doc.get("delivery") or {}
    totals = doc.get("totals") or {}
    rate = doc.get("vatRate")
    who = _e(customer.get("companyName") or customer.get("name"))
    if customer.get("companyName"):
        who += f"<br>Org.nr {_e(customer.get('orgNumber'))}<br>Kontakt: {_e(customer.get('name'))}"
    signatory = doc.get("signatory")
    if signatory:
        who += f"<br>Signerar: {_e(signatory.get('name'))}, {_e(signatory.get('role'))}"
    address = delivery.get("address") or {}
    where = (f"Leverans till {_e(address.get('street'))}, {_e(address.get('postalCode'))} {_e(address.get('city'))}"
             if delivery.get("fulfilment") == "delivery" else f"Avhämtning hos {_e(restaurant.get('address'))}")
    rows = "".join(
        f"<tr><td>{_e(line['name'])}</td><td class='num'>{int(line['quantity'])}</td>"
        f"<td class='num'>{money(line['unitPrice'])}</td>"
        f"<td class='num'>{int(line['vatRate']) if line.get('vatRate') is not None else ''}"
        f"{' %' if line.get('vatRate') is not None else ''}</td>"
        f"<td class='num'>{money(int(line['unitPrice']) * int(line['quantity']))}</td></tr>"
        for line in doc.get("lines") or [])
    extra = ""
    if int(totals.get("discount") or 0):
        extra += f"<tr><td colspan='4'>Rabatt</td><td class='num'>-{money(totals['discount'])}</td></tr>"
    if int(totals.get("deliveryFee") or 0):
        extra += f"<tr><td colspan='4'>Leverans</td><td class='num'>{money(totals['deliveryFee'])}</td></tr>"
    if int(doc.get("cleaningFee") or 0):
        extra += (f"<tr><td colspan='4'>Rengöring av utrustning</td>"
                  f"<td class='num'>{money(doc['cleaningFee'])}</td></tr>")
    equipment = ""
    if doc.get("equipmentReturn") == "cleaned":
        equipment = "Disk och utrustning lämnas tillbaka rengjord."
    elif doc.get("equipmentReturn") == "not_cleaned":
        equipment = ("Disk och utrustning lämnas tillbaka utan rengöring"
                     + (" (rengöringsavgift enligt nedan)." if int(doc.get("cleaningFee") or 0) else "."))
    vat_text = f"varav moms {rate} %" if rate is not None else "varav moms"
    service = ""
    if doc.get("serviceIncluded") is not None:
        service = ("Servering ingår." if doc["serviceIncluded"] else "Mat utan servering.")
    # Companies always get an invoice; 0 days is sent due in 1 (Stripe's minimum, shared/catering_stripe.py).
    terms_days = max(1, int(doc.get("paymentTermsDays") or 0))
    payment = (f"Faktura, {terms_days} {'dag' if terms_days == 1 else 'dagar'} netto."
               if customer.get("type") == "company" or doc.get("paymentTermsDays")
               else "Betalas med kort eller Swish efter signering.")
    message = f"<div class='box'>{_e(doc.get('message'))}</div>" if doc.get("message") else ""
    terms = (f"<h2>Villkor</h2><p>{_e(doc.get('terms')).replace(chr(10), '<br>')}</p>" if doc.get("terms") else "")
    return f"""<!doctype html><html lang="sv"><head><meta charset="utf-8">
<title>Offert catering v{int(doc['version'])}</title><style>{CSS}</style></head><body>
<h1>Offert catering</h1>
<p class="muted">Version {int(doc['version'])} · Giltig till och med {day(doc.get('validUntil'))}</p>
<div class="parties">
  <div><strong>Säljare</strong><br>{_e(seller.get('name'))}<br>Org.nr {_e(seller.get('orgNumber'))}<br>
    {_e(seller.get('location'))}<br>{_e(restaurant.get('address'))}<br>{_e(restaurant.get('phone'))}
    {('<br>' + _e(restaurant.get('email'))) if restaurant.get('email') else ''}</div>
  <div><strong>Kund</strong><br>{who}<br>{_e(customer.get('email'))}</div>
</div>
<h2>Leverans</h2>
<p>{day(delivery.get('date'))} kl {_e(delivery.get('time'))}. {where}.
{f"Antal gäster: {int(doc['guests'])}." if doc.get('guests') else ''} {service} {equipment}</p>
<h2>Innehåll</h2>
<table><thead><tr><th>Beskrivning</th><th class="num">Antal</th><th class="num">À-pris</th>
<th class="num">Moms</th><th class="num">Summa</th></tr></thead>
<tbody>{rows}{extra}
<tr class="total"><td colspan="4">Totalt inkl. moms</td><td class="num">{money(totals.get('total') or 0)}</td></tr>
<tr><td colspan="4" class="muted">{vat_text}</td><td class="num muted">{money(totals.get('vat') or 0)}</td></tr>
</tbody></table>
<p class="muted">Alla priser i svenska kronor inklusive moms. {payment}</p>
{message}{terms}
<h2>Godkännande</h2>
<p>Signeras med BankID via Booqy. Avtalet blir bindande när både restaurangen och kunden har signerat den här versionen av offerten.
Restaurangen signerar först. Ändras offerten efter att den skickats skapas en ny version och tidigare
signaturer gäller inte.</p>
<div class="sign"><div>Restaurangen<br>{_e(seller.get('name'))}</div><div>Kunden<br>{who}</div></div>
<p class="muted" style="margin-top:8mm">Förfrågan {_e(doc.get('requestId'))}</p>
</body></html>"""


def _parties(doc, restaurant):
    seller, customer = doc.get("seller") or {}, doc.get("customer") or {}
    who = _e(customer.get("companyName") or customer.get("name"))
    if customer.get("companyName"):
        who += f"<br>Org.nr {_e(customer.get('orgNumber'))}<br>Kontakt: {_e(customer.get('name'))}"
    signatory = doc.get("signatory")
    if signatory:
        who += f"<br>Signerar: {_e(signatory.get('name'))}, {_e(signatory.get('role'))}"
    return seller, customer, who


def render_v2(doc, restaurant):
    """Catering v2: totals only (D4), the three dates (D2), who signs first (D3)."""
    seller, customer, who = _parties(doc, restaurant)
    delivery, totals = doc.get("delivery") or {}, doc.get("totals") or {}
    rate = doc.get("vatRate")
    company = customer.get("type") == "company"
    address = delivery.get("address") or {}
    # "Leverans" is only the date and time (Datum); the place and the fee have their own names (D2).
    if delivery.get("fulfilment") == "delivery":
        place_heading = "Leveransadress"
        place = f"{_e(address.get('street'))}, {_e(address.get('postalCode'))} {_e(address.get('city'))}"
    else:
        place_heading, place = "Hämtas hos", _e(restaurant.get("address") or seller.get("location"))
    unit = {"package": " gäster", "custom": ""}
    rows = "".join(
        f"<tr><td>{_e(line['name'])}</td><td class='num'>"
        f"{int(line['quantity'])}{unit.get(line.get('kind'), ' portioner')}</td></tr>"
        for line in doc.get("lines") or [])
    fees = ""
    if int(totals.get("deliveryFee") or 0):
        fees += f"<tr><td>Leveransavgift</td><td class='num'>{money(totals['deliveryFee'])}</td></tr>"
    cleaning = int(doc.get("cleaningFee") or 0)
    if cleaning:
        label = "Rengöringsavgift"
        if doc.get("cleaningTrays") is not None:
            label = (f"Rengöringsavgift om utrustningen lämnas tillbaka orengjord: {int(doc['cleaningTrays'])} bleck "
                     f"x {money(doc.get('cleaningFeePerTray') or 0)}")
        fees += f"<tr><td>{_e(label)}</td><td class='num'>{money(cleaning)}</td></tr>"
    total, vat = int(totals.get("total") or 0), int(totals.get("vat") or 0)
    discount = (f"<p class='muted'>Mängdrabatt {int(doc['discountPercent'])} % på maten ingår.</p>"
                if int(doc.get("discountPercent") or 0) else "")
    equipment = ""
    if doc.get("equipmentReturn") == "cleaned":
        equipment = "Disk och utrustning lämnas tillbaka rengjord."
    elif doc.get("equipmentReturn") == "not_cleaned":
        equipment = "Disk och utrustning lämnas tillbaka utan rengöring."
    service = ""
    if doc.get("serviceIncluded") is not None:
        service = "Servering ingår." if doc["serviceIncluded"] else "Mat utan servering."
    third = (f"<div><strong>Fakturan ska vara betald senast</strong>{short_day(doc.get('invoiceDueDate'))}</div>"
             if company and doc.get("invoiceDueDate") else
             "<div><strong>Betalning</strong>Online när båda har signerat</div>")
    dates = (f"<div class='dates'><div><strong>Leverans</strong>{short_day(delivery.get('date'), weekday=True)} "
             f"kl {_e(delivery.get('time'))}</div>"
             f"<div><strong>Sista dag att signera</strong>{short_day(doc.get('signingDeadline') or doc.get('validUntil'))}"
             f"</div>{third}</div>")
    payment = ("Betalas mot faktura." if company else "Betalas online med kort, Swish eller Klarna när båda har signerat.")
    customer_first = doc.get("signOrder") == "customer_first"
    if customer_first:
        order_text = "Kunden signerar först. Sedan signerar restaurangen. Avtalet är bindande när båda har signerat."
        blocks = f"<div>Kunden<br>{who}</div><div>Restaurangen<br>{_e(seller.get('name'))}</div>"
    else:
        order_text = ("Restaurangen signerar först. Sedan signerar kunden. Avtalet är bindande när båda har "
                      "signerat.")
        blocks = f"<div>Restaurangen<br>{_e(seller.get('name'))}</div><div>Kunden<br>{who}</div>"
    message = f"<div class='box'>{_e(doc.get('message'))}</div>" if doc.get("message") else ""
    terms = (f"<h2>Villkor</h2><p>{_e(doc.get('terms')).replace(chr(10), '<br>')}</p>" if doc.get("terms") else "")
    vat_label = f"Moms {rate} %" if rate is not None else "Moms"
    return f"""<!doctype html><html lang="sv"><head><meta charset="utf-8">
<title>Offert catering v{int(doc['version'])}</title><style>{CSS}</style></head><body>
<h1>Offert catering</h1>
<p class="muted">Version {int(doc['version'])}</p>
<div class="parties">
  <div><strong>Säljare</strong><br>{_e(seller.get('name'))}<br>Org.nr {_e(seller.get('orgNumber'))}<br>
    {_e(seller.get('location'))}<br>{_e(restaurant.get('address'))}<br>{_e(restaurant.get('phone'))}
    {('<br>' + _e(restaurant.get('email'))) if restaurant.get('email') else ''}</div>
  <div><strong>Kund</strong><br>{who}<br>{_e(customer.get('email'))}</div>
</div>
<h2>Datum</h2>
{dates}
<h2>{place_heading}</h2>
<p>{place}</p>
<p>{f"Antal gäster: {int(doc['guests'])}." if doc.get('guests') else ''} {service} {equipment}</p>
<h2>Innehåll</h2>
<table><thead><tr><th>Rätt</th><th class="num">Antal</th></tr></thead>
<tbody>{rows}</tbody></table>
<h2>Pris</h2>
<table><thead><tr><th></th><th class="num">Belopp</th></tr></thead>
<tbody>{fees}
<tr><td>Pris exkl. moms</td><td class="num">{money(total - vat)}</td></tr>
<tr><td>{vat_label}</td><td class="num">{money(vat)}</td></tr>
<tr class="total"><td>Totalt inkl. moms</td><td class="num">{money(total)}</td></tr>
</tbody></table>
{discount}
<p class="muted">Alla belopp i svenska kronor. {payment}</p>
{message}{terms}
<h2>Godkännande</h2>
<p>Signeras med BankID via Booqy. {order_text} Ändras offerten efter att den skickats skapas en ny version och tidigare signaturer gäller inte.</p>
<div class="sign">{blocks}</div>
<p class="muted" style="margin-top:8mm">Förfrågan {_e(doc.get('requestId'))}</p>
</body></html>"""


def render_pdf(page_html):
    from weasyprint import HTML  # imported here: the native Pango libraries exist only in the image

    return HTML(string=page_html).write_pdf(pdf_variant="pdf/a-3b")


_ROLE_NAMES = {"customer": "Kund", "restaurant": "Restaurang"}
_METHODS = {"bankid": "BankID via Booqy", "simple_acceptance": "Enkelt godkännande", "simulator": "Simulator (test)"}
_STOCKHOLM = ZoneInfo("Europe/Stockholm")


def _signed_at(value):
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return _e(value)
    if moment.tzinfo is None:
        return _e(value)
    local = moment.astimezone(_STOCKHOLM)
    return f"{local.day} {_MONTHS[local.month - 1]} {local.year} kl. {local:%H:%M:%S} (svensk tid)"


def render_appendix_html(request_id, appendix):
    """The "Signaturer" page appended to the signed offer."""
    rows = ""
    for sig in appendix.get("signatures") or []:
        ref = f"<br>BankID orderRef {_e(sig['bankidOrderRef'])}" if sig.get("bankidOrderRef") else ""
        rows += (f"<tr><td>{_e(_ROLE_NAMES.get(sig.get('role'), sig.get('role')))}</td>"
                 f"<td><strong>{_e(sig.get('name'))}</strong></td>"
                 f"<td>{_e(_METHODS.get(sig.get('method'), sig.get('method')))}{ref}</td>"
                 f"<td>{_signed_at(sig.get('signedAt'))}</td></tr>")
    sigs = appendix.get("signatures") or []
    if sigs and all(sig.get("method") == "bankid" for sig in sigs):
        method_text = "Signeras med BankID via Booqy (IT Hjälparna Nordic AB). Restaurangen är den som lämnar offerten."
    else:
        method_text = "Signeringsmetod anges per part i tabellen ovan. Restaurangen är den som lämnar offerten."
    css = PAGE_CSS + BASE_CSS
    return f"""<!doctype html><html lang="sv"><head><meta charset="utf-8"><style>{css}</style></head><body>
<h1>Signaturer</h1>
<p class="muted">Bilaga till offert {_e(request_id)}, version {_e(appendix.get('offerVersion'))}</p>
<table><thead><tr><th>Part</th><th>Signerad av</th><th>Metod</th><th>Tidpunkt</th></tr></thead>
<tbody>{rows}</tbody></table>
<div class="box">Dokumentets SHA-256 (offerten före denna bilaga, det dokument som signerades):<br>
<span style="font-family: 'DejaVu Sans Mono', monospace; font-size: 8pt">{_e(appendix.get('pdfSha256'))}</span></div>
<p style="margin-top:6mm">{method_text}</p>
<p class="muted">Signaturbevisen (BankID:s signatur och OCSP-svar) sparas låsta hos Booqy
tillsammans med offerten.</p>
</body></html>"""


def merge_pdfs(first, second):
    """`first`'s pages unchanged, then `second`'s."""
    import io  # noqa: PLC0415

    from pypdf import PdfWriter  # noqa: PLC0415 - only this mode needs it

    writer = PdfWriter()
    writer.append(io.BytesIO(first))
    writer.append(io.BytesIO(second))
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def signed_appendix(event):
    request_id = event["requestId"]
    if not (isinstance(request_id, str) and request_id.isalnum()):
        raise ValueError("requestId is required")
    offer = base64.b64decode(event["pdf"])
    page = HTML_RENDER(render_appendix_html(request_id, event.get("appendix") or {}))
    pdf = merge_pdfs(offer, page)
    logger.info(json.dumps({"document": "signed_appendix", "requestId": request_id, "bytes": len(pdf)}))
    return {"appendix": True, "sha256": hashlib.sha256(pdf).hexdigest(), "pdf": base64.b64encode(pdf).decode("ascii")}


def _render_plain(page_html):
    from weasyprint import HTML  # noqa: PLC0415

    return HTML(string=page_html).write_pdf()


HTML_RENDER = _render_plain


def handler(event, context):
    if event.get("mode") == "signed_appendix":
        return signed_appendix(event)
    tenant_id, request_id, version = event["tenantId"], event["requestId"], int(event["version"])
    if not (isinstance(tenant_id, str) and tenant_id and "/" not in tenant_id and isinstance(request_id, str)
            and request_id.isalnum()):
        raise ValueError("tenantId and requestId are required")
    pdf = render_pdf(render_html(event["document"], event.get("restaurant") or {}))
    key = f"{tenant_id}/offers/{request_id}/v{version:04d}.pdf"
    put = boto3.client("s3").put_object(Bucket=os.environ["CATERING_DOCUMENTS_BUCKET_NAME"], Key=key, Body=pdf,
                                        ContentType="application/pdf", ChecksumAlgorithm="SHA256",
                                        Tagging="retention=offer")
    sha = hashlib.sha256(pdf).hexdigest()
    logger.info(json.dumps({"document": "offer", "requestId": request_id, "version": version, "bytes": len(pdf)}))
    # The version id pins exactly these bytes: a later render of the same key never replaces what was signed.
    return {"key": key, "versionId": put.get("VersionId"), "sha256": sha, "size": len(pdf),
            "pdf": base64.b64encode(pdf).decode("ascii")}
