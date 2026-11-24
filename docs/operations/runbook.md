# Backend Operations Runbook: Processes, Queues, Migrations, Health

**Scope:** how the backend runs. It covers the processes, the RabbitMQ topology, migrations and deploy
order, health signals, and common failure modes.
**Audience:** DevOps and deployment engineers, backend on-call, QA.
**Last verified:** 2026-10-12 against `main` @ `ee0f90d` (SENDLO-BACKEND-DOC-AUDIT-1).
**What "verified" means here:** checked against repository source: `docker-compose*.yml`, Dockerfiles,
`infra/nginx/`, worker modules, `shared-lib`, Alembic version files. **No runtime, staging or production
system was inspected.** Statements about production elsewhere in `docs/` are dated and may be stale.

Related: [configuration reference](configuration-reference.md) ·
[architecture/00-current-state.md](../architecture/00-current-state.md) (what each worker is for) ·
[architecture/04-event-architecture.md](../architecture/04-event-architecture.md) (event catalog) ·
[payment-service/RUNBOOK.md](../../payment-service/RUNBOOK.md) (payment-specific operations) ·
[infra/nginx/README.md](../../infra/nginx/README.md).

## 1. Process inventory (`docker-compose.yml`)

50 Compose services:

| Kind | Count | Names |
|---|---|---|
| Infrastructure | 4 | `postgres` (16-alpine), `redis` (7-alpine, AOF on), `rabbitmq` (3.13-management), `minio` (pinned release) |
| Edge | 1 | `nginx` (1.27-alpine). The only port published in production mode: `${NGINX_HTTP_PORT:-8010}:80` |
| HTTP APIs | 12 | `auth-service`, `instagram-service`, `automation-service`, `webhook-service`, `payment-service`, `analytics-service`, `admin-service`, `usage-service`, `notification-service`, `gmb-service`, `whatsapp-service`, `review-service` |
| Workers | 33 | Listed with roles in [00-current-state §5](../architecture/00-current-state.md#5-background-workers) |

- Every API container runs `uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers
  --forwarded-allow-ips=*` (each service's `Dockerfile`). Read §6.3 before relying on client IPs.
- Workers reuse their service's image with a different `command:` (`python -m app.workers.<name>`).
- Every app container `depends_on` Postgres, Redis and RabbitMQ being `service_healthy`. `auth-service`
  and `review-service` also wait for MinIO. `gmb-service` does **not**, even though its logo and post-image
  features use MinIO; on a cold start those features can fail until MinIO is up.
- `docker-compose.dev.yml` (renamed from `docker-compose.override.yml` on 2026-11-07 so it is never auto-loaded)
  is enabled in development via `COMPOSE_FILE` in the root `.env`. It publishes Postgres `5432`,
  Redis `6379`, RabbitMQ `5672`/`15672`, MinIO `9000`/`9001` and direct API ports `8015`–`8026`. Production
  must run `docker compose -f docker-compose.yml -f docker-compose.prod.yml …` so that only Nginx is published and
  Redis/Postgres/RabbitMQ use real credentials (see `docker-compose.prod.yml`).
  `usage-service` and `notification-service` have no direct dev port; reach them via Nginx.

### Not deployed: manual operational tools

Each runs once, by hand: `docker compose exec <service> python -m <module>`. None is in Compose.

| Module | Purpose |
|---|---|
| `auth-service` `app.workers.rebuild_capability_cache` | Republish `capability.changed` for every user (rebuilds `capability:*` in Redis) |
| `instagram-service` `app.workers.rebuild_instagram_status` | Republish `instagram_status.changed` for every account |
| `instagram-service` `app.workers.rebuild_instagram_account_cache` | Rewrite `instagram_account:by_instagram_user_id:*` Redis keys |
| `payment-service` `app.scripts.seed_plans` | Seed or update `plans` (idempotent; no plan-authoring API exists) |
| `review-service` `app.scripts.seed_questionnaire` | Seed a starter questionnaire niche |
| `analytics-service` `app.scripts.backfill_mrr_arr_currency_fix` | One-off MRR/ARR backfill (`docs/MRR_ARR_CALCULATION_AUDIT.md`) |
| `automation-service` `app.scripts.{migrate_automations_to_workflows,cutover_workflows,validate_workflows}` | Workflow-engine migration and validation (historical) |
| `instagram-service` `app.scripts.{resubscribe_webhook_fields,validate_workflow_replication}` | Webhook-field resubscription and replication audit |

The other `app/scripts/*` modules are labelled "throwaway" or "experiment" in their own docstrings. Some
call live Meta APIs. Do not run them in production.

## 2. Database and migrations

- One Postgres database `sendlo`, one schema per service, created by `infra/postgres/init-schemas.sql`.
  There are no cross-schema foreign keys (see [00-current-state §3](../architecture/00-current-state.md#3-database)).
- **Migrations never run automatically.** No Dockerfile, entrypoint or app startup calls Alembic. Each
  service has its own Alembic history and version table in its own schema.
- Apply migrations before the new code takes traffic. **A migration that ships with the release must run
  from the new image**, not the running container (which doesn't contain the new revision file): build first,
  then `docker compose run --rm --no-deps <service> alembic upgrade head`. `docker compose exec <service>
  alembic …` is only right for inspecting (`alembic current`) or for migrations already in the running image.
  Check state with `alembic current` and `alembic history`. The same discipline is spelled out for
  payments in [payment-service/RUNBOOK.md](../../payment-service/RUNBOOK.md).

Migration heads at `ee0f90d` (parsed from `alembic/versions/*.py`; every service has exactly one head):

| Service | Migrations | Head |
|---|---|---|
| admin-service | 14 | `e2b6a4d91f73` |
| analytics-service | 1 | `a0e1c9f3b2d4` |
| auth-service | 5 | `7527306e842a` (added 2026-10-14, `auth.user_identities`; production was still at `c2e6f4a8d915` on 2026-10-14) |
| automation-service | 11 | `d3a6f8c2b715` |
| gmb-service | 35 | `f7c2a9d4e1b6` (GMB-AUTOFIX-P2, additive; parent `e4d1b6c3a5f8`) |
| instagram-service | 19 | `e8f2a4c6b910` |
| notification-service | 6 | `c3d8f6a1b524` |
| payment-service | 12 | `a4c8e1f9d372` |
| review-service | 16 | `b5d8f2a91c47` |
| usage-service | 1 | `a1f4c8e2b6d3` |
| webhook-service | 7 | `b7f2a5c8e913` |
| whatsapp-service | 6 | `b7c4a1e8f2d9` |

**Rollback.** Migrations in this repo are additive by policy (`AGENTS.md` §3). Rolling back code normally
leaves the newer schema in place. Run `alembic downgrade -1` only when the migration itself is the
problem, and read that migration's `downgrade()` first; some intentionally do not restore dropped data.

**Backups.** The repository defines **no** backup or restore procedure: no `pg_dump` script, no scheduled
job, and nothing for MinIO. Redis uses AOF persistence (`--appendonly yes`), but it holds only rebuildable
caches, locks, OTPs and in-progress registrations. Backups of the Postgres volume and the MinIO volume are
an operational responsibility outside this repo and are **unverified**.

## 3. Deploy order (repository-defined)

1. Infrastructure healthy (Compose enforces this through `depends_on`).
2. `alembic upgrade head` for each service whose migrations changed.
3. API containers, then that service's workers. Workers query tables directly, so they must not start
   against an un-migrated schema.
4. Nginx last when its config changed (`nginx -t` first).
5. Smoke check: `GET /{service}/health` through Nginx for each service (§5).

No deployment automation exists in the repo; CI only runs tests (see
[ci-and-quality-gates.md](../ci-and-quality-gates.md)).

### 3.1 auth-service release with migration `7527306e842a` (Google fix + dormant Apple backend)

- **What the migration does:** `CREATE TABLE auth.user_identities` (FK to `auth.users` `ON DELETE CASCADE`,
  two unique constraints) + one index. No existing table or row is modified. Creating the FK briefly locks
  `auth.users` against writes; on a small table this is milliseconds, but run it outside peak sign-up time.
- **Order matters:** the new code queries `user_identities` on `GET /auth/me` and every profile/admin user
  response, so **new code against an un-migrated schema returns 500s**. Old code ignores the table, so
  migrate first (from the new image), then recreate the container.
- **No Apple configuration is needed.** With `APPLE_SIGN_IN_ENABLED` absent/false, no `APPLE_*` variable or
  `TOKEN_ENCRYPTION_KEY` is read for validation and every `/api/v1/auth/apple/*` route is `404`.
- **Rollback:** redeploy the previous image; leave the table (old code ignores it). Only run
  `alembic downgrade c2e6f4a8d915` if the migration itself is faulty **and** no identity rows exist
  (`select count(*) from auth.user_identities` = 0): downgrading after Apple-only accounts exist locks them
  out and discards the tokens needed for revocation.
- **Already migrated?** If `alembic current` already shows `7527306e842a`, skip the upgrade (it is a no-op)
  and confirm the table/constraints exist before recreating the container.
- **Post-deploy checks:** `GET /auth/health` → `data.status: healthy`; `POST /api/v1/auth/apple/callback`
  → `404`; `POST /api/v1/auth/google/callback` with a bogus code → `502 EXTERNAL_SERVICE_ERROR` (route
  alive, Google reached, nothing written); a real web Google sign-in and `GET /api/v1/auth/me` showing
  `apple_linked: false`; container logs free of `Traceback`/`ERROR` for auth-service.

## 4. RabbitMQ topology

- One durable **topic** exchange, `sendlo.events`. The routing key is the event's `event_name`.
- One dead-letter exchange, `sendlo.dlx`. Every consumer queue sets `x-dead-letter-exchange` and has a
  durable `<queue>.dlq` bound to it (`shared-lib/sendlo_shared/rabbitmq/dead_letter.py`).
- Messages are persistent and publishes use publisher confirms. Consumer prefetch is 10.
- **Ack semantics:** a message is acked when its handler returns. If the handler raises, the message is
  **nacked without requeue** and goes to `<queue>.dlq`. There is no automatic retry loop at the broker
  level. Retry happens by replaying from the DLQ (manually) or through a service's own DB-backed retries.
- **Duplicate delivery:** consumers built with Redis take `event_processed:{queue}:{event_id}` (7-day TTL)
  before handling and release it on failure, so a replay after a failure is not blocked.
  notification-service relies on DB unique constraints instead.
- Unknown `event_name` values are logged (`event_bus.unknown_event`) and acked (dropped).
- Each consumer logs its DLQ depth at startup (`dlq.depth`, level WARNING when non-zero).

| Queue (default name · env override) | Consumer process | Bound routing keys |
|---|---|---|
| `comment_events` · `COMMENT_EVENTS_QUEUE` | `comment-consumer` (automation) | `comment.received` |
| `capability_events` · `CAPABILITY_EVENTS_QUEUE` | `capability-cache-consumer` (automation) | `capability.changed`, `instagram_status.changed`, `entitlement.changed`, `plan.free_changed` |
| `automation_matched_events` · `AUTOMATION_MATCHED_QUEUE` | `automation-matched-consumer` (instagram) | `automation.matched` |
| `workflow_published_events` · `WORKFLOW_PUBLISHED_QUEUE` | `workflow-definition-consumer` (instagram) | `workflow.published` |
| `workflow_interaction_events` · `WORKFLOW_INTERACTION_QUEUE` | `workflow-interaction-consumer` (instagram) | `instagram_message.received`, `instagram_postback.received` |
| `watermark_events` · `WATERMARK_EVENTS_QUEUE` | `watermark-cache-consumer` (instagram) | `entitlement.changed`, `plan.free_changed` |
| `usage_events` · `USAGE_EVENTS_QUEUE` | `usage-event-consumer` (usage) | `automation.matched`, `dm.sent`, `public_reply.sent` |
| `analytics-service.raw_events` · `EVENT_CONSUMER_QUEUE` | `analytics-event-consumer` (analytics) | 28 keys: `SUBSCRIBED_EVENT_NAMES` in `analytics-service/app/services/event_mapper.py` (no `review.*`, `gmb.*` or `whatsapp_*`) |
| `notification_events` · `NOTIFICATION_EVENTS_QUEUE` | `notification-event-consumer` (notification) | 17 keys: `ROUTING_KEYS` in `notification-service/app/workers/notification_event_consumer.py` |
| `whatsapp_inbound_events` · `WHATSAPP_INBOUND_QUEUE` | `whatsapp-inbound-consumer` (whatsapp) | `whatsapp_message.received`, `whatsapp_message.status_updated` |
| `gmb_review_discovered_events` · `GMB_REVIEW_DISCOVERED_QUEUE` | **none.** Declared and bound by `gmb-review-sync-worker` "for a future consumer" | `gmb.review.discovered` |

**Warning:** `gmb_review_discovered_events` has no consumer and no length or TTL limit. Every newly
discovered Google review adds a persistent message that is never removed, so this queue grows without
bound. Watch its depth (management UI or `rabbitmqctl list_queues`). Recorded as finding F-10 in the
[coverage audit](../audits/backend-documentation-coverage.md#5-findings).

Events published with **no bound queue**, which the broker drops as unroutable: all 15 `review.*` events
(review-service reads its own tables for owner analytics), `gmb.status.changed`, and the reserved
`link.clicked`, which nothing publishes.

### Publishers

| Publisher | Events | Mechanism |
|---|---|---|
| `webhook-service` `outbox-worker` | `comment.received`, `instagram_message.received`, `instagram_postback.received`, `whatsapp_message.received`, `whatsapp_message.status_updated` | Transactional outbox (`webhook.events`) |
| `payment-service` `payment-outbox-worker` + services | `payment.*`, `subscription.*`, `trial.*`, `entitlement.changed`, `plan.free_changed` | Outbox for webhook-driven events (`payment.webhook_events`) |
| `review-service` `review-event-publisher` | 15 `review.*` | Transactional outbox (`review.review_outbox`) |
| `auth-service` (in-request) | `user.registered`, `user.logged_in`, `auth.security_event`, `capability.changed` | **Direct publish inside the request** (see §6.2) |
| `instagram-service` | `instagram_account.*`, `instagram_status.changed`, `dm.sent`, `public_reply.sent`, `workflow_step.*`, `workflow.completed`, `follow_gate.checked` | Direct publish from services/workers |
| `automation-service` | `automation.matched` (comment-consumer), `workflow.published` (API) | Direct publish |
| `gmb-service` `gmb-review-sync-worker` | `gmb.review.discovered`, `gmb.status.changed` | Direct publish |

## 5. Health signals

| Signal | Where | Semantics |
|---|---|---|
| `GET /health` (each API, unversioned) | Publicly via Nginx as `/auth/health`, `/instagram/health`, `/automation/health`, `/webhook/health`, `/payment/health`, `/analytics/health`, `/admin-service/health`, `/usage/health`, `/notification-service/health`, `/gmb/health`, `/whatsapp/health`, `/review/health` | Envelope with `data.status` `healthy`/`degraded`, `service`, `version`, `environment`, and per-dependency `healthy`/`unhealthy`. **Always HTTP 200, even when degraded.** |
| Docker `HEALTHCHECK` (APIs) | `curl -fsS http://localhost:8000/health` | Fails only on non-2xx, so a **degraded** dependency never marks the container unhealthy. Alert on the body's `data.status`, not on the status code or container health. |
| Worker heartbeat | `/tmp/worker_healthy`, touched every 15 s (`sendlo_shared.health.run_heartbeat`); Compose healthcheck fails if older than 60 s | Liveness only. review-service's retention worker ties it to real Postgres reachability (RC-8). |
| review-service `dependencies.outbox_publishing` | `/review/health` | Threshold on FAILED outbox rows and the age of the oldest PENDING row (RC-9) |
| `/nginx-health` | Nginx | Nginx itself only |
| Metrics / tracing | — | **Not implemented.** `ENABLE_METRICS`/`ENABLE_TRACING` are no-ops (see [configuration reference §4](configuration-reference.md#inert-or-no-op-base-flags)) |

### 5.1 Account deletion pipeline (Sendlo V1.1)

Feature flag: `ACCOUNT_DELETION_ENABLED` on auth-service, default **false**. While it is false, every
creator/public deletion endpoint and the hosted page return 404.

- **Process:** `account-deletion-worker` (admin-service image, `python -m app.workers.account_deletion_worker`).
  - Each pass runs these steps in order:
    1. Auto-approves PENDING requests at the 14-day deadline.
    2. Starts APPROVED requests whose `cancel_until` has passed.
    3. Runs the purge steps, with the auth identity step last.
    4. Pushes per-category progress to auth-service.
    5. Dispatches due user notifications.
  - Every transition is judged by the auth DB clock.
  - Safe to run as several replicas: leases, `SKIP LOCKED`, fenced writes.
- **Health:** `GET /api/v1/admin/deletion-requests/health` (`users.read`) returns `status`
  `ok|degraded|down`, worker heartbeats, request/operation/step counts and `alerts[]`.
- **Alerts:** structured log `account_deletion.alert alert=<code>`. Route these to a pager; the repo has no
  alert routing. Codes:
  - `WORKER_NOT_RUNNING`, `WORKER_PASS_ERRORS`, `REQUEST_STATS_UNAVAILABLE`.
  - `REVIEW_DEADLINE_OVERDUE`, `DELETION_START_OVERDUE`.
  - `OPERATION_STALE_CLAIM`, `OPERATION_STUCK`, `OPERATION_DEAD_LETTER`.
  - `STEPS_RETRYING` (informational).
  - `OPERATION_BLOCKED_ON_DEPENDENCY` (informational; should not occur since D6, when no step is blocked).
  - `COMPLETION_UNCONFIRMED`, `RENEWAL_PROTECTION_FAILED`.
  - `NOTIFICATION_DEAD_LETTER`.
- **Dead step:** fix the cause, then a SUPER_ADMIN calls `POST /api/v1/admin/operations/{id}/retry
  {service}`. BLOCKED steps refuse (409).
- **D6 (2026-11-06): access removed, history retained.** `gmb-service` revokes the Google grant,
  destroys credentials, sets `google_user_id = deleted-account:<row id>` (so a reconnect of the same
  Google identity creates a NEW account row) and cancels future automation; it deletes only OAuth
  state. `review-service` deactivates collection; `review-service:historical-retention` verifies and
  records. Nothing in either service is deleted. The auth identity step still runs last.
- **Analytics late events:** the analytics step writes a pseudonymous tombstone
  (`analytics.purged_subjects`, SHA-256 of the user id) under an advisory lock; every `raw_events`
  write path refuses events naming it (`raw_event.dropped_purged_subject`). Covers queued events,
  later saga steps and DLQ replays. Retention of the tombstone is D1 (open).
- **Restriction enforcement (§5.7.8 fallback, not Redis):** each outbound service keeps
  `<schema>.account_restriction_snapshot`, refreshed from auth `GET /internal/account-restrictions`
  (peer credential). Settings on all six services: `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED` (default
  **false**; must be true everywhere before `ACCOUNT_DELETION_ENABLED`), `ACCOUNT_RESTRICTION_AUTH_URL`,
  `ACCOUNT_RESTRICTION_REFRESH_SECONDS` (15), `ACCOUNT_RESTRICTION_MAX_STALENESS_SECONDS` (60). Log
  `account_restriction.not_ready` = state UNKNOWN: outbound work for users is held (Instagram calls
  deferred, GMB posts/replies and WhatsApp sends skipped for the pass, user notifications held, review
  collector 503). Alert on it.
- **Notifications** (auth table `account_deletion_notifications`):
  - One row per (request, event), written in the same transaction as the winning transition.
  - Sent by email through auth-service SMTP. `POST /internal/deletion-requests/notifications/dispatch`
    is called by the worker.
  - Failures back off up to 6 h. After `ACCOUNT_DELETION_NOTIFICATION_MAX_ATTEMPTS` (8) a row goes
    DEAD, which raises the alert.
  - A row whose event no longer matches the request status is SKIPPED, so no stale or false notice
    goes out.
  - No SMS: MSG91 needs a DLT template that does not exist yet.
- **auth-service settings** (V1.1.4; see `.env.example`):
  - `ACCOUNT_DELETION_PUBLIC_PAGE_URL`: link in emails; no link while empty.
  - `ACCOUNT_DELETION_SUPPORT_CONTACT`.
  - `ACCOUNT_DELETION_NOTICE_TIMEZONE` (default `Asia/Kolkata`; UTC is always shown too).
  - `ACCOUNT_DELETION_RETENTION_NOTICE`: legal text, **no periods until legal sets them**.
  - `ACCOUNT_DELETION_NOTIFICATION_MAX_ATTEMPTS`, `ACCOUNT_DELETION_NOTIFICATION_LEASE_SECONDS`.
- **Migrations:**
  - auth `d1f4a7c9e2b6` (V1.1.1) → `e3a9c5b1d7f2` (V1.1.4: progress columns and notification outbox).
  - admin `f8c2d6a1b4e9` → `b5d9e3a7c1f4`.
  - analytics `c4f1a8e2d6b9` (purged_subjects).
  - `account_restriction_snapshot`: review `e1a7c3f9b2d5`, automation `e2b8d4a1c3f6`, instagram
    `e3c9a5b2d4f7`, gmb `e4d1b6c3a5f8`, whatsapp `e5e2c7d4b6a9`, notification `e6f3d8e5c7b1`.
  - All additive. Apply them before starting the new code and the worker.

### 5.2 GMB description fixes (`gmb-fix-worker`, GMB-AUTOFIX-P2)

- **Off by default.** With `GMB_FIX_ENABLED=false` the worker only runs retention sweeps (proposal expiry,
  content clearing at ≤ 30 days, metadata deletion at 12 months) and makes **no Google call**. Enabling it is a
  separately authorised release step.
- **Health:**
  - heartbeat as other workers;
  - logs `gmb_fix.item_processed` / `gmb_fix.executed` (fix id, status, code; never profile text) and
    `gmb_fix.retention`.
- **Stuck states:**

  | State | What it means | What resolves it |
  |---|---|---|
  | `UNKNOWN` | Google may have applied the write | Resolved by READING only, never by re-sending |
  | `ACCEPTED_PENDING_GOOGLE` | Google is reviewing the edit | Rechecked for up to 30 days, then `FAILED pending_review_timeout` |
  | `EXECUTING` older than `GMB_FIX_CLAIM_TTL_SECONDS` | The worker died | Re-queued, or moved to `UNKNOWN` if the write marker was set |

- **Never do by hand:**
  - re-send a fix in `UNKNOWN`, `STALE` or `REVERTED_BY_GOOGLE`;
  - edit `approved_value` (the worker refuses a value whose hash no longer matches the recorded consent).
- **Account deletion:** open fixes become `CANCELLED` / `ACCOUNT_DELETED`; rows are retained (D6).

## 6. Cross-cutting behaviour on-call should know

### 6.1 Request IDs and logs

- `RequestContextLogMiddleware` reads `X-Request-ID` from the request (**client-supplied values are
  accepted as-is**) or generates a UUID. It echoes the header on the response and logs `http.request` with
  path, method, status and latency. Error envelopes also carry `metadata.request_id`.
- The unhandled-500 path is the exception: it usually has no request id (see
  `shared-lib/sendlo_shared/exceptions/handlers.py`).
- Event consumers set the log context to the event's `correlation_id`, which publishers fill from the
  originating request id. Grep one id across services to follow a flow.
- Logs are JSON (`python-json-logger`). GMB log redaction and rotation are covered in
  [12-observability.md](../architecture/12-observability.md).

### 6.2 Degraded modes (derived from code, not exercised in this audit)

| Dependency down | Effect |
|---|---|
| RabbitMQ | Outbox-based publishers (webhook, payment, review) keep accepting writes and catch up later. **auth-service publishes inside the request**, so registration completion, login, Google sign-in, password and identifier changes return `500` until the broker is back. A failed `register/set-password` rolls back the user insert, but the Redis registration session is already deleted, so the user must restart registration. |
| Redis | IP rate limits, OTP issuance/verification, registration sessions, capability/entitlement caches and event idempotency locks all depend on it. Auth registration, OTP and rate-limited routes fail. |
| MinIO | Avatar, business-image, GMB logo and post-image uploads fail. Already-stored public images are served by Nginx straight from MinIO, so they also fail. |
| Google / Meta / Razorpay / AI providers | The owning feature fails, usually as `502 EXTERNAL_SERVICE_ERROR`. GMB AI chains can exceed the 30 s Nginx proxy timeout on `/api/v1/gmb` (§6.4). |

### 6.3 Client IP, rate limits and `X-Forwarded-For`

- All route-level rate limits use `sendlo_shared.redis.build_rate_limit_dependency`, keyed by
  `{scope}:{client_ip}`. That is **per client IP, not per user**, including the GMB limits some docs call
  "per user".
- uvicorn runs with `--forwarded-allow-ips=*`. With that setting it takes the **left-most**
  `X-Forwarded-For` entry as the client IP. Nginx *appends* `$remote_addr` (`$proxy_add_x_forwarded_for`),
  so a value the client sends itself stays left-most. **IP-scoped limits and logged client IPs (sessions,
  login attempts, OTP per-IP daily caps) are therefore client-influenced.** Per-identifier limits (login
  failures per identifier, OTP cooldown and daily cap per identifier) are not affected. Recorded as finding
  F-01 in the [coverage audit](../audits/backend-documentation-coverage.md#5-findings); the fix is a config
  change and needs approval.
- Mobile users behind carrier-grade NAT share one public IP, so they share IP-scoped buckets.

### 6.4 Nginx

- Default `proxy_read_timeout` is 30 s. `/api/v1/r` (90 s) and `/api/v1/whatsapp/realtime/stream`
  (3600 s) override it. `/api/v1/gmb` does not, although its synchronous AI calls can take longer, so a
  `504` can arrive while the work still completes upstream.
- `client_max_body_size 20m`.
- `/{service}/docs` and `/{service}/openapi.json` are publicly routed. The OpenAPI documents list
  **every** route, including `/internal/*`. Those routes are not reachable through Nginx, but their shapes
  are published.
- The commented-out HTTPS server block lists only a subset of locations. Enabling it as written would drop
  the `billing`, `analytics`, `admin`, `usage`, `notifications`, `gmb`, `whatsapp`, `review`, `r` and
  `whatsapp/realtime/stream` API locations, plus 7 services' `/health` and `/docs` aliases. The 2026-10-03 mobile
  docs report recorded that TLS terminates in front of this Nginx in production; this audit did not
  re-verify that.

## 7. Troubleshooting quick reference

| Symptom | Check |
|---|---|
| Messages piling up in a `*.dlq` | The consumer's logs for `rabbitmq.consume.handler_failed` with the same correlation id. Fix the cause, then move messages back to the main queue (RabbitMQ management UI "Move messages" or shovel). The idempotency lock was released on failure, so a replay will be processed. |
| Creator gets `403 EMAIL_NOT_VERIFIED`/`PHONE_NOT_VERIFIED`/… on `/automation/*` right after verifying | `capability-cache-consumer` lag or DLQ. Recovery: `rebuild_capability_cache` (§1). |
| WhatsApp send stuck `QUEUED`/`SENDING` | `whatsapp-outbound-worker` heartbeat and logs. Stale `SENDING` claims become `UNKNOWN` by design (see [integration ch12](../frontend-integration/12-whatsapp-service.md)). |
| GMB scheduled post/series did not fire | `gmb-post-schedule-worker` / `gmb-post-series-worker` logs. Check `GMB_POST_AUTO_APPROVAL_ENABLED` and the location's Content-expiry margin (configuration reference). |
| A GMB description fix stays `UNKNOWN` / `ACCEPTED_PENDING_GOOGLE` | Expected while Google decides (§5.2). Check `gmb-fix-worker` logs for the fix id; never re-send it by hand. |
| All authenticated calls to one service return 401 | That service's `JWT_*` settings differ from auth-service's ([configuration reference §3](configuration-reference.md#3-settings-that-must-agree-across-services)). |
| Every admin action against one service returns 401 | `ADMIN_SERVICE_CREDENTIAL` mismatch between admin-service and that service. |
| `/health` 200 but `data.status: degraded` | Look at `data.dependencies`. Container health will still say healthy (§5). |
