# Personalliggare (feature H, `personalliggare`)

ADR: `infrastructure/docs/adr/ADR-H-personalliggare.md`. Contract: CONTRACTS.md 6.H, 4, 5, 9.2, 9.3.

**Needs legal review.** The feature ships off in every plan and must never be
described as compliant, approved or certified (`tests/test_personalliggare_copy.py`
checks the admin, console, site-kit and booqy-website sources when they sit
beside this repo). The admin page title is "Personalliggare (under granskning)".

## Pieces

| Piece | Where | What |
|---|---|---|
| API Lambda `personalliggare` | `functions/personalliggare/app.py` | routes H1-H8; hooks `platform` (H9 `personalliggare.export`, forwarded by Booqy Console) and `tenant.purge` |
| Logic | `shared/features/personalliggare/__init__.py` | keys, personnummer check, the append transaction, chain verification, corrected view, CSV |
| OpenAPI | `docs/openapi/personalliggare.yaml` | 8 JWT routes (H9 is documented in Booqy Console) |

## Rules that matter

- **Append only.** Check-in, check-out, correction and inspection view are each
  one new ledger record written in one transaction: REQ marker
  (`attribute_not_exists`) + HEAD (`seq = :prev`, or a first Put) + ledger Put
  (`attribute_not_exists(SK)`) + the presence pointer (Put on check-in, Delete
  on check-out). A lost race on the head retries up to 3 times, then 409
  `changed_retry`. The code only Puts, Gets and Queries the ledger table
  (tested); the table's resource policy denies Update/Delete/BatchWrite.
- **Hash chain.** `hash = shared.hash_chain.entry_hash(record)` (sha256 of the sorted
  JSON without `hash`), `prevHash` = the previous record's
  hash. The export verifies the whole chain of the location from seq 1 and
  against the HEAD: a changed record, a broken link, a gap or a cut tail sets
  `chainOk: false` and `firstBadSeq`. Rows past their `ttl` count as expired
  (DynamoDB deletes them lazily, in no set order); the check then starts at the
  first record still kept and the export reports `expiredThroughSeq`. `ttl` never
  goes below the previous record's, and the HEAD keeps `ttlStarts` (the first seq
  of each ttl) and `lastTtl`, so a missing prefix is accepted only when it can
  have expired: rows deleted before their ttl still give `chainOk: false`. HEADs
  from before `ttlStarts` accept an expired prefix only from 2027-01-01.
  An export too large for one response is 400 `export_too_large`.
- **Server time.** `recordedAt` is always the server clock; check-in/out take no
  time from the client. A late or offline registration is a correction
  without `correctsSeq` (it moves the presence pointer like the registration it
  stands in for, but one older than the shift that is open now only adds to
  the ledger); a wrong time is a correction with `correctsSeq`. Reason 5-300
  characters; `eventTime` not in the future and not before 1 January of the
  second calendar year back.
- **Corrected view.** H1 and H5 show each check-in/out with its latest
  correction applied and the original beside it (`original`), and late
  registrations as their own rows (`late: true`). Records are read for the day
  and its two neighbours, so a correction that moves a time across midnight is
  shown on the right day.
- **Who.** Staff check themselves in through their login's person
  (`TENANT#<t>/USER#<sub>` pointer; 409 `no_person_for_user` without one) and
  are held to their own location; the owner records for anyone (403
  `owner_only` for staff naming another person). A person with no
  `locationIds` works at every location of the tenant.
- **Identity numbers** (personnummer/samordningsnummer, Luhn and date checked,
  stored as `YYYYMMDD-XXXX`) appear only in H5, H6, H7/H8 and H9 bodies; never
  in H1, logs, events or error bodies. Events carry ids and times only.
- **Entitlement off** refuses every route with 403 except H6 for the owner while
  the location has records (the duty to keep the ledger outlives the
  subscription).
- **Purge** deletes the state table rows only; the ledger is never purged and
  expires by `ttl` (end of the 2nd calendar year after the record, legal to
  confirm). H9 works from the ledger rows alone, so it works for offboarded
  tenants.
- `Personalliggare.Corrected` carries `correctsSeq: 0` for a late registration
  (the contract field is a required int).

- **Slow AWS calls:** this function gives up a silent AWS call after 4 s and
  tries again (4 tries); boto3's own 60 s is longer than the function's 28 s
  and ended in a bare 500. No answer at all is a 503 `service_unavailable`.

## Unverified

- That the `Deny` resource policy blocks Update/Delete for the Lambda role and
  does **not** block TTL deletes (moto enforces neither; needs a real AWS check).
- The legal points of ADR-H (scope, required fields, retention, offline
  behaviour, paper fallback wording, own-phone check-in): **needs legal review**.
- No official Skatteverket export format is assumed.

## Personal code (check in and out on a shared device)

Status: proposed (ADR-H amendment, needs owner and legal sign-off); the page stays "under granskning".

- A personal six-digit code belongs to a person in the ledger (not to a login). The owner creates or replaces it
  (C3, `PUT /tenant/personalliggare/persons/{personId}/code`) or removes it (C4); a person with a login can do the
  same for themselves (C5, C6) within 15 minutes of signing in (JWT `auth_time`). The code is always generated
  (random, never trivial like 000000, 123456, 121212, 123123), unique in the tenant, never the identity number,
  and is shown once: it is only in the response that set it (`Cache-Control: no-store`).
- Stored only as `HMAC-SHA256(pepper, "plcode|v1|<tenant>|<code>")` in the state table (`CODE#<hmac>`,
  `PCODE#<personId>`); the pepper is the Secrets Manager secret in `PERSONALLIGGARE_PEPPER_SECRET_ARN`
  (`personalliggare/code-pepper`, generated once per environment by Terraform in CI through an ephemeral resource, not stored in state, never seeded by hand; rotation = bump `secret_string_wo_version`, which invalidates every code). Missing: the
  code routes answer 503, the rest of the ledger works. Audit rows (`CODEAUDIT#`, 2 years) say who set, rotated or
  removed a code and never hold a code or a hash. Setting a person inactive deletes the code.
- On a tablet where any staff user is signed in (the DEVICE), C1 `code/lookup` takes the six digits and answers
  `{ticket, name, present, since}`; C2 `code/register` takes the ticket (60 s, bound to tenant, location, device user and
  person), `kind` and a `recordId`. The ledger row is the normal check-in/out (name, identity number snapshot,
  employer, premises, server `recordedAt`) plus `method: "code"` and `deviceUserId`. Same `recordId` twice: the
  stored result with 200; double check-in or out: 409 `already_checked_in` / `not_checked_in`.
- Lockout: 5 wrong codes in 10 minutes from the same signed-in user or the same IP (30 for the whole location) lock
  that device for 5 minutes (429 `code_locked`, `retryAfterSeconds`, `Retry-After`), answered without looking at the
  code, also for a right one. A right code gives its attempt back. If the counter store cannot be reached the
  lookup is refused (503), never allowed. Unknown, malformed, other-location and inactive codes get the same 422
  `invalid_code`.
- Views: `method` (`login` or `code`) is in H1, H5, the JSON export and H9; `deviceUserId` only in the identity views
  (H5, H6 json, H9). The simple CSV is unchanged. No code appears in logs (`{route, outcome}` only), events, audit
  rows, exports or error bodies.
- Open for legal: whether a knowledge factor on a shared device meets the register's identity and reliability
  requirements, and the risk that someone uses a colleague's code.
