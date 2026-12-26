# Reservations

Guests book a table on the restaurant's booking site; staff manage bookings in
the admin app. Code: `shared/reservations.py` (data, locks, views),
`shared/availability.py` (the availability engine, also behind
`GET /locations/{locationId}/availability`) and four functions.

## Routes

| Route | Auth | Function |
|---|---|---|
| `POST /locations/{l}/reservations` | none (guest) | create-pending-reservation |
| `POST /locations/{l}/reservations/manual` | JWT (staff: phone, walk-in) | create-pending-reservation |
| `POST /locations/{l}/reservations/{r}/guarantee-link` | JWT (staff: send the card link SMS again) | create-pending-reservation |
| `POST /locations/{l}/holds` | none (guest) + bot check | create-pending-reservation |
| `DELETE /locations/{l}/holds/{h}` | none + `X-Manage-Token` | create-pending-reservation |
| `GET /locations/{l}/reservations/{r}/change?date=&partySize=` | none + `X-Manage-Token` | create-pending-reservation |
| `POST /locations/{l}/reservations/{r}/change` | none + `X-Manage-Token` + bot check | create-pending-reservation |
| `POST /locations/{l}/reservations/{r}/change/{h}/confirm` | none + `X-Manage-Token` | create-pending-reservation |
| `DELETE /locations/{l}/reservations/{r}/change/{h}` | none + `X-Manage-Token` | create-pending-reservation |
| `GET /locations/{l}/reservations?date=` | JWT | get-reservation |
| `GET /locations/{l}/reservations/{r}` | JWT | get-reservation |
| `GET /locations/{l}/reservations/{r}/guest` | none + `X-Manage-Token` | get-reservation |
| `POST /locations/{l}/reservations/{r}/cancel` | none + `X-Manage-Token` | cancel-reservation |
| `POST /locations/{l}/reservations/{r}/status` | JWT | mark-arrived |
| `PATCH /locations/{l}/reservations/{r}` | JWT | mark-arrived |

The location is in every path, so the tenant is always resolved by key
(`tenant.for_public` / `tenant.for_jwt`) - no Scan, no GSI. Staff are limited
to their own location.

## Booking flow

1. The guest picks the party size and a date; the site calls
   `/availability?date=&partySize=` and shows each slot's `options` - the
   tables (or restaurant-defined table combinations) that party may book
   online (see "Online table rules").
2. The guest picks a start time and one of the options, passes the bot
   check (AWS WAF, see "Abuse protection") and confirms the table(s):
   `POST .../holds` claims them - same engine, locks and slot rows as a
   booking - for 15 minutes ("Table holds" below). The site counts down.
3. The guest enters name, email, phone (+ notes, language, marketing
   opt-in) and accepts the booking terms. `POST .../reservations` with
   `holdId` (+ the hold's `X-Manage-Token`) turns the hold into the
   booking. The response carries the `manageToken` (the same token); the
   guest's link is `/bokning/{l}/{r}#<token>` - the site sends the token as
   the `X-Manage-Token` header, so it never reaches access logs.
   (`POST .../reservations` without `holdId` still books in one step.)

## Table holds

| | |
|---|---|
| Create | `POST /locations/{l}/holds` `{date, startTime, tableIds, partySize}` -> 201 `{holdId, manageToken, expiresAt, holdMinutes: 15, date, startTime, endTime, tableIds, partySize, cardRequired}`; 409 `table_taken` |
| Let go | `DELETE /locations/{l}/holds/{h}` + `X-Manage-Token` -> 200 `{released}` - idempotent, never cancels a booking |
| Book | `POST .../reservations` with `holdId` -> 201 booking; 409 `hold_expired` after `expiresAt` |

- A hold is a reservation item in status `held` (no guest data,
  `holdOnly`), with `pendingExpiresAt` and a `PENDING#` marker like a
  card-guarantee booking. Its slot rows carry `holdExpiresAt` (epoch).
- **It ends by itself.** Once `holdExpiresAt` passes, availability ignores
  the rows (the tables are free at once) and any new claim may take a row
  over (`attribute_not_exists(PK) OR holdExpiresAt <= :now`). A closed
  browser never keeps tables blocked. reservation-reminders (every 15 min)
  then marks the hold `expired` and deletes the rows it still owns.
- Booking from a hold: no card -> `reserved`, the rows stop expiring. Card
  guarantee -> `pending` on the **same clock** (the card step does not get
  a fresh 20 minutes); confirming after the hold ran out -> 409 `expired`.
- Staff never see holds (`list_day` skips `held` and never-booked holds);
  a staff booking of a held table gets `table_taken` until the hold ends.
- Limits: 8 holds per IP per 15 minutes, API Gateway throttling as for
  bookings, the bot check on the hold and on the booking.

## Manage link

`token = base64url(HMAC-SHA256(key, "reservation-manage|v1|<tenant>|<location>|<reservation>|<linkVersion>"))`
with the platform key in Secrets Manager (`reservations/link-signing-key`,
`shared/manage_link.py`). Nothing is stored: create returns it, the
notification function rebuilds it for confirmations, change notices and
reminders, the guest routes verify it in constant time. Bumping a booking's
`linkVersion` revokes its links; rotating the key revokes all. Bookings from
before signed links keep their `manageTokenHash` and old token.

The link host is the tenant's active domain (`primaryDomain` first); in dev
without one it is `CUSTOMER_SITE_URL` + `?restaurang=<slug>`, in production
without one the message has no link.

## Messages (M3)

A write the guest should hear about sets `notice = {id, type, at}` on the
booking. The Reservation stream forwards INSERT/MODIFY records with a notice
to `notification`, which sends once per notice id (OldImage with the same id
= unrelated write, skipped; older than 24 h = dropped).

| Notice | Set by | Guest | Restaurant |
|---|---|---|---|
| `confirmed` | create (online; staff unless `notifyGuest:false`, walk-ins opt in) | confirmation + link | email for online bookings |
| `changed` | staff move to another date/time (`notifyGuest`) | new time + link | - |
| `changed_by_guest` | the guest's own change (Guest self-change) | new booking + fee sentence + link | email (any source; "Tidigare: ..." line) |
| `card_added` | the card of a `cardNeeded` link is attached | card saved + terms + link (texted whenever the link was) | - |
| `cancelled_by_guest` | guest cancel | receipt | email for online bookings |
| `cancelled_by_restaurant` | staff cancel (`notifyGuest`; never for a booking still `pending`, whose guest had no confirmation) | notice (reason is never sent) | - |
| `reminder` | `reservation-reminders` (every 15 min) | reminder + cancel link | - |

Guests get email when they have an address; SMS too when the tenant turned
`notifications.sms` on (sender = `senderName`), and always for the
confirmation of a booking made with a card link by SMS (`guaranteeLink` on
the item: the link SMS promised it; Nordic numbers only). `notifications.reminderHours`
(default 24, 0 = off) sets the reminder; bookings made or moved to a new time
(`timeChangedAt`) inside that window get none (the guest was just told), and
nothing within 1 h of the start. Reminders go out 09:00-21:00 local time: one
due in the night waits until 09:00, or goes before 21:00 the evening before
when the booking starts before 10:00 (not when the guest was told after that
evening's last run began). A reminder is claimed with one conditional update (`reminderSentAt`),
so overlapping runs never send twice; a move clears it. Restaurant emails go
to the location's email unless `notifications.staffEmails` is false.

Delivery: guest email first - a retryable failure there fails only that
record (ReportBatchItemFailures) before anything was sent; SMS / restaurant
email failures after it are logged, never retried, so nobody gets the same
email twice.

Online limits: party size up to the seats of the chosen tables, up to 6
tables, and the location's optional `maxPartySizeOnline`.

## Data

Reservation table:

| Key | Item |
|---|---|
| `LOCATION#<l>` / `RESERVATION#<date>#<id>` | the booking: times (`bookedFor`/`endsAt` UTC, local `date`/`startTime`/`endTime`, `timezone`), `tableIds`, `tableLabels` (Table names), `seats`, `partySize`, `layoutVersion`, guest fields, `source` (online/phone/walk_in/staff), `status`, `linkVersion` (`manageTokenHash` on older bookings), `notice`, `reminderSentAt`, `timeChangedAt`, `termsAcceptedAt`, `history[]`, `version`, `tenantId`, `ttl`; a phone booking with a card link also `guaranteeLink` {url, page, by, sends, textedAt} (Phone bookings) |
| `LOCATION#<l>` / `RID#<id>` | pointer: id -> `date` (read a booking by id; moves update it) |
| (booking) | also `cardNeeded`, `cardLink` {code, url, sessionId, expiresAt, partySize, sends, textedAt, smsFailed?, smsUnconfirmed?, doneAt?, earlier?}, `cardLinkSends`, `changeHold` {holdId, expiresAt} |
| `LOCATION#<l>` / `REQUEST#<requestId>` | a staff post seen once: `reservationId`, `bodyHash`, `ttl` 24 h (the same post again answers with that booking; another body `409 request_reused`) |
| `LOCATION#<l>` / `RESERVATION#<date>#<hold>` | a change hold (`held`, `changeOf`, `baseVersion`, `claimedTableIds`, `cardRequired`, `appliedAt` once applied) |

Slot Occupancy table:

| Key | Item |
|---|---|
| `LOCATION#<l>` / `SLOT#<date>#<s>-<e>#<table>` | hold per booked table (`reservationId`, `ttl` = end). Exactly the rows availability excludes. Two rows when the booking runs past midnight ("Past midnight"). |
| `LOCATION#<l>` / `LOCK#<date>#<table>` | lock counter (`version`) |

`ttl` on a booking = visit end + `RESERVATION_RETENTION_DAYS` (default 395,
~13 months): guest data is deleted automatically after that.

## Table names

A person never reads or hears a table id: not in emails, SMS, printed
slips, screens, aria-labels, phone agent speech or the tool results the
phone model reads. Ids stay in machine fields only (API JSON, URLs, DOM
data attributes, the GDPR export).

A table is named by its label (`shared/table_names.py`, the same count as
admin `src/shared/tables.ts` tablesFromLayout and the site kit's
labelTables): its own label, else its number 1, 2, 3 over all floors of the
layout version that applies to the slot (floors by level, tables in drawing
order). A label that starts with a digit gets the word ("Bord 3", "Table 3"
in English); an own name ("Bar") is shown as it is.

- `get-availability` gives every slot table a `label` from that slot's own
  `layoutVersion` (also on `unavailable` entries).
- `tableLabels` on a reservation is a snapshot aligned with `tableIds`,
  stamped from the slot's layout version by create-pending-reservation
  (online, staff, walk-in, phone, holds), mark-arrived (a move or a table
  change) and waitlist (offers and seats). It is not refreshed when a later
  layout version renumbers tables.
- A slot after a scheduled layout cutover is named by the pending version
  (its `label` and the booking's `tableLabels`). A client naming a booking
  uses `tableLabels` first, then the booking's `layoutVersion`, and the
  active layout last: the active layout alone gives other numbers (or no
  name for a table that is new in the pending version) until the cutover.
  If the switch is stopped or moved later, the booking keeps the pending
  labels.
- Where the layout is not read (notification, stripe webhook, guest manage
  page), the name comes from `tableLabels`. Bookings made before 2026-11-24
  have no snapshot: the staff email says "Bord: se bokningen i admin".

## Double-booking protection

Create and move: read the tables' lock versions (consistent), then the day's
holds, check availability, and commit in ONE transaction: bump every lock
iff unchanged + put holds (`attribute_not_exists`) + write the booking. Two
writers to the same table and date can never both commit, even with
different start times or durations. The loser gets 409 `table_taken`.

Manual blocks (`block-table`) read and bump the same per-table lock in the
transaction that writes the block, so a block and a booking, move or
extension can never both commit for overlapping times.

## Status

| From | To | Who | Rule |
|---|---|---|---|
| (new) | `reserved` | guest / staff | `pending` first when a card guarantee applies |
| `pending` | `reserved` / `expired` | guest / Stripe / sweep | card confirmed / not within 20 min |
| `reserved` | `arrived` | staff | from 3 h before the start |
| `arrived` | `reserved` | staff | undo, before the end |
| `arrived` | `arrived` + `leftAt` | staff | paid and gone; frees the tables (see "Leaving early") |
| `reserved` | `no_show` | staff | after start + `gracePeriodHours`; frees the tables |
| `no_show` | `arrived` | staff | the guest came late after all |
| `reserved`/`pending` | `cancelled_no_charge` | guest | before the start; frees the tables |
| `reserved`/`pending` | `cancelled_no_charge` | phone assistant | `cancelledBy: "guest"`, before the end; the guest's receipt, no automatic fee |
| `reserved`/`pending` | `cancelled_by_restaurant` | staff | before the end; frees the tables |

Charged outcomes (`cancelled_charged`, `no_show_charged`, ...) are written by
the payment functions (M4). Every change appends `{action, by, at, ...}` to
`history` and bumps `version` (edits are optimistic on it).

## Leaving early

A guest who has paid and left no longer occupies the table, whatever time was
booked. `leftAt` is set on the arrived booking (the status stays `arrived`: it
was a visit) and its holds are released in one transaction
(`shared/departure.py`), so online, phone and drop-in bookings can take the
table for the rest of that time under the usual rules. It happens when the
booking's order is closed (docs/TABLE_ORDERS.md "Paid and gone"), with
"Har gått" on the table or in Bokningar. Restaurants with the "ordering"
feature always go through table-order, which refuses while an order is open
(`mark-arrived` answers status `left` with `409 leave_in_orders` for them);
the others use status `left`. Undo (status
`arrived` again) works while the table is still free, else `409 table_taken`.
A booking whose guest has left cannot be moved, resized or extended
(`409 guest_left`).

## Errors

`400` validation (message), `404` unknown / foreign / wrong token, `409`
`table_taken`, `availability_changed`, `changed_retry` or a transition code
(`too_early`, `grace_period_not_over`, `not_cancellable`, `already_started`,
`not_movable`, ...), `429` `too_many_requests` (online) or `sms_limit` (card
link SMS), `502` `sms_failed` (the card link SMS did not go out), `503`
dependency down (`sms_unavailable` when the card link SMS cannot be sent).

## Card guarantee (M4)

Per location `guarantee` = {enabled, minPartySize, noShowFeePerPerson,
lateCancelFeePerPerson (kr), cancelCutoffHours} - edited with
`PUT /locations/{id}`, shown on the site through `/site-config`
(`locations[].guarantee`, null = no card). It applies only when the
location's (or tenant's) Stripe account can take charges.

| Step | What happens |
|---|---|
| Book (party >= minPartySize) | status `pending`, tables held 20 min, Customer + SetupIntent on the restaurant's account; response `setup.clientSecret` / `stripeAccount`; fees snapshotted (`guarantee`, öre) |
| Card form | Stripe Payment Element confirms the SetupIntent (3-D Secure while present) |
| `POST .../confirm` or webhook `setup_intent.succeeded` | SetupIntent checked with Stripe -> `reserved`, card stored, confirmation sent |
| Not confirmed in 20 min | `reservation-reminders` -> `expired`, tables released (PENDING# marker rows) |
| Guest cancels inside the cutoff | 409 `fee_applies` until `acceptFee: true`; then cancelled + late fee charged -> `cancelled_charged` / `cancelled_charge_failed` |
| Staff marks no-show | tables freed, no-show fee charged (`chargeFee: false` waives) -> `no_show_charged` / `no_show_charge_failed` |
| `POST .../payment {action: charge}` | retry; an interrupted attempt reuses its Stripe idempotency key (never charges twice), a declined one starts a new attempt |
| Stripe does not answer for a fee | `payment.status` stays `pending`; `reservation-reminders` charges it again every 15 min with the same key (found by the FEE# marker row every charge writes before Stripe is asked, removed by the same job), after 23 h it is recorded as failed and the restaurant is told |
| `POST .../payment {action: refund}` | owner only, partial or full; Dashboard refunds arrive via `charge.refunded` |

**Methods:** card (Visa, Mastercard), Apple Pay and Google Pay (wallets
on a card: the SetupIntent stays `payment_method_types: ["card"]`, the
site's host is registered on the account first, shared/payment_domains.py).
Swish is single-use, Klarna's saved methods are for a customer who is
present (on-demand, subscriptions) and PayPal is not offered for direct
charges, so none of them can carry a later no-show or late-cancel fee. The
card that secures the booking is stored as `guaranteeCard` (`{method:
card | apple_pay | google_pay, brand, last4}`, staff view only): from the
SetupIntent with `payment_method` expanded on `POST .../confirm`, from the
PaymentMethod on the webhook (best effort).

Guests get a receipt (`fee_charged` notice), the restaurant an email when a
fee fails (`fee_failed`) or when a refund of one comes back
(`refund.failed`: `fee_refund_failed`, once per refund id in `refundFailed`,
staff view only; `payment.refundedAmount` stays, the guest is still owed it
and the restaurant pays another way). Off-session charges that need 3-D Secure fail as
`authentication_required` - the restaurant settles those with the guest
(a pay-by-link flow is a later addition).

### Changing the party (staff)

`PATCH .../reservations/{r}` with a new `partySize` settles the guarantee
in the same version-guarded write as the party (and tables):

| Booking | Result |
|---|---|
| Card on file | `guarantee` restamped: the stored per-person amounts (else the old totals / old party) times the new party, same currency and cutoff, never the live policy; the same card is charged later with the new amount. Increase and decrease alike, also below minPartySize (no refund logic). |
| Charge already started or done (`payment` set) | 409 `charge_started`, nothing changes. A charge that starts meanwhile loses: 409 `changed_retry`. |
| Pending, snapshot but no card yet | 409 `pending_card`, nothing changes: the guest sees the old amounts on the card page and confirming never restamps. Cancel and rebook, or wait for the card. |
| No card, party grew past minPartySize (reserved, not a walk-in, policy on and Stripe ready) | the change goes through and the guest keeps the table; `cardNeeded` = {since, partySize, noShowFee, lateCancelFee (öre), currency, cutoffHours, per-person kr}. `waiveCard: true` skips it (history `guarantee_waived`), also on its own to clear an existing `cardNeeded`. Falling back under the threshold drops it. |
| Otherwise | nothing about fees |

History `edited` carries previousPartySize/partySize and, with a card,
previousNoShowFee/noShowFee and previousLateCancelFee/lateCancelFee; a new
`cardNeeded` adds a `card_needed` entry. The answer is the booking plus
`partyChange` (docs/openapi.yaml PartyChange, amounts in öre). The guest gets
the `changed` notice (once, also when date/time changed in the same request,
and for a party-only change of a reserved booking) unless `notifyGuest` is
false; its SMS and e-mail add "Avgift vid uteblivet besök: 800 kr." (en:
"No-show fee: 800 kr.") only when the card is on file (a `cardNeeded`
booking has no card, so no fee that could be charged is stated).
A repeated identical PATCH writes nothing and notifies nobody.

A pending booking (card not added yet) keeps the fees the guest is shown on
the card page; a party change is refused (`pending_card`, above).

Every other writer of the booking is version guarded too: a status change
(no-show with its fee, cancel by staff) and the guest's cancel lose to an
edit that committed after they read the booking (409 `changed_retry`), so a
charge or a release never uses a stale amount or stale tables. The guest's
late-cancel consent can carry the amount shown (`fee`, öre): a different
current fee answers 409 `fee_applies` again.

**Card link for `cardNeeded`** (`shared/card_link.py`). A RESERVED booking
(not a walk-in) that newly gets `cardNeeded` in a PATCH texts the guest a
card link right after the edit's write, unless `notifyGuest` is false:

| Step | What happens |
|---|---|
| Checks | Nordic mobile of the guest's own (not a filler, not the restaurant's number), `NOTIFICATION_FUNCTION_NAME` and `SHORT_LINK_BASE` set, Stripe ready, at most 3 link SMS per booking (`cardLinkSends`, never reset), at least 31 minutes to the start. Otherwise nothing is sent: `partyChange.cardLinkSkipped` says why. |
| Page | Customer (reused on the same account) + Checkout Session (mode setup) on the restaurant's account, `expires_at` = the start, at most 24 h; metadata (and its SetupIntent's) `{reservationId, locationId, tenantId, date, purpose: card_needed, cardLinkCode}`; `success_url` = the short link; the fee terms of `cardNeeded` above the button. |
| Record | ONE version-guarded transaction BEFORE the SMS: `cardLink` {code, url, sessionId, expiresAt, partySize, sends, textedAt}, `cardLinkSends`, `stripeAccountId`, `stripeCustomerId`, history `card_link_sent`, and the `LINK#<code>` row (`purpose: card_needed`). A staff edit in between: nothing sent (`changed_retry`), the page is expired. The Stripe idempotency keys carry the code (`customer-cn-<r>-<code>`, `checkout-cn-<r>-<code>`), so an attempt that was never stored (a racing edit, a timeout) never blocks the next. A resend keeps the replaced links in `cardLink.earlier` [{code, sessionId}]. |
| SMS | `notification:live`, RequestResponse, kind `reservations.guarantee-link` (`shared/link_sms.py`, the staff phone booking's contract): "Din bokning ... gäller nu 4 personer. Lägg till kort som garanti: <link> Inget dras nu. Avgifter: ...". Failed: `cardLink.smsFailed`, `cardLinkSkipped: sms_failed` (the next party change texts again). No answer (timeout, maybe sent): `cardLink.smsUnconfirmed`, `cardLinkSkipped: sms_unconfirmed`, never texted again by itself (staff may resend). The edit's `changed` notice then sends only its email (`notice.smsBy: card_link`): the card link text already says the time and the party. |
| /k/ | Redirects to the Stripe page while the booking still needs the card and the code is its newest link; "Kortet är tillagt" (200) once the card is in or the page was completed (Stripe is asked; also for a link a resend replaced); otherwise "Länken har gått ut" with "Din bokning finns kvar", or "Bokningen är avbokad". |
| Attach | `setup_intent.succeeded` (stripe-webhook) or `POST .../confirm` (`confirm_if_ready`, reads the Checkout Session): the SetupIntent must have succeeded, be the booking's customer's, carry its reservationId and the `cardLinkCode` of the current link or one in `earlier` (a guest who finished the older page during a resend keeps that card; the newer page is then expired). Stripe down on the confirm: the booking is answered unchanged. One version-guarded update: `guarantee` = the per-person amounts of `cardNeeded` times the current party (the card-on-file restamp rule, so a later party change before the card is covered), `stripePaymentMethodId`, `setupIntentId`, `guaranteeCard`, `cardLink.doneAt`, history `guarantee_confirmed` (purpose card_needed), a `card_added` notice; `cardNeeded` removed. Status (reserved or arrived), tables, slot rows, locks and `pendingExpiresAt` are never touched; it never goes back to pending. A cancelled booking, a charge already started or an old link's SetupIntent is refused. |
| Again | `{"sendCardLink": true}` (alone or with other fields) sends a new link (new page and code; the previous page is expired and its code stops working). A later party change with an open link sends nothing new (`already_sent`). |
| Closed | `cardNeeded` dropped (party back under the threshold) or waived, a new date or time (staff or guest), or a guest change that brought the card: `cardLink` is dropped and the open page expired (best effort). A staff move that keeps `cardNeeded` texts a new link (same checks). |

Staff views carry `cardLink` {sends, textedAt, expiresAt, doneAt?,
smsFailed?, smsUnconfirmed?, canSend}, never the url. `canSend` comes from the
booking only (status, card need, sends, the guest's number, time left), so
get-reservation and mark-arrived answer the same. mark-arrived has
`lambda:InvokeFunction` on `notification:live` only for this (infrastructure).

## Guest self-change

From the manage link (SMS / e-mail) the guest changes party size and/or
date, time and table(s) (`shared/guest_change.py`, routes above, all with
the booking's own `X-Manage-Token`; a wrong one is 404).

| Step | What happens |
|---|---|
| Options | `GET .../change?date=&partySize=`: the guest view of availability (the shape of `/availability?partySize=`), the booking's own tables counted as free, plus `cardRequired`. |
| Pick | `POST .../change` `{date?, startTime?, tableIds?, partySize?}` (missing = the booking's), bot check and the hold limit (8 per IP per 15 min) -> 201 change hold {holdId, expiresAt, holdMinutes: 15, date, startTime, endTime, tableIds, tableLabels, partySize, durationMinutes, cardRequired, fees, feeText}. |
| Hold | A reservation item `held` (holdOnly, fromHold, `changeOf`, `baseVersion` = the booking's version, `claimedTableIds`, `cardRequired`) with a PENDING# marker: the "Table holds" mechanics, so the new tables are unavailable to everyone else and free by themselves at expiry. Only slot rows the booking does not own already are claimed (a party-only change on its tables claims none). The booking itself only gets `changeHold` {holdId, expiresAt} (no version bump), written only over the pointer the pick read (two racing picks: one wins, the other 409 `changed_retry` with its rows rolled back); a new pick lets the previous hold go first. |
| Confirm | `POST .../change/{h}/confirm`: ONE transaction: locks of the old and new date bumped, the booking's old rows it does not keep deleted, the hold's rows handed to the booking (reservationId, ttl, holdExpiresAt removed; condition: the hold still owns them), the booking written (condition: reserved, version = baseVersion, no `payment`; another date: Delete + Put + the RID pointer), the hold set `expired` with `appliedAt` (condition: still held and not expired), its marker deleted. History `guest_changed` {previousDate, previousStartTime, previousPartySize, previousTableIds, ...fees}, notice `changed_by_guest`. A new start time takes that time's rule (extension gone, a new reminder); the same time keeps the booking's own end. |
| Abandon | `DELETE .../change/{h}` (idempotent) or the clock: the hold ends, the booking is as it was. The reminders sweep tidies expired holds. |

Rules: only a `reserved` booking that is not a walk-in and has no fee
charge started (409 `not_changeable`), at least 30 minutes before its
start and, for a card booking, outside its late-cancellation cutoff (409
`change_closed`: inside it a smaller party or a later time would dodge the
fee; the guest calls the restaurant). The new slot goes through the online
booking rules: horizon, lead time, opening hours, special days, `no_online`
days, the online table options and `maxPartySizeOnline`.

Fees: a card on file is restamped (the per-person amounts the guest
accepted times the new party). Without a card, a party that grows past
`minPartySize` (or a `cardNeeded` booking) needs the card first: the
confirm opens the card step on the hold (Customer + SetupIntent with the
guest's name and contact, metadata `purpose: change`, `changeOf`) and
answers 202 `{cardRequired, holdId, expiresAt, setup}`; after Stripe.js
confirmed it the guest confirms again and the swap stores the card and the
policy's snapshot for the new party. The card step keeps the hold's 15
minutes. The webhook never makes the swap (stripe-webhook has no slot
occupancy access); a guest who closes the tab after the card keeps the old
booking. `cardNeeded` follows the new party (dropped below the threshold).

Races: two guests on one table: the lock and the row conditions let one
win, the other gets 409 `table_taken`. An expired hold: 409
`hold_expired`, the booking stays (another guest may already hold the
table). Double confirm: the second answers the changed booking (200), the
booking changes once. A staff edit, a status change or a cancel during the
hold: 409 `changed_retry`, the hold is let go and the booking stays as staff
left it.

### Phone bookings

A phone booking (`POST .../reservations/manual`, `source: phone`, the
default) by a person needs the guest's phone number (400 `phone is
required for a phone booking`); walk-ins and `source: staff` do not. The
AI phone agent's system principal (`agent:<l>`, `tenant.is_system_sub`)
may book a hidden caller ID without one. The rule is for new bookings
only: an edit may still clear a number.

With `guarantee` set, a party the policy covers is booked `pending` the
same way as online (tables, snapshot, PENDING# marker), held 30 minutes
plus a 2 minute margin, with a Customer + Checkout Session (mode setup,
`locale` sv/en, `expires_at` 31 minutes) on the restaurant's account
instead of a SetupIntent:

| `guarantee` | Who texts the link | Answer |
|---|---|---|
| `link` (AI agent) | the agent, to the caller ID (Nordic numbers only, a `phone-agent.guarantee-link` notice); if it cannot, the agent cancels the booking at once (no message) and offers the callback | `guaranteeLink` {url, expiresAt, minutes, page} |
| `sms` (staff on the call) | Booqy, right after the booking is written: one invoke of `notification:live` (RequestResponse, kind `reservations.guarantee-link`, botocore retries off) to the booking's own number | `guaranteeLink` {by, sends, textedAt, canResend, minutes, expiresAt, page, sms: `sent`}, never the url |
| `waived` (staff: "Boka utan kort") | nobody: reserved at once, history `guarantee_waived` by the staff user | the booking |

Staff `sms` rules, checked before Stripe is asked or anything is written:
a Nordic mobile number (`shared/sms.py` `textable`: Swedish 070/072/073/
076/079, Norway 4/9, Denmark, Finland 04x/050, Iceland 6/7/8, within
`SMS_ALLOWED_PREFIXES`; else 400 `guarantee sms needs a mobile number`),
not the restaurant's own number or a filler such as 070 000 00 00 (400
`guarantee sms needs the guest's own mobile number`),
`NOTIFICATION_FUNCTION_NAME` set (else 503 `sms_unavailable`), and the
request-guard counters `link-sms-loc` (60 per location a day) and
`link-sms-sub` (20 per staff user an hour; 429 `sms_limit` with
`retryAfter` seconds in the body as well as Retry-After), given back
when nothing was sent (a timed-out invoke may have sent it and keeps its
count). No card is asked (reserved at once, the normal confirmation) when
the booking starts less than 47 minutes ahead (30 minute lead time, the
32 minute hold and a 15 minute buffer, so a pending hold never lapses
while the guest is seated): the 201 says `guaranteeSkipped: too_soon` and
the `created` history entry `cardSkipped: too_soon`. The agent's `link`
mode keeps its own rules (no lead or mobile rule).

A failed SMS (an invoke error such as AccessDenied, a timeout, a
FunctionError, a dropped notice, or too little Lambda time left to send
and release) releases the booking at once: `expired`, history
`link_failed`, tables free, marker gone, no notice, and the Checkout
Session is expired (the site page's SetupIntent cancelled) and the
booking's Stripe Customer (the guest's name and number on the
restaurant's account) is deleted, both best effort and logged without
personal data, so the link cannot complete later. The answer is 502
`sms_failed` and nothing stays booked (the released row only shows among
cancelled ones). In the rare case the release itself fails (a DynamoDB
error, or the booking kept changing while still pending) it is logged as
an error and left to the expiry sweep with its card page open, so the
resend still works for a booking that holds tables. If the guest added the card in that
same instant the release conflicts and the answer is the reserved 201.
The link SMS never travels on the stream (no stream retry, no DLQ replay
of a dead link); the confirmation after the card does, as every notice.

Both texting modes store `guaranteeLink` {url, page, by: `booqy` |
`caller`, sends, textedAt (Booqy's last SMS)} on the booking. The url is a
bearer link (the same target as the `LINK#<code>` row): never in
`staff_view`, `guest_view`, history, logs or the GDPR export. Staff views
carry `guaranteeLink` {by, sends, textedAt?, canResend}.

`POST .../reservations/{r}/guarantee-link` (staff, no body) texts the same
link again to the booking's current number with the minutes left, also
for agent bookings: only while `pending` (409 `not_pending`), with at
least 3 minutes of the window left (`link_closed`), at most 3 SMS by
Booqy's counter (the first and 2 resends, `resend_limit`; the AI agent's
own resend during its call is not counted, so an agent booking may get
one more) and the guest's own mobile number (`not_textable`: also a
filler like 070 000 00 00 or the restaurant's own number, the same rule as
the booking). It claims the
counter first with a conditional update (`guaranteeLink.sends`,
`textedAt`, history `link_resent`), so a double click texts once and the
other click gets 409 `changed_retry`. A failed resend answers 502
`sms_failed`: the booking stays pending (the first SMS went out) and the
send still counts. Resends count against the same request-guard limits.

Once the card is in, the confirmation always goes by SMS as well
(`notification` ignores `notifications.sms` for a `confirmed` notice on a
booking with `guaranteeLink`, agent and staff alike; still Nordic numbers
only), because the link SMS promised it. An unticked "Skicka bekräftelse
till gästen" does not stop it: `confirm_items` always sets the notice.
Staff cancelling a booking that still waits for the card send the guest
nothing.

The Checkout page's SetupIntent carries the booking's metadata:
`setup_intent.succeeded` stores it as `setupIntentId` and turns the
booking `reserved` (confirmation then). The page's `success_url` is the
booking's manage page, whose `POST .../confirm` reads the completed
Checkout Session and confirms it too; before expiring one, the expiry job
asks Stripe the same way (when it has `STRIPE_SECRET_ARN`; Stripe down: it
waits up to an hour). Unconfirmed ones expire as above, without a message.
`PHONE_CARD_PAGE=site` (create-pending-reservation; default `stripe`)
texts the booking's manage link on the restaurant's own site instead: the
booking gets a Customer + SetupIntent exactly like an online one
(`guaranteeLink.page` `site`), the manage page's guest GET returns `setup`
{clientSecret, stripeAccount, expiresAt} while it is `pending` (read from
Stripe, never stored) and `POST .../confirm` or the webhook confirms it.
Only for tenants whose row has `cardStepOnManagePage` true: set it once
the tenant's live site runs site-kit 0.4.0 or later (0.3.x has no card
step: its manage page tells the guest the booking failed). Without the
flag, a site address or the link key: the Stripe page as before. A
pending booking whose card form cannot be read from Stripe right now
returns `setupUnavailable` true with `pendingExpiresAt` (the page asks the
guest to reload and says how long the table is held). The expiry job
asks Stripe for both kinds (`setupIntentId` and `checkoutSessionId`).
The SMS never carries the long page URL (phones stop a link at `#` or
`%`, and a Stripe Checkout URL has a long `#` fragment, so the guest got
"This link is incomplete"): with `SHORT_LINK_BASE` (infrastructure:
`https://restaurang.<domain>/api/k`) `guaranteeLink.url` is a short plain
link `<base>/<10 random letters/digits>` (`shared/short_link.py`). The
base is the restaurant's own site when it is live (own domain, else its
slug address, `shared/site.py`; restaurant sites send `/api/*` to this
API), so guests see `https://example.se/api/k/<code>`; `SHORT_LINK_BASE`
only without one (the shared dev site, or no site). Stored
in the booking's transaction as `LINK#<code>` / `LINK` {target, doneUrl,
tenantId, locationId, reservationId, expiresAt = the hold's end, ttl = the
visit's end}.
get-reservation's public `GET /k/{code}` redirects (302) to the stored
target only while the booking is pending and held, to the manage page
(`doneUrl`, or a short "booked" page) once the card is in, and otherwise
answers a Swedish page with the restaurant's name and phone number
("Länken har gått ut", or "Bokningen är avbokad" for a cancelled booking). The target never comes from the request. The SMS names the
restaurant as guests know it (`messages.restaurant_name`: never a tenant
name ending in a company form such as AB, so "Restaurant 1", not
"RADIN DJ AB Restaurant 1").
The "Avboka" link of the booking SMS is a short link too, so the message
fits one part: notification writes `LINK#<code>` with purpose `manage`
{target = the manage page without its token, linkVersion, expiresAt and ttl =
a day after the visit's end}; the code is derived from the booking
(`manage_link.short_code`), so sending again reuses it. `GET /k/{code}`
adds the token when the row's linkVersion still is the booking's. The link is on
the restaurant's own site, or on `SHORT_LINK_BASE` when that saves an SMS part. When the
row cannot be written the SMS carries the long link.
A move never texts a pending booking's link: any party change of a booking
waiting for its card is a callback (a reserved booking that grows into a
card size gets the card link above). A hidden or foreign number cannot get
the SMS: the agent makes it a callback.

## Admin

The admin app's Bokningar page uses these staff routes: the day list,
arrive/undo, no-show (charging or waiving the fee), cancel, edit/move,
retry a failed charge, refund (owner), and new phone / walk-in bookings.

## Start times and lead time

Bookings start on the clock's half hours (14:00, 14:30 - never 14:02),
every 30 minutes inside opening hours, with the whole booking before
closing (also when closing is after midnight, see "Past midnight"; a booking
that runs exactly to midnight is stored as ending 23:59, one
minute under its rule: 22:00 with two hours is 22:00-23:59) and no start later than `lastSeatingMinutes` before it (`shared/availability.py`, `SLOT_STEP_MINUTES`). A booking must
start at least 30 minutes from now (`LEAD_TIME`) - online, by phone and
when staff move a booking to another time. At 13:32 the first bookable
start is 14:30. Exceptions, all staff-only:

- a walk-in (the guest is there) sits down now: its start is the local time
  rounded down to 5 minutes (12:38 -> 12:35), whatever the opening hours,
  special days, lead time or last seating. Its length is the booking time
  rule of that minute, past midnight only on an evening open past it (else it
  ends 23:59), on tables free from
  that start until the end; a clock change inside it leaves no slot.
  `?walkIn=true` on GET availability returns exactly that slot and POST
  manual with `source: walk_in` accepts it or one up to 10 minutes older,
  never newer (`409 table_taken` otherwise); both use `walk_in_context` in
  shared/availability.py. It is created `arrived` (`arrivedAt`), sends no
  message it did not send before and never asks for a card. While arrived
  it may still change tables and party, keeping its own time even outside
  opening hours (`own_time_context`), or move to a half-hour start today
  from `?walkIn=running`, the older list (running and imminent slots) that
  the waitlist table picker also uses. Seating a waiting party (waitlist
  `seat`) books the walk-in slot above; while the restaurant is open the
  waitlist's suggestions and an offer for now use it too (before opening,
  and for an offer later today, the half-hour grid). A walk-in is always booked for today
  in the location's timezone and is never moved to another day;
- a seated guest of any source may change tables (`tableIds`), never date or
  time (`409 not_movable`). The new table must be free from now to the
  booking's end, with nobody else sitting there (`409 table_taken`), and a
  guest who stays past the end may still change. Where the restaurant takes
  table orders the admin calls table-order `guests/{r}/move`, so the open
  order follows (docs/TABLE_ORDERS.md);
- editing a booking that keeps its own date and time (new tables, more
  guests) works right up to and during the visit, even when that time
  predates the grid (a booking made under an older schedule).

Manual table blocks (block-table) use the same half-hour starts. Holds
are checked by interval overlap and serialised by the per-table lock, so
overlapping half-hour starts can never double-book a table.

## Past midnight

Open 18:00 to 02:00 with two hour bookings: 22:30, 23:00 and 23:30 are
offered and end 00:30, 01:00 and 01:30.

- **One booking, one date.** A booking belongs to the date it starts: its
  key, the day list, statistics and messages use that date. `endTime` at or
  before `startTime` is on the next date; `endsAt` is the real instant. A
  start after midnight belongs to the new date, as before.
- **Two slot rows, two locks.** 22:30-00:30 on the 20th claims
  `SLOT#<20th>#22:30-23:59#<table>` and `SLOT#<21st>#00:00-00:30#<table>` and
  bumps the table's lock on both dates, in the booking's one transaction
  (`slot_rows`, `read_locks`, `bump_locks` in shared/reservations.py). Every
  writer reads the locks of both dates first, then the rows
  (`availability.context_occupancies`). So availability under either date
  excludes the table, and two writers that overlap on either side of midnight
  always meet on a lock: one gets 409 `table_taken`. Cancel, no-show, leaving,
  expiry, moves and extensions give back or swap both rows together. A manual
  block's two rows name each other in `otherRow`; unblocking either removes both.
- **Bookings from before** (cut at 23:59, one row) stay as they are and need
  no migration: 23:59 is still how an end at midnight is stored. Each row on its
  own has the old format, so a release before this one reads the rows of either
  date and never double-books. It cannot release a booking that ends past
  midnight, though (both rows stay until their `ttl`): fix forward, do not
  roll back while such bookings are ahead.
- **Clock changes.** A booking is always as long as its clock times say:
  one that starts or ends in the skipped or repeated hour, or runs across the
  change, is not offered. With two hours 22:30 to 23:30 are not affected.
- **New floor plan.** A plan takes over at midnight. On the evening before, a
  booking that runs past it is offered only the tables both plans have. A
  drop-in with no such table ends 23:59.
- **Closing.** Guests, staff and blocks stay within closing time. Hours
  after midnight follow `closed_hours` and the special days of both dates.
- `GET table-order tabs` carries `eveningClosesAt` (UTC) while tonight's
  hours pass midnight: how far the admin offers to extend a stay.

## Booking length and extension

`bookingTimeRules` on the location (`shared/booking_rules.py`, edited in
the admin's Inställningar > Profil "Bokningstid"):

| Field | |
|---|---|
| `defaultMinutes` | length of a booking outside every window (15-480, 15-minute steps) |
| `extension` | `{allowed, maxMinutes}`: may staff extend, by how much (up to 240) |
| `lastSeatingMinutes` | no start less than this before closing (default 120; the booking length wins when longer) |
| `windows[]` | up to 20 special rules: `name` (shown to guests), `weekdays`, `startTime`-`endTime` (local, no midnight crossing), optional `dateFrom`/`dateTo`, `durationMinutes`, `extension`, `priority` |

- **Rule by start time.** A booking gets the rule of its local start: the
  windows containing it (`startTime` inclusive, `endTime` exclusive, weekday
  and dates); a window with dates beats a recurring one, then the higher
  priority. Overlaps that can't be resolved are refused on save. A booking
  that starts before a buffet and runs into it keeps its own rule.
- **Snapshot.** Holds and bookings store `bookingRule {windowId, name,
  durationMinutes, extensionAllowed, maxExtensionMinutes}` and
  `extendedMinutes`; later rule changes never move them. Editing tables or
  the party keeps the booking's own end; a move to another time takes the
  rule of that time.
- **Extension (staff only).** `PATCH .../reservations/{r}` `{endTime,
  overrideRule?}` for `reserved`/`arrived`: 15-minute steps (or 23:59), an end
  at or before the start is on the next date, at least 15
  minutes long, never past closing (`after_closing`; a walk-in or a party seated from
  the waitlist may pass it, over midnight only on an evening open past it and to 06:00,
  and its quarters may also count from its own start), free on every table
  of the booking (`table_taken`). Longer than the rule needs the rule to
  allow it (`not_extendable`), within its max (`extension_too_long`) and not
  into a window without extension (`window_not_extendable`); staff may
  override these three with `overrideRule: true` (history entry `extended`
  with `override: true`). Shortening is always allowed (history entry
  `shortened`, `extendedMinutes` never below 0). Locks, old and new slot
  rows and the booking are swapped in one transaction; manual blocks take
  the same table lock, so a block can't overlap an extension or booking.
- **Without rules** (locations from before) the length is
  `bookingDurationHours`, nothing extends and last seating is 120 minutes.
  Bookings without a snapshot keep their own length and extend only with an
  override.
- `gracePeriodHours` must stay shorter than the shortest booking length.
- Availability slots carry `durationMinutes`, `extendable` and `ruleName`;
  so do the hold and the guest view. Manual blocks (block-table) take the
  same length as a booking starting then, past midnight or to it (23:59) too.

## Online table rules

Guests pick their own table(s), but only among the options the location's
rules allow (`shared/booking_rules.py`); staff may seat any party at any free
tables with enough seats, and combine any tables.

- **Per table** (`tableRules` on the location, keyed by table id):
  `minParty`-`maxParty` and `online` (false = staff only). Without a rule a
  table is offered online to parties of half its seats, rounded up, through
  all of them - one guest can't take the 10-seat table. `maxParty` never
  exceeds the table's seats.
- **Combinations** (`tableCombinations`): tables guests may book together
  online, with their own party range (capped by the tables' seats
  together). A combination is offered when all its tables are free, whatever
  the tables' own rules say. Without combinations online bookings are one
  table each.
- `GET /availability?partySize=N` lists each slot's `options`, best fit
  first; `POST .../reservations` refuses table ids that aren't one of them
  (400 `tableIds are not offered online for this party size`).

## Special days

`specialDays` on the location: `closed` (no bookings at all),
`closed_hours` (`intervals` are FULLY BOOKED periods: online guests cannot
book into them, staff can; see below), `hours`
(special opening hours replace the weekday's, for everyone) and
`no_online` (normal hours, but only staff can book - online bookings get
400 `online booking is closed for this date`). An optional `note` (80
characters) is shown to guests. Days before today are dropped on every save;
at most two years ahead. Existing bookings on a day that is closed later are
kept - the admin warns how many there are and staff decide.

Fully booked periods (`closed_hours`, for example an after-work group
17:00-20:00): same date, `opensAt` before `closesAt`, not overlapping, at
least one. The restaurant is open its normal hours; only new online guests
see those times as taken.

- Online (public `GET availability`, public create and hold, the guest's own
  change, the phone assistant): a slot whose [start, end) touches a period is
  not offered and cannot be booked; `closedTimes` lists those start times.
  With 2 hour bookings and 17:00-20:00: 15:00 is the last start before,
  20:00 the first after. Last seating counts from the real closing, never
  from a period. A period ending 23:59 also covers the hours after midnight
  of that evening, and a date's periods apply to the previous evening's
  hours after midnight.
- Staff (admin new and edited bookings, walk-ins, waitlist, extending, table
  blocks, `GET availability?staff=true`): a normal day, every weekly slot.
  The restaurant enters the booked group's bookings itself.
- Takeaway and delivery, catering, insights and Google Business hours ignore
  the periods.

Rollback: application releases before `closed_hours` reject a stored list
that has one (availability and table blocks fail for every date of that
location, online ordering ignores all its special days). Fix forward; before
reverting past this release, convert or remove every stored `closed_hours`
entry.

Guests never see the kind `closed_hours` (live sites only know `closed`,
`hours`, `no_online`): `/site-config` and `day` publish `kind: "hours"`
with the `intervals` online guests can book, or `kind: "closed"` when nothing
remains, both with `closedIntervals` (shown as fully booked). Authenticated
routes return the stored form.

Availability and table blocks follow the special day; `/site-config` lists
the next 60 days of them for the guest site (date list, opening hours), and
`/availability` returns `day` for a date that has one.

## Abuse protection

The public booking form must not be a way to fill a restaurant's tables or
to send messages at the platform's cost:

- **Bot check** (`shared/bot_check.py`): runs in AWS WAF on the
  CloudFront distributions of the restaurant sites (infrastructure
  `network/waf-sites`). The site loads the web ACL's JavaScript integration
  (`botCheck.integrationUrl` in `/site-config`, `<url>challenge.js`) and
  sends its form posts to `/api/*` on its own domain; the web ACL lets a
  write through only with a valid token, then CloudFront adds the
  `x-booqy-waf` origin header (`SITE_WAF_SECRET`). The Lambda only compares
  that header, so the check costs no time and makes no outside call. With
  `BOT_CHECK_ENFORCED=true` a hold or booking without it answers 400
  `bot_check_failed` (503 `verification_unavailable` when enforced but
  `SITE_WAF_SECRET` is missing). Not enforced: every post passes and the
  ones that skipped the WAF are logged (`bot_check: not_through_waf`), so
  the switch can be turned on once no real site posts past the WAF. The
  same check covers orders, catering requests, the welcome-offer sign-up,
  gift cards, event tickets and the waiting list. `turnstileToken` is
  still accepted in the body (ignored) so older sites keep working.
- **Attempt limits** (`shared/request_guard.py`, table
  `REQUEST_GUARD_TABLE_NAME`): 10 attempts per IP address per 10 minutes, 5
  bookings per phone number and 5 per e-mail per 24 hours; then 429
  `too_many_requests` with `Retry-After`. An attempt that books nothing
  (table taken, closed day, failed check ...) is given back to the phone
  number and e-mail, so a guest who loses a table a few times isn't locked
  out; the IP address keeps it. Identifiers are stored hashed and expire
  with their window; if the table can't be reached bookings go through
  (logged).
- **SMS only to Nordic numbers** (+46, +45, +47, +358, +354; notification
  `SMS_ALLOWED_PREFIXES`): other guests get the e-mail only.
- Staff bookings (logged in) skip the bot check and the limits.

