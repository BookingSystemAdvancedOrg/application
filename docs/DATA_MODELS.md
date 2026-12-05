# DynamoDB Data Models

Authoritative attribute-level schema for every table referenced in `docs/LAMBDA_REFERENCE.md`. That document says *which* table a function touches and *why* - this one says exactly what's in it. Read both before implementing a handler; neither replaces the other.

Table names themselves are never hardcoded - each function gets its table's real (environment-prefixed) name via an env var, per `docs/LAMBDA_REFERENCE.md`. The names below (`Menu`, `Users`, etc.) are just how this doc refers to them.

---

## Menu

Stores each restaurant's menu items, including the S3 key path to the item's food image. Staff and owner-users have full CRUD; the menu is also publicly readable with no login required.

| Attribute | Type |
|---|---|
| `PK` (`LOCATION#<locationId>`) | String |
| `SK` (`MENU#<menuItemId>`) | String |
| `menuItemId` | String |
| `name` | String |
| `description` | String |
| `price` | Number (SEK) |
| `category` | String (`starters`\|`mains`\|`desserts`\|`drinks`) |
| `imageKey` | String (complete S3 object key returned by `pre-signed-url`, `menu-images/locations/<locationId>/menu/<uuid>.<extension>`) |
| `active` | Boolean |
| `createdBy` | String |
| `createdAt` | String (ISO8601) |
| `updatedBy` | String |
| `updatedAt` | String (ISO8601) |
| `serving` | List, optional: 1-6 weekly periods `{days: [1-7, 1 = Monday], from, to}` in the location's local time (`shared/menu.py`) |

The location's own categories are one row, `SK` = `CATEGORIES`: `categories` (list in display order of `{categoryId, name, course?, description?, serving?}`, the last two stored only when set; `description` 1-200 characters, `serving` as on a dish and used by every dish of the category without its own), `version` (optimistic lock), `updatedBy`, `updatedAt`.

After the direct S3 PUT succeeds, store the returned `imageKey` exactly as provided, including the leading `menu-images/` prefix. CloudFront forwards that full path to S3, so stripping or reconstructing the prefix points at a different object and produces a `404`. Legacy rows may contain older key shapes and remain readable; this change does not migrate their DynamoDB values or S3 objects.

---

## Catering menu

Separate from the regular Menu: its own table (`CATERING_MENU_TABLE_NAME`), its own dishes, prices and active flags. Written by `catering-settings` (owner only), priced from by `catering-requests`. `PK` = `LOCATION#<locationId>`; `SK` = `DISH#<dishId>` or `PACKAGE#<packageId>`. A PUT replaces the whole item.

DISH# attributes:

| Attribute | Type |
|---|---|
| `name` | String (1-120) |
| `description` | String (0-500) |
| `pricePerPortion` | Number (kronor incl. VAT, at most two decimals, 0-10000) |
| `allergens` | List of String (EU 1169/2011 codes) |
| `dietary` | List of String (`vegetarian`\|`vegan`\|`gluten_free`\|`lactose_free`) |
| `active` | Boolean |
| `sort` | Number (0-10000) |
| `sourceMenuItemId` | String, optional (the regular dish it was copied from) |
| `imageKey` | String, optional (a key from `pre-signed-url` under `menu-images/<tenantId>/locations/<locationId>/`, or the pre-tenant `menu-images/locations/<locationId>/` and `locations/<locationId>/` shapes a regular dish may still carry; only letters, digits, `.`, `_`, `-` and `/` with no `..`, ending in avif/jpg/jpeg/png/webp, at most 512 characters; may be the same key as a regular dish) |
| `imageFocus` | Map `{x, y}`, optional (whole numbers 0-100; only checked and stored with an `imageKey`, dropped without one) |
| `version` | Number (optimistic lock) |

The guest view (`GET /locations/{locationId}/catering/menu`) returns `dishId`, `name`, `description`, `pricePerPortion`, `allergens`, `dietary` and, when set, `imageKey` and `imageFocus`.

---

## Users

Directory of all registered internal users (staff / owner-user / super-admin). Staff are scoped to one location; owner-users and super-admins have access to all locations. Mirrors Cognito identities for listing/editing - Cognito remains the auth source of truth.

Keyed by `cognitoSub` rather than location, because the frequent operation is "look up the calling user's role/location from their token" (used by `block-table` and anything else doing per-request authorization) - a direct `GetItem`, no `Query`, no GSI. Directory listing uses a paginated, strongly consistent `Scan` - cheap enough given this table's realistic size (a staff directory, not millions of rows) - and sorts results case-insensitively by `name`, then `cognitoSub`. A `super_user` may read every valid mirror; an `owner_user` may read staff mirrors plus their own record, but not another owner or super-user. The collection view uses the mirror without N+1 Cognito calls. A non-self owner read of one staff record additionally verifies that the target's current managed Cognito membership is exactly `staff_user`.

| Attribute | Type |
|---|---|
| `PK` (`USER#<cognitoSub>`) | String |
| `SK` (`PROFILE`) | String |
| `cognitoSub` | String |
| `role` | String (`staff`\|`owner_user`\|`super_admin`) |
| `locationId` | String (empty for `owner_user`/`super_admin`) |
| `name` | String |
| `email` | String |
| `phone` | String |
| `status` | String (`active`\|`disabled`) |
| `createdBy` | String |
| `createdAt` | String (ISO8601) |

**Lookup pattern (the one this table is optimized for):** `GetItem(PK=f"USER#{sub}", SK="PROFILE")` where `sub` comes from the verified JWT claims (`shared.auth.get_sub`). This is the `block-table` pattern referenced throughout `LAMBDA_REFERENCE.md` for "is this staff member allowed to act on this location."

Note: `role` values here are `staff|owner_user|super_admin`, while the Cognito group names established elsewhere are `staff_user|owner_user|super_user` - check which the caller actually has (`cognito:groups` from the JWT) rather than assuming this table's `role` string always matches it verbatim.

---

## Slot occupancy

Per-table availability marker for a specific date and time slot. Written atomically alongside the reservation to prevent double-booking; deleted immediately on cancellation.

| Attribute | Type |
|---|---|
| `PK` (`LOCATION#<locationId>`) | String |
| `SK` (`SLOT#<date>#<start-end>#<tableId>`) | String |
| `reservationId` | String |
| `ttl` | Number (Unix epoch) |
| `source` | String (`manual_block`, manual holds only) |
| `layoutVersion` | Number (positive integer; new manual holds only; optional on legacy manual holds) |
| `createdBy` | String (Cognito `sub`, manual holds only) |
| `createdAt` | String (ISO8601, manual holds only) |

`SK` is composite and self-describing - `date`, the `start-end` time range,
and `tableId` are all embedded in it, not stored as separate attributes. A
manual hold created by `block-table` uses
`reservationId = MANUAL_BLOCK#<UUIDv4>`, `source = manual_block`, and creation
audit fields; ordinary reservation holds do not need those manual-only
attributes. Its `ttl` is the derived slot-end instant in UTC. Every new manual
hold also stores the positive published `layoutVersion` selected for the
slot's complete interval. This is internal creation-time provenance, not
client request or public response data, and it does not assert that the same
version will remain effective forever. Existing manual rows may omit the
field, and reservation occupancy rows do not use it. An idempotent repeat
preserves the existing valid row and version, including legacy absence or a
different positive version, rather than backfilling or rewriting it.

`block-table` writes with an attribute-not-exists condition and deletes only
when the stored manual ID, source, TTL, audit values, and provenance state
still match. For a versioned row the delete requires exact `layoutVersion`
equality; for a legacy row it requires the field to remain absent. A present
version must be a positive integer, while absence remains valid and removable.
It never overwrites or deletes a reservation. A consistent query over the
location/date prefix detects already-stored overlapping intervals, including
holds created under an older booking duration. Different time ranges produce
different sort keys, however, so the current key alone cannot serialize
simultaneous cross-key overlapping writes; add a transactional canonical
guard item if that stronger invariant becomes necessary.

---

## Published Layout Snapshot

Compiled, versioned snapshot of the layout that customers read and
reservations or manual holds may reference. Uses SCD Type 2 - every version is
retained with an effective date range, so privileged users can list or
reactivate non-archived old versions without changing their compiled content.
The snapshot's top-level `label` is its generated version name (`Version <N>`);
it is distinct from an optional `label` nested inside an individual table or
cash-register element. The `version`, top-level `label`, `elements`,
`validPositions`, and creation audit fields are immutable after publication.
Activation may update
only `isCurrent`, `effectiveFrom`, `effectiveTo`, `expiresAt`, and the update
audit fields; soft archive adds the paired archive fields and also updates the
update audit fields. Before the first activation a location has no current
snapshot; afterward, the activation state machine keeps exactly one snapshot
current, including while a replacement is pending.

| Attribute | Type |
|---|---|
| `PK` (`LOCATION#<locationId>`) | String |
| `SK` (`LAYOUT#v<N>`) | String |
| `version` | Number |
| `label` | String |
| `isCurrent` | Boolean |
| `effectiveFrom` | String (ISO8601) or Null |
| `effectiveTo` | String (ISO8601) or Null |
| `expiresAt` | String (ISO8601) or Null |
| `elements` | List (Map) |
| `elements[].label` | Nonblank trimmed String, max 128 characters (optional on table and cash-register maps only) |
| `validPositions` | List (Map) |
| `createdBy` | String |
| `createdAt` | String (ISO8601) |
| `updatedBy` | String |
| `updatedAt` | String (ISO8601) |
| `archivedBy` | String, archived snapshots only |
| `archivedAt` | String (ISO8601), archived snapshots only |

On initial publication, `publish-layout` assigns the numeric maximum existing version plus one, including archived versions in that maximum, generates the snapshot's top-level `label` as `Version <N>`, and stores `isCurrent=false`, `effectiveFrom=null`, and `effectiveTo=null`. It initially sets `expiresAt` to the UTC publication time plus 28 days. That value is a pre-activation safety deadline, not the replacement activation cutoff and not immutable content; activation replaces it as described below. Immutable `createdAt` is the publication timestamp used to calculate replacement eligibility. `elements` contains only validated logical layout fields-never the source records' `PK`, `SK`, or unexpected attributes-and preserves floor `name`/`level`, child `floorId`, floor-area and cash-register geometry, an optional door `kind`, and each table's or cash register's optional nested `label`. The only persisted door-kind values are `entrance` and `kitchen`; a legacy door without `kind` remains valid and the field remains absent. A legacy table or cash register without a nested `label` is likewise valid and the field remains absent. A multi-floor snapshot contains every floor and child element for the location and is activated as one unit; activation is not per floor. `validPositions` is currently `[]`; no rule for compiling that reserved field has been specified yet. Publishing an empty `elements` list is allowed because this Lambda has no Location-table access with which to distinguish an empty draft from an unknown location.

**Lifecycle fields:**

- The first activation is immediate when the request omits `effectiveFrom` or supplies an instant at or before server now: the selected snapshot gets `isCurrent=true`, `effectiveFrom=server now`, `effectiveTo=null`, and `expiresAt=null`. A future first activation is not represented by this model and is rejected.
- A replacement is never immediate. In every environment it is eligible at
  local midnight (location `timezone`) of today + 22 days, the day after the
  21-day booking window, counted from the day of the request. Without
  `effectiveFrom`, `cutoverAt` is exactly that midnight. Readers and the
  cutover worker check a floor of the target's `createdAt` plus 21 days minus
  one hour (`shared/availability.layout_cutover_floor`).
- An explicit future `effectiveFrom` supplies the exact cutoff after
  normalization from its timezone-aware ISO 8601 offset to UTC. A new future
  transition must use a whole minute, be at least 60 seconds ahead, and be no
  earlier than the whole-minute ceiling of `eligibleAt`. An explicit instant
  at or before server now requests an atomic immediate replacement, but only
  after eligibility; it cannot bypass the publication delay.
- Before a scheduled cutoff, the old snapshot remains the only
  `isCurrent=true` record and receives `effectiveTo=cutoverAt` and
  `expiresAt=cutoverAt`. The target remains `isCurrent=false`, but receives
  `effectiveFrom=cutoverAt`, `effectiveTo=null`, and `expiresAt=null`.
- Scheduling saves the target's exact prior lifecycle in
  `pendingTargetPreviousLifecycle`. Moving a `scheduled` transition first
  restores that lifecycle, rotates the transition token/name, and then stages
  the new boundary; moving a `scheduling` transition condition-checks its
  already-unstaged snapshots. Cancelling reopens the current lifecycle and
  restores the target only from `scheduled`; a `scheduling` cancellation needs
  no lifecycle writes because staging has not happened yet.
- At cutover, `expire-layout-version` revalidates the target's immutable
  `createdAt` and environment-specific delay, then atomically changes the old
  snapshot to `isCurrent=false`, the replacement to `isCurrent=true`, and
  advances the activation-state record. If state is still `scheduling`
  because Scheduler creation succeeded but lifecycle staging failed, that
  transaction first applies the planned lifecycle boundary. `effectiveTo` is
  the planned/actual end of a serving interval; `expiresAt` is the booking
  cutoff for the current serving snapshot and is null when none is pending.
- Slot-aware readers resolve a valid `scheduled` transition by interval:
  `slotEndUtc <= cutoverAt` uses the current snapshot and
  `slotStartUtc >= cutoverAt` uses the pending snapshot even though it is not
  yet current. Availability omits a slot crossing the cutoff; block creation
  returns `409`. During `scheduling`, only a slot ending at or before the
  cutoff can use the current snapshot. Later-reaching slots, due/overdue
  scheduled state, inconsistent state, and unresolved state races fail
  closed. The public active-layout route remains current-only.
- Unblocking skips every activation and snapshot read so an old or legacy
  manual hold remains removable after a layout change.
- Slot-aware and public readers treat `LAYOUT#ACTIVATION` as authoritative. A
  legacy snapshot with `isCurrent=true` but no state item is not inferred as
  active; calling `activate-layout-version` for that current version
  bootstraps the state machine before those readers can use it.

Pending-management reads the Reservation table: cancelling a pending layout,
or moving it later, is refused (`409` `bookings_on_removed_tables`) while
bookings made on it sit on tables the current layout lacks. This model does
not silently migrate those records.

**Archive fields:** `archivedBy` and `archivedAt` are optional as a pair: both are absent on an ordinary snapshot, and both must be present and valid on an archived snapshot. A partial or malformed pair is inconsistent data. Archiving is a soft-delete operation and never removes the DynamoDB row or compiled content. It sets `archivedBy` to the owner's/super-user's Cognito subject and `archivedAt` to the archive time, and sets `updatedBy`/`updatedAt` to the same values. The snapshot's version remains allocated permanently, preserving reservation references and historical continuity; publishing therefore cannot reuse an archived version number.

Only an inactive version that is neither `LAYOUT#ACTIVATION.currentVersion` nor `pendingVersion` may be archived. A current or pending version is rejected, and an archived version cannot later be selected for activation. Valid archived snapshots are omitted from the protected version list and can never be returned by the public active-layout route. If activation state incorrectly points to an archived snapshot, readers and transition workers treat that as inconsistent state rather than serving or activating it. Repeating archive for an already valid archived version is an idempotent no-op.

The public active-layout read also treats `LAYOUT#ACTIVATION.currentVersion` as authoritative. It performs strongly consistent state → snapshot → state reads and retries once if the pointer changes, preventing a response assembled across a cutover. It validates the same active lifecycle and archive rules and never serves the future pending snapshot. Its customer projection separates floor records into `floors` (`floorId`, `name`, `level`) and returns safe non-floor geometry in `elements`, including `floorArea` and `cashRegister` elements, a door's optional persisted `kind`, and a table's or cash register's optional persisted `label`; snapshot version, lifecycle, audit, DynamoDB, and activation-state metadata are omitted. Legacy tables and cash registers without `label`, legacy doors without `kind`, plus legacy flat and empty active snapshots, remain representable.

### Layout Activation State

Each location that has activated a layout also has one internal coordination item in the Published Layout Snapshot table. Its sort key does not use the `LAYOUT#v` prefix, so snapshot-list and version-allocation queries exclude it.

| Attribute | Type |
|---|---|
| `PK` (`LOCATION#<locationId>`) | String |
| `SK` (`LAYOUT#ACTIVATION`) | String |
| `recordType` (`layoutActivationState`) | String |
| `currentVersion` | Number |
| `revision` | Number |
| `updatedBy` | String |
| `updatedAt` | String (ISO8601) |
| `pendingVersion` | Number, pending activation only |
| `pendingStatus` | String (`scheduling`\|`scheduled`), pending activation only |
| `activationToken` | String, pending activation only |
| `cutoverAt` | String (ISO8601 UTC whole minute), pending activation only |
| `scheduleName` | String, pending activation only |
| `scheduleArn` | String, `scheduled` phase only |
| `pendingTargetPreviousLifecycle` | Map with exactly nullable `effectiveFrom`, `effectiveTo`, and `expiresAt`, new pending activations |

`pendingVersion`, `pendingStatus`, `activationToken`, `cutoverAt`, and
`scheduleName` form one transition and must never be partially populated.
`scheduleArn` must be absent in `scheduling` and present in `scheduled`.
New transitions also store `pendingTargetPreviousLifecycle`; its three values
are the target snapshot's exact pre-staging lifecycle, including nulls, and
remain unchanged when the cutoff is moved. A default `cutoverAt` is the
whole-minute ceiling of
`max(target.createdAt + environment delay, server now + 60 seconds)`; an
explicit cutoff is the caller's exact valid UTC-normalized future minute. A
matching retry may resume the same target with no explicit time or with an
explicit time equal to that stored instant. It preserves the stored cutoff
rather than recomputing it. The version-specific POST route cannot replace an
existing transition with an immediate request, different instant, or target.
The dedicated PUT route can move the same target to another valid future
instant; changing target is DELETE followed by a new POST activation.

`scheduling` is a durable intent created before the external Scheduler call;
it has no `scheduleArn` and does not alter either snapshot's serving
lifecycle. Slot-aware readers may use only its current side through
`cutoverAt`. `scheduled` means the one-time schedule exists, `scheduleArn` is
present, and the old/replacement lifecycle timestamps have been atomically
staged; slot-aware readers may then select either snapshot using the interval
boundary. If a still-future scheduled transition has lost its external
schedule, recovery changes the revision/token/name and recreates it while
preserving the exact stored `cutoverAt`. An at-or-past-due pending transition
is treated as a conflict and is not moved to a later cutoff.

A changed-cutoff reschedule reserves a new `scheduling` transition atomically.
For an already `scheduled` transition, that reservation also restores the
old/current and target lifecycle values before creating the replacement
schedule. Finalizing the replacement stages the new boundary, after which
deletion of the old schedule is best effort. An equal-cutoff request resumes or
verifies the existing transition without rotating it. Cancellation atomically
removes the pending fields;
for `scheduled`, it performs the same lifecycle restoration, while for
`scheduling` it condition-checks unchanged snapshots. No pending transition is
an idempotent cancellation success. Due/overdue or changing state fails closed.
In every case, the old token is made non-authoritative before external cleanup,
so a stale worker invocation cannot commit.

The cutover worker accepts either complete phase: `scheduled` is the normal
path, while a due `scheduling` event recovers the narrow case where schedule
creation succeeded but lifecycle staging failed and the already-created event
reaches the worker. The activation token binds the state, schedule, and worker
event so a stale or retried schedule cannot apply a different activation. On
success, the worker increments `revision`, moves `currentVersion`, and removes
all pending fields. Scheduler metadata and the coordination record are
internal. The public active-layout API reads only the pointer and integrity
fields needed to resolve the current snapshot; it never returns the state item
or pending-transition metadata.

An orphan `pendingTargetPreviousLifecycle` with no core pending fields is
ignored. For compatibility, a legacy `scheduling` transition without the map
can derive it from the still-unstaged target when rescheduled, and cancellation
leaves its snapshots unchanged. A legacy `scheduled` transition without the
map can still cut over normally, but PUT/DELETE management returns `409`
because the target's earlier lifecycle is no longer knowable.

---

## Live Layout Elements

Individual floor storeys, floor areas, walls, doors, windows, tables, and cash registers in a location's floor plan, CRUD'd directly during 3D editing. Staff, owner-users, and super-users have full read/write access; each element is its own item for cheap, granular edits.

| Attribute | Type |
|---|---|
| `PK` (`LOCATION#<locationId>`) | String |
| `SK` (`LAYOUT#ELEMENT#<elementId>`) | String |
| `elementId` | String |
| `type` | String (`floor`\|`floorArea`\|`wall`\|`door`\|`window`\|`table`\|`cashRegister`) |
| `x`, `y`, `z` | Number |
| `width`, `height`, `depth` | Positive Number (required on every type) |
| `rotationY` | Number |
| `name` | Nonblank String, max 128 characters (floors only) |
| `level` | Signed integer (floors only) |
| `floorId` | Nonblank String, max 128 characters (optional on non-floor elements; references a floor `elementId`) |
| `shape` | String (`rect`\|`round`, tables only) |
| `seats` | Positive integer (tables only) |
| `zone` | String (tables only) |
| `label` | Nonblank trimmed String, max 128 characters (optional on tables and cash registers only) |
| `wallId` | Nonblank String, max 128 characters (doors/windows only) |
| `kind` | String (`entrance`\|`kitchen`, optional on doors only) |
| `updatedBy` | String |
| `updatedAt` | String (ISO8601) |

The live table is a mutable draft, so it may temporarily contain missing or
dangling `floorId` relationships while the editor performs several requests.
Deleting a floor is non-cascading: its child elements remain in the draft and
must be moved or deleted explicitly. Floor names and levels do not have a
uniqueness constraint. An existing child can be moved by updating `floorId`,
but the API does not accept null or an empty string to clear it.

Every element type uses the canonical backend 3D geometry fields `x`, `y`,
`z`, `width`, `height`, `depth`, and `rotationY`; dimensions are positive
numbers. A `floor` is the storey record with `name` and `level`. By contrast,
a `floorArea` is a renderable, non-bookable area within a storey. It uses
exactly `type="floorArea"`, the common geometry, and an optional draft
`floorId`, with no floor-area-specific variant fields.

When the frontend adapts a 2D canvas `floorArea`, 50 canvas units equal one
metre. Backend `x` is `canvas x / 50`, backend `z` is `canvas y / 50`, `width`
is `canvas w / 50`, and `depth` is `canvas h / 50`; backend `y` and `rotationY`
are both `0`. The frontend owns and sends an explicit positive `height`. The
backend does not infer it, and the contract intentionally specifies no
required numeric height default.

A door may persist `kind="entrance"` or `kind="kitchen"`. The field is
optional for backward compatibility: its absence means legacy/unspecified,
not either enum value. It may be added or changed by a partial update, but it
cannot be set to null, cleared with an empty string, or stored on another
element type.

A cash register uses exactly `type="cashRegister"` and the shared geometry
fields. Like every non-floor element, it may have a `floorId`; apart from the
optional `label` described below, it has no cash-register-specific fields and
cannot carry floor, table, door, or window variant fields. The casing is part
of the stored contract.

A table or cash register may carry an optional staff-assigned `label` with the
same behavior. Input is trimmed at its edges and must remain nonblank and at
most 128 characters; internal spaces, casing, and Unicode are preserved.
Labels are display values, are not generated by the backend, and have no
uniqueness constraint, including across floors. The element's `elementId`
remains its identity. A label may be added or changed through partial update
but cannot be cleared with null, an empty string, or whitespace. Existing
table and cash-register records without `label` remain valid. Label metadata
does not make a cash register bookable.

`publish-layout` reads every item in this table for a location (`Query` on `PK`,
`SK begins_with "LAYOUT#ELEMENT#"`) and writes them into a new Published Layout
Snapshot version's `elements` list-that's the "compile" step referenced above.
The compile step preserves every `floorArea` and `cashRegister`, their
canonical geometry, a valid door `kind`, and each table's or cash register's
optional `label`; staff version reads and the public active-layout projection
return those values unchanged after label canonicalization.
Publication enforces the relationship boundary:

- If the draft contains at least one floor (the modern multi-floor form), every
  non-floor element, including each `floorArea`, must have a `floorId` matching
  a floor element in that same location-wide draft.
- If the draft contains no floors, non-floor elements must omit `floorId`; this
  preserves legacy flat layouts.
- A floor may have no child elements. Floors themselves never have `floorId`.

Invalid relationships prevent publication; they do not mutate or repair the
draft. Publication does not verify that `wallId` identifies a wall, require a
door/window wall to be on the same floor, enforce geometry containment, or
apply deletion cascades.

Availability and manual block creation validate the complete slot-effective
published snapshot before using its tables. That may be the scheduled pending
snapshot for a slot wholly at or after its cutover. `floor`, `floorArea`, and
`cashRegister` elements are never bookable. Availability ignores all three
types and considers tables across all floors. Each slot identifies its
`layoutVersion`, while each nested table remains only `tableId` and `seats`;
an optional label is validated but does not change that table object. A
`floor`, `floorArea`, or `cashRegister` ID cannot be used as a `tableId` by
block creation.
Manual occupancy keys and public block request/response data remain based on
the table's `elementId`, not its display label; stored manual provenance
remains internal.

The public `/locations/{locationId}/layout/active` route reads only the
Published Layout Snapshot table. It never reads this mutable live table, so
customers cannot see unpublished editor changes.

`floorArea` and `cashRegister` elements use the same Live Layout Element and
Published Layout Snapshot tables, routes, environment variables, and IAM
permissions as the existing layout types; neither type adds a separate
resource. Optional table and cash-register labels use this same layout
lifecycle and likewise add no route, table, environment variable, or IAM
permission.

---

## Reservations

Full customer booking record, including the reserved amount and the layout version referenced at booking time. The customer selects only a start time; the occupancy end time is derived from the booking time rule of the start (`bookingTimeRules`, else `bookingDurationHours`) **at booking time** and frozen on the record together with the rule (`bookingRule`; `extendedMinutes` = minutes staff extended beyond it, 0 when shortened) - a later change to the location's policy never retroactively changes an existing reservation's `endsAt`. Only staff change it afterwards (extend or shorten, docs/RESERVATIONS.md).

No charge happens at booking - the card is saved via a Stripe SetupIntent instead. It's only charged if the customer cancels less than 24 hours before the booked time, or doesn't show up; never charged if they arrive or cancel 24+ hours in advance.

| Attribute | Type |
|---|---|
| `PK` (`LOCATION#<locationId>`) | String |
| `SK` (`RESERVATION#<date>#<reservationId>`) | String |
| `reservationId` | String |
| `locationId` | String |
| `customerName` | String |
| `customerEmail` | String |
| `customerPhone` | String |
| `tablePositions` | List (String) |
| `layoutVersion` | Number |
| `amount` | Number |
| `status` | String (`pending`\|`reserved`\|`arrived`\|`cancelled_no_charge`\|`cancelled_charged`\|`cancelled_charge_failed`\|`no_show_charged`\|`no_show_charge_failed`) |
| `bookedFor` | String (ISO8601) |
| `endsAt` | String (ISO8601) |
| `stripeCustomerId` | String |
| `stripePaymentMethodId` | String |
| `stripePaymentIntentId` | String - only set if a charge actually occurs |
| `guaranteeLink` | Map - phone bookings with a card link only: `url` (the short or long card page link; a bearer link, never in a view, history, log or export), `page` (`stripe`\|`site`), `by` (`booqy`: Booqy texted it for a staff booking; `caller`: the AI phone agent did), `sends` (card link SMS so far, at most 3), `textedAt` (ISO8601, Booqy's last SMS). docs/RESERVATIONS.md "Phone bookings" |
| `ttl` | Number (Unix epoch) |

`status` is exactly the state machine in `LAMBDA_REFERENCE.md`'s "Reservation status state machine" section, and `notification`'s DynamoDB Stream filters key off this same field. The "24 hours before booked time" cutoff compares against `bookedFor`, not `endsAt`.

---

## Location

Directory of all restaurant locations, created by an owner or super-admin when onboarding a new location. Also stores per-location booking policy.

| Attribute | Type |
|---|---|
| `PK` (`PLATFORM`) | String |
| `SK` (`LOCATION#<locationId>`) | String |
| `locationId` | String |
| `name` | String |
| `address` | String |
| `email` | String |
| `phoneNumber` | String (E.164) |
| `timezone` | String (IANA timezone, e.g. `Europe/Stockholm`) |
| `businessHours` | Map (lowercase weekday to a list of `{opensAt, closesAt}` maps) |
| `bookingDurationHours` | Number |
| `gracePeriodHours` | Number |
| `bookingTimeRules` | Map, optional (booking length per start time, extension; shared/booking_rules.py) |
| `createdBy` | String |
| `createdAt` | String (ISO8601) |
| `updatedBy` | String |
| `updatedAt` | String (ISO8601) |

`PK` is the fixed literal string `PLATFORM` for every item in this table - every location lives in one partition. Listing all locations is a `Query` on `PK = "PLATFORM"`, `SK begins_with "LOCATION#"`; fetching one is a direct `GetItem` on `PK="PLATFORM", SK=f"LOCATION#{locationId}"`.

New records require a valid contact `email` of at most 320 characters and an E.164 `phoneNumber`, for example `+46812345678`. Existing records created before contact details were introduced may omit both fields and remain readable. A legacy record's first contact update supplies both fields; storing only one is inconsistent.

The public-info API exposes only `locationId`, `name`, `address`, `timezone`,
and `businessHours`, plus `email` and `phoneNumber` when both exist. It
deliberately excludes `bookingDurationHours`, `gracePeriodHours`, audit fields,
DynamoDB keys, and unknown stored attributes. Protected location APIs continue
to return the complete logical record.

New records initialize `updatedBy`/`updatedAt` to the same values as `createdBy`/`createdAt`. An effective partial update changes `updatedBy`/`updatedAt`; an idempotent no-op preserves them. Legacy records created before update auditing may omit these two fields and remain readable.

Deleting a location is a hard, non-cascading delete of this directory item only. It does not remove or validate User, Menu, Layout, Reservation, or other location-scoped records. Those records can remain orphaned, and a Lambda without Location-table access can continue to return them. A future archival or cascading workflow requires an explicit cross-table design rather than being inferred from this table operation.

`businessHours` contains all seven lowercase weekday names. Each value is a list of non-overlapping, same-day intervals using 24-hour `HH:MM` strings; an empty list means the location is closed that day. `timezone` determines how these local wall-clock times are interpreted, including daylight-saving transitions.

`gracePeriodHours` is what `stripe-webhook` uses to compute `run_at` when scheduling the one-time `no-show-check` EventBridge Scheduler invocation (see that function's section in `LAMBDA_REFERENCE.md`).

---

## PaymentDelinquency

One record per failed charge, keyed by phone number so you can look up "does this person have unpaid debt" at booking time.

| Attribute | Type |
|---|---|
| `PK` (`PHONE#<normalizedPhoneNumber>`) | String |
| `SK` (`DEBT#<reservationId>`) | String |
| `reservationId` | String |
| `locationId` | String |
| `customerEmail` | String |
| `customerPhone` | String |
| `stripeCustomerId` | String - needed to issue the retry charge/Checkout Session against Stripe |
| `amount` | Number |
| `reason` | String (`no_show`\|`late_cancellation`) |
| `attemptCount` | Number |
| `lastAttemptAt` | String (ISO8601) |
| `nextRetryAt` | String (ISO8601) |
| `paymentLinkUrl` | String - set once retries are exhausted |
| `paymentLinkSentAt` | String (ISO8601) |
| `status` | String (`retrying`\|`payment_link_sent`\|`paid`\|`written_off`) |
| `paid` | Boolean |
| `paidAt` | String (ISO8601), only set once paid |
| `stripePaymentIntentId` | String - whichever attempt actually succeeded |
| `createdAt` | String (ISO8601) |

**Phone number normalization matters here** - `PK` is keyed on a *normalized* phone number, so `create-pending-reservation`'s delinquency check and whatever writes this table on charge failure (`no-show-check` / `stripe-webhook`) both need to normalize the same way (e.g. E.164) before building the key, or lookups will silently miss real matches.

`reason` values (`no_show`\|`late_cancellation`) map onto the Reservation `status` values that create a delinquency record: `no_show_charge_failed` → `reason="no_show"`; `cancelled_charge_failed` → `reason="late_cancellation"`.

---

## Table Orders

Staff table orders ("Bordsbeställning", docs/TABLE_ORDERS.md): one open tab per table, items by course, rounds of kitchen and bar tickets. Its own table (`TABLE_ORDER_TABLE_NAME`) with no stream and no index, so accounting, Statistik, finance-rollup, guest CRM, marketing, notification and data-retention never see it. Read and written only by `table-order` (`shared/table_orders.py`). Amounts are öre and only a reference for the restaurant's own till: no payment is taken or recorded.

All rows of a location share `PK` = `LOCATION#<locationId>`.

| `SK` | Row |
|---|---|
| `TAB#<openedDate>#<tabId>` | The tab (`openedDate` = location-local YYYY-MM-DD at open) |
| `TID#<tabId>` | Pointer `{date, ttl}`, so a tab loads by id |
| `OPEN#<tableId>` | Lock `{tabId, date, ttl}` while the table has an open tab |
| `REQ#<requestId>` | Idempotency `{tabId, round?, action, at, ttl}` |
| `STATE` | `{version}`, ADD 1 on every write (cheap poll) |

Tab row:

| Attribute | Type |
|---|---|
| `tabId`, `tenantId`, `locationId` | String (`tabId` 32 lowercase hex) |
| `status` | String (`open`\|`closed`) |
| `tableId`, `tableLabel`, `floorName` | String (layout element id; label and floor snapshotted at open and move) |
| `openedDate` | String (YYYY-MM-DD) |
| `covers` | Number (1-50, optional) |
| `reservationId`, `guestName` | String (optional; the booking's guest snapshotted at open, or typed for walk-ins) |
| `note` | String (optional, max 200) |
| `items` | List of Map: `itemId` (12 hex), `menuItemId`, `name`, `unitPrice` (öre, options included), `quantity`, `options` [{group, choice}], `note?`, `allergy`, `alcohol`, `course` (`drinks`\|`starters`\|`mains`\|`desserts`\|`other`), `category?`, `categoryName?`, `station?`, `components?`, `stationId`, `stationName`, `state` (`held`\|`sent`\|`void`), `round?`, `addedAt`, `addedBy`, `addedByName`, `voidedAt?`, `voidedBy?`, `voidedByName?`, `voidReason?` (`wrong`\|`guest_changed`\|`other`\|`before_send`\|`closed`), `voidRound?`, `splitFrom?`; max 150 |
| `rounds` | List of Map: `round`, `kind` (`order`\|`fire`\|`void`\|`move`), `at`, `by`, `byName`, `sourceId` (`<tabId>r<round>`), `courses`, `itemIds`, `dispatched`, `stations` [{stationId, stationName, printers, fallback}], `reason?`, `note?`, `fromTable?`, `toTable?`, `fromLabel?`, `toLabel?`; max 60 |
| `nextRound` | Number |
| `referenceTotal` | Number (öre, non-void items) |
| `openedAt`, `openedBy`, `openedByName` | String |
| `closedAt`, `closedBy`, `closedByName`, `closeReason` | String (`closeReason` = `paid_elsewhere`) |
| `version` | Number (optimistic lock, +1 per write) |
| `updatedAt` | String (ISO8601) |
| `history` | List of Map `{action, at, by, byName, ...}`, last 100 |
| `ttl` | Number (Unix epoch) |

### Retention

| Row | Kept |
|---|---|
| Closed tab (guest name) | 14 days after close (`ttl`) |
| Open tab, `OPEN#` lock | 48 hours after its last write |
| `REQ#` | 24 hours |
| `TID#` | A day longer than its tab |
| `STATE` | Stays (a counter, no personal data) |

tenant-purge does not delete these rows: TTL clears a closed restaurant's tabs within 14 days (accepted trade-off). data-retention does not read this table.
