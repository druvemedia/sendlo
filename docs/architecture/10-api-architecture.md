# 10 — API Architecture

## 1. Current state (reused as-is)

- **Nginx is the one public entry point** in production; every service is
  otherwise reachable only inside the `sendlo-network` Docker network. The
  route table (`infra/nginx/conf.d/sendlo.conf`) is exact-path proxying
  with no rewriting — a new service gets a new location block, nothing
  else changes.
- **Every endpoint in every service returns the same envelope**:
  `{success, message, data, errors, metadata}`, assembled once by
  `sendlo_shared.app_factory.create_app()` and `responses/__init__.py`.
  This is non-negotiable for any new service or endpoint — an external
  client (which doesn't exist in this repo, but is documented in
  `docs/frontend-integration/`) depends on this shape universally.
- **`/api/v1` prefix on every product endpoint**, `/health`/`/docs`/`/openapi.json`
  unversioned (infrastructure, not product surface) — `create_app()`
  enforces this for every service automatically.
- **`/internal/*` routes are never given a public Nginx location** —
  reachable only inside the Docker network, gated by the shared-secret
  service-credential dependency, not a public API surface at all. This is
  the existing pattern for admin-service's proxying and for
  service-to-service reads (e.g. notification-service reading
  usage-service/payment-service internals).
- **Correlation IDs** (`X-Request-ID`) propagate automatically through
  every HTTP call made via `sendlo_shared.clients` and every event
  published via `sendlo_shared.event_bus` during a request — already true
  platform-wide, reused unchanged for any new service.

## 2. New services follow the identical skeleton

Every new service in this design (`integration-service`, Core Platform
Service, a future `whatsapp-service`) is built exactly like the existing
10: `app_factory.create_app()`, its own schema, its own Alembic history,
`/internal/*` for service-to-service calls, a public Nginx location only
for genuinely public routes. There is no new "API gateway pattern" to
design — the existing one already generalizes.

## 3. Versioning and backward compatibility

The platform vision requires supporting "arbitrary" future integrations
and channels without breaking existing clients. The rule, matching how
`payment-service`'s own `docs/CHANGELOG.md` already documents real
precedent (the Payment Service 2.0 rollout, which explicitly called out
its one breaking change — a `GET /plans` shape change — separately from
every additive change around it):

- **Additive changes never bump anything.** New optional response fields,
  new endpoints, new optional request fields are always safe and don't
  require a version bump or a changelog "breaking" flag.
- **A breaking change to an existing `/api/v1` endpoint requires either**:
  (a) a new endpoint/field instead if at all possible, or (b) a new
  version path (`/api/v2/...`) run alongside `/api/v1` until every known
  consumer has migrated — never an in-place breaking edit to a live `/api/v1`
  route.
- **Every breaking change is logged in `docs/CHANGELOG.md`**, following
  the existing convention of explicitly stating whether it's breaking for
  the frontend — this repo already treats that changelog as the
  authoritative "did this break a documented contract" record; keep doing
  that for every new service too.
- Response envelope, error-code shapes (`error_code`/`errors[]`), and
  pagination metadata shape (`ResponseMetadata`) are platform-wide
  invariants — a new service does not get to invent its own error or
  pagination shape.

## 4. Handling clients that don't exist in this repo

No frontend or mobile codebase lives in this repository (confirmed for
both the creator-facing and admin-facing surfaces). This makes the
API-compatibility discipline **more** important, not less — there is no
way to grep a client to check "does anything actually use this," so:

- Treat every endpoint documented in `docs/frontend-integration/` and
  `docs/admin-frontend-integration/` as consumed by real, unmodifiable
  code.
- When a new architectural component changes what an existing endpoint
  returns (e.g. `GET /plans` gaining plan-authoring awareness, or a future
  Contact-aware response field), extend the response additively and
  update the relevant `frontend-integration`/`admin-frontend-integration`
  chapter in the same change — those docs are supposed to be
  "generated directly from the backend source," per their own stated
  purpose, and this audit already found two places where they'd drifted
  (see `13-compatibility-rules.md`). Don't let that drift grow further.

## 5. New surfaces this architecture introduces

| New surface | Public via Nginx? | Notes |
|---|---|---|
| Core Platform Service (Contact/Conversation/Business Objects/Inbox) | Yes, creator-facing routes only | `/api/v1/contacts`, `/api/v1/conversations`, `/api/v1/inbox`, `/api/v1/objects/*` — new prefixes, zero collision with existing routes |
| `integration-service` | Yes, creator-facing routes only | `/api/v1/integrations/*` for connection management; connector-specific webhook receivers get their own path per Connection, not a shared one |
| Flow Engine extensions (automation-service) | Yes, additive endpoints under existing `/automation` prefix | New node/condition/campaign endpoints alongside existing automation/workflow endpoints, which are untouched |
| AI Gateway | No — internal only, called by other services | Not a creator-facing API; a `/internal/*`-style surface like usage-service/analytics-service's internal routes |

None of these collide with an existing Nginx location block or an existing
service's route prefix (`/api/v1/auth`, `/api/v1/instagram`,
`/api/v1/automation`, `/api/v1/webhook`, `/api/v1/plans`+billing routes,
`/api/v1/analytics`, `/api/v1/admin`, `/api/v1/usage`,
`/api/v1/notifications`, `/api/v1/gmb`), so adding them requires no change
to any existing route.
