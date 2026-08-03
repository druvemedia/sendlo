# payment-service — Operational Runbook

For API/architecture documentation see
[`docs/frontend-integration/08-payment-service.md`](../docs/frontend-integration/08-payment-service.md).
This file is for whoever is deploying, debugging, or on call for this service — not for frontend
integration.

Three containers make up this service, all built from the same image (`payment-service/Dockerfile`,
build context `backend/`), differing only in their `command`:

| Container | Command | Role |
|---|---|---|
| `sendlo-payment-service` | `uvicorn app.main:app ...` | HTTP API |
| `sendlo-payment-outbox-worker` | `python -m app.workers.payment_outbox_worker` | Processes Razorpay webhooks into domain events |
| `sendlo-subscription-worker` | `python -m app.workers.subscription_worker` | Safety-net sweeps (reconciliation, grace, abandoned orders, plan changes) |

All three share one Postgres database/schema (`payment`) and one `.env` file
(`payment-service/.env`).

## Deploy

```bash
cd backend
docker compose build payment-service payment-outbox-worker subscription-worker
docker compose up -d payment-service payment-outbox-worker subscription-worker
```

Apply pending migrations **before** traffic hits the new code (the API and both workers assume the
schema they were built against):

```bash
docker compose exec payment-service alembic upgrade head
```

Check current migration state without changing anything:

```bash
docker compose exec payment-service alembic current
docker compose exec payment-service alembic history
```

**Migrations in this service are additive-only by design** (see the Payment Service 2.0 plan) — no
column has ever been dropped or renamed, only added. A partial deploy (new code, old schema, or vice
versa) is expected to degrade gracefully rather than hard-crash, but should still be avoided; migrate
first, then roll out the new image.

Verify after any deploy:

```bash
curl -s http://localhost:8019/health              # API process up
curl -s http://localhost:8019/api/v1/billing/health  # workers + Razorpay reachability (see below)
docker logs sendlo-payment-outbox-worker --tail 20
docker logs sendlo-subscription-worker --tail 20
```

## Rollback

There is no automated rollback script — this is a standard "redeploy the previous image tag" service.

1. If a migration shipped with the bad deploy and it's purely additive (the norm here), the previous
   application code should still run against the new schema unmodified — additive columns/tables the old
   code doesn't know about are simply ignored. Roll back the **containers only**:
   ```bash
   docker compose up -d --force-recreate payment-service payment-outbox-worker subscription-worker
   # (after checking out the previous commit / re-tagging the previous image)
   ```
2. Only run `alembic downgrade -1` if the migration itself is the problem (e.g. a bad index blocking
   writes) — confirm the downgrade is safe by reading the specific migration file first
   (`alembic/versions/`); this codebase has never needed to exercise a real downgrade in production, so
   treat this as a last resort, not a rehearsed path.
3. Re-run `GET /billing/health` and check both workers' logs after any rollback, same as a forward
   deploy.

## Worker restart

Both workers are safe to stop/start/restart at any time — every sweep and the outbox loop re-derive
"what needs doing" from Postgres on each pass (`list_due`/`list_stuck_for_reconciliation`/etc. all
query current state), not from in-memory state. Nothing is lost by a restart; at most, whatever that
worker would have done in the next poll cycle happens one cycle later.

```bash
docker compose restart payment-outbox-worker
docker compose restart subscription-worker
```

**Before running the local test suite against the same dev database**, stop both workers first — they
will otherwise race against and steal rows the tests expect to control themselves, causing confusing,
non-deterministic local test failures (a real, repeatedly-hit issue during this service's development,
not hypothetical):

```bash
docker stop sendlo-payment-outbox-worker sendlo-subscription-worker
# ... run tests ...
docker start sendlo-payment-outbox-worker sendlo-subscription-worker
```

## Health checks

`GET /health` confirms the API process is up. The two workers have no HTTP surface at all — Docker's own
`HEALTHCHECK` for them (`docker-compose.yml`'s `worker-healthcheck` anchor) just checks that each
process touched a `/tmp/worker_healthy` heartbeat file within the last 60 seconds (`run_heartbeat()`,
`sendlo_shared.health`). None of this says anything about whether webhooks are actually being processed
or whether Razorpay is reachable — a worker can be "healthy" by this check while stuck in a state where
every sweep is failing for a different reason.

**`GET /api/v1/billing/health`** (unauthenticated by design, same convention as `/health` — see its own
docstring in `app/api/v1/billing.py`) is the real diagnostic:

```json
{
  "outbox_worker_status": "healthy",
  "subscription_worker_status": "healthy",
  "oldest_pending_webhook_event_seconds": null,
  "failed_webhook_events": 0,
  "razorpay_reachable": true
}
```

| Field | Meaning | Action if abnormal |
|---|---|---|
| `outbox_worker_status: "stale"` | The oldest `PENDING` webhook row has been waiting more than 5× the worker's own poll interval | Check `docker logs sendlo-payment-outbox-worker` — likely crash-looping or stuck on RabbitMQ/DB connectivity |
| `subscription_worker_status: "stale"` | A MANUAL subscription is well past when its sweep should have handled it | Check `docker logs sendlo-subscription-worker`; confirm the container is actually running (`docker ps`) |
| `failed_webhook_events > 0` | At least one webhook exhausted its retry budget (`OUTBOX_MAX_PUBLISH_ATTEMPTS`, default 8) and was permanently marked `FAILED` | Query `payment.webhook_events WHERE processing_status = 'FAILED'`, read `last_error`, decide whether to fix and manually reset to `PENDING` |
| `razorpay_reachable: false` | A live `GET /payments?count=1` call to Razorpay just failed | Check Razorpay's own status page and this service's outbound network access before assuming an application bug |

**Not currently gated by anything beyond "unauthenticated, same as base `/health`."** Before this service
is reachable from the public internet in a real production deployment, restrict this route at the
network/reverse-proxy layer (internal-only route, VPN, IP allowlist) — deliberately not solved with new
application code, since there's no admin-auth concept anywhere in this service today and building one
just for this endpoint would be scope creep for what should stay operational plumbing.

## Common troubleshooting

**"A creator says they paid but the app still shows unpaid."**
1. `GET /api/v1/billing/health` — is the outbox worker `stale`? If so, that's the whole story.
2. If the worker looks healthy, check `payment.webhook_events` for a row matching that payment
   (`payload @> '{"payload": {"payment": {"entity": {"id": "pay_xxx"}}}}'` or search by approximate
   `created_at`). No row at all means Razorpay never called the webhook, or the signature check silently
   rejected it (check `docker logs sendlo-payment-service` for `400` responses on `/webhook/razorpay`
   around that time) — a Razorpay dashboard check of the webhook's own delivery log is the fastest way to
   tell these apart.
3. A row that exists but is stuck `PENDING` with a high `publish_attempts` and a populated `last_error`
   means the handler itself is failing every retry — read `last_error` first, it's usually enough.

**"A new Razorpay event type (a new refund/dispute reason, a new webhook Razorpay added) doesn't seem to
do anything."**
An unrecognized `event_type` is marked `PUBLISHED` with zero domain events **silently** — this is
intentional (an unknown event type is not an error), but it means a real gap won't page anyone. Check
`app/workers/payment_outbox_worker.py`'s `_HANDLERS` dict against the actual `event_type` string stored
on the `webhook_events` row (not against Razorpay's documentation — the stored value is ground truth for
what your integration actually receives).

**"`subscription-worker` container keeps restarting / crash-looping."**
This exact failure mode happened once for real during this project (a stale `provider_subscription_id`
404ing against Razorpay with no per-item error handling around the sweep loop) — every sweep in this
worker now has per-item `try/except` specifically because of that incident (see
`app/workers/subscription_worker.py`). If it's crash-looping again, the bug is most likely a **new**
sweep or handler that was added without the same per-item isolation — check the stack trace for which
loop it originated in before assuming it's the same class of bug recurring.

**"Local test suite is flaky / failing in ways that don't reproduce on a second run."**
First check whether `sendlo-payment-outbox-worker`/`sendlo-subscription-worker` were left running against
the same dev database the tests use (see "Worker restart" above — this is the single most common cause).
Second, several worker-level tests commit real rows to the shared dev database (they use the real
`database` singleton, not a rollback fixture) — a long-lived dev environment accumulates leftover rows
across many manual test runs over time, which can make a table-wide sweep query pick up more rows than a
given test expects. If a test fails only sometimes and only in this dev environment, suspect accumulated
state before suspecting a real regression — but confirm by isolating the test (`pytest
tests/path::test_name -v`) rather than assuming.

## Seeding plans

No plan-authoring API exists on purpose (avoids a second, weaker source of truth for pricing). Plans are
seeded via an idempotent script — safe to re-run after editing `app/scripts/seed_plans.py`:

```bash
docker compose exec payment-service python -m app.scripts.seed_plans
```
