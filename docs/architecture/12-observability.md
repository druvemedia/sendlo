# 12 — Observability

## 1. Current state

**Logging is real and good; tracing and metrics are not implemented at
all**, despite looking like they are from the settings surface:

- **Structured JSON logging** (`sendlo_shared.logging`) with
  request/correlation-id context vars is live in every service —
  genuinely useful today, and the foundation any tracing work should sit
  on top of rather than replace.
- **gmb-service log privacy** (gmb processes only; other services are
  unchanged): every gmb entry point calls
  `app.core.log_privacy.configure_gmb_logging`. This wraps the shared
  formatter so each finished line is redacted before it is written:
  - Google resource ids become `accounts/<id>`, `locations/<id>`, ….
  - Page tokens, OAuth tokens and Bearer values become `<redacted>`.
  - This covers the message, `extra` fields and tracebacks.

  It also caps third-party loggers, even at `LOG_LEVEL=DEBUG`:
  - `httpx`/`httpcore` at WARNING (httpx logs every request URL,
    including `pageToken`, at INFO).
  - `openai` at INFO (the SDK logs request bodies at DEBUG).

  Google error messages, which the shared handler also returns in API
  error bodies, carry the same masked URL. The 8 GMB containers use
  `json-file` rotation (`x-gmb-logging`: 20 MB × 5 in
  `docker-compose.yml`).
- **`ENABLE_TRACING`/`ENABLE_METRICS` feature flags exist in
  `BaseServiceSettings`**, and `sendlo_shared.tracing`/`sendlo_shared.metrics`
  are real, imported modules — but both are **explicit no-op
  placeholders** (they log `"...not_yet_implemented"` and do nothing
  else). There is no OpenTelemetry integration and no Prometheus
  `/metrics` endpoint anywhere in the codebase today. A reader who sees
  `ENABLE_TRACING=true` in an `.env.example` would reasonably assume
  tracing is active; it is not.
- **`analytics-service`'s event-driven aggregation is business
  observability, not systems observability** — it answers "how much
  revenue/DAU/messages" not "is this service healthy/slow/erroring." Don't
  conflate the two when reasoning about what's already covered.
- **CI now runs every service's existing test suite on every PR/push**
  (Phase 0B, see `11-infrastructure.md` §4 and `docs/ci-and-quality-gates.md`)
  — but this is a test-execution gate, not observability: it doesn't feed
  a coverage trend, a lint signal (none exists to run), or any dashboard.
  It answers "did the tests pass," not "how healthy is the system," which
  is what the rest of this document is about.

### Rolling out GMB log privacy and rotation

Production measurements, 2026-10-11 (read-only):

| What | Value |
|---|---|
| Each GMB container log | 4 KB – 432 KB (containers recreated 2026-10-10 20:15 UTC) |
| All container json logs | 501 MB in total; the largest is `outbox-worker` at 315 MB, outside this change |
| Disk `/` | 69% used |
| GMB log lines with `pageToken=` | 321 in 24 h |
| `LOG_LEVEL` | `INFO` |

Rotation caps each GMB container at 100 MB (20 MB × 5). Docker applies a logging driver only when a
container is **created**. Existing log files are not rotated retroactively; they go when the container is
recreated.

Rollout, in a quiet window (no post publish or series run due; review sync between passes):

1. Merge the change. `docker compose config` must show `logging` on exactly the 8 `gmb-*` services.
2. Run `docker compose up -d --build` for the 8 GMB services only. No migration is needed.
3. Watch the API through nginx. It can keep the old container IPs for about 7 minutes and return 502;
   reload nginx if that persists.
4. Verify:
   - `docker inspect` shows `max-size=20m max-file=5` on all 8 GMB containers;
   - 0 `pageToken=` and 0 `HTTP Request` lines in one hour;
   - error lines show `accounts/<id>`;
   - `LOG_LEVEL` is still `INFO`.

Rollback: redeploy the previous commit and recreate the same 8 services.

### Credentials in logs: auth, admin and instagram services (2026-12-15)

`httpx` logs every request URL at INFO. MSG91 takes the one-time code there and Meta takes the access token (and, when a
token is exchanged, the app secret), so both ended up in container logs. Every process of auth-service, admin-service's
API and instagram-service now calls `configure_logging(..., protect_credentials=True)` (`sendlo_shared/logging/privacy.py`):
HTTP client loggers stay at WARNING, every finished line is redacted, and an exception that ends the process is logged as
`process.crashed` instead of being printed past the logger. A new worker or script in these services must do the same;
instagram-service has a test for it.

For calls to Meta, use `graph_api.request` (method, path, status, latency), `graph_api.error` and
`graph_api.transport_error` instead of the old `HTTP Request` lines.

`_request` in instagram-service's `graph_client.py` is the only place that talks to Meta. It also removes credentials from
Meta's answers, because its error text can quote the token, and that text goes on into `last_error` and published events.

Not covered: logs written before the change. Nginx's own logs: [runbook §6.4](../operations/runbook.md#64-nginx).

### Verified 2026-10-12 (repository audit)

- `GET /health` always returns HTTP 200; `data.status` is `healthy`/`degraded`. The Docker API
  healthcheck (`curl -f`) therefore never reports a degraded dependency.
- Workers expose liveness only, through `/tmp/worker_healthy` (15 s touch, 60 s staleness).
- Consumers log `dlq.depth` at startup; there is no continuous queue-depth metric.
- `ENABLE_METRICS`/`ENABLE_TRACING` call no-op hooks; `ENABLE_RATE_LIMIT`/`ENABLE_REDIS_CACHE`/
  `ENABLE_ANALYTICS` are never read.

Operational detail: [`docs/operations/runbook.md` §5–7](../operations/runbook.md#5-health-signals).

## 2. Target observability stack

This is filling in an existing, already-wired hook — not introducing a
new cross-cutting mechanism the way tracing/metrics currently pretend to
be:

| Concern | Target | Notes |
|---|---|---|
| Tracing | OpenTelemetry, wired into `sendlo_shared.tracing.configure_tracing()` | The call site already exists in `app_factory.create_app()`, gated by `ENABLE_TRACING` — implementing this is filling in a function body, not restructuring anything |
| Metrics | Prometheus, wired into `sendlo_shared.metrics.configure_metrics()`, exposing a `/metrics` endpoint alongside the existing unversioned `/health` | Same story — the flag and call site already exist |
| Correlation | Already real (`X-Request-ID` propagation) | Reused unchanged; tracing spans should carry the same correlation ID so logs and traces can be cross-referenced by the same key |
| Dashboards/alerting | Whatever consumes Prometheus (Grafana, etc.) | Not decided here — an operational choice, not an architectural one |
| Health checks | Already real (`/health` per service, filesystem heartbeat per worker) | Reused unchanged; extend `health_check()` callbacks for any new service's own dependency pings, matching the existing per-service pattern |

## 3. What this unblocks for the multi-channel platform

Once real, this becomes load-bearing for the new domains, not just a
nice-to-have:

- **Flow Runtime executions** span multiple services (Channel adapter →
  event bus → Flow Runtime → Integration Framework → another Channel).
  Distributed tracing is the only realistic way to answer "why did this
  specific customer's flow take 40 seconds" once flows can call arbitrary
  third-party integrations with their own latency profiles.
- **Integration Framework** calls arbitrary external APIs with unknown
  reliability — metrics (per-connector error rate, latency, rate-limit
  hits) are necessary to know when a connector (not the platform) is the
  problem, especially since a broken customer-owned connection must never
  be allowed to look like a platform incident.
- **Channel adapters** (a future WhatsApp service especially) need
  provider-specific SLOs tracked the same way `payment-service`'s RUNBOOK
  already tracks Razorpay-specific operational signals (outbox lag,
  subscription-worker staleness) — the RUNBOOK's `GET /billing/health`
  pattern (a diagnostic endpoint reporting worker staleness and provider
  reachability) is a good template to replicate for any new provider-backed
  worker, before real metrics infrastructure exists and after.

## 4. Recommended sequencing (not mandated, a suggestion)

The CI test-gate from Phase 0B is done (`docs/ci-and-quality-gates.md`).
Real tracing and metrics — wiring up the existing `ENABLE_TRACING`/
`ENABLE_METRICS` no-op hooks for real — remains the next independent,
high-value, low-risk piece of work (tracked as Phase 0C). It doesn't
depend on any of the new multi-channel architecture landing first — it
benefits the existing 10 services immediately and makes every subsequent
phase (Contact Core, Integration Framework, channels) land with actual
visibility instead of relying on structured logs and CI test results
alone.
