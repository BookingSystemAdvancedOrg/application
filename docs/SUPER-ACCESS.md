# Booqy super users (support access to a restaurant's admin)

Status: design, 2026-12-06. Owner requirement: Booqy staff can open a
restaurant's admin and view, create, edit and delete what an owner can,
except anything about payments and money, which is a hard no.

## 1. What is money (the rule)

Allowed: the restaurant's content and operations, including **list prices of
what it sells** (menu, catering dishes and packages, discount tiers, ticket
types), which are public on its site and needed to set a restaurant up.

Denied: **money that moves or has moved, and how it moves**. Stripe (connect,
payment methods, payouts, keys), Booqy subscription and invoices, saved cards,
charges, refunds, fees (setting or charging them), gift cards (all), what a
guest paid or owes (order, ticket, catering, booking fee amounts), revenue,
guest spend, margins and costs, accounting and exports, ad spend, and the
staff register (personalliggare: payroll-like, personal identity numbers).

Also denied (escalation, lockout, legal): inviting, editing, disabling or
deleting any user account; staff permissions; changing where the restaurant's
mail goes (reply-to, location e-mail, catering notify address/phone);
creating or rotating device secrets; connecting or disconnecting OAuth
integrations; accepting terms or the DPA; BankID signing; erasing or
exporting the guest register; adding locations. Operators do account work in
Booqy Console, which has the last-owner guard.

## 2. Identity

- Super user = a **Booqy Console operator** granted to a restaurant. Not a new
  directory of people: operators already sign in with mandatory TOTP MFA.
- A platform owner adds or removes an operator as super user per restaurant
  (Console, Users tab, "Booqy access"; also offered when creating a customer).
- To get in, the granted operator (only for themself) presses **Open admin**,
  with a reason and a duration (1 to 8 hours). The console creates a
  **single-use account in the restaurant pool**: synthetic address
  `s-<random>@support.booqy.invalid` (can never receive mail,
  `email_verified=false`, so no password reset), `custom:tenant_id` = that
  restaurant (immutable, so no cross-restaurant token can exist), group
  `super_user` only, random temporary password. It returns a one-time link
  `<admin>/support#<fragment>`; the fragment never reaches a server. The admin
  signs in with the temporary password, immediately replaces it with a random
  one nobody sees, and removes the fragment. The link works once.
- MFA: the only way to obtain a credential is an MFA'd operator session. The
  restaurant pool's MFA setting is unchanged.
- The pre-token trigger gives role `super_user` (checked before owner/staff,
  so extra group membership can never upgrade it).
- No row in the user table: a super user is never an owner or staff member,
  never counts toward or against the last owner, never appears in staff lists,
  mailings or plan limits.
- Cognito IAM: none new (the console role already has AdminCreateUser,
  AdminAddUserToGroup, AdminDisableUser, AdminUserGlobalSignOut).

## 3. Grant and session (tenant PROFILE row)

```
booqyAccess: {
  version: n,
  grants:   { <operator>: { name, grantedBy, grantedAt } },
  sessions: { <sub>: { operator, name, reason, openedAt, expiresAt } }
}
```

Only the console writes it (tenant-account's PATCH does not accept it). Every
super request reads the tenant row **strongly consistent** and requires: a
session for the token's sub, not expired, its operator still granted. So
revoke and expiry take effect on the next request, independent of the token's
or refresh token's lifetime. Removing a grant deletes its sessions, disables
the accounts and signs them out. Disabling or deleting an operator removes
all their grants. Expired and closed sessions are pruned and their accounts
disabled whenever the console next writes the block.

## 4. Enforcement (server side)

`shared/super_access.py`, default deny at three layers:

1. **Role:** `tenant.for_jwt` and every other role reader refuse `super_user`
   (also by group). A Lambda that does nothing new answers 403.
2. **Route gate:** a Lambda opts in by wrapping its handler with
   `super_access.guard`. For a super token the guard: checks the session;
   matches `routeKey` (and, for proxy routes, method plus path) against an
   explicit allowlist (`shared/super_policy.py`), anything else is
   `403 super_forbidden`; refuses forbidden body fields and values (fee
   fields, mail redirects, `no_show` charging, order cancel, ...); writes the
   audit row; only then runs the handler, with the claims unchanged.
   `tenant.for_jwt` gives owner reach only while that gate is running the same
   session, with `ctx.super` set and `ctx.sees_money` false. Public routes
   never treat a super token as staff.
   Rules that need the stored row live in the handler: no step on a booking
   that waits for a card, no new phone number or call redirect, no ticket
   resale, stored fees and terms kept on catering and event saves.
3. **Money chokepoints:** while a super request is being handled, building a
   Stripe client (and any other money writer) raises. A path nobody thought
   of cannot move or read money at Stripe.

**Responses** of allowed routes are redacted centrally: every JSON key whose
camelCase words are money words (amount, total, revenue, fee, price, paid,
refund, payment, stripe, invoice, billing, card, spend, margin, cost,
balance, payout, vat, charge, sek, ore, budget, deposit, gift) is removed;
only the catalogue routes keep list-price keys. Free-text money carriers
(histories, event logs) are removed where they occur. A non-JSON body or a
body that cannot be parsed is not passed through. New money fields are
therefore hidden by default, and new routes are denied by default.

Writes on routes where a super user cannot see money fields must not erase
them: a handler that replaces a whole object keeps the stored money fields.

## 5. Traceability

New table `<tenant table>-access-log` (PK `TENANT#<id>`, SK `<iso time>#<id>`,
TTL 24 months, point-in-time recovery). One row per super request, allowed or
refused: operator, name, sub, time, method, routeKey, path, location,
outcome, reason of the session. No bodies, no guest data. Written before the
handler runs; if it cannot be written the request is refused (503).
Console actions (grant, revoke, open) also go to the existing AUDIT rows.

Shown in Booqy Console (Booqy access card) and to the owner in the admin.

**IAM change (called out):** two managed policies on the new table only:
`dynamodb:PutItem`, attached to the roles of the Lambdas that serve restaurant
routes (allowed and refused requests are both logged); `dynamodb:Query`, for
tenant-account and the console's platform-tenants. No Cognito permission is
added.
No OIDC or deploy role changes.

## 6. How the restaurant knows

- E-mail to the customer's contact owner when a Booqy person is added.
- Admin, Inställningar, "Booqy-åtkomst" (owner and super user): who is added,
  open sessions with reason and end time, and the latest actions.
- While a super user works, the admin shows a fixed "Booqy support" bar.

## 7. GDPR and DPA

Support access is processing under the restaurant's instructions (DPA 3, 4).
`docs/privacy.md` records the new data (access log, grants). Proposed DPA
clause for the next lawyer-reviewed version (not applied here, because a new
version asks every owner to accept again):

> Behörig personal hos Biträdet kan öppna Restaurangens konto i Booqy Admin
> för support och inställningar. Åtkomsten är personlig, tidsbegränsad och
> loggas, omfattar inte betalnings- eller ekonomiuppgifter, och Restaurangen
> kan se loggen i Booqy Admin.

## 8. Known limit

A Console operator can already invite a restaurant owner from the Console's
Users tab (e-mail to any address). That path predates super users and is not
changed here: this design stops escalation from the restaurant's admin. Whether
Console invitations of owners should be limited to platform owners is an open
business decision.

## 9. Rollout

infrastructure (group, trigger, table, IAM, routes), then application
(guard, tenant-account route), then console and admin. Each step is safe on
its own: until the console ships nobody can get a super account, and until
the application ships a super token is refused everywhere.
