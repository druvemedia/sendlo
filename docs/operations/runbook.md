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

55 services are defined in `docker-compose.yml`. None has a `profiles:` entry, so all of them start by default:

| Kind | Count | Names |
|---|---|---|
| Infrastructure | 4 | `postgres` (16-alpine), `redis` (7-alpine, AOF on), `rabbitmq` (3.13-management), `minio` (image from `MINIO_IMAGE`, see [MinIO image](../ci-and-quality-gates.md#minio-image)) |
| Edge | 1 | `nginx` (1.27-alpine). The only port published in production mode: `${NGINX_HTTP_PORT:-8010}:80` |
| HTTP APIs | 12 | `auth-service`, `instagram-service`, `automation-service`, `webhook-service`, `payment-service`, `analytics-service`, `admin-service`, `usage-service`, `notification-service`, `gmb-service`, `whatsapp-service`, `review-service` |
| Workers | 38 | `account-deletion-worker` (§5.1); the other 37 are listed with roles in [00-current-state §5](../architecture/00-current-state.md#5-background-workers) |

- Every API container runs `uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers
  --forwarded-allow-ips=<loopback and private ranges>` (each service's `Dockerfile`). Read §6.3 before relying on client IPs.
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
| `whatsapp-service` `app.workers.rebuild_whatsapp_account_cache` | Repair `whatsapp_account:by_phone_number_id:*` Redis keys now instead of within a minute (§5.9) |
| `payment-service` `app.scripts.seed_plans` | Seed or update `plans` (idempotent; no plan-authoring API exists) |
| `review-service` `app.scripts.seed_questionnaire` | Seed a starter questionnaire niche |
| `analytics-service` `app.scripts.backfill_mrr_arr_currency_fix` | One-off MRR/ARR backfill (`docs/MRR_ARR_CALCULATION_AUDIT.md`) |
| `automation-service` `app.scripts.{migrate_automations_to_workflows,cutover_workflows,validate_workflows}` | Workflow-engine migration and validation (historical) |
| `instagram-service` `app.scripts.{resubscribe_webhook_fields,validate_workflow_replication}` | Webhook-field resubscription and replication audit |
| `notification-service` `app.workers.notification_dlq_tool` | Inspect `notification_events.dlq` (read-only) or replay one message by event id (§5.8). No purge, no bulk replay |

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
| notification-service | 11 | `c9a4d7e2f6b8` (Unified Notifications Phase 0, 2026-12-22, local branch `feature/unified-notifications`; production was at `f4d9a2b6e5c1` on 2026-12-22) |
| payment-service | 12 | `a4c8e1f9d372` |
| review-service | 16 | `b5d8f2a91c47` |
| usage-service | 1 | `a1f4c8e2b6d3` |
| webhook-service | 10 | `e6a1c9d4f3b7` (WA-3, 2026-12-23; builds an index `CONCURRENTLY`, so run it again if it is interrupted) |
| whatsapp-service | 9 | `a9b4d7e2c6f1` (WA-3, 2026-12-23) |

`whatsapp-service` creates its own schema before Alembic starts (WA-2), so `alembic upgrade head` also works on a
volume that is older than the `whatsapp` line in `infra/postgres/init-schemas.sql`. If the schema is missing, the
database user needs the `CREATE` privilege on the database.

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

### 3.2 OTP-only sign-in release

Order, configuration checks and rollback: [OTP-only authentication §5](../auth/OTP_ONLY_AUTH_MIGRATION.md#5-rollout).

**Blocked until the admin panel frontend is updated:** it is excluded from this change and was built for the password
login, which this release answers with 410.

**The only Super Admin has lost their phone.** Another Super Admin would use *Reset sign-in*. With nobody left to do that,
clear the number in the database (needs approval and a second person; take the id from a `SELECT` first):

```sql
BEGIN;
UPDATE admin.admin_users SET phone = NULL, phone_verified_at = NULL WHERE id = '<admin id>';  -- must report 1 row
COMMIT;
```

They then enrol a new number with their email. If the old phone may be in someone else's hands, revoke that admin's rows
in `admin.admin_sessions` in the same transaction. Not exercised against a real deployment.

### 3.3 Check before deploying the example-secret guard

`instagram-service`, `gmb-service` and `admin-service` refuse to start in production while a secret still has a value
from this repository. **Production must not be deployed until the owner has checked, by hand and on the host, that
none of these is an example value or missing:**

- [ ] `instagram-service/.env`: `JWT_SECRET_KEY`, `ADMIN_SERVICE_CREDENTIAL`, `TOKEN_ENCRYPTION_KEY`
- [ ] `gmb-service/.env`: the same three, and `MINIO_SECRET_KEY`
- [ ] `admin-service/.env`: `JWT_SECRET_KEY`, `ADMIN_SERVICE_CREDENTIAL`; `ADMIN_BOOTSTRAP_SECRET` if it is set

If one is, don't deploy: the services would not come back up. `JWT_SECRET_KEY` and `ADMIN_SERVICE_CREDENTIAL` are
shared between services and have to change everywhere at once (admin-service has a `JWT_SECRET_KEY` of its own), and a
new `TOKEN_ENCRYPTION_KEY` makes stored tokens unreadable
([configuration reference §5](configuration-reference.md#5-secrets-names-handling-and-fail-safe-behaviour)). Plan that
as a change of its own.

### 3.4 Setting up a new staging environment

1. Copy the root `.env.example` to `.env`. Keep its `MINIO_IMAGE` line: the default image can't be downloaded any
   more. Only an environment that already has a `minio-data` volume leaves it out.
2. Copy each service's `.env.example` to `.env` and replace every example secret, although staging would start with
   them. Set `MINIO_SECRET_KEY` to the value of `MINIO_ROOT_PASSWORD` in auth, review **and** gmb (where the example
   file doesn't list it).
3. Setting `ENVIRONMENT=production` for one start shows whether an example value was left in the three services of §3.3.
4. Start with `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d` in the order given above.
5. Restart one worker and look for `worker.shutdown_complete` in its log (§3.5).

### 3.5 Stopping and restarting workers

`docker compose stop`, `restart` and `up -d` send SIGTERM. The 22 workers started through `run_worker`
([`worker_shutdown.py`](../../shared-lib/sendlo_shared/worker_shutdown.py)) then:

1. take no new work: consumers cancel their subscription, polling workers finish the current item only;
2. get up to **25 s** to finish what they started;
3. are cut off after that, and get up to 10 s to close their connections before the process ends itself.

An idle worker stops within about a second. `docker-compose.yml` gives them `stop_grace_period: 40s`. **Keep that above 35 s**,
and don't use a shorter `docker stop -t` or `docker kill`: Docker would then cut the work off without any of the
clean-up below. The gmb, review and account-deletion workers and `notification-retention-worker` have their own signal
handling and Docker's default of 10 s.

What happens to work that is cut off after the 25 s:

| Work | Result |
|---|---|
| Queue message | Never acknowledged. It returns to the queue and is handled again. |
| Message of `comment-consumer` or `workflow-interaction-consumer` | Goes to the dead-letter queue, because repeating it could send a DM twice. Look at `<queue>.dlq` and replay by hand. If RabbitMQ is unreachable at that moment, the message is redelivered later and skipped as already seen. |
| WhatsApp reply being sent | Stays `SENDING`, and becomes `UNKNOWN` after the stale timeout. Never `SENT`, never sent again. |
| Instagram DM or workflow step being sent | Stays due and **is sent again** after the restart, even if Meta had already accepted it: these tables have no `UNKNOWN` state. DMs finished earlier in the batch stay sent. |
| Other polled rows (webhook and payment outbox, refreshes, notifications) | Stay due and are repeated. |

Log lines: `worker.shutdown_requested`, `worker.shutdown_complete`, `worker.shutdown_grace_expired` (work was cut off,
exit status 1), `worker.shutdown_forced` (clean-up hung, exit status 1), `rabbitmq.handlers_interrupted`.

### 3.6 auth-service release with migration `d7a1f3c8e5b2` (refresh replay)

- **What the migration does:** four nullable columns on `auth.sessions` and the trigger
  `sessions_refuse_stale_rotation`. No row is rewritten. It gives up after 5 s without the table lock; run it again.
- **Before it: the web app must refresh in one tab at a time.** From the migration on, two tabs that refresh the same
  session at once can be signed out at once. Before, that happened at a later refresh.
- **Order:** migration from the new image, then recreate auth-service with `REFRESH_REPLAY_ENABLED=false`. The new code
  selects the new columns in every session query, so **without the migration every sign-in and refresh returns 500**.
- **The trigger** refuses a refresh that decided on an older copy of the session (SQLSTATE `40001`, "stale refresh token
  rotation refused", a 500 for that caller). It protects against an older auth-service running at the same time. The new
  code locks the row first, so from it this error should never appear.
- **Then** set `REFRESH_REPLAY_ENABLED=true` and recreate auth-service. Repeat one refresh with the same `operation_id` on
  a test account: same refresh token twice.
- **Logs** (session id only, never a token, an operation id or a hash): `auth.refresh_replayed`;
  `auth.refresh_token_reuse_detected` with `reason` `NO_KEY` (the client sent no `operation_id`, now or then),
  `KEY_MISMATCH`, `NOT_LATEST` (an older token, or its successor was used), `REPLAY_DISABLED`, `REBUILD_MISMATCH` (an older
  auth-service refreshed in between, or a JWT setting changed).
- **Roll back:** switch off first. For the code, redeploy the previous image and **leave the migration**: that code runs on
  it. `alembic downgrade b9e2d7c4a1f8` only after the old code is back; it loses nothing but pending repeats.

## 4. RabbitMQ topology

- One durable **topic** exchange, `sendlo.events`. The routing key is the event's `event_name`.
- One dead-letter exchange, `sendlo.dlx`. Every consumer queue sets `x-dead-letter-exchange` and has a
  durable `<queue>.dlq` bound to it (`shared-lib/sendlo_shared/rabbitmq/dead_letter.py`).
- Messages are persistent and publishes use publisher confirms. Consumer prefetch is 10.
- **Ack semantics:** a message is acked when its handler returns. If the handler raises, the message is
  **nacked without requeue** and goes to `<queue>.dlq`. There is no automatic retry loop at the broker
  level. Retry happens by replaying from the DLQ (manually) or through a service's own DB-backed retries.
  For `notification_events.dlq`, use the single-message tool in §5.8.
- **Exception, `whatsapp_inbound_events`:** when the database or Redis is unavailable, the message waits in
  `whatsapp_inbound_events.retry.<milliseconds>` and returns to the main queue by itself, up to 6 times over
  about 1 h 40 min. Only then, or on any other error, does it go to the DLQ (§5.9). Other consumers are unchanged.
- **Duplicate delivery:** consumers built with Redis take `event_processed:{queue}:{event_id}` (7-day TTL)
  before handling and release it on failure or when a shutdown cuts the handler off (§3.5), so a replay or
  redelivery is not blocked.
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
| `notification_events` · `NOTIFICATION_EVENTS_QUEUE` | `notification-event-consumer` (notification) | 22 keys: `ROUTING_KEYS` in `notification-service/app/workers/notification_event_consumer.py` |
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
| `gmb-service` `gmb-event-publisher` | `gmb.reply.published`, `gmb.post.published`, `gmb.post.failed` | Transactional outbox (`gmb.gmb_event_outbox`) |

## 5. Health signals

| Signal | Where | Semantics |
|---|---|---|
| `GET /health` (each API, unversioned) | Publicly via Nginx as `/auth/health`, `/instagram/health`, `/automation/health`, `/webhook/health`, `/payment/health`, `/analytics/health`, `/admin-service/health`, `/usage/health`, `/notification-service/health`, `/gmb/health`, `/whatsapp/health`, `/review/health` | Envelope with `data.status` `healthy`/`degraded`, `service`, `version`, `environment`, and per-dependency `healthy`/`unhealthy`. **Always HTTP 200, even when degraded.** |
| whatsapp-service `schema`, `whatsapp_inbound_consumer`, `whatsapp_outbound_worker` | `/whatsapp/health` | WA-2. `schema`: the database has the migrations this code needs. Workers: reported to Redis in the last 60 s. The outbound worker stops reporting if it makes no progress for 3 minutes |
| `GET /health/ready`, `GET /health/live` (whatsapp-service only) | Inside the Docker network only | `ready`: `200` if database, Redis, schema and both workers are healthy, else **`503`**. `live`: `200` while the process answers, whatever its dependencies do. Use `ready` as the deployment gate, not to restart containers |
| Docker `HEALTHCHECK` (APIs) | `curl -fsS http://localhost:8000/health` | Fails only on non-2xx, so a **degraded** dependency never marks the container unhealthy. Alert on the body's `data.status`, not on the status code or container health. |
| Worker heartbeat | `/tmp/worker_healthy`, touched every 15 s (`sendlo_shared.health.run_heartbeat`); Compose healthcheck fails if older than 60 s | Liveness only. review-service's retention worker ties it to real Postgres reachability (RC-8). |
| review-service `dependencies.outbox_publishing` | `/review/health` | Threshold on FAILED outbox rows and the age of the oldest PENDING row (RC-9) |
| gmb-service `dependencies.outbox_publishing` | `/gmb/health` | Unified Notifications Phase 1.1: `gmb.gmb_event_outbox` backlog, recent FAILED rows, and whether `gmb-event-publisher` is alive and publishing (its status in Redis). Cached 30 s. Detail on the internal `GET /api/v1/internal/gmb/event-outbox/health`; recovery steps in [PHASE1_EVENTS.md](../notifications/PHASE1_EVENTS.md#recovery-runbook-gmb-outbox) |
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
  - `RESTRICTION_ENFORCEMENT_UNCONFIRMED` (H1 / M-B): the pass started no deletion and ran no cleanup because a
    gated service didn't confirm enforcement. It is a per-pass log alert. On the health endpoint it shows as the
    worker heartbeat's `last_pass_error_code` (`restriction:<code>`).
- **Dead step:** fix the cause, then a SUPER_ADMIN calls `POST /api/v1/admin/operations/{id}/retry
  {service}`. BLOCKED steps refuse (409).
- **Manual admin hard delete (`POST /api/v1/admin/users/{id}/hard-delete`, `USER_HARD_DELETE`; H1,
  2026-11-24).** Not gated by `ACCOUNT_DELETION_ENABLED`; SUPER_ADMIN only.
  - It runs the **same plan** as the worker (`STEP_PLAN` / `DEPENDS_ON`, shared through
    `admin-service/app/services/deletion_plan.py`), preceded by two admin-only steps,
    `auth-service:deletion-lock` and `account-restrictions:propagation`. Before H1 it ran only 6 steps (no
    gmb-service, webhook-service, review-service, usage-service, Razorpay cancellation or analytics-service).
  - **Fail-closed contract (H-2).** It is **not** gated by `ACCOUNT_DELETION_ENABLED`, so it can't rely on the
    rule "enforcement on before deletion is enabled". Before an operation is created, and before every retry,
    admin-service asks all seven gated services (automation, instagram, notification, review, whatsapp, gmb,
    payment) `GET /api/v1/internal/account-restrictions/status`. It refuses — nothing locked, nothing deleted — unless
    each one answers `enabled: true, ready: true` and lists every required worker as `ok` (see *Worker proof*):
    - enforcement disabled in the API or in a worker, or `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED` **missing**
      (defaults to false) → 409 `RESTRICTION_ENFORCEMENT_INACTIVE`;
    - snapshot unknown (auth-service unreachable for the gate), a worker that is stale, missing or not ready, service
      unreachable, credential rejected, or the probe route missing (an older deployment) →
      503 `RESTRICTION_ENFORCEMENT_UNAVAILABLE`.
    The refusal is audited (`user.hard_delete_refused`, `reason` = the error code).
  - **Sequence:** preflight → `auth-service:deletion-lock` → `account-restrictions:propagation` → cleanup →
    identity. Propagation waits until *lock time + the longest `ACCOUNT_RESTRICTION_MAX_STALENESS_SECONDS` any API
    process or worker reported + 15 s* (audit AD-06; at most 120 s, else it fails), then requires every service to
    confirm enforcement again and report the user `RESTRICTED`. The staleness, not the refresh time, is the bound: a
    process that can't reach auth-service keeps using its old copy that long. The 15 s cover an outside call that was
    already running when the copy expired, and small clock differences. A hard delete therefore takes **at least ~75 s**
    with the defaults. If the lock found no identity (`user_found: false`) the wait is skipped; enforcement is still
    required.
  - **The request is slow.** Nginx allows it 300 s (`infra/nginx/conf.d/sendlo.conf`). A proxy in front of Nginx may
    give up earlier (504). Don't start another hard delete then: the operation goes on; a second start is refused (409)
    and names it. Follow it with `GET /api/v1/admin/operations/{id}`.
  - **Lock first:** `auth-service:deletion-lock` sets `users.deletion_requested_at` (the same restriction a
    self-service request sets: login, refresh and JWT-loaded auth routes refused; the user enters every
    service's restricted set) and revokes all sessions. It deletes nothing and is idempotent. Every other
    step waits for it.
  - **Identity last, and only after everything else is COMPLETED.** A failed step leaves the identity step
    `BLOCKED` (`error_code: PREREQUISITES_INCOMPLETE`), the account locked and the operation
    `PARTIALLY_FAILED`. Steps that depend on the failed one are `BLOCKED` too; independent steps still run.
  - **Recovery:** fix the cause, then `POST /api/v1/admin/operations/{id}/retry {service}` for the FAILED
    step. A successful retry runs every step it was blocking, identity included, and completes the
    operation. Retrying a step whose prerequisites aren't COMPLETED (e.g. the identity step) returns 409.
    A retry after a lost response is safe: every purge is idempotent.
  - **One runner at a time (M-1).** A second hard delete for the same user is refused (409) while an
    operation for them is `IN_PROGRESS` and less than 1 hour old, or is being run. A retry takes the
    operation's claim (`claim_token`, DB clock, 15-minute lease renewed before every step) and is refused
    (409) while another request holds it — a running start, another retry — or while another operation for
    the same user is being run. A runner that lost its claim stops at once and writes nothing more; the
    identity step is only ever decided on statuses re-read from the database. A crashed request's claim
    expires after 15 minutes, after which its operation can be retried.
  - **Operations created before H1** hold only the old 6 steps. Their retries are refused (409, "older
    deletion plan … backfill"); they are never completed by the new code. Bringing them up to the current
    plan, and finding users whose identity was already deleted without GMB/Razorpay/review cleanup, is a
    separately authorised backfill. **It has not been run.** Known limit of that backfill: for those users
    the instagram/whatsapp purge has already removed the account ids webhook-service needs, so their stored
    webhook events can't be located by the existing step and would need a separate decision.
  - **After the identity is deleted (H-1).** Access JWTs are stateless (≤ `ACCESS_TOKEN_EXPIRE_MINUTES`). The
    identity step writes `auth.deleted_user_tombstones` in the same transaction, and the restriction
    snapshot keeps the deleted id for `ACCOUNT_DELETION_TOMBSTONE_MINUTES` (default 1440, never less than the
    token lifetime + 5 min). Tombstones hold only the id and a timestamp and are pruned when outside the window.
    A still-valid pre-lock token is refused **only where a route or worker is gated** — see *What the
    restriction covers (H1)* below for the exact list and what it does not cover.
  - **Rollout procedure (H1).** Execute in this order; each step is safe to stop after.
    0. **Freeze manual admin hard deletes** for the whole rollout, and keep production
       `ACCOUNT_DELETION_ENABLED=false` until the rollout and the staging sign-off are complete. Until admin-service
       is deployed (step 6), the **old** hard delete is live: 6 steps, no lock, identity deleted even after failed
       steps. Nobody runs `POST /admin/users/{id}/hard-delete` until step 7 has passed.
    1. **Migrations first**, each from the new image (`docker compose run --rm --no-deps <service> alembic upgrade
       head`), **before** that service's new code takes traffic (migrations are not run on container start):
       auth-service `f4b8d2c6a1e9` (`auth.deleted_user_tombstones`), payment-service `b3e7d1c9a4f2`
       (`payment.account_restriction_snapshot`), usage-service `c7d2e9f4a1b3` (`usage.purged_subjects`),
       notification-service `a7c3e9f1d2b5` (`notification.purged_subjects`). All are additive; old code ignores the
       new tables. New auth code against an un-migrated schema fails the
       restriction-snapshot query: with enforcement on, every gated service turns `UNKNOWN` within
       `ACCOUNT_RESTRICTION_MAX_STALENESS_SECONDS` (outbound work deferred, gated user routes and the public review
       page 503) — fail closed, but an outage.
    2. auth-service code (lock route, tombstones, snapshot union).
    3. The **seven gated services** with the new shared-lib — automation, instagram, notification, review,
       whatsapp, gmb, payment — each with `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED=true`,
       `ACCOUNT_RESTRICTION_AUTH_URL` pointing at auth-service and the shared `ADMIN_SERVICE_CREDENTIAL`.
       **Probe each one individually** with the admin credential:
       `GET /api/v1/internal/account-restrictions/status` must answer `enabled: true, ready: true`. Turning
       enforcement on makes every gated user route depend on auth-service being reachable: an auth outage longer
       than `ACCOUNT_RESTRICTION_MAX_STALENESS_SECONDS` returns 503 on those routes for everyone. Confirm
       auth-service reachability from each service before continuing.
    4. usage-service code (late-event guard) and the remaining cleanup-step services — webhook-service and
       analytics-service — reachable from admin-service with the same credential. Check each service's
       `/internal/users/{id}/purge` route answers 401 without the credential (route present, authenticated).
    5. Re-probe all seven (step 3).
    6. **admin-service last** (API and `account-deletion-worker`). Deployed earlier, every hard delete fails closed
       at the preflight (probe route missing), and the deletion worker starts no deletion and runs no cleanup —
       nothing is locked or deleted.
    7. Staging validation (separately authorised). Only after its sign-off: lift the freeze; enabling
       `ACCOUNT_DELETION_ENABLED` is a separate decision.
  - **Rollback (fail-closed by construction).**
    - admin-service back to pre-H1: re-instates the old hard delete → re-freeze manual hard deletes first.
    - Any gated service back to pre-H1 code: its probe route disappears (404) → the hard delete and the deletion
      worker refuse to run (`RESTRICTION_ENFORCEMENT_UNAVAILABLE`) until it is restored.
    - auth-service code back: `/internal/users/{id}/deletion-lock` disappears → the lock step fails → nothing is
      cleaned up. Restore the old auth code **before** downgrading `f4b8d2c6a1e9`; downgrading the migration under
      new auth code is the outage described in step 1.
    - payment-service / usage-service migrations: downgrade only after their previous code is back (the
      downgrades drop the new tables; old code never reads them).
    - Turning `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED` off in any of the seven makes every hard delete and every
      worker pass refuse (409 / `RESTRICTION_ENFORCEMENT_INACTIVE`) — it never lets one run unprotected.
- **Worker proof (audit AD-03).** A worker is its own container and reads the enforcement flag when it starts, so the
  API's answer proves nothing about it. Every gated worker writes a row to `<schema>.account_restriction_worker_status`
  every 15 s: its own flag, whether its gate is ready, the enforcement version of its code, its maximum staleness. The
  status probe returns `workers[]` with a `state` for each:

  | State | Meaning | What to do |
  |---|---|---|
  | `ok` | enforcing, ready, heard from within 60 s | — |
  | `disabled` | the worker runs with enforcement off | set the flag, recreate **that** container |
  | `stale` | no report for over 60 s | check the worker. Most workers have no stop handler, so a redeploy kills them and leaves the old container's row: deletions and new requests are refused until it goes, up to 15 minutes after its last report. To end that sooner, see *Recovery: leftover row of a replaced worker* below |
  | `missing` | never reported, or stopped cleanly | start the worker |
  | `outdated` | runs code from before the current enforcement version | redeploy the worker |
  | `not_ready` | it can't get a fresh restricted set | check auth-service from that container |
  | `unavailable` | the service couldn't read the table | migration missing, or database trouble |

  With several replicas the worst one counts. Required workers are listed in
  `sendlo_shared.account_restriction_workers.REQUIRED_WORKERS`; a test compares that list with `docker-compose.yml`.
  A worker that isn't needed in an environment still blocks deletions there: that is intended.
  - **Wrong address.** The answer's `service` must be exactly the service that was asked. Otherwise the check refuses
    (`does not identify itself as …; check <NAME>_SERVICE_URL`): correct that URL in auth-service and admin-service.
  - **Recovery: leftover row of a replaced worker.** Waiting also works: the running worker removes the row once it is
    15 minutes old. Restarting the same container instead of recreating it leaves no such row. To recover sooner:
    1. **Identify the service.** The refusal names service and worker, e.g. `payment-service has workers …
       (subscription_worker=stale)`: in admin-service's answer, or in auth-service's log under
       `account_deletion.enforcement_unconfirmed`. The schema is that service's `POSTGRES_SCHEMA` (`automation`,
       `instagram`, `notification`, `whatsapp`, `gmb` or `payment`; review-service has no required worker).
    2. **List the rows.** `instance_id` starts with the container's hostname, by default its short container ID:

       ```sql
       SELECT instance_id, enforcement_enabled, ready, enforcement_version, service_version, started_at,
              now() - heartbeat_at AS age
       FROM payment.account_restriction_worker_status WHERE worker = 'subscription_worker' ORDER BY heartbeat_at;
       ```
    3. **Confirm the old container is gone:** `docker ps -a --filter id=<hostname from instance_id>` lists nothing, on
       every host that runs this worker. If it is still there, stop and remove it first: it may be hung and still act
       on an old snapshot.
    4. **Remove only that row.** The age condition (60 s, `STALE_AFTER_SECONDS`) protects a worker that still reports:

       ```sql
       DELETE FROM payment.account_restriction_worker_status
       WHERE worker = 'subscription_worker' AND instance_id = '<old instance_id>'
         AND heartbeat_at < now() - interval '60 seconds';
       ```

       Expect `DELETE 1`. `DELETE 0` means the ID is wrong or that worker still reports: go back to step 2.
    5. **Verify the replacement.** Step 2 now shows only the new container's `instance_id`, with `enforcement_enabled`
       and `ready` true, `enforcement_version` equal to `ENFORCEMENT_VERSION` in the deployed code, the expected
       `service_version`, and an age under 60 s that drops back about every 15 s.
    6. **Retry.** `GET /api/v1/internal/account-restrictions/status` of that service, with the internal credential, must
       show its own name in `service`, `enabled` and `ready` true, and every entry in `workers[]` as `ok`. Then repeat
       the refused request; the deletion worker tries again by itself on its next pass.

    Deleting a row never replaces a worker. If no worker is running, its state becomes `missing` instead of `stale` and
    deletions stay refused. Never insert or update a row by hand: that would claim enforcement nobody confirmed.
  - Migrations (all additive, run **before** the new code): automation `f1a6c8e3b2d7`, gmb `f2b7d9e4c3a8`, instagram
    `f3c8e1a5d4b9`, notification `f4d9a2b6e5c1`, review `f5e1b3c7a6d2`, whatsapp `f6a2c4d8b7e3`, payment
    `f7b3d5e9c8a4`. Without its table a worker keeps working and logs
    `account_restriction.worker_status_not_written`; deletions are refused.
  - Deploy all seven services and their workers before admin-service and auth-service. The other way round, both
    refuse until the services report their workers.
- **New requests need enforcement (audit AD-05).** auth-service asks the same seven services before it accepts a
  **new** deletion request. If one doesn't confirm, the answer is 503 `TEMPORARILY_UNAVAILABLE` ("Account deletion is
  temporarily unavailable"), the same for everyone and without naming a service; the reason is logged as
  `account_deletion.enforcement_unconfirmed` (alert on it). Codes, status, cancelling and an already open request don't
  depend on it. auth-service needs the seven `*_SERVICE_URL` settings; their defaults are the Compose names.
- **Self-service worker preflight (H1 / M-B).** Before moving any APPROVED request to DELETING, and before
  running any cleanup step, each worker pass asks the same seven services the same status probe as the hard delete
  (as `system:account-deletion-worker`). Unless every one confirms, its workers included, **neither** runs
  that pass: the request stays APPROVED (its 7-day cancellation window is unchanged) and an existing DELETING
  operation keeps its steps as they are. Refusal reasons: disabled or setting missing →
  `RESTRICTION_ENFORCEMENT_INACTIVE`; not ready, unreachable, 401, an old deployment without the probe (404) or
  5xx → `RESTRICTION_ENFORCEMENT_UNAVAILABLE`; no guard wired → `NOT_CONFIGURED`. The pass records
  `restriction:<code>` (it becomes the heartbeat's `last_pass_error_code`), raises the alert
  `RESTRICTION_ENFORCEMENT_UNCONFIRMED`, and logs `account_deletion_worker.restriction_preflight_failed` with
  the service and code (no user data). The next pass retries automatically; nothing has to be re-armed.
  Auto-approval (a decision only), renewal protection (prevents a charge) and bookkeeping still run.
  - **No propagation wait on this path**, verified in code: a request restricts the account at submission
    (`deletion_requested_at` set and sessions revoked in the same transaction), and DELETING can only begin once
    `cancel_until` has passed — `cancel_until = requested_at + 7 days` is a DB CHECK, and both transitions
    (`start_due`, `mark_deleting`) require `now() >= cancel_until`. A gate that reports `ready` holds a snapshot
    at most `ACCOUNT_RESTRICTION_MAX_STALENESS_SECONDS` old, taken days after the restriction began.
- **What the restriction covers (H1, 2026-11-24).** "Restricted" = an open self-service request, a manual hard
  delete's lock, or a deletion within the tombstone window. Every check below answers 403 `ACCOUNT_RESTRICTED`
  for a restricted account and fails closed (503 `TEMPORARILY_UNAVAILABLE`, or nothing done that pass) while the
  state is unknown. All of them are inert while that service's `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED` is
  false — which is exactly the state the hard delete's and the worker's preflight refuse to run under.
  - **Outbound actions (V1.1):** instagram-service `MetaCallGuard` (every DM, reply and hide-comment);
    automation-service match suppression; whatsapp-service outbound worker; gmb-service reply and post workers
    and the fix executor; notification campaigns; the public review collector.
  - **Connections (H1.3, H-1, H-A):** gmb-service OAuth connect and callback, location discovery and enabling,
    automation settings and consent grants; instagram-service `POST /oauth/connect` and `GET /oauth/callback`
    (checked on the state's owner after the state is burned and **before** the code is exchanged: no token, no
    account row, no webhook subscription, no connected event), `POST /accounts/{id}/refresh-profile` and
    `POST /accounts/{id}/media/sync`; whatsapp-service `POST /whatsapp/accounts/connect` (checked **before** the
    credentials are sent to Meta or stored) and `POST /whatsapp/conversations/{id}/messages`.
  - **instagram-service workers (H-A):** token refresh, profile refresh and media-URL refresh make no Meta call for
    a restricted owner, and unknown state skips the pass. The token is **not** renewed while the restriction
    lasts, so an owner who cancels a self-service request may have to reconnect if it expired meanwhile.
  - **User-owned writes (M-A):** automation-service create/update of automations, workflows and message
    templates; notification-service `PATCH /notifications/preferences` and `POST /notifications/device-tokens`;
    review-service console creates, updates, deletes, uploads, campaign activation and questionnaire-draft
    generate/publish/discard (review data is D6-retained, so its destructive writes are gated too). Each service's
    route list is pinned by a contract test (`test_*_routes_deletion_restriction.py`): a new write route fails it
    until it is classified.
  - **Billing (H1, 2026-11-25):** payment-service `POST /checkout/order`, `/checkout/verify`,
    `/payments/{id}/retry`, `/subscription/resume`, `/subscription/manual-renew`, `/subscription/change-plan` refuse
    before any Razorpay call or billing write. Webhooks: `subscription.authenticated` / `.activated` and a MANUAL
    first `payment.captured` never activate a subscription for a restricted owner — an AUTO mandate is cancelled at
    Razorpay (verified) and the row ends CANCELLED (audit `subscription.activation_refused_account_restricted`); a
    captured payment stays recorded (refunds are a separate decision); unknown restriction state retries the
    webhook with backoff. A late `subscription.activated` never revives a CANCELLED/EXPIRED row, whoever owns it
    (audit `subscription.activation_ignored_terminal`). `subscription_worker` creates no new mandate for a due
    plan change of a restricted owner (nothing at all while state is unknown).
  - **GMB owner actions (H1 / M-1, 2026-11-25):** every gmb-service user route that publishes, updates or deletes
    on Google, syncs from it, or creates or changes user-owned records — posts (generate, edit, approve, restore,
    publish, Google update/delete, verify, mark-not-published, schedule), replies (generate, regenerate, edit,
    approve, publish), photos (upload, retry, sync, delete locally and on Google), review sync, audits and audit
    schedules (create, update, resume, delete), post series (create, update, resume, delete), owner services,
    business context and logo, audit actions, fixes (create, edit, regenerate, approve, retry). This is checked on
    the account, so a location that was **already enabled** before the lock gives no way around it. Pinned by
    `test_gmb_owner_actions_deletion_restriction.py`.
  - **Usage late events (H1 / L-1, 2026-11-25):** the usage step writes `usage.purged_subjects` (SHA-256 of the
    user id) in its purge transaction under the subject's advisory lock; `automation.matched` / `dm.sent` /
    `public_reply.sent` consumed afterwards (late, in flight or DLQ-replayed) create no period or ledger row
    (`usage_ledger.dropped_purged_subject`). Retention of the tombstone: D1 (open), as for analytics.
  - **Notification late events (H1 / M-1, 2026-11-25):** the notification step writes `notification.purged_subjects`
    (same hash) in its purge transaction under the subject's exclusive advisory lock. The rules engine's single
    delivery-creation point (events, scheduled checks, campaigns) and the dispatcher (before any send or in-app row)
    check it under a shared lock in the same transaction, so neither creates a delivery or in-app row for the user
    afterwards: not a late, retried or DLQ-replayed event, not an event a later deletion step publishes
    (`payment-service:subscription-cancel` → `subscription.cancelled`, today without a notification rule; the guard
    holds when one is added), and not a delivery the dispatcher already held (`*.dropped_purged_subject` logs).
    Retention: D1 (open). Not dependent on the 24-hour restriction tombstone.
    **Not covered (open decision):** a notification *preference* row. `GET /notifications/preferences` (any still
    valid access token) and admin-service's internal `GET /users/{id}/preferences` create a default row (user id
    and default flags only) when none exists, so either can re-create one after the purge.
  - **GMB background workers (H1 / M-2, 2026-11-25):** photo uploads, audits (schedule triggers, runs, follow-ups),
    post series (scheduling, materialisation, AI generation, images), review and profile sync, reply automation and
    post publishing (incl. stale recovery). Each owner-scoped step excludes restricted owners' locations **in its
    selection query** (no batch slots taken, no starvation of active owners), claims nothing while restriction state
    is unknown (rows stay due — nothing is discarded for an outage), and re-checks the owner fresh **immediately
    before** each item's Google / AI call (`*.deferred_account_restricted` / `*.deferred_restriction_unknown`).
    - Post publishing's stale-claim recovery (M2-A) excludes restricted owners in its query too and selects nothing
      while the state is unknown. Deferred items don't count as work, so the worker sleeps instead of spinning.
    - Automated review replies (M2-B) re-check restriction **after** the AI generation: before the pre-write Google
      read and again immediately before the Google write. A refusal holds the attempt (`hold_reason`
      `ACCOUNT_RESTRICTED` / `RESTRICTION_UNKNOWN`) with no Google write and no new attempt. If the owner later
      becomes allowed again, a later pass regenerates, as for every other final-recheck hold.
    - An audit run is checked once, before it starts; its Google reads and AI calls then run to completion.
    - Steps that only create database rows for a restricted owner (scheduling approved series posts, generation
      recovery's auto-approval) aren't re-checked per item; publishing those rows is.

    Cleanup is unchanged: retention sweeps, series mirroring, expiry and completion, and stale takeovers that make no
    Google call. The fix executor already re-checked per item; `GMB_FIX_ENABLED` stays false.
  - **Deliberately open (read-only or cleanup):** every GET (gmb location discovery excepted, gated); Instagram and
    WhatsApp disconnect; GMB disconnect, disable, consent revoke, audit-schedule and post-series pause, occurrence
    skip, post discard and unschedule, fix reject and cancel; automation and template DELETE;
    `POST /automation/test` and `/automation/workflow/analyze` (dry runs); notification device-token DELETE and
    mark-read; review `POST /campaigns/{id}/deactivate`; payment `POST /subscription/cancel`.
  - **Not covered — known limits, not guaranteed:**
    - analytics-service `POST /analytics/events` is not gated; its own `purged_subjects` guard refuses events once
      the analytics step has run, and the step deletes what came before.
    - **Inbound webhooks after deletion** (M-2): webhook-service stores every signed Meta event and never prunes
      unresolved ones, so events for a deleted user's WhatsApp number (which can't be unsubscribed from Sendlo's
      side) or an Instagram account whose unsubscription failed keep accumulating as FAILED rows. Design and the
      decisions it needs: `docs/audits/H1_WEBHOOK_EVENT_RETENTION_DESIGN.md` (revised 2026-11-25). A purged-account
      marker records the deleted identity. Only a mapping to a *different* Sendlo identity supersedes it, so the
      deletion's own still-cached mapping and stale entries can't. A different identity that reconnects the Meta id
      keeps its events; a delayed old event after that reconnection still can't be told apart (decision 4).
      **Not implemented: no webhook event is pruned today.**
    - **In-flight work.** The whatsapp outbound worker checks only at batch selection (up to
      `WHATSAPP_OUTBOUND_BATCH_SIZE` items selected before the lock reached them are still sent); propagation does
      not wait for it to drain, and a gate never cancels a request already in progress. instagram `MetaCallGuard`,
      the gmb fix executor and (since M-2) every owner-scoped gmb worker check per item, immediately before the call —
      a Google / AI call already started when the restriction lands still completes. A call already holding a token can
      complete after the credential row is deleted: the purge revokes Google grants, but Meta tokens are not
      revoked at Meta (WhatsApp System User tokens can only be revoked in Meta Business Manager). A Razorpay
      checkout already open in the browser can still be paid; its webhook then cancels instead of activating.
    - After the tombstone window an id is no longer restricted. Rows a pre-lock token wrote before the gates
      above existed, or through a path not listed here, are not swept by the saga.
    - **Still open, not decided by the H1 work:**
      - D1, how long purge markers are kept;
      - the webhook retention period, and approval to implement it;
      - decision 4, delayed old Meta events after a reconnection;
      - releasing webhook markers for an abandoned deletion;
      - the refund policy for payments captured after deletion;
      - notification preference lazy-creation;
      - a per-send restriction re-check for whatsapp outbound;
      - Meta token revocation;
      - in-flight operations, which aren't cancelled.
- **D6 (2026-11-06): access removed, history retained.** `gmb-service` revokes the Google grant,
  destroys credentials, sets `google_user_id = deleted-account:<row id>` (so a reconnect of the same
  Google identity creates a NEW account row) and cancels future automation; it deletes only OAuth
  state. `review-service` deactivates collection; `review-service:historical-retention` verifies and
  records. Nothing in either service is deleted. The auth identity step still runs last.
  - gmb-service's step result `left_on_google.description_fixes` (H1) and `.services_fixes` (audit AD-08) count
    business descriptions and services written by Sendlo fixes: `applied`, `accepted_pending_google`,
    `outcome_unknown`. `outcome_unknown` is never resolved by the deletion (the write may or may not have been
    applied); the content stays on Google.
  - `credentials_destroyed` counts account rows **read back** without credentials; if one isn't, the step fails
    (`CREDENTIALS_NOT_CLEARED`) and can be retried. `retained.objects` says what happens to stored files later: logos
    and never-published photos stay; copies of published or removed photos, and post images, are still deleted by their
    usual sweeps.
  - `POST /gmb/oauth/connect`, the OAuth callback, location discovery and enabling, and automation
    settings / consent grants refuse a restricted account (H1.3 / H-1): one with an open request, one locked
    by a hard delete, and one deleted within the tombstone window. They only bite while gmb-service has
    `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED=true`; the hard delete and the deletion worker refuse to run
    otherwise. The same applies to the instagram, whatsapp, automation, notification, review and payment checks listed
    under *What the restriction covers (H1)*.
- **Analytics late events:** the analytics step writes a pseudonymous tombstone
  (`analytics.purged_subjects`, SHA-256 of the user id) under an advisory lock; every `raw_events`
  write path refuses events naming it (`raw_event.dropped_purged_subject`). Covers queued events,
  later saga steps and DLQ replays. Retention of the tombstone is D1 (open).
- **Restriction enforcement (§5.7.8 fallback, not Redis):** each outbound service keeps
  `<schema>.account_restriction_snapshot`, refreshed from auth `GET /internal/account-restrictions`
  (peer credential). Settings on all seven services: `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED` (default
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
  | `UNKNOWN` | Google may have applied the write (a timeout, or a read-back still showing the original text) | Resolved by READING only, never by re-sending: `APPLIED` when the new text appears, `FAILED write_not_applied` if it hasn't 24 h after the write started (P3.7.4; descriptions used to be re-sent). Other description fixes of the location wait meanwhile (P3.7.2) |
  | `ACCEPTED_PENDING_GOOGLE` | Google is reviewing the edit | Rechecked for up to 30 days, then `FAILED pending_review_timeout` |
  | `EXECUTING` older than `GMB_FIX_CLAIM_TTL_SECONDS` | The worker died | Re-queued, or moved to `UNKNOWN` if the write marker was set |

- **Never do by hand:**
  - re-send a fix in `UNKNOWN`, `STALE` or `REVERTED_BY_GOOGLE`;
  - edit `approved_value` (the worker refuses a value whose hash no longer matches the recorded consent).
- **Account deletion:** open fixes become `CANCELLED` / `ACCOUNT_DELETED`; rows are retained (D6).
- **Services fixes (P3, `SERVICE_ITEMS`):** flags, kill switch, outcome codes, read-only inspection, escalation and
  the staging log-watch checklist are in the
  [GMB services fix staging runbook](gmb-services-fix-staging-runbook.md).
- **Crashed reconciliation (P3.7.1, all fix kinds):** a reconciliation that raises unexpectedly is logged as
  `gmb_fix.reconcile_crashed` and its next read is pushed back (`reconcile_crashed` event; 5 min doubling to 6 h),
  so it can't keep the worker busy or hold up other fixes. Repeated crashes of one fix are a defect: escalate.
- **One write per location (P3.7.2, all fix kinds):** while any fix of a location is `EXECUTING`, or one is `UNKNOWN`
  / `ACCEPTED_PENDING_GOOGLE`, other fixes of that location (for the latter: of the same field) wait, `APPROVED` and
  due. A fix approved against a value another possibly-applied fix replaced goes `STALE` `base_superseded` with no
  Google call. Details: [staging runbook §3.1](gmb-services-fix-staging-runbook.md#31-one-write-per-location-at-a-time-enforced-p372).

### 5.3 Instagram token refresh (`token-refresh-worker`)

Changed in code 2026-12-15, not deployed yet. Older deployments disconnect the creator on **any** failed refresh.

The worker renews tokens that expire within 10 days, once an hour. What a failure does:

| Failure | Meaning | Effect on the account |
|---|---|---|
| `temporary` | No answer (DNS, refused, reset, timeout), HTTP 408, 429 or 5xx, `is_transient`, or Meta code 1, 2, 4, 17, 32, 341, 368 or 613 | Stays connected, token kept, retried |
| `reauth_required` | Meta code 10, 102, 190 or 200-299 | Disconnected; the creator has to reconnect |
| `unknown` | Anything else, including errors about Sendlo's own Meta app and unreadable answers | Stays connected, token kept, retried, **reported at once** |

- **Retries:** 30 minutes, doubling up to 6 hours, plus up to 25% jitter. `Retry-After` is honoured up to a day.
  Retries happen on the hourly poll. After 8 attempts (about 30 hours) the account needs attention and is tried once
  a day, until 14 days after the first failure. Then the worker stops trying.
- **Outages:** five temporary failures in a row end the pass. An app-wide rate limit pauses every account.

**Alert on `token_refresh.needs_attention`** (level ERROR). It carries `instagram_account_id`, `failure`, `status`,
`error_code`, `attempts`, `next_attempt_at` (`null`: no more attempts) and `token_expires_at`. The account has until
`token_expires_at`; after that its automations fail although it still shows as connected. If many accounts report the same
`unknown` code at once, check the Meta app itself before anything else.

Retry state is in Redis, one key per account, removed after a successful refresh or after 30 days:

```bash
docker compose exec redis redis-cli --scan --pattern 'instagram_token_refresh:retry:*'
docker compose exec redis redis-cli get instagram_token_refresh:retry:<account id>
# After fixing the cause: forget the failures, so that the next poll tries again.
docker compose exec redis redis-cli del instagram_token_refresh:retry:<account id>
```

Losing these keys is harmless: the backoff starts over.

### 5.4 GMB photos and Google disconnects (audit PH-01, PH-02, PH-05, XS-01, XS-03)

- **Migrations** (gmb, run **before** the new code, in this order): `a4c9e1f7b2d6` replaces the photo duplicate index
  (builds the new one, then drops the old; brief write lock on `gmb_location_photos`), then `b8d3f6a1c5e9` adds six
  columns and a partial index to `gmb_accounts` (no rewrite). The downgrade of `a4c9e1f7b2d6` stops without changes once
  a file has been uploaded again; which photo record to delete is then an owner decision.
- **Pending Google revocations.** A disconnect whose revocation Google didn't confirm keeps its tokens (unused,
  `connected=false`) and is retried by `gmb-review-sync-worker` at the start of each pass, back-off 1 min doubling to
  6 h, without end. Logs: `gmb_account.revoke_failed` (per attempt), `gmb_account.credentials_removed`,
  `gmb_account.revocation_retry_failed`. Count: `SELECT count(*), max(revocation_attempts) FROM gmb.gmb_accounts WHERE
  revocation_requested_at IS NOT NULL;`. A reconnect cancels the retry. Accounts disconnected before this release are
  **not** revoked by it; their stored tokens stay until a separately approved clean-up.
- **Reconnect during a revocation (Task 9B).** Each connect raises `credential_generation`; a revocation and its retries
  act only for the generation they were created for (`gmb_account.stale_revocation_skipped` /
  `gmb_account.stale_revocation_dropped` otherwise). A reconnect that may overlap a revocation (one still due, or one
  sent to Google up to 2 minutes before the connect flow began, or later) first checks the new grant with
  Google (its refresh token, or its access token when Google issued no refresh token): `gmb_account.reconnect_grant_confirmed`, or `gmb_account.reconnect_refused` and the callback redirects with
  `token_exchange_failed`; the owner connects again and that works. Google may end the whole grant when it revokes,
  which is why the check exists.
- **Ownership change.** Logged as `gmb_account.ownership_changed` with counts per kind of stopped work.
- **Photo store.** `gmb_photo.storage_unavailable` means MinIO couldn't be read; the photo is retried and fails
  (retryable) after `GMB_LOCATION_PHOTO_MAX_ATTEMPTS`. The worker stops waiting after 30 s, but the read itself keeps a
  thread of the process's default thread pool until the MinIO client gives up (300 s per attempt, up to 6 attempts) —
  see §5.5 for what that means during a long outage.

### 5.5 GMB work left by ownership changes before Task 9 (Task 9B)

Before Task 9 a Google account reconnected by another Sendlo user kept the previous owner's consents, automatic modes,
series, scheduled posts, audit schedules, queued audits and photo uploads. Sendlo has no record of past owners; such
work is recognised by who authorised or created it not being the account's current owner.

- **What already can't run** (no data changed until a worker meets the item):
  - audit schedule: pauses (`LOCATION_UNAVAILABLE`) instead of queuing an audit;
  - queued or running audit: ends `FAILED` / `ownership_changed` before any Google or AI call, which also frees the
    location for the new owner's own audit;
  - post series: pauses with `paused_reason` `OWNERSHIP_CHANGED` and generates nothing; the new owner can't resume it
    (they can create their own);
  - reply and post consents: ignored (only the current owner's count), so nothing is replied to or approved
    automatically;
  - queued photo: ends `FAILED` / `OWNERSHIP_CHANGED` before Google is called;
  - scheduled post: ends `FAILED` / `OWNERSHIP_CHANGED` at fire time, before Google is called;
  - fixes: the executor has always refused another user's fix (`ownership_changed`).
- **Dry-run report** (read-only: the transaction is `READ ONLY` and rolled back):
  `python -m app.scripts.ownership_history_report [--details]` in a gmb-service container. Prints JSON with, per
  affected account, the current owner, the other user ids found and counts by kind (`reply_consents`, `post_consents`,
  `audit_schedules`, `audits`, `photos`, `post_schedules`, `post_series`, `series_occurrences`, `audit_fixes`,
  `automatic_replies_without_owner_consent`, `automatic_posts_without_owner_consent`); `--details` adds every item id.
  Running it against production needs approval like any production access.
- **Proposed clean-up — not to be run without the owner's explicit, written approval of the account list:**
  1. The owner (with legal where personal data is involved) decides first whether the previous owners' history is
     kept, handed to the new owner or erased. Nothing below decides that; it only ends pending work.
  2. Take a database backup. Run the report with `--details` and keep its output as the record.
  3. The owner approves the list of `gmb_account_id`s (and may exclude kinds).
  4. For each approved account, in one transaction, under a lock on its `gmb_accounts` row, and only for rows
     whose user/creator/grantor is not the current owner: revoke unrevoked consents (`revoked_at` now,
     `revoked_by_user_id` NULL); set automatic reply/post modes back to approval where the current owner has no
     consent; cancel `ACTIVE`/`PAUSED` series and their open occurrences except `PUBLISHING`; cancel `SCHEDULED` post
     schedules; cancel `ACTIVE`/`PAUSED` audit schedules and withdraw their `QUEUED` run; fail `QUEUED` photos
     (`OWNERSHIP_CHANGED`). The same statements as `ownership_transition.stop_previous_owner_work`, with the extra
     owner condition. No row is deleted.
  5. Run the report again; the cleaned kinds must show 0 for those accounts.
  Out of scope: published content, what the new owner can see, tokens of accounts disconnected before Task 9.
- **Long MinIO outage** (measured 2026-12-17 against a paused disposable MinIO). Each read keeps a default-pool
  thread (min(32, CPUs + 4); 20 on a 16-CPU host) for as long as the MinIO client waits: 300 s per attempt, 6 attempts,
  about 30 minutes. The photo worker stops waiting after 30 s, the API's photo preview and upload don't stop waiting.
  With the pool full, the event loop and requests that need no new connection stay fast, but name lookups (so new
  database and Google connections) in that process wait until MinIO answers. Once it answers, everything recovers
  within a second. Changing the MinIO client's timeouts needs its own impact analysis and approval.

### 5.6 Business analytics (Task 16)

What it does: [integration 16](../frontend-integration/16-business-analytics.md). Flag: `GMB_ANALYTICS_ENABLED` (gmb-service,
off by default).

**Before the flag goes on in production**

- **Legal review.** Google allows its content to be stored for at most 30 days and says it "cannot be manipulated or
  aggregated in any way" ([policies](https://developers.google.com/my-business/content/policies)). Sendlo stores only raw daily
  values and monthly search terms for 29 days, works out totals and comparisons when they are shown, and stores none of them.
  Whether showing such totals is allowed is an interpretation nobody has confirmed. The product owner's approval doesn't replace
  this review.
- The Google OAuth app is published, not in "Testing" (otherwise access ends 7 days after each connection), and the quota of the
  Business Profile Performance API in the Cloud Console covers one request per location a day.

**Release order.** Each step needs its own approval.

1. Migrations from the new images: gmb `d7b4e2f9a1c6`, review `a6c1e8d3b5f7`. Both only add; the old code ignores them.
2. gmb-service, all its workers and `gmb-performance-worker` together (the new worker idles while the flag is off), then
   review-service and analytics-service, flag off. auth-service, admin-service and `account-deletion-worker` aren't part of
   this step: Task 16 changes none of their code.
3. Which gmb workers must report before an account deletion is decided by the caller, not by gmb-service. auth-service (before
   it accepts a deletion request) and admin-service with `account-deletion-worker` (before they delete) compare gmb's answer
   with their own copy of `REQUIRED_WORKERS` in `sendlo_shared.account_restriction_workers`.
   - Builds from before Task 16, which production runs until they are rebuilt, don't know `performance_sync_worker`. They
     neither wait for it nor check it, so deletions carry on as before whether or not `gmb-performance-worker` runs.
   - Builds with Task 16's shared library require it. Until `gmb-performance-worker` has a fresh, ready row in
     `gmb.account_restriction_worker_status`, auth-service refuses deletion requests and admin-service refuses deletions.
   - Rebuild auth-service, admin-service and `account-deletion-worker` only once that row is there, each with its own
     approval, and before the flag goes on, so that deletions also wait for this worker.
4. After the legal review: `GMB_ANALYTICS_ENABLED=true`, restart gmb-service and `gmb-performance-worker`.
5. Compare one location with Google's own dashboard for the same dates (last 7 days, up to "data through").
6. Website, then the mobile app (needs a new store build: `react-native-svg` is native code).
7. The collector website, only after review-service ([change](../analytics/COLLECTOR_QR_SOURCE_CHANGE.md)).

**Is it healthy?** No Google content is in this query:

```sql
SELECT status, reason, count(*), min(data_through), max(last_success_at) FROM gmb.gmb_performance_sync GROUP BY 1, 2;
SELECT count(*) FROM gmb.gmb_performance_daily WHERE expires_at < now() - interval '2 hours';  -- must be 0
```

| Seen | Meaning |
|---|---|
| `RECONNECT_REQUIRED` | Access was revoked. The owner reconnects Google; the sync then continues by itself |
| `failures` rising, `next_run_at` in the future | Temporary Google errors; retried with growing delays. The last good figures stay until they expire |
| Second query above 0 | `gmb-profile-retention-worker` isn't running. Expired rows are never shown, but must be deleted |

**Switch off:** `GMB_ANALYTICS_ENABLED=false` and restart both. Google figures show as unavailable; stored rows expire within
29 days, or at once with `TRUNCATE gmb.gmb_performance_daily, gmb.gmb_performance_keywords, gmb.gmb_performance_sync;` (needs
approval; Google returns the data again at the next sync).

**Roll back:** deploy the previous images and leave the columns and tables. A downgrade of the review migration loses the links
owners made and the recorded QR sources. Once auth-service and admin-service run the new list, roll them back before
gmb-service: an older gmb-service doesn't report `performance_sync_worker`, and they would refuse every deletion.

**No Instagram figures since 31 August 2026:** [cause and repair](../analytics/INSTAGRAM_EVENT_GAP.md).

### 5.7 Push delivery switch (Unified Notifications Phase 2, E1)

`NOTIFICATIONS_PUSH_ENABLED` (notification-service, **off by default**) is the one switch for push delivery: every rule,
scheduled check and campaign, every tier. While it is off:

- each new PUSH delivery is recorded `SUPPRESSED` with `last_error` = `push delivery disabled (NOTIFICATIONS_PUSH_ENABLED is off)`;
- the dispatch worker suppresses any PUSH row still `PENDING` the same way, without calling APNs, FCM or Web Push;
- an admin retry of a `FAILED` push returns `409` and leaves the row `FAILED`.

Email and in-app are unaffected. Turning it on needs a separate approval.

**Push also needs the session check (M-A Phase 1).** Push is delivered only while `DEVICE_REGISTRATION_SESSION_CHECK_ENABLED`
is on as well. With `NOTIFICATIONS_PUSH_ENABLED=true` alone, all of the above still applies (same `last_error`, same
`409`), and notification-service and the dispatch worker log `push_switch_misconfigured` at error level when they
start. Turn the session check on first, after auth-service serves `/api/v1/internal/sessions/status`, and confirm
registrations still succeed; see [PUSH_SESSION_VALIDATION.md](../notifications/PUSH_SESSION_VALIDATION.md#turning-it-on).
Both switches are read at start-up by all four processes below, and both changes need the same restart.

**Session binding (M-A Phase 2).** notification-service migration `e7b2c4d9a1f6` adds `device_tokens.session_id`
and must run before the new notification-service code starts. auth-service's `SESSION_REVOCATION_EVENTS_ENABLED`
(default `false`) is turned on last, after notification-service consumes `auth.session_revoked`; see
[PUSH_SESSION_VALIDATION.md](../notifications/PUSH_SESSION_VALIDATION.md#deployment-order-and-rollback-phase-2).
A dead-lettered `auth.session_revoked` needs `--confirm-device-token-invalidation` to replay.
auth-service migration `b9e2d7c4a1f8` adds `auth.session_event_outbox`, drained by the new
`auth-session-event-publisher` container; notification-service migration `a4f1c8e2d9b7` adds
`processed_session_events`. Watch `session_event_outbox.backlog` (warning = events waiting longer than 120 s, or
a `FAILED` row); recovery steps are in
[PUSH_SESSION_VALIDATION.md](../notifications/PUSH_SESSION_VALIDATION.md#monitoring-and-recovery).
With the switch on, auth-service refuses to start until migration `b9e2d7c4a1f8` has run (critical log
`auth.session_event_outbox_unavailable`).
**Run `b9e2d7c4a1f8` before `auth-session-event-publisher` starts, also with the switch off.** The publisher reads the
table whatever the switch says, and nothing in Compose makes it wait for migrations. Without the table it publishes
nothing and logs `session_event_publisher.pass_failed` about once a second, while its container still counts as
healthy. It recovers by itself once the migration has run.
Downgrading `b9e2d7c4a1f8` refuses while the outbox holds any event:
switch off, let the publisher drain it, then downgrade. Known limit: an all-sessions event (suspension, deletion,
"sign out everywhere", phone change) delivered late, after the user signed in again, also switches off the newer
device once; it registers again on its next launch or foreground. Logout and refresh-token reuse affect only
their own session.

**The setting is read once, when a process starts.** All four notification processes read it from
`notification-service/.env`, and each enforces part of it:

| Process | Uses the switch for |
|---|---|
| `notification-service` (API) | admin retry of a `FAILED` push |
| `notification-event-consumer` | PUSH rows created for events |
| `notification-scheduled-poller` | PUSH rows created for scheduled checks and campaigns |
| `notification-dispatch-worker` | `PENDING` PUSH rows, before any device token or provider is touched |

**Changing it:** edit `notification-service/.env`, then restart all four together. Recreate the containers
(`docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d <the four services>` in production);
`docker compose restart` keeps the old environment. Until all four have restarted they disagree, with these effects:

- **Turning on** with the event consumer or scheduled poller not yet restarted: they keep recording new pushes as
  `SUPPRESSED`, and those are never sent.
- **Turning off** with the dispatch worker not yet restarted: it keeps sending `PENDING` pushes.

**Emergency stop:** set it to `false` and restart `notification-dispatch-worker` alone. Once it is back up, no further
push is sent: every `PENDING` PUSH row is suppressed as it comes due. The row being sent at the moment of the restart may
still go out. Restart the other three afterwards, so that new pushes are recorded `SUPPRESSED` straight away.

**Switching on does not release anything.** Rows suppressed while the switch was off stay `SUPPRESSED` and are never
sent; the events behind them are not re-sent either. Only notifications created after all four processes restart are
delivered by push. Rows can be counted without any personal data:

```sql
SELECT count(*) FROM notification.notification_deliveries
WHERE channel = 'PUSH' AND status = 'SUPPRESSED' AND last_error = 'push delivery disabled (NOTIFICATIONS_PUSH_ENABLED is off)';
```

### 5.8 Notification dead-letter queue: inspection and single-message replay (Unified Notifications Phase 2, E3)

`notification-service` `app.workers.notification_dlq_tool` works on `notification_events.dlq` only. Run it inside the
`notification-service` container, one command at a time:

```bash
docker compose exec notification-service python -m app.workers.notification_dlq_tool inspect [--limit 20] [--offset 0] [--max-scan 1000]
docker compose exec notification-service python -m app.workers.notification_dlq_tool status --event-id <event id>
docker compose exec notification-service python -m app.workers.notification_dlq_tool replay --event-id <event id> --operator <handle>
```

Save the output of every command, and attach it to the incident record: add `-T` and pipe it through `tee`, for example
`docker compose exec -T notification-service python -m app.workers.notification_dlq_tool replay --event-id <event id> --operator <handle> 2>&1 | tee <incident-file>`
(see "Audit and ledger" for why).

**Purging the DLQ, replaying in bulk, and moving messages with the management UI ("Move messages", "Purge") or a
shovel are prohibited for this queue without a separate approval.** The tool has no purge, bulk or "replay all" command.
Each replay needs its own approval, naming the event id.

The result is one JSON object on the last line of output; earlier lines are ordinary logs. It never contains the
payload, user ids, email addresses, phone numbers, tokens or raw error text. The process exits with the `exit_code`
in that object:

| Code | `result` | Meaning | What to do |
|---|---|---|---|
| 0 | `ok` / `replayed` | Inspection done, or the copy was published and the original removed | For a replay: watch the consumer (below) |
| 2 | `missing_event_id`, `malformed_event_id`, `invalid_operator`, argument errors | Nothing was touched | Fix the command |
| 3 | `unknown_event_id` | No DLQ message carries this id; nothing changed | Check the id with `inspect`; after a completed replay this is expected |
| 4 | `ambiguous_event_id` | More than one DLQ message carries this id; nothing changed | Investigate; the tool will not choose |
| 5 | `dlq_larger_than_max_scan`, `scan_incomplete`, `schema_invalid`, `schema_unknown_event`, `schema_malformed_body`, `schema_unparseable`, `event_not_bound_to_target_queue`, `side_effect_confirmation_required`, `already_replayed`, `previous_replay_unresolved`, `another_dlq_operation_in_progress` | Refused; nothing changed. `inspect` and `status` also return `another_dlq_operation_in_progress` while another DLQ command runs | See below; for the lock, wait and run the command again |
| 6 | `publish_failed` | The broker returned the copy as unroutable (no such queue); nothing was published; the original is still in the DLQ | Fix the cause; a new replay is allowed |
| 7 | `published_ack_unconfirmed`, `published_ack_unverified` | The copy was published, but the original may still be in the DLQ | **Do not run replay again.** See "Duplicates" |
| 8 | `broker_unavailable`, `ledger_unavailable` | RabbitMQ or Redis unreachable (or a queue missing) before anything was published. `inspect` without Redis still lists, with a `warning`; `status` and `replay` need Redis | Retry later by hand |
| 9 | `publish_outcome_unknown` | While publishing, the connection failed, the confirm timed out, or the broker answered with a negative confirm (`basic.nack`, an internal broker error): the copy may or may not exist; the original is still in the DLQ | **Do not run replay again.** See "Unresolved replay records" |
| 10 | `rejected_after_replay` | The copy was published, the original removed, and the consumer has already dead-lettered the copy again | Fix the cause, then see "Replaying a copy again" |
| 11 | `internal_error` | An error in the tool itself (not RabbitMQ or Redis) before anything was published; nothing changed | Keep the output and report it; do not retry until it is understood |

**Inspection** (`inspect`, `status`) is read-only: nothing is acknowledged, rejected, published or deleted. It opens its
own connection, takes the queue's messages with `basic.get` without acknowledging them, and closes the connection,
which returns every message to its original place. The one trace: RabbitMQ marks each message `redelivered`. Nothing
consumes this queue, so that flag has no effect. Per message it shows the `event_id` (the stable id), `event_name`
(only names in the event registry), `occurred_at`, the first dead-letter time, death count and reason, the replay
count, whether the body still matches the current event schema (error type and field name only), a failure category,
and side effects. The exception class is **not** stored in a dead-lettered message: find it in the consumer's
`rabbitmq.consume.handler_failed` log line. `--limit` (at most 100) and `--offset` page the output; at most
`--max-scan` messages (default 1000, at most 5000) are read, and `scan_complete: false` says the queue held more.
A message whose headers are in a shape neither RabbitMQ nor this tool writes is listed as `unparseable` (its `event_id`
is still shown when the body is readable); the other messages are listed normally, and `replay` refuses an unparseable
message (`schema_unparseable`).

`inspect`, `status` and `replay` take the same lock in Redis while they hold messages, so only one runs at a time: a scan
holds every message it reads, and a second scan at the same time would see an incomplete queue (a replay could then miss
a second copy of its event, or miss the original when it checks its own result). A command that finds the lock taken
refuses (`another_dlq_operation_in_progress`) without touching the queue, and none of them ever removes a lock it does not
own (release compares the owner's token in one Redis step). A lock left by a killed command expires after 10 minutes. If
Redis is down, `inspect` still lists the queue but adds a `warning` that a running replay could make the list incomplete.

**Replay procedure**

1. Fix and deploy the cause first. If the body does not match the current schema the tool refuses (`schema_invalid`),
   because the consumer would only dead-letter it again.
2. `inspect`; note the `event_id`, `event_name`, `occurred_at` and `side_effects`. Replaying an old event creates its
   notifications now, late. `auth.security_event` with `SESSIONS_REVOKED` or `PHONE_CHANGED` invalidates **every**
   device token of the user, including ones registered after the event; it needs
   `--confirm-device-token-invalidation`.
3. Get approval for that one event id, then run `replay --event-id <id> --operator <handle>`. The handle is a short
   name (letters, digits, `.`, `_`, `-`), never an email address.
4. The tool takes a lock in Redis (one DLQ operation at a time), reads the whole DLQ, and refuses unless exactly one
   message has that `event_id`. It publishes an exact copy of the body (same `event_id`, `occurred_at`, payload,
   `correlation_id`) **directly to `notification_events`** through the default exchange, never to `sendlo.events`
   (which would deliver it to every other service again), and waits for the broker's confirm. Only then does it
   acknowledge the original. It then reads the DLQ again to check that the original is gone.
5. Afterwards: `rabbitmq.consume.handler_failed` should not appear for the event; for events with rules, the deliveries
   have `triggering_event_id` = the event id; `status --event-id <id>` shows the ledger and any DLQ copy.

The copy carries `sendlo-dlq-replay-id`, `sendlo-dlq-replay-count` and `sendlo-dlq-replayed-at` headers; the consumer
ignores them. Nothing is retried automatically: every failure stops and reports.

**Audit and ledger.** Every replay command logs one `notification_dlq.replay` line (`audit_action`, `event_id`,
`event_name`, `replay_id`, `operator`, `outcome`, `exit_code`, and the error class if any) with its timestamp. Run
through `docker compose exec`, that line and the JSON result appear **only in the operator's terminal**: they are not in
`docker logs` or any central log, so they are not a durable audit record by themselves. Save them with `2>&1 | tee
<incident-file>` (above) and keep the file with the incident. Refused attempts (exit 2 to 5) leave no other trace. The
ledger in Redis (`notification:dlq_replay:notification_events.dlq:<event id>`, kept 90 days) records the state and a
history of attempts (time, replay id, operator, outcome). Without Redis the tool refuses to replay (`ledger_unavailable`).
The ledger is not durable like the database. Once the record for an event id is gone (a Redis flush, a restart without
persistence, or the 90-day expiry), the tool can no longer tell that the id was replayed or that an earlier attempt is
unresolved: that protection against replaying the same id twice is lost. A replay whose original was removed stays safe,
because the id is no longer in the DLQ. But an original left in the DLQ after exit 7 or 9 could then be replayed a
second time. Before any replay, check `status` and the consumer logs for that event id.
The Redis history is therefore temporary too. A durable audit table in the database would need its own design, a
migration and approval; it does not exist.

**Duplicates.** This is at-least-once, not exactly-once.

- After a confirmed publish, an acknowledgement can still be lost (connection drop). The original then returns to the
  DLQ while the copy is processed: exit 7, ledger `ack_unconfirmed`. A second replay of that id is refused
  (`previous_replay_unresolved`). Removing the leftover original needs a separate approval; there is no command for it.
- A connection failure during publish (exit 9, `publish_unknown`) is refused the same way.
- If the tool is killed between publish and acknowledgement, the ledger stays `publishing` or `published` and blocks
  further replays of that id.
- The consumer's own protection still applies: notification-service has no Redis idempotency key. For email and in-app,
  `ux_notification_deliveries_event_dedup` allows one delivery row per (event, `notification_key`, channel, recipient);
  for push, `ux_notification_deliveries_push_device_dedup` allows one per (event, `notification_key`, device token).
  A duplicate insert is skipped, not an error, so the copy is not dead-lettered again for it. Push is per device: a
  device registered after the event was first processed has no row yet, so processing the same event again sends that
  new device a push. Condition state ignores events older than the last one applied. The device-token invalidation of a
  session-ending `auth.security_event` is not idempotent in effect (it also removes newer tokens).
- If Redis is down while a replay runs, `inspect` cannot see the lock: it warns, and its listing may be incomplete.
- The tool assumes `notification_events.dlq` is a classic queue (as `declare_dead_letter_queue` declares it). On a
  quorum queue, returning held messages changes their order and delivery count.

**Unresolved replay records.** `replay` refuses an id whose record is `publishing`, `publish_unknown`, `published` or
`ack_unconfirmed` (`previous_replay_unresolved`, also with `--allow-repeat`), because a copy may already be on the queue.
The record stays for 90 days. To find out what happened:

1. `status --event-id <id>`: the record's state, replay id, history and the DLQ copies of the event (the original still
   there, or the tool's copy back again).
2. Delivery rows for the event: `SELECT channel, status, created_at FROM notification.notification_deliveries WHERE
   triggering_event_id = '<event id>';` (rows only exist for events that match an enabled rule).
3. The consumer's logs around the record's `started_at`: `rabbitmq.consume.handler_failed` or rule-engine log lines for
   the event id.
4. From these, decide whether the copy was published, whether the consumer processed it, and whether the original is
   still in the DLQ.

Changing or deleting the Redis record, or removing a leftover original, is a manual action: it needs explicit operator
approval and a recorded incident decision (what was checked, what was found, who approved). The tool has no command for
it and never deletes a record itself.

**Replaying a copy again.** After a completed replay (`completed` or `rejected_after_replay`), `replay` refuses that id
(`already_replayed`). The one exception: the DLQ message is the tool's own copy that came back (its
`sendlo-dlq-replay-id` equals the ledger's latest replay id; `status` shows `is_latest_replayed_copy: true`). After
fixing the cause, `--allow-repeat` replays it once more. Any other message with the same id is refused.

### 5.9 WhatsApp: recover inbound messages (WA-2)

An inbound message passes three stores. Find out where it stopped, then use that step's recovery.

| Where it stopped | How to see it | Recovery |
|---|---|---|
| `webhook.events` with status `FAILED` (webhook-service could not find the number, or nothing consumed the event) | `SELECT count(*), left(last_error, 120) FROM webhook.events WHERE processing_status = 'FAILED' AND whatsapp_phone_number_id IS NOT NULL GROUP BY 2` | A, then B |
| `whatsapp_inbound_events.retry.*` | Queue depth in RabbitMQ | None needed; it retries by itself |
| `whatsapp_inbound_events.dlq` | `dlq.depth` in the consumer's log, or C with `dry_run` | Fix the cause, then C |

The HTTP calls below need `Authorization: Bearer <ADMIN_SERVICE_CREDENTIAL>`,
`X-Admin-Service-Identity: admin-service` and `X-Admin-User-Id: <your admin user id>`. They are only reachable inside
the Docker network, and each one is logged with that user id. **Both replays only report what they would do until you
send `"dry_run": false`.** They can be repeated safely: a message that is already stored is not stored twice.

**A. Repair number routing in Redis.** The inbound consumer does this every minute. To do it now:
`docker compose exec whatsapp-service python -m app.workers.rebuild_whatsapp_account_cache`

**B. Put `FAILED` events back in the outbox.** `POST http://webhook-service:8000/api/v1/internal/events/whatsapp/requeue`

```json
{ "phone_number_ids": ["106540352242922"], "created_from": "2026-12-23T00:00:00Z", "limit": 100, "dry_run": true }
```

All fields are optional. Events for a number that is not connected are left alone; `"include_disconnected": true`
includes them, but the business owner had disconnected that number, so ask first. Repeat until nothing is left;
one call takes at most 500 events.

**C. Replay the dead-letter queue.** `GET http://whatsapp-service:8000/api/v1/internal/whatsapp-inbound-dlq?limit=50`
lists the events: ids, attempts and last error, never message text or phone numbers. Then
`POST …/whatsapp-inbound-dlq/replay`:

```json
{ "event_ids": ["<event_id>"], "dry_run": true }
```

Without `event_ids` it takes the oldest `limit` events (at most 100). An event that fails again returns to the DLQ.

**Never** resend an outbound message that ended `UNKNOWN`: the customer may already have it.

**Deploying or stopping workers.** Start `whatsapp-inbound-consumer` before webhook-service's `outbox-worker`. While
no consumer queue exists, WhatsApp events are retried for about two hours and then become `FAILED` (recovery B).
Instagram events are not affected.

**Changing `WHATSAPP_INBOUND_RETRY_DELAYS_SECONDS`** creates new retry queues. The old ones still return their
messages; delete them once empty.

### 5.10 WhatsApp: connection health, held messages, send limits (WA-3)

The internal calls need the same three headers as §5.9.

**Is a number able to receive messages?** `whatsapp.whatsapp_accounts` has `auth_status`, `subscription_status`,
`health_error_code` (Meta's code), `health_checked_at` and `health_next_check_at`.

| State | Meaning | Action |
|---|---|---|
| `auth_status` `INVALID_TOKEN`, `WRONG_APP`, `MISSING_PERMISSION`, `WRONG_NUMBER` | Only the owner can fix it | Owner reconnects |
| `subscription_status` `FAILED` | Meta refused; checked again every 6 hours | Look up the code; then the owner uses "Check again" |
| `subscription_status` `PENDING` | Meta did not answer; retried after 1 minute, up to 1 hour | None. If many accounts are `PENDING`, check Meta's status page |
| Everything `UNKNOWN` | `META_APP_ID`/`META_APP_SECRET` not set, or not checked yet | Look for `account_checks` in `whatsapp_outbound_worker.started` |

The checks run in `whatsapp-outbound-worker`. To have one done now:
`UPDATE whatsapp.whatsapp_accounts SET health_next_check_at = now() WHERE id = '<id>' AND connected;`

If **all** accounts stop being confirmed at once (`health_failures` rises everywhere), suspect Sendlo's own app id or
secret. Such errors never mark a customer's token as bad.

**Messages held for a disconnected number.** They are rows in `webhook.events` with status `HELD`.
`GET http://webhook-service:8000/api/v1/internal/events/whatsapp/held` shows the number, how many and since when, never
content. After the same Sendlo user reconnects, the `outbox-worker` delivers them oldest first, at most
`OUTBOX_HELD_RELEASE_BATCH_SIZE` per number and pass. If one cannot be delivered, the later ones wait behind it; see
`outbox.held_release_paused`. The account purge deletes them.

**Retention: at most 90 days from receipt** (`WHATSAPP_HELD_RETENTION_DAYS`, 1 to 90). Once an hour the `outbox-worker`
deletes the content of every older WhatsApp event that was never delivered, whatever the reason: `HELD`, `FAILED` (also
for a deleted or unknown number) or `PENDING`. It logs `outbox.held_expired`. The row stays with status `EXPIRED` as a
record; it cannot be requeued or recovered. An event past its time is not delivered or requeued even if the pass is late.
`outbox.held_expiry_failed` means the pass failed; it runs again after a minute.

**Send limits.** `GET`/`PUT http://whatsapp-service:8000/api/v1/internal/whatsapp/send-limits`:

```json
{ "per_conversation_per_minute": 20, "per_user_per_minute": 60, "per_number_per_day": 5000 }
```

All three fields are required. `null` returns to the environment's default, `0` turns that limit off. A change applies
to the next reply and is logged with your admin user id as `whatsapp_send_limits.changed`.

### 5.11 WhatsApp: Graph API version

The version is part of one setting of whatsapp-service, `WHATSAPP_GRAPH_API_BASE_URL`; every WhatsApp call uses it.
Code default: `https://graph.facebook.com/v25.0`
([valid until 29 July 2028](https://developers.facebook.com/docs/graph-api/changelog/versions/); v21.0 ends on
21 January 2027).

**A value in `.env` wins over the code default.** `.env` files made from the earlier `.env.example` name v21.0, so
deploying new code does not change the version there: edit the value as part of the approved release. Always keep a
version in the URL. Without one, Meta uses the version set in the app dashboard.

**Check the value in use** (prints no secret):

```bash
docker compose exec whatsapp-service python -c "from app.core.config import get_settings as s; print(s().whatsapp_graph_api_base_url)"
docker compose exec whatsapp-outbound-worker python -c "from app.core.config import get_settings as s; print(s().whatsapp_graph_api_base_url)"
```

This shows what the container is configured with.

**Before the release:** Meta allows an older version only if the app
[has already called it](https://developers.facebook.com/docs/graph-api/guides/versioning/). Make one approved read-only
call with v24.0 using Sendlo's Meta app, otherwise the rollback below may be refused.

**Roll back to v24.0** (needs approval, like any production change):

1. Set `WHATSAPP_GRAPH_API_BASE_URL=https://graph.facebook.com/v24.0` in `whatsapp-service/.env`.
2. Recreate the three containers that read this file, with the Compose files this host normally uses.
   `docker compose restart` is not enough, because it does not read `.env` again:

   ```bash
   docker compose up -d --no-deps --no-build --force-recreate whatsapp-service whatsapp-inbound-consumer whatsapp-outbound-worker
   ```

3. Check the value as above, send one test message, and watch for new `whatsapp_api.error` lines.

This changes configuration only: no migration to undo, no image to rebuild, and customers do not reconnect. Do not go
back to v21.0: after 21 January 2027 Meta answers it with a later version. Instagram has its own setting
(`META_GRAPH_API_BASE_URL` in instagram-service), so leave it alone.

### 5.12 Instagram: Graph API version

The version is part of one setting of instagram-service, `META_GRAPH_API_BASE_URL`; every versioned Instagram call uses
it. Code default: `https://graph.instagram.com/v25.0`.

- **Keep the host.** Sendlo uses Instagram Login, and Meta serves that
  [only on `graph.instagram.com`](https://developers.facebook.com/docs/instagram-platform/overview/).
  `graph.facebook.com` is for Facebook tokens, which Sendlo does not have.
- **No version applies to login and tokens:** `www.instagram.com/oauth/authorize`, `api.instagram.com/oauth/access_token`
  and `graph.instagram.com/access_token` and `/refresh_access_token` have none in Meta's documentation. Leave
  `META_GRAPH_API_HOST`, `META_TOKEN_EXCHANGE_BASE_URL` and `META_OAUTH_DIALOG_BASE_URL` as they are.
- **A value in `.env` wins over the code default.** `.env` files made from the earlier `.env.example` name v21.0, so
  deploying new code does not change the version there: edit the value as part of the approved release.

**Check the value in use** (prints no secret; repeat with the workers, for example `workflow-worker`):

```bash
docker compose exec instagram-service python -c "from app.core.config import get_settings as s; print(s().meta_graph_api_base_url)"
```

**What is verified (24 December 2026).** Meta's Graph API changelogs for v22.0 to v25.0 and its Instagram changelog name
no change to a call Sendlo makes. The code is tested against simulated answers only, never against Meta. Not settled by
Meta's documentation, so check these with a test account before the release, on v21.0 or v24.0 first and then v25.0:

| Check | Why |
|---|---|
| Any call with v25.0 | [Meta's version table](https://developers.facebook.com/docs/graph-api/changelog/versions/) (v21.0 until 21 January 2027, v25.0 until 29 July 2028) does not say that it covers `graph.instagram.com`. |
| Connect: username and account type are stored | Meta's example for `/me` wraps the fields in a `data` list. Sendlo reads them at the top level. |
| Connect: the code is exchanged for a token | Meta's example wraps this answer in a `data` list too. It has no version, so v25.0 does not change it. |
| Disconnect removes the webhook subscription | `DELETE /me/subscribed_apps` is not on Meta's Instagram webhook page. |
| Media sync loads a second page, with captions and Reels | `after` and `limit` are not described for `/me/media`; `caption` and `media_product_type` are listed for Facebook Login only. |
| Follow check, before and after the user writes | Meta gives no error code for missing consent; Sendlo recognises the message text. |

`media_url` can be missing on every version since 30 July 2026 (for example, copyrighted audio); it is stored as empty.

**Roll back to v24.0** (needs approval, like any production change). Meta allows an older version only if the app
[has already called it](https://developers.facebook.com/docs/graph-api/guides/versioning/), so make one approved
read-only call with v24.0 before the release.

1. Set `META_GRAPH_API_BASE_URL=https://graph.instagram.com/v24.0` in `instagram-service/.env`.
2. Recreate the ten containers that read this file, with the Compose files this host normally uses.
   `docker compose restart` is not enough, because it does not read `.env` again:

   ```bash
   docker compose up -d --no-deps --no-build --force-recreate \
     instagram-service automation-matched-consumer workflow-definition-consumer dm-delivery-worker \
     watermark-cache-consumer workflow-worker workflow-interaction-consumer token-refresh-worker \
     profile-refresh-worker media-url-refresh-worker
   ```

3. Check the value as above, comment on a test post to trigger one automation, and watch for new `graph_api.error` lines.

This changes configuration only: no migration to undo, no image to rebuild, and customers do not reconnect. WhatsApp has
its own setting (§5.11).

### 5.13 WhatsApp: customers without a phone number

A conversation belongs to Meta's user id of the customer (`whatsapp.conversations.contact_user_id`), and to the phone
number only until that id is known. The id is filled in with the customer's next message.

**Release order:** whatsapp-service migration `c4e8b1f6d3a7`, then whatsapp-service with its workers, then
webhook-service. The earlier inbound consumer refuses events without a phone number.

**A message with neither id nor number** is not stored. The inbound consumer logs `MissingContactIdentityError` and the
event goes to the dead-letter queue (§5.9 C). Replaying it unchanged fails again.

**Conversations from before the migration without any identifier** are left as they are, and no new message is added to
them. Count them, read-only:

```sql
SELECT count(*) FROM whatsapp.conversations WHERE coalesce(contact_wa_id, '') = '' AND contact_user_id IS NULL;
```

**Going back:** the downgrade forgets the user ids and refuses as soon as a conversation has no phone number, or two
share one. From then on fix forward: the earlier API cannot list such a conversation.

**Known limits:**

- Replies go to the phone number stored in the conversation. If that number has passed to another person, a reply
  written in the previous owner's conversation can reach the new owner.
- If a number changed hands before its conversation got a user id, the new owner's first message links that
  conversation to them. This cannot be detected reliably.
- A customer who changes number can end up with two conversations. They are not merged.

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
| RabbitMQ | Outbox-based publishers (webhook, payment, review) keep accepting writes and catch up later. **auth-service publishes inside the request**, so registration completion, login, Google sign-in, recovery and identifier changes return `500` until the broker is back. A failed `register/complete` rolls back the user insert, but the Redis registration session is already deleted, so the user must restart registration. |
| Redis | IP rate limits, OTP issuance/verification, registration sessions, capability/entitlement caches and event idempotency locks all depend on it. Auth registration, OTP and rate-limited routes fail. |
| MinIO | Avatar, business-image, GMB logo and post-image uploads fail. Already-stored public images are served by Nginx straight from MinIO, so they also fail. |
| Google / Meta / Razorpay / AI providers | The owning feature fails, usually as `502 EXTERNAL_SERVICE_ERROR`. GMB AI chains can exceed the 30 s Nginx proxy timeout on `/api/v1/gmb` (§6.4). |

### 6.3 Client IP, rate limits and `X-Forwarded-For`

- All route-level rate limits use `sendlo_shared.redis.build_rate_limit_dependency`, keyed by
  `{scope}:{client_ip}`. That is **per client IP, not per user**, including the GMB limits some docs call
  "per user".
- **How the client IP is found** (changed in code 2026-12-15, not deployed yet; finding F-01). Nginx takes the address
  from the proxy in front of it only when that proxy has a loopback or private address, then *overwrites*
  `X-Forwarded-For` with the result. uvicorn trusts the header only from loopback and private ranges. A value the
  client sends is ignored. Deployments older than that release use
  the left-most, client-sent entry.
- **This holds only if port 8010 cannot be reached from outside** other than through the TLS proxy. If a CDN with public
  addresses is put in front, add its ranges to `set_real_ip_from` in `infra/nginx/conf.d/sendlo.conf`; otherwise
  all visitors share the CDN's addresses and its rate-limit buckets.
- Mobile users behind carrier-grade NAT share one public IP, so they share IP-scoped buckets.

### 6.4 Nginx

- **URLs in logs** (changed in code 2026-12-16, not deployed yet). The access log keeps its format, but a URL or referrer
  is cut where its query string starts: `"GET /api/v1/oauth/callback?<redacted> HTTP/1.1"`. Query strings carry OAuth
  codes, session tokens and phone numbers. To trace one request, use its `X-Request-ID` in the service logs.
- The error log can't be redacted: it quotes the whole request. It is therefore silenced (`emerg`) for `/api/v1/auth/`,
  `/api/v1/oauth/`, `/api/v1/gmb/oauth/`, `/api/v1/webhook`, `/api/v1/admin`, `/api/v1/r` and the WhatsApp stream. There,
  read upstream failures from the access log: 502 with `uct="-"` is a refused connection, 504 a timeout. Unknown paths are
  no longer reported to it either (`log_not_found off`).
- The TLS proxy in front of this Nginx writes its own access log, which this configuration doesn't control.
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
| Messages piling up in a `*.dlq` | The consumer's logs for `rabbitmq.consume.handler_failed` with the same correlation id. Fix the cause, then move messages back to the main queue (RabbitMQ management UI "Move messages" or shovel). The idempotency lock was released on failure, so a replay will be processed. **Not for `notification_events.dlq`:** use `notification_dlq_tool` (§5.8), one approved message at a time; no "Move messages", purge or shovel without separate approval. |
| Creator gets `403 EMAIL_NOT_VERIFIED`/`PHONE_NOT_VERIFIED`/… on `/automation/*` right after verifying | `capability-cache-consumer` lag or DLQ. Recovery: `rebuild_capability_cache` (§1). |
| WhatsApp customers write but nothing appears in the inbox | `/whatsapp/health` components, then §5.9. If `webhook.events` has no new WhatsApp rows at all, Meta is not calling us: check the account's `subscription_status` (§5.10). Rows with status `HELD` mean the number is disconnected in Sendlo; `EXPIRED` means it stayed so for the whole retention period. |
| WhatsApp send stuck `QUEUED`/`SENDING` | `whatsapp-outbound-worker` heartbeat and logs. Stale `SENDING` claims become `UNKNOWN` by design (see [integration ch12](../frontend-integration/12-whatsapp-service.md)). |
| An Instagram account disconnected by itself | `token_refresh.failed` with `failure: reauth_required` and Meta's `error_code` in the `token-refresh-worker` logs (§5.3). The creator has to reconnect. |
| GMB scheduled post/series did not fire | `gmb-post-schedule-worker` / `gmb-post-series-worker` logs. Check `GMB_POST_AUTO_APPROVAL_ENABLED` and the location's Content-expiry margin (configuration reference). |
| A GMB description fix stays `UNKNOWN` / `ACCEPTED_PENDING_GOOGLE` | Expected while Google decides (§5.2). Check `gmb-fix-worker` logs for the fix id; never re-send it by hand. |
| All authenticated calls to one service return 401 | That service's `JWT_*` settings differ from auth-service's ([configuration reference §3](configuration-reference.md#3-settings-that-must-agree-across-services)). |
| Every admin action against one service returns 401 | `ADMIN_SERVICE_CREDENTIAL` mismatch between admin-service and that service. |
| A log line shows a database error without its values, or `wam_…` / `fp_…` instead of an id | Intended: bound values, rows and message ids are customer data. Start from the internal id on the line (`event_id`, `request_id`), the `sqlstate`, table and constraint. webhook-service and payment-service write `fp_…` in the log field `fingerprint_ref`, which replaces the earlier field `fingerprint` (the full value): change saved log searches and alerts, and search both names while older logs are kept. `fp_` is followed by the first 16 characters of `webhook.events.payload_fingerprint` or `payment.webhook_events.payload_fingerprint` (`LIKE '<16 characters>%'`). `wam_` is the same reference to a Meta message id (WhatsApp or Instagram) in every service; whatsapp-service writes it in `wa_message_ref`, which replaces `wa_message_id`, and webhook-service in `whatsapp_message_id`, `meta_message_id` and `postback_mid`. It is followed by the first 16 characters of the id's SHA-256, for WhatsApp: `left(encode(sha256(convert_to(wa_message_id, 'UTF8')), 'hex'), 16)`, limited to a time range because no index covers it. |
| An exception in a log has a traceback but no text, or `last_error` / the error of a failed workflow step is only a type and a place (`KeyError at send_dm_executor.py:81`) | Intended: the text of an unexpected exception can quote a customer's message, so it is not logged, stored or published. Look at that line of the code; `[Errno …]`, `status_code=`, `sqlstate=` and similar codes are kept. A refused connection no longer names the host: take it from the failing line and the service's configuration. Errors that Sendlo words itself, such as a disconnected account or an answer from Meta, are kept as text. |
| `/health` 200 but `data.status: degraded` | Look at `data.dependencies`. Container health will still say healthy (§5). |
