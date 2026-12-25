# Table orders (Bordsbeställning)

Staff take a table's order at the table on an iPad, phone or monitor. Food
goes to the kitchen and drinks to the bar as tickets, on the same stations,
kitchen display and printers as online orders. The guest pays afterwards in
the restaurant's own till; staff then close the tab with "Betald i kassan,
stäng".

Code: `functions/table-order/app.py` (API), `shared/table_orders.py` (model,
rows, views, table numbering, guest matching), `shared/tab_tickets.py`
(tickets, stations, menu view). Admin: Beställningar > Bord and "Ny
bordsbeställning".

## Product boundary

- Booqy takes no payment for table orders, prints nothing that looks like a
  bill and is not a cash register. Closing only records that the tab was
  paid in the restaurant's own system (`closeReason: paid_elsewhere`).
- `referenceTotal` ("Att slå in") is what staff key into their own till. It
  is shown on screen only: never printed, never sent to the guest.
- Tickets carry no prices and no guest phone number, and keep the existing
  kitchen ticket footer.
- No guest QR ordering (off since 2026-11-17, `docs/parked/kassa-2027`), no
  Stripe, no `paymentStatus`, no SMS or e-mail. Online pickup orders are
  unchanged.

## Model

One open tab per table. A tab has items and rounds.

| Item state | Meaning |
|---|---|
| `held` | Taken, waits for its course ("Vänta"); on no ticket |
| `sent` | On a ticket (`round` = the round that sent it) |
| `void` | Voided: `before_send` (removed while held), `closed` (held at close), or `wrong` / `guest_changed` / `other` (Makulera, with a void ticket) |

Courses: `drinks`, `starters`, `mains`, `desserts`, `other` (Dryck, Förrätt,
Varmrätt, Efterrätt, Övrigt). A dish's course: the category's `course` field,
else a default category id, else `drinks` when it goes to the drinks station,
is alcohol or its category name sounds like drinks, else `other`. Staff can
override it per item.

Pacing defaults (server `default_hold`, admin `courses.ts`): drinks, starters
and other go now; mains wait while starters are in the same send or on the
tab and not ready on the kitchen display; desserts wait while the same send
has starters or mains, or the tab has some held or cooking (Tillagas on the
kitchen display). A dessert ordered later goes now: a printed ticket nobody
marks says nothing about the plate. A request item may set `hold` explicitly.

Rounds (`order`, `fire`, `void`, `move`) each make tickets with source id
`<tabId>r<round>`. `dispatched` turns true once the tickets are stored.

Status: `open -> closed`; `closed -> open` ("Ångra") within 15 minutes and
only if the table is free. There is no cancelled status: a tab opened by
mistake is emptied and closed.

## API

Base `/locations/{locationId}/table-orders`, JWT, owner and staff (staff only
on their own location, staff area `bestallningar`), plan feature `ordering`.
Not dependent on online ordering being on, the pause flag or Stripe.

| Method and path | Purpose |
|---|---|
| `GET ?version=N` | Open tabs, closed in the last 12 h, tables with tab and guest; `{unchanged, version}` when nothing changed |
| `GET /menu` | Dishes that can be ordered now (schedule and serving periods, the dish's own else its category's, location time) with course and station |
| `GET /closed?date=` | Tabs closed that local day |
| `POST` | Open a tab (`tableId`, items, covers, guest) |
| `GET /{tabId}` | One tab with ticket states per round |
| `PATCH /{tabId}` | Held items, covers, guest name, note (`expectedVersion`) |
| `POST /{tabId}/items` | Add items |
| `POST /{tabId}/send` | Fire held courses or items |
| `POST /{tabId}/void` | Void sent items, whole or part (`expectedVersion`) |
| `POST /{tabId}/move` | Another table (`expectedVersion`) |
| `POST /{tabId}/close` | Paid in the restaurant's till (`expectedVersion`, `dropHeld`); the guest has left |
| `POST /{tabId}/reopen` | Undo a close within 15 minutes |
| `POST /guests/{reservationId}/left` | "Har gått": a seated guest without an open order leaves |
| `POST /guests/{reservationId}/returned` | Undo it, while the table is still free |
| `POST /guests/{reservationId}/move` | Other tables (`tableIds`) for a seated party, its open orders along: Bokningar's table change (staff areas `bokningar`, `layout` or `bestallningar`) |
| `POST /{tabId}/rounds/{n}/dispatch` | Tickets for a round that was not dispatched |

With the plan feature `reservations`, a new tab opens only where a guest has
arrived: the request's `reservationId` is a booking with status `arrived` at
that table (today's, or last night's, see below), or the table's guest
(below) is `arrived`. Otherwise `409 table_not_seated` ("Ingen gäst har
kommit till bordet. Markera Anlänt i Bokningar eller lägg in en drop-in.");
a reserved or pending booking does not count. A named `reservationId` is
never swapped for another guest: arrived at another table (or, past
midnight, today's guest sits there instead) answers `409 guest_moved`
("Gästen sitter vid ett annat bord nu. Välj bord igen."), not arrived
answers `table_not_seated`. Adding to an open tab, moving, reopening and
replays are not affected.

Without `reservations` (features are switched one by one, so `ordering` can
be on alone and nobody can be marked arrived) a new tab needs no guest: it
takes the named booking of today (`arrived`, `reserved` or `pending`), else
the table's guest unless `upcoming`, else none.

A dish outside its serving periods (its own, else its category's, shared/menu.py) can't be added
(`menu_item_unavailable`). Items already on a tab are not affected: they can
be fired, moved, voided and closed, and a replayed request stays a replay.

Errors are `{"error": code, "message": Swedish text}`, plus `tab` when the
client should show the fresh tab. Codes: `invalid_request`,
`option_required`, `option_invalid`, `not_found`, `table_has_open_order`,
`table_not_found`, `no_tables`, `menu_item_unavailable`, `changed_retry`,
`held_items`, `tab_closed`, `reopen_expired`, `booking_not_found`,
`table_not_seated`, `guest_moved`, `guest_has_open_order`, `table_taken`,
`booking_changed`, `tab_full` (413), `internal` (500, "Booqys fel."). Print problems never fail
a request: they come back as `warnings` (`station_no_printer`,
`dispatch_failed`) with a text that says who acts.

## Safety

- Every write carries a client `requestId`. Its `REQ#` row is written in the
  same transaction as the tab. A repeated request returns the tab with
  `replayed: true` and dispatches the round again only when it was not
  dispatched (tickets are put once), so a double tap or a network retry
  never makes a second round or ticket. A `requestId` belongs to one action
  on one tab: reused for another action or tab it answers `400
  invalid_request` instead of replaying the wrong tab.
- Add and fire are commutative: read, apply and write conditional on
  `version`, retried up to three times. Close, move, void and PATCH take the
  version the screen showed and answer `409 changed_retry` with the fresh
  tab.
- `OPEN#<tableId>` is the per-table lock, written in the same transaction as
  the open, move, close and reopen. A second waiter opening the same table
  gets `409 table_has_open_order` with the open tab and adds to it instead.
  A lock whose tab expired or is closed is removed (conditional on the row
  as read), so it never blocks the table. A DynamoDB `TransactionConflict`
  on open is retried up to three times.
- Closed lists (`closedToday`, `/closed`) read tabs opened up to two days
  before, so a tab that stayed open past midnight is still listed.
- Ticket states (Skickad, Klar) live in the print table and do not move
  `STATE.version`: a screen that polls with `?version=N` must also load the
  full list now and then (about every 15 seconds while a tab has tickets
  that are not ready), or it never sees "Klar".
- A ready ticket waits on the pass (status `ready`, no `servedAt`) until a
  waiter sends `{"status": "served"}` to `PUT print/tickets/<source>/<station>`,
  a later course is sent, the tab is paid or closed, or 15 minutes pass. The
  last three are worked out when the tab is read, so every device agrees. A
  MAKULERAD or FLYTTAD slip carries no food and never waits.
- Tickets are made after the write. If that fails the round stays "not
  dispatched"; "Skicka igen" or a replay of the request sends it.

## Tables and guests

Tables come from the active published layout and are numbered exactly like
admin `tablesFromLayout` and the booking site (floors by level, tables in
drawing order, numbered across floors, an own label wins;
`tests/test_table_order_numbering.py`). The guest of a table is today's
booking: arrived first (until two hours after its end), else reserved or
pending running now (from 30 minutes before its start), else the next one
within 90 minutes (`upcoming`). Opening a tab snapshots the arrived guest's
name and party size so the right guest pays for the right order: the named
booking when it is arrived at the table, else the table's arrived guest.

Past midnight: before 06:00 local time yesterday's `arrived` bookings also
count, until two hours after their end (a drop-in capped at 23:59 until
01:59), both in the tables list and for a named `reservationId`. Today's
arrived guest on the same table always wins (naming yesterday's booking
then answers `409 guest_moved`). Yesterday's `reserved` or `pending`
booking that runs past midnight keeps its table until its end and needs Anlänt
first. Other statuses never count; naming
one, or one past its time, answers `409 booking_not_found`.

## Paid and gone

Closing a booking's last open order means the guest has left: the booking
gets `leftAt` and gives its table holds back in the same transaction, so the
table disappears from the guest list and the rest of the booked time can be
booked again (`shared/departure.py`, docs/RESERVATIONS.md "Leaving early").
With another order of the same booking still open (a party on two tables)
nothing is released until that one is closed too. Reopening the order within
15 minutes brings the guest back; if the table has been booked meanwhile the
order reopens and the booking stays ended. A seated guest without an order
leaves with `POST /guests/{reservationId}/left`.

Moving the order (`POST /{tabId}/move`) moves the seated booking's table hold
in the same transaction (`departure.move_table`): same start and end, the old
table free, the new one taken. The new table must be free from now to the
booking's end (`409 table_taken` with the time it is taken from). A table
another open order of the party stands on is kept.

Bokningar goes the other way: `POST /guests/{reservationId}/move` with all
the tables the party should have. The booking's hold and its open orders
change in one transaction and the kitchen gets the same moved slip. An order
on a kept table stays; the others go to the new tables, one per table (more
orders than tables: `409 guest_has_orders`, nothing moves). The answer has
the booking and print warnings, never an order. The same request again
changes nothing. Without the plan feature `ordering` the admin uses the
booking PATCH (mark-arrived, which cannot see orders).

## Stay over: tables free themselves

A seated party's stay ends at its booking's `endsAt`: the booking length set
in Inställningar (Bokningstid; a drop-in gets the same) plus any extension
staff give from the table (Förläng, mark-arrived `endTime`, never into the
next booking on the table, `nextStartsAt`, with 15 minutes of air). The admin
map counts down to it. Every 15 minutes reservation-reminders runs
`shared/table_auto_free.py` for each location:

A booking that runs past midnight has its real end (docs/RESERVATIONS.md "Past
midnight"). One that ends at midnight is stored as 23:59; on an evening open
past midnight its guests stay until closing (06:00 at the latest,
`reservations.stay_ends_at`): the hold still ends at 23:59, but the sweep and
the guest list go by the closing time.

* an arrived booking past its end without an open order is marked as left;
* an open order past its booking's end (or, without a booking, opened before
  today; yesterday's orders stay until 06:00 local) with nothing to pay is closed exactly as Stäng closes it;
* one with something to pay is never closed or voided: it is parked
  (`parkedAt`, a `PARKED#<tabId>` row, no table lock). The table is free, the
  order stays in the list with the marker "Bordet frigjort" until staff close
  it or move it to a table, and it is kept 14 days instead of 48 hours.

Every write is conditional, so runs that overlap or retry do nothing twice.

## Live updates

Every write bumps the location's `STATE.version`. Screens poll
`GET ?version=N` (one read when nothing changed): every 5 s on the Bord view,
table picker and an open tab, the shared live pulse elsewhere. The kitchen
display keeps its own 5 s ticket poll. A later option is EventBridge with
WebSocket or AppSync push; there is no websocket infrastructure today.

## Isolation and retention

Table orders live in their own DynamoDB table (`table-order`) without a
stream. Accounting (Fortnox, Visma), Statistik, finance-rollup, guest CRM,
marketing, notification, Google Business and data-retention never read it
(`tests/test_table_order_isolation.py`); reservation-reminders reads it only to
free tables whose stay is over. Tickets in the print table expire
after 2 days and carry no prices.

Guest names on tabs are kept at most 14 days after close (`ttl`). Open tabs
and table locks expire 48 hours after their last write, request rows after
24 hours. tenant-purge does not touch the table: TTL clears a closed
restaurant's tabs within 14 days (accepted trade-off).

## Infrastructure

Lambda `table-order` (image, alias `live`) with its own role: table-order
table (item actions), menu (read), print table (read and write for tickets),
published layout snapshot (GetItem), reservation table (read and UpdateItem for `leftAt`),
slot occupancy (release and retake table holds), and the
tenant, location and user reads every staff-checking function has.
