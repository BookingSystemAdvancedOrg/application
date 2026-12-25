# Food orders

Guests order food online for pickup:

| Mode | Where the guest is | How they get the food |
|---|---|---|
| `pickup` | not at the restaurant - the restaurant's site, `/bestall` | collects at the counter when the "ready" SMS arrives |

Payment is always online with Stripe Checkout on the restaurant's own
connected account (direct charge, like the card guarantee): the guest pays
at once, and only a paid order reaches the kitchen, the printer and the
kitchen display. Each dish can be ordered 1-20 times; an order has at most
30 lines.

**No ordering at the table (owner decision 2026-11-17).** Ordering and
paying with a QR code at the table needs a certified register, so it is
off. A guest at the restaurant orders and pays at the counter in the
restaurant's own till; a guest with a booking arrives and pays there too.
- `POST /order` with `mode: "table"` or a `tableCode`, and
  `GET /locations/{id}/ordering?table=...`, answer **410
  `table_ordering_off`** with `message` "Beställ och betala i kassan i
  restaurangen." Guest sites send `/bestall?bord=<code>` (an old printed
  sticker) to a page that says the same, with links to the menu and booking.
- The table-codes routes (`.../orders/table-codes[/...]`) answer 410 too;
  `shared/table_qr.py` is gone. The `TABLEQR#...` items stay in the order
  table untouched, so the feature can return through a certified register.
- The ordering policy has no `table` option: a stored or sent `table` flag
  is accepted and ignored.
- Orders placed at a table before that keep `mode: "table"`, `tableId` and
  `tableLabel`: the order card, kitchen display, printed tickets, guest
  status page, SMS ("Serveras till bord 5"), refunds and Statistik ("Vid
  bordet") still show and handle them.

## Payment methods

Every guest checkout (orders, private catering, gift cards, event
tickets) offers ONLY card (Visa, Mastercard; Apple Pay and Google Pay ride
on it), Swish and Klarna (owner 2026-11-24), and of those what the
restaurant's connected account has activated, for SEK, on that device and
for that amount. Amazon Pay, Link, PayPal or any other method the account
turns on never shows (shared/payment_methods.py `checkout_session`,
`payment_intent`):

| Method | How it shows | Settles | Refund |
|---|---|---|---|
| Card (Visa, Mastercard) | card form | at once | back to the card, 5-10 bank days |
| Apple Pay, Google Pay | wallet button on a device that has one (the site's host must be registered on the account: shared/payment_domains.py) | at once | as card |
| Swish | redirect to the app on a phone, QR code on a computer; 3 kr - 150 000 kr | at once | asynchronous, usually minutes; can fail (below) |
| Klarna | redirect to Klarna; pay later, pay now or installments, up to 150 000 kr | when Klarna approves | via Klarna, up to 180 days |

How, at the pinned `STRIPE_API_VERSION` (2026-07-29.dahlia):

- **PaymentIntents** (gift cards, tickets): `allowed_payment_method_types
  [card, swish, klarna]`, a filter: Stripe keeps those the account can take
  and lists them in the answer's `payment_method_types`; an inactive Swish
  or Klarna is dropped, never an error.
- **Checkout Sessions** (orders, catering): that filter only exists from
  2026-09-30.endive (used from there on). Until then dynamic payment
  methods with `excluded_payment_method_types` (every type in the dahlia
  enum except card, Swish and Klarna: Amazon Pay, PayPal, Revolut Pay,
  MobilePay, Bizum, Satispay and the rest), then the session's
  `payment_method_types` is checked: a type the enum does not name (Wero,
  SeQura, one Stripe adds later) replaces the session with one whose
  `payment_method_types` is the allowed part of what Stripe offered (so
  activated, never refused; key `<key>-only`). The first session is never
  handed out and expires on its own (its webhook does not match the stored
  session id).
- Not `payment_method_types [card, swish, klarna]` directly: Stripe refuses
  the whole session when one is not activated. A 400 on the filter or
  exclusion parameter falls back to dynamic methods plus the same check.

The answer to the site carries `methods` (`["card", "swish", "klarna"]`,
the allowed ones this session or intent offers; absent when Stripe did not
say) so the site names only those.

Stripe Link is off (`wallet_options.link.display = never` on Checkout, not
in the allowed set on PaymentIntents: its SMS code goes to the Link
account's phone, not the guest's). PayPal is not offered: Stripe does not
support it for direct charges on Connect.

Card, Swish and Klarna are meant to be on for every restaurant's account
(owner 2026-11-24). Booqy does not request Swish or Klarna through the API:
the onboarding workflow requests `card_payments` only (a capability Stripe
refuses would fail the whole account create), and the guest Lambdas' Stripe
key stays read only on accounts. Instead the platform's payment method
settings for connected accounts (Stripe Dashboard, Settings, Connect,
Payment methods, "For your connected accounts": card, Apple Pay, Google
Pay, Swish and Klarna "On by default"; Dashboard only, no API) make Stripe
request each capability for every eligible account that has met its
requirements, existing ones included, and for a new account at creation
when it adds no new requirements (docs.stripe.com/connect/payment-methods).
The checkouts use dynamic payment methods, so that setting is needed
anyway. Stripe may still need the restaurant to activate a method or
accept its terms in its own Stripe Dashboard (Swish's terms, with their
factoring addendum), and leaves a method out for an ineligible account
(business category, Klarna's rules, B2B); until a method is active the
checkout simply leaves it out. A restaurant with the full Dashboard can
also switch a method off for its account. Admin's Betalningar card lists
each method's status from the account's capabilities (`GET /tenant`
`stripe.paymentMethods`, kept current by `account.updated` in
platform-stripe-webhook); the steps are in infrastructure
docs/PLATFORM-SETUP.md and docs/TENANT-ONBOARDING.md.

**How it was paid:** when the order is settled, the PaymentIntent is read
on the account (`expand latest_charge`) and `paidWith` stored: `{method:
card | apple_pay | google_pay | swish | klarna | other, brand?, last4?}`
(no payer details; paypal, link, amazon_pay, revolut_pay and mobilepay are
still named on a payment from before the allowed set, never "Stripe"). Best effort: without an answer the order still
confirms, without `paidWith` (receipt then says Kort (Stripe)). The
receipt, the refund e-mails ("via Swish, oftast inom några minuter"), the
guest's status page and admin's order card name the method.

**Only paid confirms:** an order is confirmed on `payment_status = paid`
only (checkout.session.completed, or async_payment_succeeded for a method
that settles later); `unpaid` on completed waits.

**A refund that fails** (`refund.failed`, Swish can refuse one after
accepting it): Stripe puts the money back on the restaurant's balance. The
refund stays recorded (the guest is still owed it), the failure is listed
once per refund id in `refundFailed` with a `refund_failed` history entry,
admin tells staff to pay the guest back another way, and the
`order_refund_failed` notice e-mails the restaurant (location e-mail, also
with staff e-mails off: the order may be from another day than the one on
the screen). The guest's status page gets `refundIssue: true` (no amounts)
and says the restaurant pays back another way instead of naming the
method. Stripe drops a failed refund from the charge's `amount_refunded`
while Booqy keeps it (the guest is owed it), so `charge.refunded` adds the
failed amounts back before comparing. The accounting
export books the balance coming back (`refund_failure`) to the OBS account
with the same advice. A Dashboard refund has no order metadata: the
webhook reads the PaymentIntent's.

**Paid by hand:** staff mark it with "Klart" (POST
`.../orders/{orderId}/repaid`, the amount shown: `repayOre`). It is stored as
`refundHandled` {amount, at, by} with a `repaid_by_hand` history entry; the
guest's page gets `refundHandled: true`. If more comes back later, `repayOre`
is that difference.

**A void gift card:** refunding or cancelling an order paid with a gift card
that was voided meanwhile puts nothing back on the card (`giftCard.refundedOre` 0).
`giftCard.unreturnedOre` is what the restaurant pays the guest by hand: the
`order_gift_card_unreturned` notice e-mails the restaurant once, the guest's
messages say the restaurant pays it back, and the status page gets
`refundIssue: true`, never `unreturnedOre`. The page's own `giftCard` is
{last4, debitedOre, refundedOre?}: what the gift card paid of `totalAmount`
(the payment method paid the rest) and what went back to it.

**A payment the guest left** (a cancelled Swish payment): while the
Checkout Session is open, `GET .../order-status/{orderId}` answers
`payment` {clientSecret, stripeAccount, methods?, chargedAmount} so the site
can show the same payment again. Never a second session or order.

## Flow

1. **Open?** `GET /locations/{id}/ordering` - the owner's policy is on, the
   tenant's Stripe account can take charges, ordering isn't paused, and the
   location is open (business hours / special days) with more than
   `lastOrderMinutes` left before closing.
2. **Order:** `POST /order` (payment-intent). Prices, names and VAT come from
   the menu table; the request only names dishes and quantities. A dish that
   is off, outside its schedule or outside its serving periods (its own,
   else its category's) right now (location time, shared/menu.py) answers
   `menu_item_unavailable`. The order is written `pending_payment` with a TTL
   backstop, then the Checkout Session is created. The site sends `embedded: true`: the session is `ui_mode:
   elements` and the answer carries `clientSecret` + `stripeAccount`; the
   site's own "Betala" step shows Stripe's Payment Element (card data stays
   in Stripe's iframes, PCI SAQ A) styled with the site's tokens, and
   confirms it there. Without `embedded` (older sites) the browser goes to
   hosted Checkout at `checkoutUrl`. Same session, events and settling.
3. **Paid:** the site (or Stripe, after a redirect method such as Swish,
   Klarna or a 3-D Secure redirect) opens `/bestallning/<locationId>/<orderId>`. The
   page polls `GET /locations/{id}/order-status/{orderId}` with the status
   token; while pending, get-order asks Stripe itself. The webhook
   (`checkout.session.completed`, `payment_status=paid`) does the same - the
   first one wins (conditional write). Confirming assigns the day's number
   (`COUNTER#<date>`), sets `readyEstimate = now + prepMinutes` and the
   `order_confirmed` notice.
4. **Messages:** the Order table's stream (filtered on a notice) runs the
   notification function:
   - `order_confirmed` - receipt e-mail only (paid)
   - `order_started` - the confirmation SMS when staff press "Påbörja"
     (e-mail when no SMS can be sent). `readyEstimate` is set again from
     that click.
   - `order_ready` - SMS "ready to collect" (pickup only; e-mail when no
     SMS can be sent)
   - `order_cancelled` - e-mail only, with the refund amount. Never an
     SMS: cancellation SMS are for table bookings.
   - `order_refunded` - e-mail only: the owner refunded (part of) the
     order without cancelling it, with the amount and the owner's message.

   Order SMS are short and plain, always one SMS part (max 160
   characters, no link - the link is in the receipt e-mail):

       Roma: Beställning #12 bekräftad. Klar ca 18:40. Adress: Götgatan 1, Stockholm
       Roma: Beställning #12 bekräftad. Serveras till bord 5.   (past table orders)
       Roma: Beställning #12 är klar att hämta. Adress: Götgatan 1, Stockholm
5. **Kitchen:** the admin's Beställningar screen lists the day's paid
   orders. Two clicks: "Påbörja - skicka sms" (`preparing`, the
   confirmation SMS) and "Klar - skicka sms" (`ready`, pickup) / "Klar att
   servera" (past table orders), then `completed`; or `cancelled` (refunds what is left
   of the order). The owner can also refund part or all of it without
   cancelling ("Återbetala", POST `.../orders/{orderId}/refund`, also on
   completed orders): the card part first, the rest back to the gift card.
   paymentStatus `partly_refunded` / `refunded` (both parts back), one key per
   refund and part, rules in `shared/refunds.py`. The guest gets one message
   that names both parts; admin and the status page say the same.

6. **Kitchen printer** (optional, Star CloudPRNT, e.g. mC-Print3 on
   Ethernet): the order table's stream runs `print-jobs`, which puts one
   auto job per paid order in the `print` table (conditional put, so a
   retried record never prints twice) when the location has auto print on.
   The printer polls `POST /print/cloudprnt/{deviceId}` every few seconds,
   fetches the ticket (StarPRNT, rendered from the order at that moment:
   "Köksnota, ej kvitto", no prices, phone on pickup only, notes in bold,
   local time) and confirms it. Errors retry after 15/30/60/120 s, then the
   job is FAILED; a ticket printed on a second attempt says "KAN VARA
   DUBBLETT". A printed order that is cancelled prints "MAKULERAD #N". The
   admin's Beställningar screen shows "Skrivaren svarar inte" / "N
   outskrivna" and "Skriv ut igen"; settings are under Inställningar,
   Skrivare. Printing never runs in the order request path. Who may do
   what: staff with Beställningar add printers, rename them, change their
   kind (Kök, Dryck, Annat) and test print; removing a printer, a new
   secret, the print settings and "Inga skrivare än" are the owner's.
   Booqy operators see each location's printers in Booqy Console
   (customer, Locations) and can add, rename, test print and remove one
   there (audited). A menu category with no "Skickas till" choice goes to
   Dryck when it is the drinks category, its name sounds like drinks
   ("Öl", "Te & kaffe", never "Salladsbar") or the dish is alcohol, else
   to Kök (shared/routing.py; each order line keeps its `categoryName`).

Abandoned checkouts: `checkout.session.expired` (30 min) marks the order
`failed`; the TTL (4 days, past Stripe's 3 days of webhook retries) removes
an order whose webhook never came. A guest erasure treats an unpaid order as
over after 60 minutes.

**Sent again (`requestId`, optional):** the order id is derived from it, so
a POST repeated after a lost answer returns the first answer and never makes
(or debits a gift card for) a second order. Same id with other content, or an
order that failed: 409 `changed_retry`, the site makes a new id (also when the
gift card's answer was lost and its debit given back). While the
first POST is still running (lease `REQ#<orderId>`): 503 `order_in_progress`.

**Back from the payment step (`replacesOrderId`, `replacesOrderToken`):** the
abandoned order's checkout is expired, the order fails and its gift card part
goes back before the new order reserves anything. Already paid: 409
`previous_order_paid`, nothing is released.

**Paid too late:** a payment reported after the order's day is recorded
(`paidLate`, status `confirmed`, so the owner can refund it) but sends no
receipt and no kitchen ticket, has no `readyEstimate`, and logs
`PAID_ORDER_LATE`. Guest and staff views return `paidLate: true`. `GET
.../orders?late=true` lists those of the last 14 days whose money is not all
back with the guest (`lateOpen`); admin shows them on Beställningar and as a
row on Översikt. A paid session
whose order is gone logs `PAID_ORDER_MISSING`. Both are for an alarm; nothing
is refunded by itself.

## Pickup later the same day

`pickupAt` on `POST /order` (optional, UTC). Without it everything is as soon
as possible, as before.

- **Times:** `GET .../ordering` answers `pickupTimes` (shared/orders.py
  `pickup_times`): today only, 15 minute steps, from opening plus
  prepMinutes to the last order, never before now plus prepMinutes, and
  the kitchen never starts during a pause. Offered also while closed or
  paused, so lunch can be ordered in the morning.
- **Checked again on the server:** another time is 409
  `pickup_time_unavailable` (10 minutes' grace for filling in the form). Each
  dish must be served at pickupAt, not now.
- **Promise:** `readyEstimate` is pickupAt when paid and when the kitchen
  presses "Påbörja", so the SMS says it too. Paid or started more than 10
  minutes too late for it: now plus prepMinutes. Paid after the day:
  `paidLate`, as for every order. A pause set after ordering changes nothing.
- **Kitchen:** starts at `kitchenAt` = pickupAt less prepMinutes. Tickets and
  print jobs are made when the order is paid but show and print from then
  (`printAt` on the job), with "HÄMTAS 18:00" on the paper. Started or printed
  by hand earlier: they go at once. Cancelled or finished earlier: nothing
  prints. Waiting prints follow when the printers, stations or auto print
  change (`printing.reroute_waiting`).
- **Statistics:** counted at the pickup hour; the kitchen's time runs from
  kitchenAt (or an earlier start).

## Orders per pickup time

The owner's `ordering.maxPerSlot` (absent = no limit): the most orders in the
same 15 minutes.

- **Slot:** `slotAt` on the order: `pickupAt`, or now plus prepMinutes, down to
  the quarter. `SLOTS#<date>` has one number per slot.
- **Counted** in the transaction that writes the order, with the limit as its
  condition: of two guests after the last place one gets it, the other 409
  `pickup_time_unavailable`. Counted without a limit too, so one that is
  turned on mid-service is right at once.
- **Given back** in the transaction that makes the order `failed` (declined,
  expired or replaced checkout) or `cancelled`: once, whoever comes first.
- **Offered:** `GET .../ordering` leaves full times out of `pickupTimes`. As
  soon as possible is full: `open: false`, `reason: full`, and the site offers
  the first free time, as during a pause.

## Record

`PK LOCATION#<locationId>`:

| SK | What |
|---|---|
| `ORDER#<date>#<orderId>` | the order |
| `OID#<orderId>` | pointer to the date (status page, webhook) |
| `COUNTER#<date>` | `lastNumber` - the day's order numbers |
| `SLOTS#<date>` | orders per pickup time, an attribute per slot (UTC); TTL 7 days after it |
| `REQ#<orderId>` | the lease of a POST with `requestId` (TTL 1 day, no guest data) |

Order attributes: `orderId, tenantId, locationId, date, timezone, mode,
tableId, tableLabel, lines[{menuItemId, name, unitPrice, quantity, total,
vatRate, category, categoryName}], totalAmount, vat[{rate, gross, net, vat}], currency,
customerName, customerPhone, customerEmail, notes, language, prepMinutes,
status, paymentStatus, number, stripeAccountId, checkoutSessionId,
paymentIntentId, refund, refundHandled, giftCard, pickupAt, slotAt, readyEstimate, confirmedAt, readyAt, completedAt,
cancelledAt, notice, history, version, ttl (pending only)`. Amounts are öre.

## VAT

| What | Rate |
|---|---|
| Alcohol (menu item `alcohol: true`) - past table orders only | 25 % |
| Food and soft drinks served at the table (past table orders) | 12 % |
| Takeaway food and soft drinks, 2026-04-01 - 2027-12-31 | 6 % |
| Takeaway food and soft drinks, otherwise | 12 % |

Alcohol can't be ordered for pickup (a restaurant may serve alcohol, not
sell it to take away), so with table ordering off it can't be ordered
online at all (`alcohol_not_for_pickup`). Whether a restaurant needs a certified cash register
(kassaregister) for these sales is the restaurant's matter with its
accountant; the receipt shows seller, org.nr, lines, VAT per rate and total.

## Security

- Public routes: prices never from the client; bot check (AWS WAF) + per-IP and
  per-contact limits on `POST /order` (10 per IP per 10 minutes); the status page
  needs the HMAC token.
- Webhook: Stripe signature; metadata + connected account + session id +
  amount must all match the order.
- Staff routes: tenant from the JWT, staff limited to their location, status
  writes conditional on the status the screen showed.
