# Guest privacy: data inventory, legal basis, consent and retention

Who is who:

- **Controller:** each restaurant for its own guests' data (bookings, orders,
  catering requests, marketing consent).
- **Processor:** IT-hjälparna Nordic AB (Booqy), on AWS in eu-north-1 (Stockholm).
- **Sub-processors:** AWS (hosting, SES e-mail, SMS, the AWS WAF bot check
  on the restaurant sites), Stripe (payments, card guarantees).
- **Booqy as controller:** only for its own customers, meaning the restaurants
  and their staff users, and Booqy's invoicing of them.

This document describes the code. It is not legal advice: items marked
**LEGAL REVIEW** need a lawyer before production.

## 1. When data is stored, and on what legal basis

Nothing a guest types is stored until they submit the form. The table-hold
step (`POST /holds`) stores no guest data, only tables and times. The guest
sites keep no form drafts in browser storage (see the cookie table on the
site, `customer-front-end/src/shared/storageRegistry.ts`).

| Form (submitted) | Legal basis (GDPR art. 6.1) |
|---|---|
| Table booking (`POST /locations/{l}/reservations`, also phone/walk-in bookings by staff) | (b) contract: the guest asks for a table and the restaurant reserves it |
| Food order (`POST /order`) | (b) contract (the sale); (c) legal obligation for the receipt and bookkeeping (bokföringslagen) |
| Catering request (`POST /locations/{l}/catering/requests`) | (b) steps at the guest's request before entering into a contract (the quote); then (b) contract once signed; (c) for invoices and receipts |
| Card guarantee (bookings above a party size) | (b) contract (the booking terms the guest accepts) |
| Messages about the above (confirmation, receipt, reminder, change, cancellation) | (b) contract. Transactional: they are sent whatever the marketing consent says |
| Marketing consent checkbox (optional) | (a) consent, separate, voluntary, unticked by default. Never required for a booking or an order |
| Visit statistics (marketing feature) | (f) legitimate interest. Daily counts only, no cookie, no IP, no id |
| Abuse limits (request guard) | (f) legitimate interest. Identifiers stored only as hashes, expiring with the window |

Every form shows a short notice (`customer-front-end/src/shared/GuestDataNotice.tsx`).
It says what data is used, why, how long it is kept and who the controller
is, and links to the restaurant's privacy notice (`/integritetspolicy`).
The notice is information only. The terms checkbox no longer bundles "I
have read the privacy policy".

## 2. Data inventory

Retention periods are Terraform variables (`var.data_retention`, defaults
below). The job that enforces them is `functions/data-retention`, described
in section 5.

| Data type | Where | Purpose | Legal basis | Retention | Access |
|---|---|---|---|---|---|
| Booking: name, e-mail, phone, party size, date and time, notes (e.g. allergies), language, terms accepted at | reservation table `RESERVATION#<date>#<id>` + `RID#` pointer | Handle the booking, contact the guest | Contract | `booking_days` (395 days, about 13 months) after the visit, then deleted (DynamoDB TTL, the job is the backstop) | Restaurant staff (their location) and owners in admin; the guest through their signed manage link |
| Booking with a card charge (no-show or late-cancel fee) | same row + `payment`, `guarantee` (Stripe ids, no card numbers) | Receipt for the fee | Contract; legal obligation | Guest fields removed at `booking_days`; the rest kept until 31 Dec of the visit year + `accounting_years` (7) | As above; card data only at Stripe |
| Table hold | reservation table, status `held` | Keep the tables while the guest fills in the form | Contract (pre-contract) | 15 minutes (TTL); no guest data | System only |
| Order: name, e-mail, phone, notes, lines, VAT, totals, payment ids, number | order table `ORDER#<date>#<id>` + `OID#` | Prepare and hand over the order, receipt | Contract; legal obligation (receipt) | Paid or refunded: guest fields removed at `guest_months` (24), the receipt fields kept until 31 Dec of the year + `accounting_years` (7). Never paid: deleted at `cancelled_months` (12). Abandoned checkout: TTL 4 days (late payment reports from Stripe); an erasure request removes the guest fields once it is 60 minutes old | Staff and owners in admin; the guest through the order status token |
| Card payment records from before 2026-11-13 (card payments at the till were removed then; none are written now): amount, note, card brand + last four digits and EMV receipt fields, payment ids; an e-mail address only if staff sent a receipt | order table `CARD#<date>#<id>` + `CID#` | Receipt (legal obligation) | Legal obligation (receipt) | Paid or refunded: the receipt address removed at `guest_months` (24), the rest kept until 31 Dec of the year + `accounting_years` (7). Never paid: deleted at `cancelled_months` (12). Covered by guest export and erasure | System only |
| Catering request: contact person, e-mail, phone, company name, org.nr, invoice reference, delivery address, guests, notes, dishes, prices | catering-requests table `REQUEST#<id>` | Quote, contract, delivery, invoice | Pre-contract steps; contract; legal obligation (invoice) | Declined, rejected, expired or cancelled without payment: deleted (with history) `cancelled_months` (12) after the last change. Paid, invoiced or signed (a binding contract): contact fields removed at `guest_months` (24) after delivery (a private person's delivery address too; a company's invoice details stay), deleted at 31 Dec of the delivery year + 7 (a signed one: of the later of the signing and the delivery year, the same end as its locked package). Others: deleted `guest_months` after delivery | Owners and staff in admin; the guest through their signed link |
| Catering history: offers (`OFFER#vNNNN`: the offer document as sent, with the guest's name, e-mail and delivery address), audit (actor, IP, user agent, document hash, BankID signature events) | catering-request-history table | Evidence of the offer and the signature | Contract; legal obligation | Deleted with the request (see above). When the request is anonymised (retention or erasure) the offer documents lose the guest's name, e-mail and a private guest's delivery address too (`offersAnonymisedAt` on the request); lines, amounts, terms and hashes stay. **Open:** the table policy blocks this today (section 7, item 9). **LEGAL REVIEW:** IP and user agent are kept as long as the request (signature evidence) | System; owners see the history |
| Catering offer PDFs and the parties' BankID or acceptance evidence as first written (an offer not yet binding, and the unlocked copies of a binding contract's evidence, `signing.pendingEvidenceKept`: name and **personal number**) | S3 `catering-documents` `<tenant>/offers/<request>/` (no lock, tagged `retention=offer`) | Quote, signing | Pre-contract steps | Expired by the bucket lifecycle 13 months after they were written; erased (every version) on a guest's erasure request once the function has the bucket (see 4a) | Presigned links only |
| Binding catering contract: the signed offer PDF, `signed.pdf` (with the "Signaturer" page: names, method, time, BankID orderRef, never a personal number), each party's evidence (BankID: name, **personal number**, device IP, the signed text, BankID's signature and OCSP response; simple acceptance: name, role, IP, browser, the accepted text) and the manifest of hashes | S3 `catering-documents` `<tenant>/signed/<request>/vNNNN/`, every object with its own Object Lock | Proof of the contract; bookkeeping record | Contract; legal obligation (bokföringslagen 7 kap. 2 §) | Prod: COMPLIANCE until 31 Dec of the later of the signing year and the delivery year + `accounting_years` (7), the same end as the request's own records (`shared/catering_signing.retain_until`, stored as `signing.lockedUntil`). Dev: GOVERNANCE, 1 day. Kept on an erasure request and when the restaurant is purged (the lock can't be lifted); **open:** nothing deletes it after the lock ends yet (infrastructure lifecycle rule, section 7) | The full personal number: inside the locked evidence file, and in the unlocked copy under `offers/` until the lifecycle rule removes it (up to 13 months after signing; deleting it at binding is open, section 7 item 8 d). Staff can download the locked file (`documents/signature`, owners and staff of the location); never in logs, notices, the guest's view, the guest's links or `signed.pdf`. The request row keeps a masked number (birth date) for staff only |
| Marketing consent records (grant, withdrawal): identifier (e-mail or phone), restaurant, location, channel, exact checkbox wording + version id, time, source form, reference | `consent-log` table, append-only (section 3) | Proof of consent; the check before every marketing send | Consent; legal obligation to show consent (art. 7.1) | Kept while the latest record is a grant. After a withdrawal, the full records stay `consent_history_days` (30, **LEGAL REVIEW**), then only a suppression record (channel, time, hashed subject, no address or number) for `suppression_months` (36, **LEGAL REVIEW**), then deleted | Owners (Inställningar > Integritet); the guest through the withdrawal link |
| Marketing subscriber list: e-mail, name, last visit, locations, status, bounce or complaint | marketing table `TENANT#<t>#SUB` | Send campaigns (e-mail only) | Consent | Follows the consent log: unsubscribed on withdrawal, deleted when the consent becomes a suppression record. Unconfirmed sign-ups (`pending`) deleted after 30 days (`RETENTION_PENDING_DAYS`). Bounced or complained: the address and every other personal field removed `consent_history_days` (30) after the bounce or complaint, the hashed row kept as a block for `suppression_months` (36, **LEGAL REVIEW**), then deleted | Owners (Marknadsföring) |
| Welcome offer codes: code, hash of the canonical e-mail, status | marketing table `CODE#` / `EMAIL#` | One personal discount per guest | Consent (sign-up) | Code validity; deleted with the restaurant | System |
| Campaign recipients (subscriber id, message id) | marketing table `CMP#<t>#<id>` | Never send the same campaign twice | Legitimate interest | Kept with the campaign; deleted with the restaurant | System |
| Visit statistics: per day, location, channel, campaign counts | marketing table `TENANT#<t>#STATS` | Statistics | Legitimate interest | Kept; no personal data | Owners |
| Request guard: hashed IP, phone and e-mail counters | request-guard table | Abuse limits | Legitimate interest | The limit window (TTL, at most 24 h) | System |
| E-mail and SMS delivery (SES message ids, SMS sends) | SES/SMS logs, CloudWatch | Deliver transactional messages | Contract | CloudWatch 30 days; SES event lookup 45 days | Booqy operators |
| Application logs | CloudWatch Logs | Operations, debugging | Legitimate interest | 30 days. Guest data is not logged (ids and counts only) | Booqy operators |
| Backups | DynamoDB point-in-time recovery | Disaster recovery | Legitimate interest | 35 days rolling (deleted rows disappear from backups after that) | Booqy operators |
| Restaurant (tenant) profile: company, org.nr, VAT nr, contacts, privacy notice text | tenant table `PROFILE` | Run the service | Contract with the restaurant | While a customer; 90 days after offboarding a tombstone without personal data (`tenant-purge`) | Owners; Booqy Console operators |
| Staff users: name, e-mail, phone, role | Cognito + user table | Log-in and access control | Contract with the restaurant | While active; deleted 90 days after offboarding | Owners; Booqy Console operators |
| Background image library of a staff user or owner (up to 20 photos they upload, may show people; a ~400 px thumbnail of each; size, upload time, which one is selected) | S3 `user-backdrops` under `admin/<tenantId>/<sub>/backdrops/` (private, encrypted) + table `user-backdrops` (`USER#<tenantId>#<sub>`) | Personalise the user's own admin screens | Contract with the restaurant (the user's own choice) | Until the user deletes the image; all deleted with the user (`manage-user`) and with the restaurant (`tenant-purge`) | Only the user, through one-hour presigned links |
| Optional profile picture of a staff user or owner (256x256 WebP of a photo they upload; never required) | S3 `user-backdrops`, `admin/<tenantId>/<sub>/avatar.webp` (upload staged at `.../avatar.upload` until processed) | Show who is who in the restaurant's staff list | Contract with the restaurant (the user's own choice) | Until the user removes it (or an owner removes it); deleted with the user (`manage-user`) and with the restaurant (`tenant-purge`) | The restaurant's owners and staff who see the user list, through one-hour presigned links |
| Profile picture of a Booqy Console operator (256x256 WebP) | S3 `user-backdrops`, `console/<sub>/avatar.webp` | Show who is who among operators | Legitimate interest (Booqy's own staff) | Until the operator removes it; deleted when the operator account is deleted | Every Booqy Console operator, through one-hour presigned links |
| Background image library of a Booqy Console operator (same contents) | S3 `user-backdrops` under `console/<sub>/backdrops/` + table `user-backdrops` (`OPERATOR#<sub>`) | Personalise the operator's own console | Legitimate interest (Booqy's own staff) | Until the operator deletes the image; all deleted when the operator account is deleted | Only the operator, through one-hour presigned links |
| Booqy support access (super users): which operators are added to a restaurant, their sessions (name, reason, times) | tenant table `PROFILE.booqyAccess`; a single-use account without a real address in the restaurant pool | Support and setup at the restaurant's request | Contract; the restaurant's instructions (DPA) | Grants until removed; sessions 1 to 8 hours, the account is disabled when closed or pruned | Booqy Console operators; the restaurant's owners |
| Booqy support access log: operator name and id, time, route, path, outcome, session reason (no request bodies, no guest data) | table `<tenant table>-access-log` | Traceability of Booqy's access | Legitimate interest, DPA obligations | 24 months (DynamoDB TTL) | Booqy Console operators; the restaurant's owners (name, time, route, reason) |
| Booqy's invoices to restaurants, usage counts | finance table, Stripe | Billing in arrears | Contract; legal obligation | 7 years. Never touched by the guest retention job | Booqy Console operators |

## 3. Consent log

Code: `shared/consent.py`. Table: `consent-log` (PK
`CONSENT#<tenant>#<subject>`, SK `<time>#<random>`, GSI `byTenant`).

- **Record contents.** Each record holds the guest identifier (e-mail or
  E.164 phone), the restaurant id and location, the channel, the exact
  checkbox wording and its version id, the time, the source form (`booking`,
  `order`, `catering`, `welcome_offer`) and the booking, order or request id.
- **One subject per channel.** E-mail consent is keyed by the address and SMS
  consent by the phone number, so "the latest record" always means one
  channel.
- **Append-only.** Records are only ever written with `PutItem` and
  `attribute_not_exists`. The guest-facing functions have IAM rights for
  Query and PutItem only. A withdrawal is a new record. Only
  `data-retention` (suppression) and `tenant-purge` (offboarding) can delete.
- **Versioned wording.** The wording comes from a server-side registry
  (`consent.TEXTS`). The site gets it from `GET /site-config`
  (`privacy.marketingConsent`), shows it as is, and sends back only
  `{channels, textVersion}`. The server stores its own rendered text, never
  text sent by the client. Change the wording by adding a version, never by
  editing one.
- **The form field.** `marketingConsent: {channels: ["email"],
  textVersion}` on bookings, orders and catering requests. Only e-mail is
  offered (`consent.OFFERED`): no SMS consent is collected while nothing
  sends marketing SMS; an old page that still sends `sms` records e-mail
  only. Existing SMS records stay valid and can be withdrawn. The old
  `marketingOptIn: true` is still accepted for one release and means
  e-mail, with the legacy wording. The checkbox shows only when the
  restaurant has the `marketing` feature.
- **Latest state.** `consent.may_send(table, tenant, channel, identifier)`
  is the single check: only a current grant allows a send, and no record at
  all means no. **Every marketing send must call it.** `marketing-send`
  does, per recipient, right before each e-mail. There is no marketing SMS
  sending; if one is ever built, it must call `may_send` for the `sms`
  channel.
- **Existing subscribers.** Run `scripts/backfill_consent.py --env <env>`
  once after the release. It writes a `legacy` grant for every subscribed
  row. Until then `marketing-send` skips them (fail closed).

## 4. Withdrawal

Withdrawal affects marketing only. Confirmations, reminders and receipts are
never affected.

- **Guest, by link:** `GET|POST /m/w/{token}` (marketing-public). The token is
  HMAC-signed with the marketing link key and expires after 90 days
  (`consent.withdraw_link`). GET shows a button, so mail scanners cannot
  withdraw. POST writes a `withdraw` record per channel and unsubscribes the
  subscriber row. The link belongs in every confirmation e-mail of a guest
  who consented (helper `consent.withdraw_link`; wiring it into
  `shared/messages.py` is still open, see section 7).
- **Guest, unsubscribe link in a campaign:** `/m/u/{token}` now also writes a
  `withdraw` record (source `unsubscribe_link`). A spam complaint from SES
  writes one too (source `complaint`).
- **Restaurant:** admin, Inställningar > Integritet (owners only). Look up a
  guest by e-mail and/or phone, see the history and withdraw per channel
  (`POST /privacy/consents/withdraw`, source `admin`, actor = the owner).
  Marknadsföring > Mottagare uses the same endpoint for "Avregistrera", so
  every withdrawal by the restaurant is in the log.

## 4a. Export and erasure (GDPR art. 15, 17, 20)

Admin, Inställningar > Integritet and Marknadsföring > Mottagare (owners
only), `functions/guest-privacy`:

- **Export:** `GET /privacy/guests?email=&phone=` returns, as JSON, the
  subscriber and welcome-offer code, the consent history, and every
  booking, order and catering request of the guest in all the restaurant's
  locations, deleted ones too (matched on e-mail, any case, or phone). A catering request
  includes its signature (name, masked personal number, time), the guest's
  own events from the history (request, signing with IP and method) and
  `signatureEvidence`: the guest's evidence file in the documents bucket,
  what it holds (for BankID: name, personal number, IP and device, the
  signed text, signature, OCSP response), whether it is locked, until when
  (`lockedUntil`) and on which legal basis, plus the unlocked copy still
  under `offers/` (`locked: false`, `copyOf`) while it exists. The file's contents are not in
  the export (the restaurant hands the export on); the restaurant downloads
  the evidence itself if the guest asks for a copy. Each feature adds what
  it stores (`features`): queue entries with contact details and note,
  ticket orders with e-mail and phone, gift cards (only the asker's own
  side: the buyer's e-mail and message, or the recipient's name, e-mail and
  message), phone calls and callbacks with number, name and preferred time.
- **Erasure:** `POST /privacy/guests/erase {email?, phone?}`:
  - consent: a withdrawal with source `erasure` (written by subject, without
    the address) on every channel that has records; the next data-retention run replaces the full records with a
    bare suppression record at once (no 30-day grace). guest-privacy stays
    append-only on the log. While the job is a dry run this step waits.
  - the subscriber row and the welcome-offer address and code rows are
    deleted (a code reserved by a checkout or redeemed stays; it holds no
    address). A bounced or complained subscriber row keeps its hashed block
    without the address, as in section 5.
  - bookings, orders and catering requests are anonymised as in section 5:
    receipt fields and company invoice details stay (bokföringslagen). On a
    catering request the row's copies of the guest's signature lose the
    name and masked personal number (method, time, hashes and the evidence
    key stay) and the signing order keeps only its reference.
  - a binding catering contract's locked package (section 2) is kept until
    its lock ends: contract and bookkeeping (art. 17.3 b and e). The
    request records why (`privacyErasure {at, legalBasis, kept: [{file,
    alsoIn, lockedUntil}]}`) and the answer lists it (`keptEvidence`).
  - the unlocked files under `offers/` (offer PDFs, the first signature's
    evidence of an offer never made binding, the unlocked copies of a
    binding contract's evidence) are deleted, every version,
    except the PDF of the version that was signed; `documentsDeleted`
    counts them. A version S3 has locked stays until its lock ends
    (`documentsLocked`). Any other S3 refusal fails the erasure, which can
    be repeated. guest-privacy has `CATERING_DOCUMENTS_BUCKET_NAME`,
    `s3:ListBucketVersions` for `*/offers/*`, `s3:DeleteObjectVersion` and
    `s3:GetObjectRetention` on `*/offers/*` (infrastructure `security/iam/guest-privacy`). Files of
    requests erased before that go with the 13-month lifecycle rule.
  - the catering history's offer documents (`OFFER#vNNNN`) lose the
    guest's name, e-mail and a private guest's delivery address
    (`offerRecordsAnonymised`). The same step removes
    the guest's own change and rejection messages from the audit events; their
    IP and user agent are not touched (signature evidence, section 7).
    **Open:** today the history table's resource policy refuses this step, so
    the text and the offer documents stay (section 7, item 9).
  - the Stripe Customer a card guarantee made on the restaurant's account
    (name, e-mail, phone, saved card) is deleted before its booking is
    anonymised (`stripeCustomersDeleted`); one already gone counts as
    deleted. Charges and refunds stay in Stripe (bookkeeping). The booking
    stays as it is, listed in `kept` with a `reason`, while its fee is open
    (`fee_open`: running, failed and chargeable again, being refunded or
    disputed; art. 17.3 e), and when Stripe does not answer
    (`stripe_unavailable`) or refuses (`stripe_refused`, for example a
    disconnected account): erase again and it is finished. guest-privacy
    reads the platform Stripe key for this (infrastructure
    `security/iam/guest-privacy`).
  - phone calls are found by the calling number, by the number to call back
    and by the bookings they made or changed (`reservationIds` in the hook),
    so an erasure by e-mail only reaches them too. Call, turns, recording
    and callbacks go together. The features are asked before the bookings
    are anonymised, so a repeat after a 503 finds the same calls.
  - anything still in progress (a coming booking, a guest at the table, an
    open or unpaid order, a catering request not yet delivered or closed) is
    kept and listed; the restaurant cancels it, then erases again. So are
    ticket orders and tickets (`ticketOrder`, `ticket`) until the event is
    over or, for a cancelled event, the buyer is told, and the last contact
    on a gift card that can still be used (`giftCard`; a lost code can be
    sent nowhere else). On a gift card only the asker's own side goes, never
    the other person's.

## 5. Automatic deletion (`functions/data-retention`)

- **Schedule.** EventBridge Scheduler runs it nightly
  (`var.data_retention_schedule`). It sweeps every restaurant and its
  locations, and continues itself asynchronously when close to the timeout.
- **Idempotent.** Already deleted rows are skipped; anonymisation is
  conditional on `attribute_not_exists(anonymisedAt)`. A run that stops is
  finished by the next one.
- **Dry run first.** With `var.data_retention_dry_run = true`, the default in
  both environments, it only logs counts per data type. The one write it
  still makes extends the expiry of a booking whose card charge succeeded
  or was refunded to the end of the accounting period (nothing is deleted). Check the counts in dev
  (CloudWatch, log line `{"retention": ...}`), then set it to false.
- **Counts only.** Logs and failure e-mails hold counts and tenant ids, never
  personal data.
- **No messages.** Anonymising is a MODIFY without a new `notice`, so the
  stream consumers send nothing.
- **Never touched:** the finance table (Booqy's invoicing), Stripe (an
  erasure does reach it, section 4a), catering
  PDFs and signature evidence in S3 (section 2), tenant profiles, statistics
  without personal data.
- **Anonymise** means the name becomes "Anonymiserad" and e-mail, phone,
  notes, language, marketing flag, attribution and (for a private catering
  guest) the delivery address are removed. On a catering request also the
  company signatory, the guest's name and masked personal number on the
  row's signature copies, the signing order down to its reference, and
  the offer documents in the history (`OFFER#vNNNN`: name, e-mail, a
  private guest's delivery address; also for requests an erasure
  anonymised, picked up by the missing `guestTextAnonymisedAt`), and the
  guest's change and rejection messages (on the request and in its audit
  events). **Open:** the history part is refused today (section 7, item 9).
  Amounts, VAT, lines, numbers, dates, payment ids and company invoice
  details stay.
- **Deleted locations** keep a `DELETEDLOCATION#<id>` marker in the location
  table, so retention, export, erasure and the purge still reach their guest
  data.
- **Offboarding** stays with `tenant-purge` (90 days), which now also deletes
  the restaurant's consent records.
- **Marketing subscriber rows:** unconfirmed sign-ups deleted after 30 days;
  bounced and complained rows lose the address after `consent_history_days`
  and are deleted after `suppression_months` (the hashed key keeps blocking
  a new sign-up until then).

## 6. SES and SMS

- **Transactional (all restaurants):** booking, order and catering messages,
  by e-mail (SES) and SMS (Nordic numbers only, per-restaurant SenderID).
- **Marketing e-mail (restaurants with the `marketing` feature):** campaigns
  and the welcome offer go only to guests with a current consent in the
  consent log, after double opt-in for the welcome offer. One-click
  unsubscribe, bounce and complaint suppression.
- **No marketing SMS.** SMS consent is no longer offered on the guest forms
  (existing records stay valid). Nothing sends marketing SMS.
- **Configuration sets:** transactional e-mail from `notification` uses
  `<env>-transactional`, marketing uses `<env>-marketing`; both suppress
  hard bounces in SES. Account reputation alarms (bounce 4 %, complaint
  0.08 %) go to `platform-alerts`.
- **DMARC:** `p=none` with aggregate reports to `dmarc@booqy.se`
  (`var.dmarc_report_address`; the mailbox must exist).

## 7. Open items and legal review

1. **LEGAL REVIEW:** the suppression period (36 months) and keeping the full
   consent history 30 days after a withdrawal.
2. **LEGAL REVIEW:** `tenant-purge` deletes orders (receipt data) 90 days
   after offboarding. The restaurant is the one obliged to keep its records
   for 7 years. It needs an export before purge, or the receipt fields must
   be kept. Not changed here.
3. **LEGAL REVIEW:** the accounting period assumes a calendar financial year.
   A restaurant with a broken financial year needs up to 1 more year (set
   `accounting_years` to 8 if needed).
4. **LEGAL REVIEW:** removing guest contact details from receipts after 24
   months assumes a B2C receipt does not need the buyer's identity.
5. **LEGAL REVIEW:** keeping the catering signing evidence (IP, user agent)
   for the life of the request, and the BankID evidence (personal number,
   signature, OCSP response) locked for the bookkeeping period, also after
   an erasure request and after the restaurant leaves.
8. **Open (infrastructure, IAM):** (a) nothing expires `signed/` objects
   after their lock ends: a lifecycle rule needs the objects tagged (e.g.
   `retention=contract`, which needs `s3:PutObjectTagging` on `*/signed/*`
   for catering-offer, catering-customer and catering-signing-webhook) and
   an expiration of about 8 years plus noncurrent-version expiration;
   (b) done: guest-privacy erases offer files at once (section 2); (c) the catering history's signing attempts
   that never became a contract keep their IP until the request is deleted;
   (d) the unlocked `offers/` copies of a binding contract's evidence (full
   personal number) stay until the 13-month lifecycle rule: deleting them at
   binding needs `s3:ListBucketVersions` and `s3:DeleteObjectVersion` on
   `*/offers/*` for catering-offer, catering-customer and
   catering-signing-webhook.
9. **Open (owner and infrastructure, IAM; settle before
   `data_retention_dry_run` is switched off):** the catering-request-history
   table's resource policy (`DenyHistoryMutation`) denies UpdateItem and
   DeleteItem to every principal, with no exemption, so neither guest-privacy
   nor data-retention can change the history, whatever their role policies
   allow. Guest text and offer documents (name, e-mail, address) stay in the
   history after an erasure or a retention period. guest-privacy only logs
   the refusal. data-retention does not catch it: with the dry run off, that
   restaurant's run fails every night before its consent and subscriber
   steps. The fix is an exemption in that policy for those two execution roles.
6. **LEGAL REVIEW:** the privacy notice template
   (`shared/privacy_notice.py`) and the guest notice texts.
7. Booking confirmations carry the withdrawal link (`shared/messages.py`,
   `_withdraw_link`) for guests who ticked "offers". The notification
   function gets `MARKETING_LINK_BASE`, `MARKETING_LINK_KEY_SECRET_ARN` and
   `secretsmanager:GetSecretValue` on that one secret (infrastructure
   `privacy-consent.tf`). If signing fails the confirmation goes out without
   the link. **Open:** a guest with SMS consent only gets no link (the e-mail
   opt-in flag decides).
