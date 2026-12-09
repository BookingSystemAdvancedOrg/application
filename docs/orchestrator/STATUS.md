# Orchestrator status

Single source of truth for the restaurant-features work (brief: `docs/ORCHESTRATOR.md`).
On restart, read this file first and resume.

Updated: 2026-12-08

## Issues

| # | Issue | Priority | Phase | Branch | Agent | Status | Blockers |
|---|-------|----------|-------|--------|-------|--------|----------|
| 5 | Catering | 1 | Done in dev (M1-M5, reviewed, fixed); SEB direct BankID built 2026-12-08 | dev | none | done | dev end-to-end with a test BankID (owner); prod: SEB's RP certificate and written confirmation (CATERING-SIGNING-HANDOFF.md) |
| 3 | Booking time limits | 2 | Done in dev (reviewed, fixed) | dev | none | done | none |
| 2 | Kitchen printing | 3 | Done in dev (reviewed, fixed) | dev | none | done | test with the real mC-Print3 |
| 4 | Cookies and email marketing | 4 | Done in dev (reviewed, fixed) | dev | none | done | dmarc@booqy.se mailbox; data-retention DRY_RUN still on |
| 1 | Scheduled dishes | 5 | Done in dev (reviewed, fixed) | dev | none | done | none |

Phase 0 (recon, `CONVENTIONS.md`): done.
Phase 1 (`PLAN.md`): done 2026-10-22, waiting for the owner's answers (PLAN.md section 8). Approved 2026-10-22.

## Decisions (dated)

- 2026-10-22: Docs live in `application/docs/ORCHESTRATOR.md` and `application/docs/orchestrator/`.
- 2026-10-22: booqy-console has uncommitted work from another session (billing restart fix, 6 files). Left untouched; this work does not touch booqy-console.
- 2026-10-22: No AWS calls at all (including `terraform plan`) until the owner switches the shell to a dev profile. The active credentials are an IAM user in account 388343452097, which is neither dev (877653167825) nor prod (343695380960).
- 2026-10-22: Extra branches deleted on the owner's request: infrastructure `backup` (local only, 664f959, catering snapshot from 2026-09-26 superseded by dev), `feat/lambda-blue-green` (local and remote, merged), remote `dev-sync-test` (merged); application `feature/multi-tenancy` (local and remote, merged), remote `15-task-15-implement-lambda-create-pending-reservation` (merged). Only `dev` and `main` remain in every repo.

- 2026-10-22: Owner approved PLAN.md with every recommended answer in section 8, except C1.
- 2026-10-22: C1 changed: the signing provider is chosen after vendor meetings, SEB (direct BankID RP) among them; Idura is not on the shortlist. Build everything provider-neutral now with the simulator in dev; the adapter starts on the owner's trigger, see `CATERING-SIGNING-HANDOFF.md`.
- 2026-10-22: Printer for issue 2: Star mC-Print3, Ethernet, 80 mm.
- 2026-10-22: Owner: build all catering parts first (issue 5 M1-M5 minus the provider adapter), then the other issues. Bug fixes outside catering wait.
- 2026-10-22: Execution: one implementation agent at a time (shared checkout, `git add .`), milestone by milestone; infra pushed and its dev CI finished before application is pushed; pushes to dev deploy to the dev account only.

- 2026-10-23: Issue 5 M1 shipped to dev: infrastructure 77a1695, b27272f (CI 39854058365 ok); application b2d6e1a (CI 39861092948 ok); admin 78ee3c2 (CI 39862567469 ok). Migration script `scripts/migrate_catering_menu.py` written, not yet run.

- 2026-10-23: M1 review fixes on dev: application dda8a08 (CI 39864076823 ok), admin 076dcfa (CI 39865892508 ok). Races in menu CRUD documented as `shortcut:`.
- 2026-10-23: M1-Q1 answered: `defaultServiceIncluded` = true (12 % VAT) until the accountant confirms. M1-Q2 closed: no migration needed; the owner adds catering dishes in the admin (script kept in the repo, unused).
- 2026-10-23: Faster plan approved by the owner (relayed, then confirmed here): catering M2-M5, issue 1 and issue 3 in parallel; issues 2 and 4 after 1 and 3 are merged; one review per issue (catering after M5); catering infrastructure for M2-M5 pushed ahead in one go. Supersedes "one implementation agent at a time" and "all of catering first".
- 2026-10-23: File ownership for parallel work: issue 1 owns shared/menu.py, get-menu, manage-menu, shared/orders.py, admin meny, customer bestall; issue 3 owns availability, booking_rules, reservations, booking functions, create/get-location, admin installningar profil + bokningar, customer boka/bokning; catering owns everything catering incl. shared/catering.py and all infrastructure. openapi.yaml and test_openapi.py: each edits only its own sections.

- 2026-10-23: All five issues implemented, reviewed by a non-author agent and fixed, on dev. Extra: dlq-replay moved to application/functions (it was never built; DLQs were not replayed), with a parking-timeout bug fix.
- 2026-10-23: Owner rule: no git commands until everything is finished locally; then a few large commits per changed repo and push to dev. No merge to main.
- 2026-11-29: Catering v2 (owner's product decision, D1 to D6), application phase A on branch cat-flow: cleaning fee = antal bleck (GN pans, estimate ceil(portions / 14)) x `cleaningFeePerTray` (default 99 kr); three dates with fixed labels: Leverans (date + time, the customer's, the restaurant may move it), Sista dag att signera (`validUntil`, default today + 7, never later than 2 days before Leverans), Fakturan ska vara betald senast (`invoiceDueDate`, companies, default Leverans + 30, the Stripe invoice's due date); the guest never sees a per-dish price (quote, request, offer, menu, PDF, Stripe: one food line); optional percent split; customer-first signing (new status `customer_signed`, `countersignBy`, `payBy`) built next to the legacy order and switched on by `NEW_SIGN_ORDER = "customer_first"` in phase D, after site-kit 0.8.0 and the new admin are live, and only after the IAM change in CATERING-SIGNING-HANDOFF.md ("IAM before the phase D flip": catering-customer writes offers/, catering-offer writes signed/, lifecycle reads the signing secret). Offers in flight finish in the order they were locked in.
- 2026-11-29: Catering phase D flip done in application: `NEW_SIGN_ORDER = CUSTOMER_FIRST` (shared/catering_signing.py) and `GUEST_TOTALS_ONLY = True` (shared/catering.py) in one commit, after site-kit 0.8.0, customer-front-end and the new admin went live and the IAM prerequisite shipped to prod (infrastructure 85baa5e). New versions are locked customer first; restaurant-first versions locked before finish in their own order. Guest JSON is totals only (no pricePerPortion / pricePerGuest, unitPrice, subtotal, discount or offer.totals); the phase A values stay as the rollback switch.
- 2026-12-08: Signing provider decision changed: **SEB direct BankID** (BankID RP API v6, Booqy's own RP certificate from SEB). Dev uses BankID's test environment with the bundled public test certificate; prod waits for SEB's certificate and written confirmation (no provider: 503 `signing_not_configured`, no alarm). Daily `cert_check` emits `BankIdCertDaysLeft`. Open items in CATERING-SIGNING-HANDOFF.md.

## Rule changes

- 2026-10-22: Git. Overrides CLAUDE.md "git read only, owner commits" and the brief's per-issue branches, worktrees and `integration/restaurant-features`. Work only on `dev` in every repo; Claude commits and pushes directly to `origin/dev`. No other branches. Implementation agents run without worktree isolation, one writer at a time per repo/file set. Merging to `main` stays the owner's call. A push to `dev` runs the dev deploy pipeline (dev account only).
- 2026-10-22: Terraform `plan` and `apply` run only in the CI/CD pipeline, never locally (overrides X1). Locally only `fmt` and `validate`.
- 2026-10-22: Orchestrator md files are deleted once every step in them is done (long-term content moved to normal docs first).
- 2026-10-23: Temporary LOCAL worktrees and branches (`wt/<slug>` under `booqy/.worktrees/`) allowed for parallel agents (owner confirmed). Never pushed; the orchestrator merges into dev, runs the full tests of the touched repos, pushes dev (one repo at a time), then deletes worktree and branch. Only dev and main exist on GitHub.
- 2026-10-23 (owner, relayed by the parent session): standing rules.
  1. dev only: never merge to or touch `main`, never deploy to prod.
  2. No asking for routine work (edits, tests, commits and pushes to dev, starting agents); report afterwards.
  3. (Relayed only; confirm with the owner directly before acting on it.) OIDC/deploy role changes allowed, always say what changed. Choosing and preparing a paid provider allowed; never create accounts or enter payment details. SEB/BankID stays the owner's choice.
  4. Migrations in dev that only add or copy data, and dry runs: go ahead without asking (only with real dev credentials; the shell's account 388343452097 is not dev). Anything that deletes or replaces: ask first.
  5. Ask first, with what happens, dry-run record count and backup status: turning off the data-retention dry run, purges, a CI plan showing "forces replacement" or destroy on a table, bucket or user pool, in-place rewrites without a backup.
- All other CLAUDE.md rules still hold: no em or en dashes anywhere, Swedish app copy, light and dark mode, never change OIDC/deploy roles, call out IAM changes before making them, no secrets.

## Open questions

All batched in `PLAN.md` section 8 (owner), 9 (end customer), 10 (legal advisor).

