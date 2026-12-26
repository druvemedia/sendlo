# 00 — Current State (Audited)

This is a code-verified inventory of the Sendlo backend as it exists today
(audited 2026-08-22). It supersedes `docs/architecture.md`, which describes
only 6 of the 12 services that now exist and is kept as historical record,
not current fact.

> **Re-verified 2026-10-12 at `ee0f90d`** (SENDLO-BACKEND-DOC-AUDIT-1, repository-only — no runtime
> was inspected). Corrected here: service count (12 + `ai-lib`), the diagram, each service's host-port /
> exposure column (usage, notification, whatsapp and review are **publicly routed by Nginx**, not
> internal-only), gmb-service's status, the analytics event count (28), MinIO's buckets, and the
> integrations table. The full route/config/worker/event accounting behind this document is in
> [`docs/audits/backend-documentation-coverage.md`](../audits/backend-documentation-coverage.md);
> operations detail is in [`docs/operations/`](../operations/runbook.md).

## 1. System at a glance

Sendlo today automates one thing end-to-end in production — **"comment a
keyword on an Instagram post → receive a DM"** — plus billing, and has a
second automation surface (GMB review-reply) mid-rollout. It is 12
independently-deployable FastAPI microservices sharing one Postgres
instance (one schema per service), one RabbitMQ broker (one topic
exchange), one Redis instance, one MinIO instance, a shared library
(`sendlo_shared`) that keeps the services on the same conventions, and a
provider-neutral AI library (`ai-lib` / `sendlo_ai`) used by gmb-service and
review-service. *(2026-10-12: GMB is now a broad surface — review replies,
Local Posts, schedules/series, deep audits — and Review Collector and the
WhatsApp inbox also exist; see §2.)*

```mermaid
flowchart TB
    subgraph Public["Public internet"]
        Meta["Meta / Instagram"]
        Google["Google Business Profile"]
        Razorpay["Razorpay"]
        Client["Frontend / mobile client\n(not in this repo)"]
    end

    Nginx["Nginx\n(single public entry point)"]

    subgraph Services["FastAPI services (12)"]
        Auth[auth-service :8015]
        IG[instagram-service :8016]
        Auto[automation-service :8017]
        Webhook[webhook-service :8018]
        Pay[payment-service :8019]
        Analytics[analytics-service :8020]
        Admin[admin-service :8021]
        GMB[gmb-service :8022]
        Usage[usage-service]
        Notif[notification-service]
        WA[whatsapp-service :8025]
        Review[review-service :8026]
    end

    PG[(PostgreSQL\n12 schemas, 1 instance)]
    Redis[(Redis)]
    MQ[[RabbitMQ\nsendlo.events exchange]]
    MinIO[(MinIO\navatars, business-images,\ngmb-logos, gmb-post-images)]

    Client -->|HTTPS| Nginx
    Meta -->|webhook| Nginx
    Razorpay -->|webhook| Nginx

    Nginx --> Auth & IG & Auto & Webhook & Pay & Analytics & Admin & GMB & Usage & Notif & WA & Review

    IG <-->|OAuth/Graph API| Meta
    GMB <-->|OAuth/My Business API| Google
    Pay <-->|OAuth/API| Razorpay

    Auth & IG & Auto & Webhook & Pay & Analytics & Admin & GMB & Usage & Notif & WA & Review --> PG
    Auth & IG & Auto & Webhook & Pay & Analytics & Admin & GMB & Usage & Notif & WA & Review --> Redis
    Auth & IG & Auto & Webhook & Pay & Analytics & Admin & GMB & Usage & Notif & WA & Review -.-> MQ
    Auth & GMB & Review --> MinIO
```

## 2. Service inventory

| Service | Port | Purpose | Schema | Status | Production-critical | Safe to change |
|---|---|---|---|---|---|---|
| `auth-service` | 8015 | Registration, login, JWT issuance, OTP verification, Google OAuth, Sign in with Apple (backend only, flag `APPLE_SIGN_IN_ENABLED` off by default), sessions, avatar | `auth` | Mature, complete | **Yes** — every other service depends on its JWTs | With care; sole JWT issuer for the whole platform |
| `instagram-service` | 8016 | Meta OAuth, token lifecycle, Graph API, DM/reply sending, workflow **execution** engine, media sync | `instagram` | Mature, actively evolved | **Yes** — real user-facing automation | With care; heaviest test suite, most consumers |
| `automation-service` | 8017 | Automation rule CRUD, keyword matching, workflow **definition**/authoring, message templates | `automation` | Mature | **Yes** | With care; `automation.matched`/`workflow.published` have real consumers |
| `webhook-service` | 8018 | Meta webhook signature verification + durable outbox → events | `webhook` | Mature, stable, narrow | **Yes** — Meta's only entry point | Low risk to extend (new event types), high risk to touch ingestion path |
| `payment-service` | 8019 | Razorpay billing: checkout, subscriptions, invoices, refunds, plan/feature catalog | `payment` | Mature, has its own RUNBOOK | **Yes — real money** | Only with the RUNBOOK's operational discipline in mind |
| `analytics-service` | 8020 | Consumes 28 event types, aggregates daily creator + platform metrics | `analytics` | Mature | Moderate — reporting only, not on any write path | Safe to extend (new consumed events), never safe to make it a dependency of a write path |
| `admin-service` | 8021 | Admin auth/RBAC, thin audited proxy to every service's `/internal/*` | `admin` | Mature | Moderate — internal tooling, not creator-facing | Safe to extend |
| `gmb-service` | 8022 | Google Business Profile OAuth, location discovery, review sync, AI review-reply generation + publish (manual and consented `AUTO_4_5`), owner services, location logo, Local Posts (generate/edit/approve/publish/schedule/recurring series, optional AI images), owner-verified publication checks, deep audits (history, PDF report, Action Center, recurring schedules), guarded Places client (off) — 73 HTTP routes, 7 workers (re-verified 2026-10-12) | `gmb` | **Active, flag-gated** — several capabilities are off by default (`GMB_POST_IMAGE_MODE`, `GMB_POST_AUTO_APPROVAL_ENABLED`, `GMB_AUDIT_SCHEDULES_ENABLED`, `GMB_AUDIT_PERFORMANCE_ENABLED`, `GMB_PLACES_ENABLED`; see `docs/operations/configuration-reference.md` §4) | **Yes** — performs Google-facing writes (reply/post publish, unpublish, update) | With care; Google API access is per Cloud project and environment-specific (see `docs/GMB_FRONTEND_INTEGRATION.md`, `docs/GMB_AUDIT_ARCHITECTURE.md`) |
| `usage-service` | — (no direct dev port; public via Nginx `/api/v1/usage`) | Records/reports plan-usage consumption; not on the enforcement hot path | `usage` | Mature, narrower scope than its name suggests | Low — reporting only | Safe to extend |
| `notification-service` | — (no direct dev port; public via Nginx `/api/v1/notifications`) | Templates, rules, deliveries, campaigns, preferences, device tokens across email/in-app/push; in-app real-time signal WebSocket (`/api/v1/notifications/realtime/*`, Redis Pub/Sub, off by default via `NOTIFICATIONS_REALTIME_ENABLED`) | `notification` | Code mature; **product integration thin** (see §7) | Low today (few live triggers) | Safe to extend — this is the natural place to wire new event→notification rules |
| `whatsapp-service` | 8025 (dev); public via Nginx `/api/v1/whatsapp` + WebSocket `/api/v1/whatsapp/realtime/stream` | Manual WhatsApp Business account connection, authenticated inbox/manual-reply, **durable queued outbound delivery** (`POST …/messages` → `201` + `QUEUED` row, delivered by `whatsapp-outbound-worker`; per-send status via `GET …/outbound/{id}`), realtime WebSocket stream; consumes `whatsapp_message.received` / `whatsapp_message.status_updated` | `whatsapp` | In progress — Phase 1A–1D + H3 outbound queue (`590a39a`) | Low today | Safe to extend — but note `POST …/messages` changed from a synchronous `200` + message to `201` + queued-send in `590a39a` (see `docs/frontend-integration/12-whatsapp-service.md`) |
| `review-service` | 8026 (dev); public via Nginx `/api/v1/review` on the catch-all vhost + `/api/v1/r/*` on the catch-all and `sendlo.one` vhosts | **Review Collector (RC-1 + RC-2 + RC-2 AI + RC-3 + RC-4 + RC-5 + RC-6):** businesses, versioned business context (owner + super-admin provenance), locations, campaigns (opaque public token); server-owned state machine — rating flow (RC-1) extended on the 4-5★ branch with a **data-driven niche/service/questionnaire engine** (RC-2): immutable `question_set_versions` pinned per session, service adopt-list per business, service-specific questions, answer validation + completion. **RC-2 AI** adds config-time questionnaire draft generation: a provider-abstracted generator (deterministic `template` provider ships; real LLM pending) drafts a DRAFT version, a human publishes it, and a business can have its own per-`(business, service)` questionnaire override resolved ahead of the global template. The generator is never invoked in the public flow. **RC-3** adds the two terminal steps of the same machine: `POST /r/{token}/feedback` (1-3★ / PRIVATE → `private_feedback`, `PRIVATE_FEEDBACK_SUBMITTED`) and `POST /r/{token}/words` (4-5★ / GOOGLE, after `QUESTIONNAIRE_COMPLETED` → `review_collections` holding the customer's own words as source content, `REVIEW_COLLECTED`); customer text is stored verbatim (`.strip()` only), never logged or put on the bus. **RC-4** adds customer-triggered AI review generation for the GOOGLE route only (`POST /r/{token}/review` + `/regenerate` + `GET` + `PUT /review/text`): a provider-abstracted `ReviewGenerator` (deterministic `template` stub ships; real LLM pending) turns the server-derived source (pinned questionnaire + answers + RC-3 words + business context) into a review; each attempt is an immutable `generated_reviews` row, `is_current` points at the latest success, customer edits live in `edited_text` separate from the immutable `generated_text` and the RC-3 `customer_words`. No new session state — a generation failure leaves `REVIEW_COLLECTED` untouched. **RC-5** adds the customer flow after generation (`POST /r/{token}/review/copy` + `/review/redirect` + `GET /review/handoff`): `/copy` returns the effective text (edit if present, else AI text) and records it; `/redirect` returns the campaign's configured Google review URL as JSON (client navigates — no HTTP 302) and records the handoff, snapshotting the URL. **Sendlo never submits to Google** — no Google API/OAuth/SDK/auto-post. One `review_handoffs` row per session, atomic `INSERT … ON CONFLICT` upsert for the copy/redirect counters; no new session state, no `review_sessions` write. Publishes 14 `review.*` events (13 funnel + `review.questionnaire_published`) via a transactional outbox. **RC-6** adds a **read-only owner analytics** surface — `GET /api/v1/review/analytics/{overview,funnel,campaigns,timeseries,ratings,services}` (creator JWT, scoped by `business.user_id`) computed **live** from review-service's own operational tables (no `analytics-service`, no new event, no worker): funnel counts, conversions, rating distribution, per-service and per-campaign performance, daily timeseries; UTC day buckets; content-free (counts/categories/dates only). **RC-7** adds operational retention via a dedicated `review-retention-worker` (Postgres-only): once past `retention_anchor_at + REVIEW_RETENTION_REDACT_AFTER_DAYS` (default 90d) a session's customer free-text (`customer_words`, `feedback_text`, `session_answers.text_value`, `generated_text`, `edited_text`) and weak identifiers (`ip_hash`/`device`/`referrer`/`session_token`) are redacted in place — **no session row is deleted**, so every RC-6 number stays computable (`reviews_edited` re-anchored on `edited_at`); plus pruning of `review_outbox` rows PUBLISHED > 14d (PENDING/FAILED retained). **RC-8** is two narrow, audit-driven fixes: RC-3's `/feedback`/`/words` completion now catches the `IntegrityError` a genuinely concurrent duplicate submission can raise (mirroring RC-4's existing race-handling pattern) so the losing request gets the documented idempotent 200 instead of a 500; `review-retention-worker`'s heartbeat now reflects real Postgres reachability (`is_healthy=database.check_connection`) instead of always reporting healthy. No schema, API, event, or route change. **RC-9** adds two narrow worker-operations fixes: `GET /health`'s `dependencies` gains an `outbox_publishing` boolean (threshold-based on `review_outbox` FAILED-row count and oldest-PENDING age, folded into the existing endpoint — no new route); both `review-event-publisher` and `review-retention-worker` now trap `SIGTERM` locally (`loop.add_signal_handler`, no `shared-lib` change) so `docker stop` triggers their existing graceful-shutdown path instead of an OS hard-kill. No Google API, no OAuth | `review` | **In progress** — RC-1…RC-9 of a longer plan (`docs/REVIEW_COLLECTOR_RC0_AUDIT.md`) | Low today | Safe to extend |
| `ai-lib` (`sendlo_ai`) | n/a | Provider-neutral AI layer: OpenAI / Gemini / xAI text adapters, OpenAI / Gemini image adapters, sequential fallback router, error taxonomy. No prompts, no persistence, never reads env/DB itself | n/a | Active — installed into gmb-service and review-service images (`-e ../ai-lib`) | Indirectly (GMB/Review AI) | Additively; see `ai-lib/README.md` and `docs/AI_COMMON_ARCHITECTURE_AUDIT.md` |
| `shared-lib` (`sendlo_shared`) | n/a | Config, DB, Redis, RabbitMQ, event bus, security, responses, logging, middleware, app factory; account-restriction gate (`account_restrictions`: snapshot gate, `require_unrestricted` + 403 `AccountRestrictedException` for user routes; seven gated services incl. payment) and its admin status probe (`account_restriction_status`); late-event guard for deletions (`purged_subjects`, used by usage- and notification-service; analytics keeps its own equivalent) | n/a | Mature | **Yes — every service depends on it** | Only additively; a breaking change here breaks every service at once |

**Update (Phase 0B, CI Foundation):** a CI quality gate now exists —
`.github/workflows/ci.yml` runs every service's existing test suite (plus
`shared-lib`'s) against real Postgres/Redis/RabbitMQ/MinIO on every PR and
push to `main`. It adds no linting/formatting/type-checking, since none
existed in this codebase to reuse — see `docs/ci-and-quality-gates.md` for
the full audit and design rationale. Before this, deployments and merges
were gated only by manual review and each service's own test suite run by
hand; that description is otherwise still accurate — this is a quality
*gate*, not a deployment pipeline.

## 3. Database

One physical PostgreSQL instance (`sendlo`), one schema per service,
enforced in code (not just convention) via `sendlo_shared.models.build_base(schema)`,
which bakes the schema name into every model's metadata so generated SQL
is always schema-qualified. **No service's ORM models reference another
service's tables — there are no cross-schema foreign keys anywhere in the
codebase.** Cross-service references (e.g. `user_id` on every non-auth
table) are plain UUID columns, trusted from the verified JWT, not FKs. This
is the single most important existing constraint for any future universal
Contact / Workspace model — see `03-data-architecture.md` and
`08-contact-architecture.md`.

| Schema | Owning service | Key tables |
|---|---|---|
| `auth` | auth-service | `users` (`email` nullable since revision `a6d3f9b2c8e4`: an account created from a mobile number has none until onboarding), `sessions` (since revision `d7a1f3c8e5b2` also the latest refresh rotation, and a trigger that refuses a stale one), `login_attempts`, `user_identities` (Sign in with Apple links, ADR 0009; revision `7527306e842a`), `deleted_user_tombstones` (H1, revision `f4b8d2c6a1e9`: short-lived ids of just-deleted users kept in the account-restriction snapshot) |
| `instagram` | instagram-service | `instagram_accounts`, `oauth_states`, `message_deliveries`, `workflow_versions`, `workflow_executions`, `workflow_execution_steps`, `creator_media` |
| `automation` | automation-service | `automations`, `workflows`, `workflow_steps`, `message_templates` |
| `webhook` | webhook-service | `events` (doubles as transactional outbox) |
| `payment` | payment-service | `plans`, `subscriptions`, `payments`, `invoices`, `webhook_events` (outbox), `features`, `subscription_entitlement_overrides`, `audit_log` |
| `analytics` | analytics-service | `raw_events`, `daily_workspace_metrics`, `daily_platform_metrics`, `daily_active_entities` |
| `admin` | admin-service | `admin_users`, `admin_roles`, `permissions`, `role_permissions`, `admin_user_roles`, `admin_sessions`, `admin_audit_log`, `deletion_operations`, `deletion_operation_steps` |
| `gmb` | gmb-service | `gmb_accounts`, `gmb_locations`, `gmb_reviews`, `gmb_automation_settings`, `gmb_business_context`, `oauth_states`, `gmb_audits` (GMB-AUDIT-1), `gmb_audit_actions` + `gmb_audit_schedules` (GMB-AUDIT-5) , `gmb_performance_daily` + `gmb_performance_keywords` + `gmb_performance_sync` (Task 16; raw Google values, at most 30 days) (this list predates the post/reply/series tables) |
| `usage` | usage-service | `usage_periods`, `usage_ledger` |
| `notification` | notification-service | `notification_templates`, `notification_template_versions`, `notification_rules`, `notification_deliveries`, `notification_campaigns`, `notification_preferences`, `device_tokens`, `in_app_notifications` |
| `whatsapp` | whatsapp-service | `whatsapp_accounts` (connection health since `a9b4d7e2c6f1`), `send_limit_settings` (admin's send limits, one row), `conversations`, `conversation_messages`, `whatsapp_unmatched_statuses` (`a2f8c1e6b9d4` — delivery statuses that arrived before their message existed), `whatsapp_outbound_sends` (`b7c4a1e8f2d9` — durable outbound intent; `UNIQUE(user_id, idempotency_key)`, partial-unique `wa_message_id`, enum `outbound_send_status_enum` = `QUEUED`/`SENDING`/`SENT`/`FAILED`/`UNKNOWN`) |
| `review` | review-service | `businesses`, `business_context_versions`, `locations`, `campaigns`, `review_sessions` (`completed_at` set by RC-3 terminal states), `review_outbox` (transactional outbox); RC-2: `niches`, `services`, `question_sets`, `question_set_versions` (immutable), `questions`, `answer_options`, `business_services` (adopt list), `session_selected_services`, `session_answers`. RC-2 AI: `question_sets.business_id` (nullable — global template vs per-business override), `question_set_versions.generated_by` + generation provenance columns (provider/model/hash/snapshot/tokens/actor/source-version); `session_selected_services.question_set_version_id` is `NOT NULL` (a service is selectable only if a PUBLISHED questionnaire version resolves for it). RC-3: `private_feedback` and `review_collections` (one per session, `unique(session_id)`; snapshot campaign/location/business/rating + verbatim customer text; `review_collections` has **no** generated/AI/Google columns); `session_state_enum` gains terminal `PRIVATE_FEEDBACK_SUBMITTED` / `REVIEW_COLLECTED`. RC-4: `generated_reviews` (one immutable row per AI-generation attempt; `unique(session_id, attempt)`, partial-unique `(session_id) WHERE is_current`; `generated_text` / `edited_text` separate; `error_kind` plain string; redacted `input_snapshot`; **no** Google/submission columns); enum `generated_review_status_enum` (`SUCCEEDED`/`FAILED`); **no** new `session_state_enum` value. RC-5: `review_handoffs` (one row per session, `unique(session_id)`; `copy_count`/`redirect_count` bumped by atomic `INSERT … ON CONFLICT`; `copied_at`/`redirected_at`/`google_review_url` snapshot immutable once set; **no** review text, **no** Google-submission/API columns); **no** new enum, **no** new `session_state_enum` value. RC-6: **no new table / column / enum** — only 6 additive `(campaign_id, <timestamp>)` composite indexes on `review_sessions` / `generated_reviews` / `review_handoffs` / `review_collections` / `private_feedback` for the live analytics group-bys. RC-7: **one additive column** `review_sessions.redacted_at` (nullable — the retention idempotency marker); the global `UNIQUE (session_token)` becomes a **partial** unique index `WHERE redacted_at IS NULL` (redaction blanks `session_token` to `''`); + 2 partial support indexes (`review_sessions (started_at) WHERE redacted_at IS NULL`, `review_outbox (processed_at) WHERE processing_status='PUBLISHED'`). **No new table / enum / `session_state` value; no session row deleted** |

Each service migrates its own schema independently via its own Alembic
history. **There is no `Workspace`/`Organization`/`Tenant` table or concept
anywhere in the codebase** (confirmed by direct search across every
service and shared-lib) — every table is scoped to a flat `user_id`
representing one creator account. This is the central structural gap
between today's system and the target multi-tenant platform; see
`09-security-tenancy.md` §"Introducing tenancy without a rewrite".

## 4. Events

All inter-service async communication flows through one topic exchange,
**`sendlo.events`**, with one dead-letter exchange, **`sendlo.dlx`**. Every
event is a typed Pydantic model in `shared-lib/sendlo_shared/event_bus/events.py`,
registered in `EVENT_REGISTRY` by `event_name` (also the routing key). See
`04-event-architecture.md` for the full catalog (52 events in `EVENT_REGISTRY`
as of 2026-10-12, including 2 `whatsapp_message.*` and 15 `review.*`) and how it
extends to new domains; queue names, DLQs and the producer → consumer map are in
`docs/operations/runbook.md` §4. Idempotency is uniform: consumers acquire a
Redis lock `event_processed:{queue_name}:{event_id}` (7-day TTL) before
handling, released on failure so retried/redelivered messages aren't
permanently blocked; `notification-service` deliberately opts out of this
in favor of DB-level unique constraints (cross-consumer key collisions were
a concern there).

## 5. Background workers

Every service that needs background work runs it in its own worker
container (same Docker image as its API sibling, different `command:`),
because every service follows the same rule: **the API process never does
slow background work.** The table below lists them (the two rows at the
bottom — `whatsapp-inbound-consumer`, `whatsapp-outbound-worker`, the
five later `gmb-*` workers, `review-event-publisher` — were added after this
doc's original "21 workers" count; worker names verified against
`docker-compose.yml` at `9ce9b53`).

| Worker | Service | Role |
|---|---|---|
| `outbox-worker` | webhook | Resolves account, publishes comment/message/postback events |
| `comment-consumer` | automation | Matches `comment.received` against automations |
| `automation-matched-consumer` | instagram | Executes legacy single-step DM/reply on match |
| `workflow-definition-consumer` | instagram | Materializes published workflow definitions |
| `workflow-worker` | instagram | Executes multi-step workflows |
| `workflow-interaction-consumer` | instagram | Advances `WAIT_FOR_MESSAGE` steps on inbound message/postback |
| `dm-delivery-worker` | instagram | Delivers queued DMs |
| `watermark-cache-consumer` | instagram | Rebuilds watermark config cache on entitlement change |
| `token-refresh-worker` | instagram | Proactive Meta token refresh |
| `profile-refresh-worker` | instagram | Periodic IG profile enrichment |
| `media-url-refresh-worker` | instagram | Refreshes expiring media URLs |
| `capability-cache-consumer` | automation | Rebuilds capability/entitlement Redis cache |
| `payment-outbox-worker` | payment | Dispatches Razorpay webhook events → domain events |
| `subscription-worker` | payment | Reconciliation safety net (missed webhooks, grace/period sweeps) |
| `gmb-review-sync-worker` | gmb | Polls Google for new/changed reviews; GMB-CONNECTION-1: also refreshes an enabled location's Google profile (`locations.get`) every `GMB_PROFILE_REFRESH_INTERVAL_DAYS`; GMB-RETENTION-1: also re-runs discovery for the account on the same cadence (once per account), because the Content clock now runs from the EARLIEST fetch of the Content a row holds — together they keep an enabled location's 30-day clock from running out |
| `usage-event-consumer` | usage | Ledgers `automation.matched`/`dm.sent`/`public_reply.sent` |
| `analytics-event-consumer` | analytics | Ingests 28 event types into `raw_events` |
| `analytics-aggregation-worker` | analytics | Hourly rollup into daily metric tables |
| `notification-event-consumer` | notification | Consumes 22 event types (see §7; Phase 1 added the 5 `gmb.*` outcome events) |
| `notification-scheduled-poller` | notification | Polls 3 peer services for "-soon" conditions |
| `notification-dispatch-worker` | notification | Renders + sends via email/in-app/push providers |
| `notification-retention-worker` | notification | Unified Notifications Phase 0: deletes aged in-app notifications (read 180 d, unread 365 d) and delivery records (90 d). Idle unless `NOTIFICATION_RETENTION_ENABLED=true`; counts only unless `NOTIFICATION_RETENTION_DRY_RUN=false` |
| `whatsapp-inbound-consumer` | whatsapp | Persists `whatsapp_message.received` as Conversation/ConversationMessage and applies `whatsapp_message.status_updated`; retries on a database or Redis outage; repairs number routing in Redis every minute |
| `whatsapp-outbound-worker` | whatsapp | Checks each connected account with Meta and keeps Sendlo's app subscribed to its WABA (WA-3; off without `META_APP_ID`/`META_APP_SECRET`). Claims `QUEUED` `whatsapp_outbound_sends` rows, calls Meta with no DB transaction held open, records `SENT`/`FAILED`/`UNKNOWN`, requeues retryable failures (bounded by `WHATSAPP_OUTBOUND_MAX_ATTEMPTS`), recovers stale `SENDING` claims to `UNKNOWN`, and reconstructs a `ConversationMessage` + realtime `message.created` for each `SENT` row |
| `gmb-profile-retention-worker` | gmb | GMB-2 Business Profile content-retention sweep |
| `gmb-reply-automation-worker` | gmb | GMB-9F unattended 4–5★ reply generate → validate → approve → publish for `AUTO_4_5` locations |
| `gmb-post-retention-worker` | gmb | GMB-7 Local Post content-retention sweep (GMB-12H-1: also clears expired Google resource ids in the `gmb_post_google_actions` audit trail) |
| `gmb-post-schedule-worker` | gmb | GMB-10F one-time scheduled post publishing |
| `gmb-post-series-worker` | gmb | GMB-10G recurring post-series materialization/generation |
| `gmb-event-publisher` | gmb | Unified Notifications Phase 1: drains `gmb.gmb_event_outbox` and publishes `gmb.reply.published`, `gmb.post.published`, `gmb.post.failed` (written by the reply and schedule transactions); prunes PUBLISHED rows after `GMB_EVENT_OUTBOX_RETENTION_DAYS` |
| `auth-session-event-publisher` | auth | M-A Phase 2: publishes the session-ending events (`auth.session_revoked`, session-ending `auth.security_event`) that each revocation stores in `auth.session_event_outbox` while `SESSION_REVOCATION_EVENTS_ENABLED` is on; retries until RabbitMQ routes them, deletes each once published |
| `gmb-audit-worker` | gmb | GMB-AUDIT-1/2 Google Business Profile deep audit: claims queued audits, read-only Google collection (Business Information, v4 reviews/posts/media, Performance, Verifications, Place Actions), deterministic checks + AI analysis (template fallback), audit retention sweeps; GMB-AUDIT-5: queues runs for due recurring audit schedules (only when `GMB_AUDIT_SCHEDULES_ENABLED`) and a once-per-audit follow-up (Action Center sync + schedule bookkeeping) — see `docs/GMB_AUDIT_ARCHITECTURE.md` §12 |
| `gmb-fix-worker` | gmb | GMB-AUTOFIX-P2 owner-approved business-description fixes: the only process that writes a description to Google (after recorded owner consent; one per location; precondition hash, `validateOnly`, marked write, read-back reconciliation; UNKNOWN resolved by reading only). Off by default (`GMB_FIX_ENABLED`); when off it only runs the fix retention sweeps and makes no Google call — see `docs/GMB_AUDIT_ARCHITECTURE.md` §14 |
| `gmb-location-photo-worker` | gmb | GMB-PHOTOS-1 owner business photos: uploads QUEUED photos from the private `gmb-location-photos` bucket to the location's Google media (`media:startUpload` -> bytes -> `media.create`), re-queues transient failures with backoff, marks an ambiguous create UNKNOWN (never re-sent automatically), takes over stale claims, and sweeps expired Google media names (30-day Content window) and old private copies. Uploads only when `GMB_LOCATION_PHOTOS_ENABLED` |
| `gmb-performance-worker` | gmb | Task 16: once a day per enabled location, reads Google's daily performance figures (400 days) and search terms and replaces the stored ones. Raw values only, deleted after 29 days by `gmb-profile-retention-worker`. Read-only at Google; idles while `GMB_ANALYTICS_ENABLED` is off |
| `review-event-publisher` | review | Drains `review.review_outbox` → publishes `review.*` funnel events |
| `review-retention-worker` | review | RC-7: redacts aged sessions' customer content + weak identifiers; prunes long-PUBLISHED `review_outbox` rows (Postgres-only; deletes no session row) |

Workers have no HTTP port; Docker healthchecks poll a filesystem heartbeat
file (`sendlo_shared.health.run_heartbeat`) instead of `curl`.

## 6. External integrations

| Provider | Used by | Purpose | Auth mechanism | Notes |
|---|---|---|---|---|
| Meta / Instagram Graph API | instagram-service, webhook-service | OAuth, DM/reply sending, media | Instagram Login OAuth (business login), webhook HMAC | Token encrypted at rest (Fernet); one identity = one account |
| Google (Business Profile) | gmb-service | OAuth, location discovery, review sync, reply publish, Local Post publish/update/unpublish, audit collection (Business Information, v4 reviews/posts/media, Performance, Verifications, Place Actions) | Google OAuth 2.0, `offline`+`consent` | Polling only — My Business API v4 has no webhook/push option. API enablement/approval is per Cloud project; not verifiable from the repo (2026-10-12) |
| Meta WhatsApp Cloud API | whatsapp-service (send), webhook-service (ingest) | Manual-reply sends; inbound message + status webhooks | Creator-supplied System User token (encrypted at rest), webhook HMAC (`META_APP_SECRET`) | No Embedded Signup; see `docs/frontend-integration/12-whatsapp-service.md` |
| OpenAI / Google Gemini / xAI | review-service, gmb-service (via `ai-lib`) | Review drafts, questionnaire drafts, GMB replies/posts/audit narrative, optional post images | Server-side API keys per service (`REVIEW_*_API_KEY`, `GMB_*_API_KEY`) | Provider chain/model configured by Super Admin in review-service (`ai_provider_configs`); default providers are deterministic `template`/`none` |
| Google Places API (New) | gmb-service | GMB-AUDIT-6.1 client only (no caller yet): public place search/details for future competitor features | Server API key (`GOOGLE_PLACES_API_KEY`, header-only) | Off by default (`GMB_PLACES_ENABLED=false`); fixed field masks; atomic daily request budget in Redis; see `docs/GMB_AUDIT_ARCHITECTURE.md` §13 |
| Razorpay | payment-service | Checkout, subscriptions, refunds | API key + webhook HMAC | Concrete, non-interfaced `RazorpayProvider` class — no `PaymentProvider` abstraction exists yet (flagged in the service's own audit doc) |
| MSG91 | auth-service | Phone OTP delivery | API key | — |
| Sign in with Apple | auth-service | Native iOS sign-in: identity-token verification (Apple JWKS), authorization-code exchange, token revocation on unlink/hard delete | Team ID + Key ID + ES256 private key (`APPLE_*`), client-secret JWT per call | Implemented 2026-10-14, **off by default**; no Apple Developer credentials configured in any environment audited; mobile client not built |
| SMTP | auth-service, notification-service | Email (OTP, notifications) | Credentials | notification-service's email provider is real (`aiosmtplib`), fully implemented |
| APNs / FCM / WebPush | notification-service | Push notifications | Provider credentials | Code-complete; **no live credentials configured in any environment audited** |
| MinIO | auth-service, review-service, gmb-service | Object storage: `avatars`, `business-images`, `gmb-logos`, `gmb-post-images` buckets (public reads via Nginx `/avatars/`, `/business-images/`, `/gmb-post-images/thumbnails/…`) | Access/secret key | The only object storage in the codebase (corrected 2026-10-12: previously listed as avatars-only) |

There is no generic "integration" or "connector" framework today — each
external provider is bespoke code inside the one service that needs it.
This is the gap `07-integration-architecture.md` addresses.

## 7. Automation reality check

Two genuinely different pieces of "automation" exist today, and neither is
channel-independent:

- **automation-service** owns automation *definitions*: a keyword-match
  rule optionally attached to a **linear, versioned, multi-step workflow**
  (`workflows`/`workflow_steps`). There is **no branching** — `WorkflowStep.condition`
  is a real column that is never read by any code path. Step types
  (`SEND_DM`, `PUBLIC_REPLY`, `HIDE_COMMENT`, `WAIT_FOR_MESSAGE`,
  `FOLLOW_GATE`) are Instagram-specific, hardcoded in a shared enum.
- **instagram-service** owns workflow *execution* — a separate,
  Instagram-only engine (`WorkflowExecution`/`WorkflowExecutionStep`,
  a `StepExecutor` protocol) materialized from automation-service's
  published definitions via an event, never a live call.

This "definition service" / "execution service" split, connected only by
an event + immutable versioning, is a real, working precedent worth
reusing for a channel-independent flow engine — see
`05-automation-architecture.md`.

**notification-service's rules engine** (`event/scheduled-check →
notification_key → N channel providers`) is a better structural analog for
channel-independent dispatch than automation-service's step types, but it
was under-integrated until Unified Notifications Phase 1 (2026-12-22, not yet
deployed): it consumed 17 event types but only `workflow_step.failed` plus 3
scheduled "-soon" checks produced a notification. Phase 1 seeds 17 rules for
GMB, Instagram connection, account security, payment and subscription events (22
bound types), **all disabled**: migrations and deploys send nothing new, and each
rule is enabled one at a time by an administrator after product (and, for the
mandatory ones, legal) approval. See `docs/notifications/PHASE1_EVENTS.md` for
what each rule does once enabled, how to activate one, and what is deliberately
left out.

## 8. Authentication, authorization, tenancy

- **Identity, not tenancy.** JWTs (`sendlo_shared.security.jwt`, HS256)
  carry `sub` (user id), `type`, `exp`, `iat`, `jti`, `sid` — no role claim,
  no workspace/tenant claim. Every service's authorization beyond "who is
  this" is local logic (ownership checks, the Redis-backed
  capability/entitlement gate), not a platform-wide RBAC.
- **admin-service is a fully separate trust domain** — a different JWT
  secret/audience, 6 fixed roles, ~25 permission codes (verified from
  Alembic migrations, not from any single prose doc — several existing
  docs undercounted this). It holds no shadow copy of business data; every
  mutation is a synchronous, audited HTTP call to the owning service's
  `/internal/*` routes, gated by a shared-secret `ADMIN_SERVICE_CREDENTIAL`.
- **No workspace/organization/tenant entity exists anywhere.** Every
  business is exactly one `auth.users` row. See `09-security-tenancy.md`
  for how this changes without breaking every existing table's `user_id`
  column.

## 9. Frontend contracts

**No frontend or mobile codebase exists in this repository.** Everything
under `docs/frontend-integration/` and `docs/admin-frontend-integration/`
is a contract for an external, not-in-repo client — treat every documented
endpoint, response shape, and error code there as consumed by real code
that cannot be inspected directly, and therefore as immovable without an
explicit, coordinated versioned change. See `10-api-architecture.md` and
`13-compatibility-rules.md`.

## 10. Known risks and gaps (from this audit)

| Risk | Detail | Where addressed |
|---|---|---|
| **Committed credentials** | `secrets/AuthKey_*.p8` (Apple) and `secrets/*firebase-adminsdk*.json` (Firebase) are tracked in git; the `.gitignore` patterns meant to exclude them are present but commented out — a prior "Gate 9 hardening" fix appears to have regressed | `09-security-tenancy.md` |
| **No tenancy model** | Every table is scoped to `user_id`, not a workspace — blocks the multi-tenant integration/channel/automation vision as stated | `09-security-tenancy.md`, `03-data-architecture.md` |
| **No integration/connector abstraction** | Each external provider is bespoke, in one service; adding a second payment provider or any customer-owned integration requires new architecture, not just new code | `07-integration-architecture.md` |
| **No channel abstraction** | Step types and event names are Instagram-specific; a second inbound channel (WhatsApp) cannot be added without first introducing the abstraction | `06-channel-architecture.md` |
| **No branching/conditional automation** | `WorkflowStep.condition` is unused; today's flows are strictly linear | `05-automation-architecture.md` |
| **No tracing/metrics** | `sendlo_shared.tracing`/`metrics` are explicit no-op placeholders; `ENABLE_TRACING`/`ENABLE_METRICS` flags exist but do nothing | `12-observability.md` |
| **No CI/CD** | ~~No pipeline configuration anywhere in the repo~~ — **resolved for the test-gate portion in Phase 0B**: a GitHub Actions workflow now runs every service's test suite on PRs/pushes to `main`. Deployment automation is still manual. | `11-infrastructure.md`, `12-observability.md`, `docs/ci-and-quality-gates.md` |
| **GMB legacy API dependency** | Review sync depends on Google's legacy My Business API v4, reported in code as pending a separate access-approval request | `06-channel-architecture.md` |
| **Audit findings 2026-10-12** | Client-controlled `X-Forwarded-For` defeats IP rate limits; webhook secrets not fail-closed when empty; literal dev `TOKEN_ENCRYPTION_KEY` defaults without a production guard (instagram, gmb); no creator self-service account deletion; unconsumed, unbounded `gmb_review_discovered_events` queue; `/health` always 200 | `docs/audits/backend-documentation-coverage.md` §5 |
| **Missing referenced doc** | gmb-service's code repeatedly cites `docs/GMB_REVIEW_AUTOMATION_ARCHITECTURE.md` as its design source of truth; that file does not exist in the repo or git history | `13-compatibility-rules.md` |
| **Stale docs** | `docs/architecture.md` (missing 4 services), `docs/frontend-integration/00-overview.md` and `07-env-vars-best-practices-checklist.md` (claim no object storage exists; false) | `13-compatibility-rules.md` |
| **No `PaymentProvider` interface** | `RazorpayProvider` is a concrete class injected directly; Razorpay ID formats are baked into domain models — flagged as the one deferred piece before a second payment provider is added | `07-integration-architecture.md` |

## 11. Tests

Every service has its own `tests/` directory with real, substantial
coverage (roughly, from most to least extensively tested: payment-service
~450 tests, instagram-service and notification-service ~300 each,
automation-service ~300, admin-service ~180, auth-service ~211,
usage/analytics/gmb/webhook in the 50-100 range, shared-lib ~19 files).
Coverage is concentrated on the highest-risk logic in each service
(webhook signature verification, subscription state machines, workflow
validation, keyword matching) rather than spread evenly — a genuinely
tested codebase, not scaffolding.
