# Review Collector — Backend GAP-1 / GAP-2 / GAP-3 / GAP-4 / GAP-5 Contract

This is the backend-side counterpart to the frontend's
`REVIEW_ADMIN_GAP_CONTRACT.md` (which lives in `products/sendlo-admin`, a
frontend repo, and was not modified in this phase). It documents what the
backend actually implements — verified against live review-service source
and a real running stack, not assumed from the frontend's expectations.

## Scope

GAP-1: an admin-service → review-service proxy exposing the Review
Collector Super Admin surface at `/api/v1/admin/review/*`.

GAP-2: five real RBAC permission codes gating that surface, granted only
to SUPER_ADMIN.

## GAP-1 — Proxy route matrix

All routes are mounted under `/api/v1/admin/review` (admin-service),
proxying to `/api/v1/internal/review/*` on review-service via the existing
`ServiceClient` (service-credential auth, see below).

| Admin route | Review-service route | Method | Required admin permission | Review-service auth | Body | Response | Error mapping |
|---|---|---|---|---|---|---|---|
| `/ai/providers` | `/ai/providers` | GET | `review_ai.read` | `admin_service_credential` | — | `AIProviderConfigListResponse` | standard `ServiceClient` mapping |
| `/ai/providers` | `/ai/providers` | PUT | `review_ai.manage` | `admin_service_credential` | `ReviewAIProvidersReplaceRequest` | `AIProviderConfigListResponse` | 422 on unknown `provider` enum value passes through unchanged |
| `/ai/image-providers` | `/ai/image-providers` | GET | `review_ai.read` | `admin_service_credential` | — | `AIImageProviderConfigListResponse` (`providers` + supported-model `catalog`) | standard `ServiceClient` mapping |
| `/ai/image-providers` | `/ai/image-providers` | PUT | `review_ai.manage` | `admin_service_credential` | `ReviewAIImageProvidersReplaceRequest` | `AIImageProviderConfigListResponse` | 422 on a non-image provider, a model outside the catalog, a duplicate provider/priority, or any secret field passes through unchanged |
| `/catalog` | `/catalog` | PUT | `review_catalog.manage` | `admin_service_credential` | `ReviewCatalogUpsertRequest` | upsert result | standard mapping |
| `/catalog/services/{service_id}/questionnaire-drafts` | same | POST (generate) | `review_catalog.manage` | `admin_service_credential` | `ReviewGenerateDraftRequest` | draft version | 60s timeout (see below), not the shared 10s default |
| `/catalog/services/{service_id}/questionnaire-drafts` | same | GET (list) | `review_catalog.read` | `admin_service_credential` | — | list of DRAFT-status versions | standard mapping |
| `/catalog/services/{service_id}/questionnaire-drafts/{version_id}` | same | GET | `review_catalog.read` | `admin_service_credential` | — | one version | 404 if not found |
| `.../{version_id}/publish` | same | POST | `review_catalog.manage` | `admin_service_credential` | — | `PublishDraftResponse` | 409 if not DRAFT |
| `.../{version_id}/discard` | same | POST | `review_catalog.manage` | `admin_service_credential` | — | `DiscardDraftResponse` | 409 if not DRAFT |
| `/businesses/{business_id}/context` | `/businesses/{business_id}/context` | PUT | `review_context.manage` | `admin_service_credential` | `ReviewBusinessContextIn` | new context version | 404 if business doesn't exist |

`service_id`, `version_id`, `business_id` are typed `uuid.UUID` in the
FastAPI path — a malformed id 422s before any network call is made
(closes a class of SSRF/injection concerns at the framework level).

## Deliberately NOT implemented (no upstream route exists)

Verified by reading review-service's actual route registrations
(`app/api/v1/internal/*.py`) fresh in this phase — these three
capabilities have no backend counterpart and are not proxied:

1. **Catalog GET** — review-service exposes `PUT /catalog` only, no read-back.
2. **Business context GET** — review-service exposes `PUT .../context` only, no read-back.
3. **Business lookup/list/search** — no such endpoint exists anywhere in
   review-service. `GET /api/v1/admin/review/businesses` correctly 404s
   (proven by `test_business_lookup_has_no_route_at_all`).

If the frontend expects any of these three, that expectation cannot be
satisfied without new review-service work — out of scope for GAP-1/GAP-2,
which implement only what the frontend audit identified against the
*actual* upstream contract.

## GAP-2 — Permission catalog

| Code | Semantics |
|---|---|
| `review_ai.read` | View the global AI provider fallback chain |
| `review_ai.manage` | Modify the global AI provider fallback chain |
| `review_catalog.read` | View the global catalog and questionnaire drafts |
| `review_catalog.manage` | Modify catalog; generate/publish/discard questionnaire drafts |
| `review_context.manage` | Set a business's SUPER_ADMIN review-context override |

No `review_context.read` — no upstream GET exists to back it, so it was
not invented. Added by migration `e2b6a4d91f73`.

## Role grants

Only **SUPER_ADMIN** holds these five permissions, and implicitly —
`RbacService.get_effective_permissions` special-cases SUPER_ADMIN to hold
every row in the `permissions` table regardless of `role_permissions`
rows, so the migration inserts zero explicit grant rows (same convention
as `users.hard_delete`, `subscriptions.hard_delete`, `plans.free.write`).
ADMIN/SUPPORT/OPERATIONS/ANALYST/FINANCE hold none of the five — verified
by `test_only_super_admin_holds_review_collector_permissions`.

Rationale: these gate mutating, platform-wide configuration (global AI
chain, global catalog, a business's SUPER_ADMIN context override), not
passive read-alongside-operational-data visibility like
`automations.read`/`instagram.read`, which several non-SUPER_ADMIN roles
do hold.

## Authentication / authorization flow

1. Browser → admin-service: `Authorization: Bearer <admin JWT>`, validated
   against admin-service's own JWT trust domain (separate secret/issuer/
   audience from creator-facing JWTs — a creator/owner token fails to even
   decode here → 401).
2. `require_permission(<code>)` dependency checks the caller's effective
   permission set → 403 if missing.
3. admin-service → review-service: `ServiceClient` sends
   `Authorization: Bearer <ADMIN_SERVICE_CREDENTIAL>` +
   `X-Admin-Service-Identity: admin-service` + `X-Admin-User-ID: <admin id>`
   (+ `X-Admin-Action-ID` for mutating calls) — review-service's
   `get_admin_service_caller` dependency validates the shared secret via
   constant-time comparison and the identity header, exactly the existing
   pattern used by every other admin-service → owning-service integration.
   No browser-supplied credential ever reaches review-service directly,
   and review-service is never exposed to the browser.

## Service-to-service security

- Reuses the existing `ADMIN_SERVICE_CREDENTIAL` shared-secret mechanism —
  no new secret type introduced.
- `REVIEW_SERVICE_URL` is a fixed, server-configured base URL
  (`.env`/`.env.example`); no request ever supplies or influences the
  upstream host — the proxy targets exactly one hardcoded base URL,
  eliminating SSRF via user input.
- No credentials, JWTs, or review content are logged. Business-context
  mutations log only `changed_fields` (the list of field *names* that
  changed), never their values, since that payload can carry a business's
  actual brand-voice / instruction text.

## Timeout / error behavior

- All routes use the shared `service_call_timeout_seconds` (10s) default
  **except** questionnaire-draft generation, which runs a real AI
  provider chain synchronously inside review-service (bounded there at
  ~45s + 5s grace ≈ 50s) — that one route uses
  `REVIEW_QUESTIONNAIRE_GENERATE_TIMEOUT_SECONDS` (default 60s) instead,
  via an added optional `timeout` parameter on `ServiceClient.request()`
  (fully backward compatible — every other call site is unaffected).
- Status mapping (unchanged, existing `ServiceClient` convention): 404→404,
  401/403→401, 409→409 (message preserved), 422→422 (errors preserved),
  429→429, any other ≥400 or a timeout/connection failure→502. No
  review-service stack trace ever reaches the client; meaningful 409/422
  responses are never flattened into a generic 500.

## Business/tenant isolation

- Review Collector admin routes are **platform-wide**, not owner-scoped —
  matching review-service's own implementation (`upsert_admin_version`
  calls `get_by_id`, not an owner-scoped `get_owned`), which is the
  correct semantics for a Super-Admin-only surface.
- This is not an accidental broadening: every route additionally requires
  its `review_*` permission, held only by SUPER_ADMIN, so platform-wide
  reach is gated by an explicit, narrow, server-side permission check —
  not inherited implicitly from a shared dependency.
- Path-typed UUIDs reject malformed ids before any lookup; nonexistent
  business/service/version ids surface as review-service's own 404, not a
  500 or a silently-succeeding no-op.

## Remaining gaps (GAP-1/GAP-2 scope)

Catalog GET, business-context GET, and business lookup/list have no
upstream route and are not implemented. See `FRONTEND_REVIEW_COLLECTOR_AUDIT.md`
for the original frontend expectations; any change here requires new
review-service work, which is out of scope for this phase.

---

# GAP-3 / GAP-4 / GAP-5 (owner console, creator JWT)

Full detail — baseline, route matrix, version semantics, security audit,
test matrix — lives in
`docs/BACKEND_REVIEW_COLLECTOR_GAP3_GAP4_GAP5_CHECKPOINT.md`. Summary:

| Gap | Endpoint(s) | Auth | Status |
|---|---|---|---|
| GAP-3 (owner reviews/feedback inbox) | `GET /api/v1/review/reviews`, `GET /api/v1/review/feedback` | creator JWT, business-owned scope | IMPLEMENTED |
| GAP-4 (published questionnaire preview) | `GET /api/v1/review/businesses/{business_id}/services/{service_id}/questionnaire` | creator JWT, business-owned scope | IMPLEMENTED |
| GAP-5 (niche catalog discovery) | `GET /api/v1/review/catalog` | creator JWT (see rationale in the checkpoint doc) | IMPLEMENTED |

All three read from existing tables/routes only — no new persistence
models, no duplicated business logic (GAP-4 reuses the exact
`CatalogRepository.get_published_version_for_service` call the public
collector already uses to pin a session's questionnaire; GAP-5's ids are
exactly what the pre-existing `niche_id` / `enabled_service_ids` inputs
already accept, proven by a live HTTP test, not merely asserted).

## GMB-10D.3 — Global AI IMAGE provider chain

A second, independent chain that Super Admin manages through the same Admin → Review proxy pattern. It configures which provider and model generate the thumbnail image for GMB posts; it does NOT touch the text chain (`review.ai_provider_configs`, `/ai/providers`), which behaves exactly as before.

**Ownership.** Review Service remains the platform's central AI-configuration authority (see `AI_COMMON_ARCHITECTURE_AUDIT.md` §9), but stores image configuration in its OWN table, `review.ai_image_provider_configs` (migration `b5d8f2a91c47`): `provider`, `model`, `enabled`, `priority`, timestamps; `UNIQUE(provider)` (one configured image model per provider) and `UNIQUE(priority)` (one global order). It starts empty — nothing is enabled by the migration, and no text row is copied (a text model is not an image model). Review itself does not generate images; GMB does.

**Routes.**
- Admin (proxied, `review_ai.read` / `review_ai.manage`, audited as `review.ai_image_providers.replaced` with requested + resulting `provider/model/enabled/priority` only): `GET|PUT /api/v1/admin/review/ai/image-providers`. The existing `review_ai.*` permissions are reused — same "global AI provider configuration" domain, SUPER_ADMIN-only via the existing seed, no permission migration.
- Review internal (`ADMIN_SERVICE_CREDENTIAL`, no public Nginx location): `GET|PUT /api/v1/internal/review/ai/image-providers`. `PUT` is an atomic full replacement of the chain.
- Review peer read for GMB (plain service credential): `GET /api/v1/internal/review/ai/image-providers/effective` — enabled rows only, priority-ascending, exactly `{provider, model, enabled, priority}`. Never an id or a secret.

**GET/PUT response** (admin view): `{"providers": [{provider, model, enabled, priority}], "catalog": [{provider, models: [{model, label}]}]}`. The `catalog` is the static supported-model list the admin UI renders its provider → model dropdowns from, so the UI never hard-codes or offers a model the backend rejects.

**Validation** (server-side, on every write): `provider` must be an image-capable provider with catalog models (`OPENAI`, `GEMINI` today — `XAI` is text-only and rejected); `model` must be EXACTLY an id in that provider's catalog (no free text, no trimming or case-folding, so never a text-only model, another provider's model or a malformed id); no duplicate provider or priority; `priority` a non-negative integer; strict `enabled`/`priority` types; `extra="forbid"` plus a service-level check rejecting `api_key`/`key`/`secret`/`token`. API keys are never accepted, stored or returned.

**Model catalog** (`sendlo_ai.image_catalog`, pure static data — no provider API discovery). Verified against provider documentation at implementation time:
- OPENAI: `gpt-image-2.5-sunburst`, `gpt-image-2.5-flare`
- GEMINI: `gemini-3.1-flash-image`, `gemini-3.1-flash-lite-image`, `gemini-3-pro-image`
Legacy/retiring models (`gpt-image-1`, `dall-e-*`, `gemini-2.5-flash-image`) are intentionally not listed. Adding a model is a code change in ai-lib plus adapter/test support for its request family.

**Secret boundary.** Only `provider/model/enabled/priority` cross services. Provider API keys stay in the environment of the service that runs generation (GMB: `GMB_OPENAI_API_KEY`, `GMB_GEMINI_API_KEY`).
