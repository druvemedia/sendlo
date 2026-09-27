# 11 — Infrastructure

## 1. Current state (reused as-is)

- **Docker Compose** defines all 10 services + 21 background workers + 5
  infra containers (Postgres 16, Redis 7, RabbitMQ 3.13-management,
  MinIO, Nginx) on one bridge network (`sendlo-network`). A dev-only
  override file publishes direct host ports; production excludes it so
  Nginx (80/443) is the only publicly reachable surface.
- **Postgres**: one instance, 10 pre-created schemas
  (`infra/postgres/init-schemas.sql`), one connection pool per service
  sized via `BaseServiceSettings` (`db_pool_size=10`, `db_max_overflow=20`
  defaults).
- **Redis**: one instance, shared across every service for caching,
  idempotency locks, rate limiting, cooldowns, and the usage-enforcement
  Lua-script gate.
- **RabbitMQ**: one broker, one topic exchange (`sendlo.events`), one DLX
  (`sendlo.dlx`), management UI on 15672.
- **MinIO**: one bucket (`avatars`), fronted by Nginx's `/avatars/` route,
  used only by `auth-service` today. This is the platform's only object
  storage — two existing docs (`docs/frontend-integration/00-overview.md`,
  `07-env-vars-best-practices-checklist.md`) incorrectly claim none
  exists; see `13-compatibility-rules.md`.
  *(Update, GMB-10E: MinIO also holds `business-images`, the public
  `gmb-post-images` bucket and the PRIVATE `gmb-logos` bucket. Nginx exposes
  only `gmb-post-images/thumbnails/<40 hex>.jpg` (GET/HEAD) so Google can
  fetch a Local Post's generated thumbnail as `media[].sourceUrl`; the logo
  bucket has no route. See `docs/GMB_FRONTEND_INTEGRATION.md` §27.13.)*
  *(Update, GMB-10F: a new worker process `gmb-post-schedule-worker` (same
  `gmb-service` image, `python -m app.workers.post_schedule_worker`) publishes
  one-time scheduled Local Posts. It is a Postgres + Redis + Google DB-scan
  worker — no RabbitMQ — that claims due rows with a conditional UPDATE, so
  several replicas may run. Requires `tzdata` (in `gmb-service/requirements.txt`)
  because the slim image ships no zone database. Details and settings:
  `docs/GMB_FRONTEND_INTEGRATION.md` §27.14.)*
  *(Update, GMB-10G: a second new worker process `gmb-post-series-worker` (same
  image, `python -m app.workers.post_series_worker`) materializes recurring post
  series into occurrences and generates their drafts (AI text + 10D image), then
  hands each APPROVED draft to the existing `gmb-post-schedule-worker` — it never
  publishes directly. Also Postgres + Redis DB-scan, no RabbitMQ; several
  replicas may run. Details: `docs/GMB_FRONTEND_INTEGRATION.md` §27.15.)*
- **Nginx**: process-wide hardening (`server_tokens off`, gzip, a
  10-second DNS `resolver` pointed at Docker's embedded DNS so container
  IPs are re-resolved rather than cached for the worker's lifetime — fixed
  a real reproduced 502 issue after container recreation). TLS is
  configured but **not active** — the HTTPS server block exists,
  commented out, pending a real certificate; the HTTP-only block is what's
  live today.
- **Workers have no HTTP port** — Docker healthchecks poll a filesystem
  heartbeat file instead, a deliberate, uniform pattern across all 21
  workers.

## 2. What's introduced for the target architecture

New services (Core Platform Service, `integration-service`, an AI
Gateway, and eventually a `whatsapp-service`) each get:

- Their own schema in the same Postgres instance, created the same way
  (`infra/postgres/init-schemas.sql` gains new `CREATE SCHEMA IF NOT EXISTS`
  lines — additive).
- Their own `docker-compose.yml` entry, following `x-service-defaults`
  exactly like every existing service.
- A new Nginx location block for their public routes only — no change to
  any existing block.
- Their own background worker containers where needed, using the same
  heartbeat-healthcheck pattern.

**No change to the shared infrastructure containers themselves** —
Postgres, Redis, RabbitMQ, MinIO, and Nginx are all reused as-is; the
target architecture adds services that use them the same way every
existing service already does, not new infrastructure primitives.

## 3. Object storage generalization (only if a second use case appears)

MinIO's client code lives entirely inside `auth-service`
(`app/services/avatar_storage.py`) — `shared-lib` has no generic
object-storage abstraction. If a second service needs object storage
(e.g. media attachments on a future Business Object, or WhatsApp media),
extract a thin `sendlo_shared.storage` client at that point, following the
same "generalize on the second real use case, not speculatively" rule
this codebase already follows elsewhere (e.g. `sendlo_shared.period`'s
`resolve_period()` was promoted to shared-lib specifically to avoid
triplicated logic once three services needed it — the same threshold
applies here).

## 4. CI/CD

**Phase 0B (CI Foundation) added a test-gate**: `.github/workflows/ci.yml`
runs every service's existing `pytest` suite (plus `shared-lib`'s) against
real Postgres/Redis/RabbitMQ/MinIO on every PR and push to `main`, using
the project's own `docker-compose.yml` for infrastructure rather than
reimplementing it. It adds no lint/format/type-check stage, since none
existed in this codebase to reuse. Full audit and rationale:
`docs/ci-and-quality-gates.md`.

This closes the "no automated gate before merge" gap for tests
specifically. **Deployment automation is still entirely manual** —
nothing in Phase 0B builds/pushes images or deploys anything; that remains
a real gap and a reasonable next investment, independent of the
multi-channel platform work. See `12-observability.md` for how this
relates to the broader observability gap (Phase 0C, not yet started).

## 5. Secrets and configuration management

- Each service's config is env-file-driven (`BaseServiceSettings`), one
  `.env` per service, not committed (`.gitignore`'d — correctly, unlike
  the `secrets/` directory issue in `09-security-tenancy.md` §1).
- The `secrets/` directory's actual purpose is unclear from the code —
  neither file it holds (the Apple key, the Firebase service account) is
  referenced by path from any `.py`/`.yml`/`.env*` file found in this
  audit; `notification-service`'s `.env.example` instead expects the
  *content* of such files pasted into env vars
  (`APNS_AUTH_KEY_CONTENT`, `FCM_SERVICE_ACCOUNT_JSON`). Resolve this
  ambiguity — and the fact that both files are live in git right now —
  before adding any new secret-bearing integration; don't assume the
  `secrets/` directory pattern is the intended convention to extend.
- A dedicated secrets manager (Vault, cloud KMS, etc.) is not present
  today and is not required for the architecture in this document to
  work — the Credential Vault described in `07-integration-architecture.md`
  can start as an encrypted-column-in-Postgres design (reusing
  `EncryptedString`, exactly like every OAuth token already stored today)
  and graduate to a dedicated secrets manager later if operational needs
  justify it. Don't introduce new infrastructure speculatively.

## 6. Scaling notes (unchanged from today's documented plan)

The existing architecture doc's own stated threshold — "revisit
[splitting a schema into its own physical database] around the 100k+
creators mark, not before" — is not superseded by anything in this
document set. Nothing here changes the number of Postgres instances,
Redis instances, or RabbitMQ brokers required; new services add schemas
and queues to the existing shared infrastructure, not new infrastructure
of their own kind.
