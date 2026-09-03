# Review Collector — Phase RC-0 Backend Audit & Architecture Proposal

**Status:** RC-0 (audit only — no code changed). Prepared for review before RC-1.
**Date:** 2026-09-03
**Method:** direct code inspection of the repo as it stands on `main` (commit `6a03f15`), cross-checked against `docs/architecture/00-current-state.md` and the ADRs.

---

## Part 1 — What the backend actually is today (code-verified)

### 1.1 Services

There are **11** FastAPI services now, not the 10 in `00-current-state.md` (that doc was audited 2026-08-22; `whatsapp-service` landed after). All share one Postgres instance, one RabbitMQ broker, one Redis, and the `sendlo_shared` library.

| Service | Port | Public via Nginx | Relevance to Review Collector |
|---|---|---|---|
| auth-service | 8015 | yes | Sole JWT issuer. Owns `auth.users`. No business/org entity. |
| instagram-service | 8016 | yes | Channel adapter pattern; workflow **execution** engine. |
| automation-service | 8017 | yes | Workflow **definition**/versioning pattern (data-driven step model). |
| webhook-service | 8018 | yes | **Reference pattern for a public, unauthenticated, fast-return ingestion endpoint.** |
| payment-service | 8019 | yes | Outbox pattern; `audit_log` pattern; plan/entitlement gating. |
| analytics-service | 8020 | partial | **Reference for event ingestion → daily rollups + a client-event ingestion API with an allowlist.** |
| admin-service | 8021 | yes (own JWT) | Separate trust domain. Proxies to every service's `/internal/*`. **This is how "Super Admin" reaches a service.** |
| gmb-service | 8022 | yes | **Closest domain analog** — `gmb_business_context`, `gmb_locations`, review sync, "AI reply" (not built). Google-coupled. |
| usage-service | internal only | no | Consumption ledger; not on any hot path. |
| notification-service | internal only | no | event → rule → template → channel. Binding an event ≠ acting on it. |
| whatsapp-service | internal only¹ | yes (`/api/v1/whatsapp`) | **Best "new service skeleton" template** (newest, cleanest). Has a realtime SSE/WS route precedent. |

¹ `whatsapp-service` exposes `8000` on the Docker network only; it is reached through Nginx, not a host port.

**Key gap for us:** `whatsapp-service` is **not in the CI test matrix** yet (`.github/workflows/ci.yml` lists 10 services; whatsapp is only wired as an `admin-service` sibling). Any new service must be added to that matrix explicitly.

### 1.2 Data / tenancy — the important one

- One physical Postgres 16 DB. **One schema per service**, baked into model metadata via `sendlo_shared.models.build_base(schema)`. Schemas are pre-created in `infra/postgres/init-schemas.sql` — **adding a new service means editing that file** (it currently ends at `whatsapp`).
- **No cross-schema foreign keys anywhere.** Cross-service references (`user_id` on nearly every table) are plain UUID columns trusted from the JWT.
- **There is no `Workspace` / `Organization` / `Tenant` / `Business` entity anywhere in code.** Verified by grep across every service + shared-lib. Every row is scoped to a flat `user_id` = one `auth.users` row = "one business" today.
- `analytics-service` already uses the *name* `workspace_id` in its schema/params as a forward-compatible alias — but it is populated with the `user_id` value. This is the sanctioned "workspace-ready, user-scoped today" precedent.
- Tenancy migration path is already designed (ADR-0008, `03-data-architecture.md` §4): add `workspaces`/`workspace_members` to `auth`, backfill every user an implicit personal workspace, new schemas are "workspace-native from birth" **in naming**, existing tables get a nullable `workspace_id` only when a concrete multi-member need appears. **No one is asking us to build workspaces now.**

### 1.3 Auth & authorization

- **JWT:** HS256, issued only by `auth-service`. Claims: `sub` (user id), `type`, `exp`, `iat`, `jti`, `sid`, `iss`, `aud`. **No role claim, no tenant claim.**
- Every other service verifies with `sendlo_shared.security.build_current_user_id_dependency(secret, algorithm, issuer, audience)` → returns the user id string. That's the entire "who is this" mechanism.
- Authorization beyond identity is **local to each service** — ownership checks (`repo.get_owned_by_user(...)`) and a Redis-backed capability/entitlement gate. No platform RBAC for creators.
- **admin-service is a separate trust domain** — different JWT secret *and* audience; a creator token cannot decode against it. Admin mutations to another service are synchronous audited HTTP calls to that service's `/internal/*` routes, gated by the shared secret `ADMIN_SERVICE_CREDENTIAL` (+ `X-Admin-Service-Identity` / `X-Admin-User-ID` headers). `build_admin_service_auth_dependency(...)` is the callee-side guard.
- `/internal/*` routes are **never given a public Nginx location** — network position + shared secret only.

### 1.4 Public / unauthenticated endpoints (directly relevant to the QR flow)

`webhook-service` is the reference:
- Routes called by outside parties carry **no `Authorization` header and check none**.
- Verify integrity on the **raw request body** (HMAC, constant-time compare), return `200` fast, write a **durable outbox row**, let a **separate worker** do everything downstream.
- The standard response envelope can be bypassed with `PlainTextResponse` when an external contract requires it (Meta's `hub.challenge`).
- **Rate limiting** is `sendlo_shared.redis.build_rate_limit_dependency(redis, limit=, window_seconds=, scope=)` — keyed **by client IP** (`request.client.host`). This is the tool for an unauthenticated public surface.

`whatsapp-service/app/api/v1/realtime.py` adds a second precedent: a client-facing SSE/WebSocket stream authorized by a **short-lived Redis "ticket"**, with its own exact-match Nginx location and an extended `proxy_read_timeout`. Useful if the owner dashboard ever wants live updates.

### 1.5 Events

- One topic exchange `sendlo.events`, one DLX `sendlo.dlx`.
- Every event is a Pydantic `BaseEvent` subclass in `shared-lib/sendlo_shared/event_bus/events.py` (`event_id`, `event_name`, `event_version`, `correlation_id`, `occurred_at`), registered in `EVENT_REGISTRY` keyed by `event_name`, which is **also the routing key**. 34 events today (incl. `whatsapp_message.*`).
- Consumer idempotency: Redis lock `event_processed:{queue}:{event_id}`, 7-day TTL, released on handler failure.
- **Outbox pattern** (durable DB row + poller worker) for anything that must not be lost — `webhook-service` and `payment-service` are the reference implementations.
- **Rule from `subscription.*`:** an event that carries reporting/commercial significance must **carry the facts** (rating, campaign id, location id, business id…), not just a reference id that can change later.
- Adding a namespace is purely additive — new `BaseEvent` subclasses + `EVENT_REGISTRY` entries, no new exchange, no other producer/consumer touched.

### 1.6 Workers

Separate containers, **same image as the API sibling, different `command:`**. No HTTP port; health via a filesystem heartbeat (`x-worker-healthcheck` in `docker-compose.yml`, `sendlo_shared.health.run_heartbeat`). Rule: **the API process never does slow work.**

### 1.7 API conventions (non-negotiable)

- Response envelope `{success, message, data, errors, metadata}` — assembled by `sendlo_shared.app_factory.create_app()`.
- `/api/v1` prefix on every product route; `/health`, `/docs`, `/openapi.json` unversioned.
- Nginx (`infra/nginx/conf.d/sendlo.conf`) is the single public entry point in prod: one `upstream` + one `location /api/v1/<prefix>` block per service, exact-path, **no path rewriting**, plus a `/…/health` and a `/…/docs` + `/…/openapi.json` block. HTTPS is a commented-out template — **there is no TLS wired yet**. `server_name _` (one catch-all vhost).
- Additive only. Never change an existing field/status/route/event meaning (AGENTS.md §3).

### 1.8 Migrations

Per-service Alembic history, run against that service's schema only via `sendlo_shared.database.migrations.run_async_migrations`. Revision files are hex-prefixed (`f1a4d7c2b9e3_conversation_last_read_at.py`). Additive migrations only.

### 1.9 Analytics — how it already works

- `analytics-event-consumer` ingests ~27 domain event types into `analytics.raw_events`; `analytics-aggregation-worker` rolls them hourly into `daily_workspace_metrics` / `daily_platform_metrics` / `daily_active_entities`.
- Creator-facing read API `/api/v1/analytics/*` (JWT). Internal-only `/api/v1/platform-analytics/*` has **no public Nginx location** by design — reserved for the future Admin Panel over the internal network.
- Client-event ingestion `POST /api/v1/analytics/events`: **hard allowlist** of event names, per-IP/JWT rate limited, and a **"never business-critical" rule** — client events are stored with `product_area="product_usage"` and the aggregation workers never read them. **Business-critical metrics come exclusively from backend domain events**, which can't be lost to a closed tab / ad blocker.

### 1.10 What does NOT exist (all greenfield for us)

- **No QR-code generation anywhere.**
- **No AI / LLM integration anywhere.** `gmb-service` explicitly "never calls OpenAI"; its Phase-3 "AI reply" is unbuilt. The "AI Gateway" in `01-platform-architecture.md` is a *target* proposal, not code. No `anthropic` / `openai` / `claude` client, no prompt infra, no provider abstraction.
- **No generalized object storage.** MinIO exists but only `auth-service` uses it, only for avatars, only the `avatars` bucket is public-read.
- No public "business directory", no location model outside `gmb-service` (and that one is Google-resource-shaped).
- No `PaymentProvider`-style interface generalization; no tracing/metrics (hooks are no-ops).

### 1.11 Standing hazards (not ours to fix, but don't make worse)

- Real credential files are still committed under `secrets/` with the `.gitignore` patterns commented out. **Do not add secrets anywhere in the tree.**
- Docs drift is a known, repeated problem — trust code over prose.

---

## Part 2 — The closest existing analog: `gmb-service`

Worth studying because it already models "business context for AI generation" and "locations you opt in", but **it is not reusable as-is** — it is Google-coupled (OAuth, `google_client`, `google_*_resource` columns, review polling).

What to **borrow as a pattern**:

- `gmb_business_context`: deliberately generically named ("business context", not "review-reply context"), one row per location, **manually maintained, admin-authoritative**, `created_by_admin_id` as a plain nullable UUID (no FK), array columns for `forbidden_topics` / `preferred_phrases`, scalar `brand_tone` / `brand_instructions` / `language` / `sign_off`. This is almost exactly the "business context with provenance" the RC requirements ask for.
- `gmb_locations`: discovered rows default `enabled=false`; the owner opts a location in explicitly; per-location settings hang off it.
- `f2dabaa20990_review_retention_compliance` migration: precedent for a data-retention/PII-compliance migration on user-generated review content.
- `automation_settings`: per-location on/off + mode enum for the "AI" feature.

What to **not** borrow: the OAuth/account model, Google resource names, polling worker, `gmb.*` events.

---

## Part 3 — Review Collector architecture proposal

### 3.1 Shape: one new service, `review-service` (schema `review`)

A **new, narrowly-scoped microservice**, standard skeleton, following the `whatsapp-service` template. Not a module inside an existing service.

Why a new service (matches the `webhook-service` split rationale in `01-platform-architecture.md` §2):
- It has a **genuinely public, unauthenticated, higher-volume surface** (QR landing + session flow) with a different abuse / scaling / failure profile than any authenticated dashboard.
- It has its **own external handoff** (the configured Google review URL) — but, per your scope, **no Google API, no OAuth, no tokens**. That makes it deployable now, independent of `gmb-service`'s pending Google approval.
- Clean `review.*` event namespace, clean `/api/v1/review` + `/api/v1/r` route prefixes — zero collision with existing Nginx locations.

Why **one** service and not two (public-collector vs owner-console): unlike `webhook → automation`, the public flow here must **write session/answer/feedback data transactionally and read questionnaire config in the same request** — it is not fire-and-forget ingestion. Keep it one process, one schema (real FKs across Campaign → Session → Answer → Feedback → GeneratedReview, the same "densely relationally coupled" argument that put Contact/Order/Invoice in one modular monolith), with **two internal modules behind the existing `repository` + `service` boundary**:

```
review-service
├── app/api/v1/public/        # unauthenticated, IP-rate-limited, Nginx /api/v1/r/*
│     landing, session lifecycle, answers, generate, handoff beacons
├── app/api/v1/console/       # creator JWT, Nginx /api/v1/review/*
│     businesses, locations, campaigns, questionnaire config, feedback inbox, analytics read
├── app/api/v1/internal/      # ADMIN_SERVICE_CREDENTIAL, no Nginx location
│     super-admin business-context management, template library management
└── app/workers/              # event publisher / retention sweeper (see 3.6)
```

The public module is a clean extraction candidate later if its traffic ever justifies it (the `01-platform-architecture.md` §5 "module → service later" path).

### 3.2 Ownership & tenancy stance

- **Every RC table is `user_id`-scoped today**, exactly like every other service. "A business" = an `auth.users` row for now. Ownership enforced with the existing `get_owned_by_user` service-layer check pattern.
- **Every RC table is named workspace-ready**: the ownership column and the API path dimension are called `business` (a first-class RC entity — see 3.3), so a future `workspace_id` backfill (ADR-0008) is invisible to API clients.
- **Do not build `workspaces`/`workspace_members` as part of RC.** RC does not force tenancy; it is a clean consumer of whatever identity model exists.

### 3.3 Domain model (new `review` schema — all additive, no cross-schema FK)

```
businesses
  id, user_id, name, description, niche_id (FK niches, nullable),
  brand_tone, terminology jsonb, emphasize text[], avoid text[],
  seo_keywords text[], review_writing_prefs jsonb, additional_instructions text,
  source enum(BUSINESS_OWNER | SUPER_ADMIN),         -- provenance
  created_by_user_id uuid, created_by_admin_id uuid, -- plain UUIDs, no FK
  updated_by ..., version int, timestamps
  -- one business may carry two context layers (owner + super-admin); model
  -- as a `business_context` child table keyed (business_id, source) if both
  -- must coexist independently, mirroring gmb_business_context's single-row-
  -- per-owner design but split by source.

locations
  id, business_id (FK), name, address, area_served,
  google_review_url, is_active, timestamps

campaigns
  id, location_id (FK), name, type enum(RECEPTION|BILLING|STAFF|WHATSAPP|OTHER),
  public_token (unique, opaque, URL-safe),           -- the /r/<token> value
  google_review_url_override (nullable), is_active,
  qr_meta jsonb, timestamps

review_sessions                                       -- the Appointment/Order analog
  id, campaign_id (FK), session_token (unique, opaque),
  state enum(STARTED|RATED|SERVICE_SELECTED|ANSWERING|FEEDBACK|GENERATED|
             COPIED|HANDED_OFF|ABANDONED),
  rating smallint (nullable), route enum(GOOGLE|PRIVATE|null),
  device, referrer, ip_hash,                          -- hashed, not raw IP
  started_at, last_activity_at, completed_at, timestamps

session_answers
  id, session_id (FK), question_id (FK), service_id (FK, nullable),
  staff_id (FK, nullable), answer jsonb, answered_at

private_feedback
  id, session_id (FK, unique), business_id, location_id, campaign_id,
  rating, selected_services jsonb, staff_id (nullable), free_text,
  submitted_at, viewed_at (nullable), internal_status enum, internal_notes text

generated_reviews
  id, session_id (FK, unique), provider, model,
  prompt_inputs_snapshot jsonb,                       -- carry the facts
  generated_text, edited_text, status enum(GENERATED|EDITED|ACCEPTED|DISCARDED),
  prompt_tokens, completion_tokens, timestamps
```

Questionnaire engine (data-driven — **no `if niche == "salon"` anywhere**):

```
niches            id, name, slug, is_template, owner_business_id (null = global)
services          id, niche_id (FK), business_id (null = template), name, slug
question_sets     id, service_id (FK), name
questions         id, question_set_id (FK), prompt, kind enum(SINGLE|MULTI|TEXT|STAFF),
                  position, required
answer_options    id, question_id (FK), label, value, position
staff             id, business_id (FK), location_id (FK, nullable), name, is_active
```

Super Admin seeds global templates (`owner_business_id`/`business_id` NULL); a business clones/overrides into its own rows. Same "definition vs instance" idea `automation-service` uses for workflows.

### 3.4 Public API (Nginx `location /api/v1/r/`, no JWT, per-IP rate limits)

| Route | Emits | Notes |
|---|---|---|
| `GET /api/v1/r/{public_token}` | `review.page_viewed` | Resolve campaign; 404/410 if inactive. Returns branding + first step + questionnaire tree. |
| `POST /api/v1/r/{public_token}/sessions` | `review.session_started` | Returns `session_token`. Per-campaign + per-IP caps. |
| `PATCH /api/v1/r/sessions/{session_token}` | `review.rating_selected`, `review.service_selected`, `review.question_answered`, `review.questionnaire_completed` | Server owns the state machine; each transition is one event carrying `{business_id, location_id, campaign_id, session_id, rating}`. |
| `POST /api/v1/r/sessions/{session_token}/feedback` | `review.private_feedback_submitted` | The `1–3★` route. |
| `POST /api/v1/r/sessions/{session_token}/generate` | `review.generation_requested` / `.completed` / `.failed` | The `4–5★` route. RC-4. |
| `PATCH /api/v1/r/sessions/{session_token}/draft` | `review.draft_edited` | |
| `POST /api/v1/r/sessions/{session_token}/handoff` | `review.copy_clicked`, `review.google_redirect_clicked` | Lightweight beacons. Named **"redirect/open", never "published"** — we can't observe what happens on Google. |

Rating-based routing (`4–5★ → generate`, `1–3★ → private feedback`) is enforced **server-side** in the session state machine, not trusted from the client.

**Funnel integrity:** every funnel number in the owner dashboard is derived from **server-side `review_sessions` state transitions and the `review.*` domain events**, never from client beacons — same discipline as `analytics-service`'s "never business-critical" rule for client events. `copy_clicked` / `redirect_clicked` are the only genuinely client-observed steps and are labelled as best-effort.

**PII minimisation:** no name/email/phone collected by default. `free_text` is the only free-form field and is volunteered by the customer. Store `ip_hash`, never raw IP. Retention sweep worker (3.6).

### 3.5 Console API (Nginx `location /api/v1/review/`, creator JWT) & Super-Admin

- `/api/v1/review/businesses|locations|campaigns` CRUD; `/questionnaire/*` config; `/feedback` inbox (list, mark-viewed, internal notes/status); `/analytics/*` read (funnel, rating distribution, per-campaign / per-location / per-service / per-staff, date filters, conversion rates, trends).
- `/api/v1/review/campaigns/{id}/qr` returns the QR — **generate the PNG/SVG in-process from the public URL** (small dependency, no storage). Do **not** stand up a new MinIO bucket unless a concrete need appears.
- **Super Admin** operates through `admin-service`: RC exposes `/internal/businesses/{id}/context`, `/internal/templates/*` etc., guarded by `build_admin_service_auth_dependency`, **no public Nginx location**. admin-service proxies with its audit headers. `source=SUPER_ADMIN` + `created_by_admin_id` records provenance, exactly like `gmb_business_context.created_by_admin_id`.

### 3.6 Events, workers, analytics

- Register a `review.*` namespace in `shared-lib/sendlo_shared/event_bus/events.py` + `EVENT_REGISTRY` (additive). ~13 events matching the list in the requirements. Each carries facts (`business_id`, `location_id`, `campaign_id`, `session_id`, `rating`, `route`, `provider`/`model` for generation events), not bare ids.
- Publish via the **outbox pattern** (durable `review.outbox` row + a `review-event-publisher` worker) so no funnel event is lost — this is the `webhook-service`/`payment-service` reference, and funnel analytics depend on completeness.
- A second worker, `review-retention-sweeper`, applies the retention policy (delete/anonymise old sessions + feedback), modelled on `gmb-service`'s retention-compliance migration.
- **Analytics, staged:**
  - **RC-6 (owner dashboard):** built directly on RC's own `review_sessions` / `session_answers` / `private_feedback` tables + a small daily rollup table inside the `review` schema. Reliable, complete, transactional. This is the deliverable the business owner sees.
  - **In parallel:** `review.*` events flow onto `sendlo.events`, so `analytics-service` (and later `platform-analytics` for the Admin Panel) can consume them with **zero RC changes** when someone wants cross-product or platform-level review metrics. Follow the "add the event now, add the consuming rule later" note in `04-event-architecture.md` §4.

### 3.7 AI review generation (RC-4) — needs its own decision

No AI infra exists. Recommendation:

- Build a **provider-abstracted client inside `review-service`** (`app/services/ai/`: a `ReviewGenerationProvider` protocol + one concrete implementation), **not** a shared platform "AI Gateway" yet — there is exactly one consumer (YAGNI; the target-arch AI Gateway is justified only once `gmb-service` Phase 3 + Flow AI nodes also need it).
- Inputs to the prompt: business context (both provenance layers merged, super-admin wins on conflict) + niche + location + selected services + question answers + staff + customer's own words + rating.
- Persist `prompt_inputs_snapshot` + `generated_text` + `edited_text` + `model`/`provider`/tokens on `generated_reviews` for reproducibility and abuse review.
- Guardrails in the prompt **and** a cheap post-generation check: no invented specifics, no keyword stuffing, respect `avoid` / `forbidden` lists, length bounds.
- Meter generation calls (per-campaign + per-IP rate limit now; emit to `usage-service` later if it needs to count toward a plan).
- Provider choice, key management (`EncryptedString` + per-env key, same as `whatsapp-service`'s `TOKEN_ENCRYPTION_KEY`), and cost ceiling are an explicit decision to make before RC-4 starts.

### 3.8 Infra checklist for the new service (RC-1)

1. `infra/postgres/init-schemas.sql` — add `CREATE SCHEMA IF NOT EXISTS review;`
2. `review-service/` skeleton from the `whatsapp-service` layout; `core/config.py` extends `BaseServiceSettings` (`service_name`, `postgres_schema="review"`, AI + token-encryption settings); `models/base.py` = `build_base("review")`; `main.py` = thin `create_app()` wrapper.
3. `review-service/Dockerfile`, `.env.example`; `docker-compose.yml` — API service on `expose: 8000` + worker container(s) with `command:` + `x-worker-healthcheck`.
4. Port assignment: **8023** (next free; only matters for the dev override file).
5. `infra/nginx/conf.d/sendlo.conf` — `upstream review_service`, `location /api/v1/review`, `location /api/v1/r/`, `location = /review/health`, `/review/docs` + `/review/openapi.json`. (Public marketing short-link `sendlo.one/r/<token>` — decide: dedicated `server_name` block vs. a later thin redirect onto this same backend. Not required for RC-1.)
6. `.github/workflows/ci.yml` — add `review-service` to the `matrix.service` list. **Also add `whatsapp-service` while we're there** (pre-existing omission).
7. Alembic history under `review-service/alembic/`, env scoped to the `review` schema.

### 3.9 Compatibility statement (per AGENTS.md §11)

- **What exists / what breaks if wrong:** nothing existing is touched. Risk is confined to the new schema, new routes, new events, new Nginx blocks, new compose services.
- **Unchanged:** all 11 services, the response envelope, `/api/v1`, JWT shape, every existing event, every existing Nginx location, `infra/postgres/init-schemas.sql`'s existing lines.
- **Extended:** `EVENT_REGISTRY` (new `review.*` entries), `init-schemas.sql` (one new line), `docker-compose.yml`, `sendlo.conf`, CI matrix — all additive.
- **New:** `review` schema + `review-service` + its workers.
- **Rollback:** stop/remove the new containers, drop the `review` schema, revert the four additive infra edits. No data migration on any existing table, so rollback is clean.

---

## Part 4 — Open decisions for sign-off before RC-1

1. **Service name / schema / prefix:** `review-service` + `review` + `/api/v1/review` & `/api/v1/r` (proposed) vs `collector-service` / other.
2. **One service, two internal modules** (proposed) vs two separate services (public vs console).
3. **Public domain:** dedicated `sendlo.one` Nginx `server` block now, vs path prefix on the existing origin + short-domain redirect later (proposed).
4. **AI:** in-service provider abstraction now (proposed) vs wait for a shared AI Gateway. Plus provider + key-management + cost-ceiling decision before RC-4.
5. **Analytics:** RC-owned rollup tables for the owner dashboard **and** publish `review.*` events for later platform consumption (proposed) vs events-only into `analytics-service`.
6. **QR image:** generate in-process, no storage (proposed) vs server-side render + a new MinIO bucket.
7. **Tenancy:** keep RC `user_id`-scoped + workspace-ready naming (proposed) — confirm we are *not* introducing `workspaces` as part of RC.
8. **Business-context provenance:** single `businesses` row with a `source` column vs a `business_context` child table keyed `(business_id, source)` so owner and super-admin layers coexist independently (proposed if both must be editable without clobbering each other).

Once these are settled, RC-1 is: the `review-service` skeleton + Business/Location/Campaign/Session models + public token + campaign activation + the public landing/session endpoints + IP rate limiting + the infra wiring in 3.8, with tests, against real infra — mirroring how `whatsapp-service` Phase 1A shipped.
