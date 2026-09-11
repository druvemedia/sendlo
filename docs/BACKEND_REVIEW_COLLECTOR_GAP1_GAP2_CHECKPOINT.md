# Backend Review Collector — GAP-1 / GAP-2 Checkpoint

Date: 2026-09-11
Scope: `sendlo-backend` only. No frontend repo (`products/Sendlo`,
`products/sendlo-collector`, `products/sendlo-admin`) was modified.

## 1. Executive Summary

GAP-1 (admin-service → review-service proxy) and GAP-2 (Review Collector
RBAC permissions + role grants) are both **IMPLEMENTED** for every
capability that actually has an upstream review-service route. Three
capabilities the frontend audit may have expected — catalog GET,
business-context GET, and business lookup/list — have **no** review-service
route at all (verified by reading review-service's source directly, not
assumed) and are documented as out-of-scope remaining gaps rather than
invented. All new code follows existing admin-service conventions
(`ServiceClient`, `require_permission`, the `*AdminService` audit-wrapper
pattern, the Alembic permission-migration template). 98 new/modified tests
pass against a live, non-mocked review-service; the full admin-service
regression suite and review-service's own suite were both re-run and their
failures attributed to pre-existing environment gaps unrelated to this diff.

## 2. Baseline

- Confirmed admin-service's existing internal-proxy pattern
  (`app/clients/service_client.py`'s `ServiceClient`) and per-service
  typed-client convention (e.g. `InstagramServiceClient`) — reused as-is,
  zero changes to the underlying auth/error-mapping logic except one
  additive optional parameter (see §9).
- Confirmed `require_permission(code)` in `app/api/deps.py` is the sole
  RBAC gate on every admin route, and admin JWTs are validated in a
  separate trust domain from creator/owner JWTs.
- Confirmed the RBAC data model (`admin.permissions`,
  `admin.role_permissions`, `admin.admin_roles`,
  `admin.admin_user_roles`) and that `RbacService.get_effective_permissions`
  gives SUPER_ADMIN every permission row implicitly, with no
  `role_permissions` insert required.
- Confirmed the shared-lib service-credential mechanism
  (`sendlo_shared.security.service_credential.build_admin_service_auth_dependency`)
  already exists on both sides (admin-service's `ServiceClient` sends it;
  review-service's `app/api/deps.py::get_admin_service_caller` already
  validates it) — **zero shared-lib changes needed**.
- Read review-service's actual route/schema/service source
  (`app/api/v1/internal/{ai_providers,catalog,business_context,
  questionnaire_drafts}.py` and their schemas/services) fresh in this
  phase to build the real contract, per instruction not to assume it.
- Read the Alembic permission-migration template
  (`c7d4b91a2e63_automation_instagram_read_permissions.py`) and the test
  templates (`test_features_api.py`, `tests/_helpers.py`,
  `test_rbac_permission_matrix.py`) used as the exact structure for new
  code.

## 3. GAP-1 Implementation

Implemented as a new typed client (`app/clients/review_service_client.py`),
a thin request/response schema module (`app/schemas/review_admin.py`), an
audit-wrapping service (`app/services/review_admin_service.py`), and a
router (`app/api/v1/review.py`) mounted at `/api/v1/admin/review` — the
same four-layer shape as every other admin-service proxy integration.

Every mutating call is audited via the existing `AuditLogRepository`
(success and failure both recorded); read-only calls are not audited,
matching the existing convention. `set_business_context` audits only the
list of changed field *names*, never their values, since that payload can
carry a business's real brand-voice/instruction text — documented
explicitly in the module docstring.

**Status: IMPLEMENTED** for all 9 routes backed by a real upstream route.
**NOT APPLICABLE** for catalog GET, business-context GET, and business
lookup — no upstream route exists (see §4, §13).

## 4. Proxy Route Matrix

| Admin route | Review-service route | Method | Admin permission | Review-service auth | Request body | Response | Error mapping |
|---|---|---|---|---|---|---|---|
| `GET /api/v1/admin/review/ai/providers` | `GET /api/v1/internal/review/ai/providers` | GET | `review_ai.read` | admin-service credential | — | `AIProviderConfigListResponse` | standard |
| `PUT /api/v1/admin/review/ai/providers` | `PUT /api/v1/internal/review/ai/providers` | PUT | `review_ai.manage` | admin-service credential | `ReviewAIProvidersReplaceRequest` | `AIProviderConfigListResponse` | 422 passthrough (incl. provider-enum rejection) |
| `PUT /api/v1/admin/review/catalog` | `PUT /api/v1/internal/review/catalog` | PUT | `review_catalog.manage` | admin-service credential | `ReviewCatalogUpsertRequest` | upsert result | standard |
| `POST .../catalog/services/{service_id}/questionnaire-drafts` | same | POST | `review_catalog.manage` | admin-service credential | `ReviewGenerateDraftRequest` | draft version | 60s timeout, not shared 10s default |
| `GET .../catalog/services/{service_id}/questionnaire-drafts` | same | GET | `review_catalog.read` | admin-service credential | — | list (DRAFT only) | standard |
| `GET .../questionnaire-drafts/{version_id}` | same | GET | `review_catalog.read` | admin-service credential | — | one version | 404 |
| `POST .../{version_id}/publish` | same | POST | `review_catalog.manage` | admin-service credential | — | `PublishDraftResponse` | 409 if not DRAFT |
| `POST .../{version_id}/discard` | same | POST | `review_catalog.manage` | admin-service credential | — | `DiscardDraftResponse` | 409 if not DRAFT |
| `PUT /api/v1/admin/review/businesses/{business_id}/context` | `PUT /api/v1/internal/review/businesses/{business_id}/context` | PUT | `review_context.manage` | admin-service credential | `ReviewBusinessContextIn` | new context version | 404 if business missing |
| `GET /api/v1/admin/review/businesses*` | — | — | — | — | — | — | **404 — no such route registered; no upstream capability exists** |

`service_id`/`version_id`/`business_id` are `uuid.UUID`-typed path
parameters — malformed values 422 before any network call.

Full narrative and rationale in `docs/REVIEW_ADMIN_GAP_CONTRACT_BACKEND.md`.

## 5. GAP-2 Permission Catalog

Added by migration `e2b6a4d91f73_review_collector_permissions.py`:

| Code | Semantics |
|---|---|
| `review_ai.read` | View global AI provider fallback chain |
| `review_ai.manage` | Modify global AI provider fallback chain |
| `review_catalog.read` | View global catalog / questionnaire drafts |
| `review_catalog.manage` | Modify catalog; generate/publish/discard drafts |
| `review_context.manage` | Set a business's SUPER_ADMIN context override |

No `review_context.read` was created — no upstream GET exists to back
it, so per instruction it was not invented.

**Status: IMPLEMENTED.**

## 6. Role Grants

| Role | Permission | Reason |
|---|---|---|
| SUPER_ADMIN | all 5 `review_*` codes | Implicit — `RbacService` gives SUPER_ADMIN every row in `permissions`; migration inserts zero `role_permissions` rows, same convention as `users.hard_delete`/`subscriptions.hard_delete`/`plans.free.write`. |
| ADMIN, SUPPORT, OPERATIONS, ANALYST, FINANCE | none | These gate mutating, platform-wide Review Collector configuration, not passive read-alongside-operational-data visibility (unlike `automations.read`/`instagram.read`, which several of these roles do hold). |
| Business owners (creator JWT domain) | none — not applicable | Separate trust domain entirely; a creator/owner JWT fails to even decode against admin-service's JWT secret/issuer/audience, so it can never reach `require_permission`. |

No new role was created. **Status: IMPLEMENTED.**

## 7. Authentication / Authorization Flow

1. Browser → admin-service with an admin JWT, validated against
   admin-service's own JWT trust domain (separate secret/issuer/audience
   from creator JWTs).
2. `require_permission(<code>)` dependency chain: `get_current_admin_id`
   → `RbacService.has_permission` → 403 `ForbiddenException` if missing.
3. admin-service → review-service: `ServiceClient` sends
   `Authorization: Bearer <ADMIN_SERVICE_CREDENTIAL>` +
   `X-Admin-Service-Identity: admin-service` + `X-Admin-User-ID` (+
   `X-Admin-Action-ID` for mutating calls); review-service's
   `get_admin_service_caller` dependency (already existed, unmodified)
   validates the shared secret via constant-time comparison.

No browser-supplied token or credential is ever forwarded to
review-service; review-service is never reachable from the browser.

## 8. Business/Tenant Isolation

Review Collector admin routes are platform-wide by design, matching
review-service's own implementation
(`BusinessContextService.upsert_admin_version` calls `get_by_id`, not an
owner-scoped `get_owned`). This platform-wide reach is gated by the
`review_*` permission (SUPER_ADMIN only) on every route — not inherited
implicitly. Path-typed UUIDs reject malformed ids before any lookup;
nonexistent business/service/version ids surface review-service's own 404
rather than a 500 or silent no-op. No endpoint here uses or could be
confused with an owner-only ownership check.

**Status: IMPLEMENTED.**

## 9. Error / Timeout Behavior

- Standard `ServiceClient` status mapping reused unchanged: 404→404,
  401/403→401, 409→409 (message preserved), 422→422 (errors preserved),
  429→429, any other ≥400 or a connection failure/timeout→502. No
  review-service stack trace is ever surfaced.
- Added one backward-compatible optional `timeout: float | None = None`
  parameter to `ServiceClient.request()` (defaults to the existing shared
  `service_call_timeout_seconds`, 10s, when omitted — every pre-existing
  caller is unaffected). Only the questionnaire-draft generate route
  passes an explicit longer timeout
  (`REVIEW_QUESTIONNAIRE_GENERATE_TIMEOUT_SECONDS`, default 60s), because
  review-service runs a real AI provider chain synchronously there,
  bounded server-side at ~45s + 5s grace.
- Verified via tests: 200, 404 (unknown draft/business), 409 (re-publish,
  discard-of-published), 422 (schema violations + the AI-provider enum
  rejection), 401 (unauth/malformed/creator JWT), 403 (missing
  permission).

**Status: IMPLEMENTED.**

## 10. Security / SSRF Review

- Diffed all new/modified files for secrets, tokens, hardcoded
  credentials, or logged sensitive values — none found. Business-context
  audit entries log only field *names* changed, never values.
- The proxy's upstream base URL (`REVIEW_SERVICE_URL`) is a fixed,
  server-configured value read once at client construction — no request
  parameter, header, or body field ever influences the upstream host.
  This forecloses the SSRF class entirely: there is no code path by which
  a caller can direct a request anywhere other than the one hardcoded
  review-service base URL.
- No new internal secret type was introduced; the existing
  `ADMIN_SERVICE_CREDENTIAL` mechanism (already used by every other
  admin-service integration) is reused verbatim.
- No `Authorization` header or arbitrary header from the inbound browser
  request is ever forwarded downstream — only the fixed service-credential
  headers `ServiceClient` always sends.
- Confirmed no route lets a caller escalate privilege: every mutating
  route requires its specific `review_*.manage` code; read routes require
  the corresponding `.read` code; none accept a permission code as input.

**Status: IMPLEMENTED — no SSRF or credential-exposure findings.**

## 11. Test Matrix

All commands run against the real Docker Compose stack (native
Homebrew Postgres/Redis were temporarily stopped for the duration of
these runs, since both intercepted `localhost:5432`/`6379` ahead of
Docker's port-forward on this machine — restarted afterward, see §12 note
below the table).

| Suite | Command | Result |
|---|---|---|
| Lint/typecheck | n/a | No linter, formatter, or type checker is configured anywhere in this codebase (documented in `.github/workflows/ci.yml`) — nothing to run, nothing skipped. |
| New GAP-1/GAP-2 tests | `pytest tests/test_review_admin_api.py tests/test_rbac_permission_matrix.py tests/test_rbac_service.py -q` (admin-service, localhost DB/redis/rabbitmq + `REVIEW_SERVICE_URL=http://localhost:8026`) | **98 passed** |
| Full admin-service suite | `pytest -q` (admin-service, all sibling `_SERVICE_URL`s set to localhost) | **238 passed, 24 failed** — all 24 pre-existing/environmental (see below), none touch review-service or any file in this diff |
| review-service's own suite | `pytest -q` (review-service, localhost DB/redis/rabbitmq) | **365 passed, 1 skipped, 1 failed** (order-dependent flake in `test_catalog_service.py::test_bulk_upsert_emits_questionnaire_published_manual`, confirmed passes in isolation; unrelated — zero review-service files were touched in this diff) |

**24 admin-service regression failures — root cause confirmed, pre-existing:**
`test_notification_campaigns_api.py`, `test_notification_dashboard_api.py`,
`test_notifications_api.py` fail because `notification-service` runs as a
container but has no published dev port (`docker-compose.override.yml`
documents this as by design), so its Docker-internal hostname
(`notification-service:8000`) can't resolve from a host-native pytest run
(`nodename nor servname provided`). `test_usage_api.py` fails because
`usage-service` is not running in this stack at all (confirmed absent
from `docker ps`). `test_user_hard_delete_saga.py`'s two failures are the
same root cause across multiple saga steps
(`notification-service`/`usage-service`/`whatsapp-service` all
unreachable). None of these failing files import, call, or reference
anything from this diff.

RBAC negative-case coverage (per instruction §6/§10), all passing:
unauthenticated→401, malformed JWT→401, creator/owner JWT→401 (wrong
trust domain, matches existing convention — never even reaches the 403
permission check), missing permission→403, wrong permission→403, valid
admin + correct permission→200. Business-lookup route proven to not
exist at all (404 regardless of auth) rather than silently accepting
requests.

## 12. Migration/Seed Changes

One new Alembic migration:
`admin-service/alembic/versions/e2b6a4d91f73_review_collector_permissions.py`
- `down_revision = 'b7e4f2a9c153'` (current head at start of this phase)
- `upgrade()`: one `op.bulk_insert` of 5 rows into `admin.permissions`
  (Python-generated UUIDs). Zero `role_permissions` rows inserted
  (SUPER_ADMIN implicit — see §6).
- `downgrade()`: deletes by code lookup (role_permissions rows first,
  defensively, then permissions rows).

Applied cleanly as a single-step upgrade against the real Docker
Postgres instance (`sendlo-postgres`), which was already at
`b7e4f2a9c153` before this migration. No unrelated schema was touched, no
production data was modified — this is a fresh dev database. No other
migration was created or modified. review-service's own schema/migrations
were not touched (its Docker container/image *was* rebuilt from current
checked-out source, since it was running a stale build predating this
phase — a deployment action, not a source-code or migration change; its
own migrations were already at the current head `e1c4a9d7f2b3` with no
new migration needed).

**Environment note (not a source change, reported for transparency):**
this machine has a native Homebrew Postgres and Redis, both bound to
`127.0.0.1`, which take priority over Docker's wildcard port-forward for
`localhost` connections on macOS. Both were temporarily stopped to run
the required tests against the real Docker containers, and have been
**restarted** (`brew services start postgresql@14` / `redis`, confirmed
"started" via `brew services list`) — this environment is left exactly as
found.

## 13. Remaining Review Collector Gaps

Three capabilities from the frontend audit have **no** corresponding
review-service route, confirmed by reading review-service's actual route
registrations directly (not the frontend's assumptions about them):

1. **Catalog GET** — review-service exposes `PUT /catalog` only.
2. **Business-context GET** — review-service exposes `PUT .../context`
   only; an admin can set a business's SUPER_ADMIN override but not read
   the current one back through this API today.
3. **Business lookup/list/search** — no such endpoint exists anywhere in
   review-service.

**Status: NOT APPLICABLE / BLOCKED at the review-service layer** — none
of these can be implemented as a proxy without new review-service work,
which is out of scope for GAP-1/GAP-2. Documented rather than invented,
per instruction.

## 14. Frontend Compatibility

No frontend repository was modified. `git status`/`git diff` in
`products/Sendlo`, `products/sendlo-collector`, and `products/sendlo-admin`
were checked; `sendlo-collector` is clean. `Sendlo` and `sendlo-admin`
carry pre-existing uncommitted changes from earlier, already-approved
frontend phases (Review Collector FRONTEND phases 1–6) — their file
modification timestamps predate this backend session and no tool call in
this phase touched any file under those three paths. If the frontend's
gated UI assumed catalog GET, business-context GET, or business lookup
would become available, those three specifically remain unsupported per
§13 — no frontend change was made to accommodate or hide this; it is
reported here for the frontend team to address separately.

## 15. Final Status

**GAP-1: IMPLEMENTED** (9 of the routes the frontend audit identified
against a real, verified upstream capability; 3 correctly left
unimplemented/documented as no upstream route exists).

**GAP-2: IMPLEMENTED** (all 5 permission codes created; granted only to
SUPER_ADMIN, verified by tests).

### Files changed

New:
- `admin-service/app/clients/review_service_client.py`
- `admin-service/app/schemas/review_admin.py`
- `admin-service/app/services/review_admin_service.py`
- `admin-service/app/api/v1/review.py`
- `admin-service/alembic/versions/e2b6a4d91f73_review_collector_permissions.py`
- `admin-service/tests/test_review_admin_api.py`
- `docs/REVIEW_ADMIN_GAP_CONTRACT_BACKEND.md`
- `docs/BACKEND_REVIEW_COLLECTOR_GAP1_GAP2_CHECKPOINT.md` (this file)

Modified:
- `admin-service/app/core/config.py` (added `review_service_url`,
  `review_questionnaire_generate_timeout_seconds`)
- `admin-service/app/clients/service_client.py` (added optional
  `timeout` param to `request()`, backward compatible)
- `admin-service/app/api/deps.py` (added
  `get_review_service_client`/`get_review_admin_service` dependency
  factories)
- `admin-service/app/api/router.py` (mounted the new review router)
- `admin-service/.env.example` (documented new env vars, no real
  credentials)
- `admin-service/tests/test_rbac_permission_matrix.py` (extended with
  the 5 new codes + their role-grant tests)

### Migrations
- `e2b6a4d91f73_review_collector_permissions.py` (applied and verified
  against the real Docker Postgres)

### Permissions
`review_ai.read`, `review_ai.manage`, `review_catalog.read`,
`review_catalog.manage`, `review_context.manage`

### Role grants
SUPER_ADMIN only (implicit, zero explicit `role_permissions` rows)

### Proxy routes
9 routes under `/api/v1/admin/review/*` (see §4); business-lookup
deliberately not registered (404).

### Tests
98 new/modified tests, all passing against a live, non-mocked
review-service. Full admin-service suite: 238 passed / 24 pre-existing
environmental failures (unrelated services unreachable). review-service's
own suite: 365 passed / 1 pre-existing flake (unrelated, passes in
isolation) / 1 skipped.

### Remaining limitations
Catalog GET, business-context GET, and business lookup/list have no
upstream review-service route and are not implemented (§13).

### Frontend follow-up required
None from this phase — no frontend code was touched. If the gated Super
Admin UI expects catalog GET, business-context GET, or business lookup to
work, that is a review-service feature gap to raise separately, not
something this proxy can paper over.

**STOPPING HERE per instruction — not proceeding to GAP-3/GAP-4/GAP-5
without further direction.**
