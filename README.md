# application

Python Lambda backend for the reservation platform. Each function in
`functions/` is built and deployed as its own container image, on its own
ECR repository, defined in the separate `infrastructure` repo.

## What to read first

**`docs/LAMBDA_REFERENCE.md`** is the single source of truth for what every
function should do, which AWS resources it can access, what environment
variables it has, and how it's invoked (API Gateway route, DynamoDB Stream,
or EventBridge Scheduler). You should be able to implement any
function from that document alone, without needing to read the Terraform in
the `infrastructure` repo.

It's copied here (not just linked) so this repo is self-contained. It's
maintained in `infrastructure`'s repo root - if it changes there, re-copy it
here rather than editing this copy directly.

## Layout

```
shared/                        Common helper package, imported by every function's app.py
  auth.py                      JWT claims / Cognito group helpers for JWT-protected routes
  responses.py                 API Gateway v2 proxy response builders
  dynamo.py                    Thin boto3 DynamoDB resource helper

functions/<name>/
  app.py                       Lambda handler - its module docstring summarizes the
                                trigger, purpose, environment variables, and resources
  requirements.txt             Third-party deps beyond boto3 (which the base image
                                already includes). Pre-filled with `stripe` for the
                                3 functions that need it.
  Dockerfile                   Builds this function's container image

docs/LAMBDA_REFERENCE.md       Full per-function reference (see above)
docs/openapi.yaml              OpenAPI 3.0 contract for implemented HTTP endpoints
```

Implementation is incremental. Completed handlers have unit tests under `tests/`;
functions scheduled for later tasks may still return `501 not implemented` or raise
`NotImplementedError`. The OpenAPI document includes only implemented HTTP routes.

## Building a function's image

Build context is the **repo root**, not the function's own directory - each
Dockerfile `COPY`s both `shared/` and its own `functions/<name>/`:

```bash
docker build -f functions/get-location/Dockerfile -t get-location:latest .
```

## CI/CD

`.github/workflows/dev.yml` (branch `dev`) and `prod.yml` (`main`) run
`reusable_cicd.yml`: tests, image builds, a push to ECR, a blue/green
release of each function through CodeDeploy (production: 10 % of the
traffic for 5 minutes, rolled back automatically if the function's alarms
fire; dev: all at once) and a smoke test. The infrastructure repo's
`docs/RELEASES.md` has the whole picture.

A push builds, pushes and releases only the functions whose code differs
from what is live. `scripts/changed-functions.sh` reads the image behind
each function's `live` alias (every image is tagged with the commit it was
built from) and asks git whether `functions/<name>/`, `requirements.txt`
or a file under `shared/` that the function reaches differ between that
commit and the pushed one. `scripts/function_deps.py <name>` lists those
files by reading the imports (nothing is run), so `shared/` and
`functions/` must not import with `importlib` or `__import__`. The table
it prints, with the reason per function, is also in the run's summary.

- `functions/<name>/**` changed: that function is released.
- `shared/**/*.py` changed: the functions that import it, directly or
  not (at the pushed commit or at the live one), are released.
- `requirements.txt` changed: every function is released.
- Any other file under `shared/` (JSON, certificates, audio) changed: every
  function whose image has `shared/` is released, without a look at the
  imports.
- Released regardless: a new function folder, a function whose live image
  carries no commit tag (the placeholder image from the infrastructure
  repo's first deploy), a live commit that is not in the clone (rewritten
  history) and a function the script cannot read. When `shared/` changed,
  also a function whose list of shared files is empty or cannot be made (a
  file that does not parse, an import that does not resolve).
- Comparing against the live commit, not the push range, also covers a
  push whose release failed, a "Redeploy a commit" run and a configuration
  release from the infrastructure repo.
- Pull requests build every image; nothing is released.
- Images are pushed four at a time and released 14 at a time; the release
  script waits for a running release of the same function instead of
  failing.
- Tests run in parallel (`pytest -n auto`, pytest-xdist). Every test brings
  its own moto mock and sets env vars with `monkeypatch`, so new tests must
  do the same: no module-level AWS state, no shared files, no fixed ports.

To force a full release: Actions, the environment's workflow ("Dev
Application CI/CD" or "Prod Application CI/CD"), "Run workflow" from `dev`
or `main` with "all" ticked (an empty commit releases nothing: nothing
differs).

`scripts/check-image-imports.sh <image>...` imports `app.handler` inside
built images, with no network and dummy variables, and fails on a missing
module or a syntax error.

Locally, with credentials for the environment,
`ENVIRONMENT=dev bash scripts/changed-functions.sh` prints the table and
writes `functions.txt` without releasing anything;
`bash scripts/changed-functions-test.sh` tests the script against a fake
`aws` and a throwaway git repository.

## Local dev

```bash
python3 -m venv .venv
source .venv/bin/activate   # .venv\Scripts\activate on Windows
pip install -r functions/<name>/requirements.txt boto3
```

For the complete test toolchain on Windows PowerShell, activate the virtual
environment and install the repository's development requirements:

```powershell
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
python -m pytest -q -n auto
```

`shared/` is a plain Python package (`shared/__init__.py` exists) - as long
as you run things from the repo root, `from shared.auth import get_claims`
etc. resolves the same way it does inside the container.

## OpenAPI and Swagger UI

Validate the OpenAPI 3.0 document and its implemented-route guard locally:

```powershell
python -m openapi_spec_validator docs\openapi.yaml
python -m pytest -q tests\test_openapi.py
```

Run Swagger UI from the repo root, then open `http://localhost:8081`:

```powershell
docker compose up -d swagger-ui
docker compose logs swagger-ui
```

`contracts/routes.json` is a copy of the API Gateway routes (method, path,
auth) from the infrastructure repo. After a route changes there, run
`python3 generate_routes.py` in `network/api-gateway/` and copy its
`routes.json` over this one. `tests/test_openapi.py` fails on a restaurant
or guest route that neither `docs/openapi.yaml` nor a fragment describes,
unless it is in `contracts/undocumented-routes.txt`, a list that only
shrinks.

In Swagger's **Servers** selector, replace the `apiId` value (`replace-me`) with
the deployed dev HTTP API ID and change `region` if needed. For a protected
operation, select **Authorize** and paste the Cognito access token itself (do
not include the `Bearer ` prefix). Swagger UI displays and calls the API; it
does not start or proxy the Lambda backend.

The OpenAPI file is the client-facing documentation and testing contract. It
does not provision API Gateway: Lambda integrations, routes, CORS, and the JWT
authorizer remain owned by the separate `infrastructure` repository.

### Public customer reads

`GET /locations/{locationId}/public-info` and
`GET /locations/{locationId}/layout/active` are public (`NONE` auth) customer
routes. The first returns only `locationId`, `name`, `address`, `timezone`,
`businessHours`, and-when present as a valid pair-`email` and `phoneNumber`.
It never exposes booking policy, audit fields, DynamoDB keys, or unexpected
stored attributes.

The active-layout route returns `{"floors": [...], "elements": [...]}`. Each
floor contains only `floorId`, `name`, and `level`; renderable non-floor
elements contain their validated geometry, optional `floorId`, and applicable
table, cash-register, door, or window fields. A table or `cashRegister` may
include its optional persisted `label`. A `floorArea` is a renderable,
non-bookable element distinct from the `floor` storey record; it has the common
geometry and optional `floorId`, with no additional type-specific fields. A
`cashRegister` has the same common geometry and optional `floorId`. A door may
include the persisted `kind` value `entrance` or `kitchen`; its absence means
the door is legacy/unspecified.
It never exposes snapshot versions, lifecycle timestamps, audit data, DynamoDB
keys, or the activation-state item. Both exact routes must remain
unauthenticated in API Gateway.

The menu route family deliberately splits reads from writes. Both
`GET /locations/{locationId}/menu` and protected GET requests below
`/locations/{locationId}/menu/{proxy+}` integrate with `get-menu`.
`POST`, `PUT`, and `DELETE` requests below the greedy route integrate
with `manage-menu`. The bare GET has no authorizer; the greedy GET route
uses the JWT authorizer and must retain the path-parameter name `proxy`.

## Multi-floor layout workflow

The layout editor stores floors and their contents as elements in one mutable
draft per location. When the user adds a floor, create an element with
`type: "floor"`, retain the returned `elementId`, and send that value as
`floorId` on each `floorArea`, wall, door, window, table, or `cashRegister`
placed on that floor. A floor area uses exactly `type: "floorArea"` (including
casing). It is the renderable area within a storey, not the `floor` storey
record itself, and is never bookable. It uses the common canonical 3D geometry
fields (`x`, `y`, `z`, `width`, `height`, `depth`, and `rotationY`) plus an
optional `floorId`, with no extra variant fields. Width, height, and depth must
be positive. A cash register similarly uses exactly `type: "cashRegister"`,
the common geometry fields, and an optional `floorId`. To render one canvas,
list the location's layout elements and filter non-floor elements by the
selected floor's `elementId`.

For a `floorArea` created from the 2D editor, the frontend adapter uses 50
canvas units per metre. It sends `canvas x / 50` as backend `x`, `canvas y / 50`
as backend `z`, `canvas w / 50` as `width`, and `canvas h / 50` as `depth`; it
sends backend `y = 0` and `rotationY = 0`. The frontend also owns and sends an
explicit positive `height`. The backend does not infer one, and this contract
does not prescribe a numeric height default.

A table or cash register may also carry a staff-assigned `label`, for example
`"Patio 4"` or `"Front till"`. The frontend sends that field in the element's
create/update payload and renders the returned value instead of deriving a
position-dependent label such as `T${index + 1}`. Surrounding whitespace is
trimmed; the remaining value must be nonblank and at most 128 characters.
Labels are not generated and need not be unique, including across floors. The
element's `elementId` remains its stable identity. Existing tables and cash
registers without `label` remain valid and may use a frontend fallback until
staff assigns one. Cash-register label metadata does not turn the fixture into
a bookable table.

Publishing and activation are location-wide: one version contains every floor
and all of their elements, and the whole version is activated together.
Publishing alone leaves the snapshot inactive. The first activation is
immediate. A replacement never is: in every environment it takes effect at the
earliest at local midnight of today + 22 days (the day after the 21-day booking
window, `shared/availability.earliest_layout_cutover`), and a default request
schedules exactly that midnight. Owners and super-users can move the same pending target with
`PUT /locations/{locationId}/layout/pending-activation` and the required body
`{"effectiveFrom":"<future whole-minute ISO 8601 timestamp>"}` (or
`{"effectiveDate":"YYYY-MM-DD"}`). Normal success is `202`. `DELETE` on the same
route cancels a still-future transition and is idempotent with an empty `204`;
due/overdue or unsafe state returns `409`. To
choose another version, cancel first and then call the existing version
activation POST. Legacy flat drafts with no floor elements and no `floorId`
values remain valid. Draft editing is intentionally non-cascading, so deleting
a floor does not delete its children; move or delete those children before
publishing again. A draft `floorArea` may omit `floorId` while it is being
edited, but once a draft contains floor storeys, publication requires it (and
every other non-floor element) to reference a valid floor in that same draft.

Availability returns slot starts on local dates from today through today + 21
days (whole days in the location's time zone; today's start at least 30
minutes from now), the same window for guests, staff and the phone agent.
Every slot includes the published
`layoutVersion` effective for its whole interval, while each available table
still contains only `tableId` and `seats`; adding a display label does not
change the table object. At a scheduled cutover, slots ending at or before it
use the current version, slots starting at or after it use the pending version,
and crossing slots are omitted. Block creation follows the same boundary but
rejects a crossing slot with `409`. It stores the selected version only as
internal occupancy provenance and does not add `layoutVersion` to the block
request or response. Unblocking does not resolve layout state. Cash registers
and floor areas are renderable elements, not bookable tables: availability
ignores them and the table-block endpoint cannot target their IDs. An optional
cash-register label does not change that rule. The block route continues to
receive the table's `elementId` as `tableId`, never its label.

From the day after a switch is booked, guests can book on the pending layout
(its cutover is inside the booking window). Cancelling the switch, or moving it
later, is therefore refused with `409` `bookings_on_removed_tables` while such
bookings sit on tables the current layout lacks, as an activation is refused
while bookings after the cutover sit on tables the new layout removes. Staff
move those bookings first; nothing is migrated silently.

The public active-layout read separates published floor records into `floors`
and returns floor areas, walls, doors, windows, tables, and cash registers in
`elements`. A client selects a floor by `floorId` and filters `elements` by that
value. A `floorArea` and its canonical geometry are preserved through
publication and returned to both staff version reads and this public response.
Door `kind`, when present, follows the same lifecycle so clients can
distinguish an `entrance` from a `kitchen` door. Existing doors without `kind`
remain valid and should be rendered as an unspecified door. A table's or cash
register's optional `label` is likewise returned unchanged after its initial
trimming. Legacy flat layouts return an empty `floors` array and elements
without `floorId`.

Floor-area and cash-register support reuse the protected layout-element CRUD,
the existing publish/activate workflow, and the public active-layout read.
They add no API route, DynamoDB table, environment variable, or IAM permission.
Optional table and cash-register labels reuse those same resources and
likewise require no new route, table, environment variable, or IAM permission.

Deploy this additive contract in compatibility order because each Lambda image
contains its own snapshot validator: update `list-layout-version`,
`get-availability`, and `block-table` first, then `publish-layout`, and finally
`manage-layout-element`. That keeps every deployed reader able to understand
newly written `floorArea` elements and cash-register labels even if a rollout
stops partway through. An atomic deployment of all five images is also safe.

For pending-activation management, deploy compatible layout readers and
`expire-layout-version` before `activate-layout-version`. Check for legacy
`scheduled` state records without `pendingTargetPreviousLifecycle` and let
them finish or remediate them deliberately before enabling the controls.
Infrastructure must route the exact JWT-protected
`PUT /locations/{locationId}/layout/pending-activation` and
`DELETE /locations/{locationId}/layout/pending-activation` operations to the
existing activation Lambda and add route-scoped invoke permissions. No new
Lambda, table, environment variable, or execution-role permission is required.

Stop and remove the local documentation container when finished:

```powershell
docker compose down
```

Swagger's requests originate in the browser. The selected API must allow
`http://localhost:8081` in its API Gateway CORS configuration even if the same
request already works from Postman or PowerShell. Admin origins must allow
`PUT`, `DELETE`, `Authorization`, and `Content-Type`; CORS preflight must not
require JWT authorization.

## Conventions (see docs/LAMBDA_REFERENCE.md for the full version)

- Every env var is read with `os.environ["NAME"]` at module import time (not
  `.get()`) - a missing env var should fail loudly at cold start, not
  silently at first use.
- JWT-protected routes: API Gateway only proves *a* valid staff account made
  the request. Checking *which* Cognito group they're in, and whether
  they're allowed to act on a specific `locationId`, is the handler's job -
  use `shared.auth.require_group()` / `shared.auth.get_sub()`.
- `NONE`-auth routes are intentionally public - customers never have
  Cognito accounts, so don't add JWT checks to those route branches.
  Authorization is route-specific: `get-menu`, `get-location`, and
  `list-layout-version` each serve public and protected routes. Dispatch only
  from the documented route identity (`routeKey` or path parameter), never
  from the presence of an authorization header or JWT claims.
- Never hardcode table/bucket names - always read them from env vars, since
  the same image runs unmodified against dev and production resources.
