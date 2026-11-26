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
    each one answers `enabled: true, ready: true`:
    - enforcement disabled, or `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED` **missing** (defaults to false) →
      409 `RESTRICTION_ENFORCEMENT_INACTIVE`;
    - snapshot unknown (auth-service unreachable for the gate), service unreachable, credential rejected, or
      the probe route missing (an older deployment) → 503 `RESTRICTION_ENFORCEMENT_UNAVAILABLE`.
    The refusal is audited (`user.hard_delete_refused`, `reason` = the error code).
  - **Sequence:** preflight → `auth-service:deletion-lock` → `account-restrictions:propagation` → cleanup →
    identity. Propagation waits until *lock time + the largest `ACCOUNT_RESTRICTION_REFRESH_SECONDS` reported
    + 5 s* (so every process of every gated service has refreshed past the lock; at most 120 s, else it fails),
    then requires every service to report the user `RESTRICTED`. A hard delete therefore takes at least ~20 s
    with the default 15 s refresh. If the lock found no identity (`user_found: false`) the wait is skipped;
    enforcement is still required.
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
- **Self-service worker preflight (H1 / M-B).** Before moving any APPROVED request to DELETING, and before
  running any cleanup step, each worker pass asks the same seven services the same status probe as the hard delete
  (as `system:account-deletion-worker`). Unless every one answers `enabled: true, ready: true`, **neither** runs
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
  - gmb-service's step result `left_on_google.description_fixes` (H1) counts business descriptions written
    by Sendlo fixes: `applied`, `accepted_pending_google`, `outcome_unknown`. `outcome_unknown` is never
    resolved by the deletion (the write may or may not have been applied); the descriptions stay on Google.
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
