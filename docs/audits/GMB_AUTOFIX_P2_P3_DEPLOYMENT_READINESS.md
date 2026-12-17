# GMB Auto-Fix P2/P3: Deployment Preparation and Readiness Audit

| | |
|---|---|
| **Date** | 2026-12-03 |
| **Audited revision** | `main` = `1e8b777a3efa31cc1b768de3b602908cf47a06fb` |
| **Mode** | Read-only. No deployment, migration, staging or production access, shared-database connection, backfill, role or credential change, environment edit, flag change, or Google, Meta or Razorpay call. Nothing committed, pushed or merged. `docs/WHATSAPP_BACKEND_COMPLETE_AUDIT.md` was not touched. |
| **Flags** | `GMB_FIX_ENABLED=false` and `GMB_SERVICES_FIX_ENABLED=false` (code defaults and `.env.example`; deployed values not checked) |
| **Sources** | Repository at `1e8b777` (compose files, Dockerfiles, CI, migrations, config, runbooks) and git history. Earlier read-only findings are labelled where used. |

**Evidence labels:**
- **[V]** verified in this audit from the repository or git;
- **[P]** from an earlier recorded read-only check, not re-verified (no access was authorised here);
- **[U]** unverified: needs separately authorised access.

---

## 0. Summary

1. **`main` is correct.** Remote `refs/heads/main` (`git ls-remote`) and `origin/main` both resolve to `1e8b777a3e…`. **[V]**
2. **Deploying `main` is not a GMB-only release.** The last recorded production revision is `219bdf8` (2026-11-03). That was **[P]**, observed 2026-11-23, and is now possibly stale. Between it and `1e8b777` are 25 commits:
   - account-deletion V1.1;
   - the GMB OAuth fix;
   - P1 and P2;
   - all six H1 commits;
   - all of P3.

   They carry **20 migrations in 11 services**, two new containers (`gmb-fix-worker`, `account-deletion-worker`) and a restructured Compose overlay. **[V]**
3. **The migration chains given in the brief are incomplete** if production is still at `219bdf8`'s heads:
   - GMB also needs `e4d1b6c3a5f8`, the parent of `f7c2a9d4e1b6`;
   - admin also needs `f8c2d6a1b4e9` → `b5d9e3a7c1f4` before `c9e2f4a7d815`. **[V]**
4. **The code is in a deployable shape with both flags off.** The specific evidence:
   - migrations are additive and run before code;
   - no container migrates on start;
   - API startup is fail-safe with flags off;
   - the fix worker runs only its retention sweeps;
   - no Google call is made.

   **But deployment is not ready**, for four reasons:
   - no hosted staging environment exists;
   - the real database state is unknown;
   - the H1 and V1.1 rollouts ship in the same artifact;
   - the CI result for `1e8b777` was not verifiable here.
5. **Activation is not ready.** Every activation blocker is open. None is resolved with evidence.

**Verdicts (§11):**
- staging deployment: **NOT READY**;
- production deployment: **NOT READY**;
- feature activation (either flag): **NOT READY**.

---

## 1. Git state

| Check | Result | Evidence |
|---|---|---|
| Remote `main` | `1e8b777a3efa31cc1b768de3b602908cf47a06fb` | **[V]** `git ls-remote origin main` |
| Remote-tracking `origin/main` | `1e8b777` | **[V]** `git rev-parse origin/main` |
| Local branch `main` | `5faaf80`, **11 behind** `origin/main` (stale; not updated) | **[V]** `git branch -vv` |
| Checked-out branch | `feature/gmb-autofix-p3-services` @ `1e8b777`, equal to origin | **[V]** |
| Working tree | Clean apart from untracked `docs/WHATSAPP_BACKEND_COMPLETE_AUDIT.md` (untouched) and this report | **[V]** |
| `219bdf8` is an ancestor of `1e8b777` | Yes. A fast-forward deploy is possible | **[V]** `git merge-base --is-ancestor` |
| CI result for `1e8b777` | **Not verified.** `gh` is not installed on this machine | **[U]**: check the GitHub Actions run for the push to `main` |
| CI migration tests | **Skipped in CI.** `ci.yml` never sets `SENDLO_TEST_MIGRATION_DB_URL`, so the migration tests skip. This covers trigger, guard and downgrade-refusal tests, including `test_gmb_fix_resolution_migration.py` and `test_gmb_fix_event_attribution_migration.py`. CI does run `alembic upgrade head` from an empty schema per service, which proves each chain is linear from base. | **[V]** |

**Deploy rule:** build images from the exact SHA `1e8b777a3e…`, never from a local `main` branch (local `main` is stale).

---

## 2. Release scope: what deploying `main` actually ships

Commits `219bdf8..1e8b777` (25 total) **[V]**:

| Workstream | Commits | Status in earlier records |
|---|---|---|
| Account deletion V1.1 | `6d09f71`, `70a3ebf`, `ef253f5` | Undeployed. Legal decisions D1 and D6 are open. `ACCOUNT_DELETION_ENABLED` must stay false. |
| GMB OAuth invalid-grant fix | `6d4cbfa` (merge `896747e`) | Undeployed |
| GMB Auto-Fix P1 | `368a76a` | Undeployed |
| GMB Auto-Fix P2 | `7f6dbad` (+ docs `5faaf80`) | Undeployed, flag off |
| H1 admin hard delete | `d235ba1`..`6d68ca3` (6) | Undeployed. "Deploy, backfill and staging not authorised." |
| GMB Auto-Fix P3 + M2 + M3 closure | `f1534d7`..`1e8b777` (11) | Undeployed, flags off |

Runtime surface changes **[V]**:
- **New containers:**
  - `gmb-fix-worker` (gmb image, P2);
  - `account-deletion-worker` (admin image, V1.1).
- **Compose overlay restructured:**
  - `docker-compose.override.yml` was renamed `docker-compose.dev.yml`, so it is no longer auto-loaded;
  - a new `docker-compose.prod.yml` requires `REDIS_PASSWORD`, `POSTGRES_PASSWORD`, `RABBITMQ_DEFAULT_USER` and `RABBITMQ_DEFAULT_PASS`.

  Earlier records **[P]** say the production host starts `docker-compose.yml` with the old override (all ports bound to 0.0.0.0) and runs Redis without auth.
- **Nginx:** config unchanged since `219bdf8` (README only). No Nginx reload is needed.
- **New backup and restore scripts:** `infra/backup/backup.sh` and `restore.sh`.

**Consequence.** The GMB and admin images cannot be isolated from H1 and V1.1:
- both images embed the new `shared-lib`, which carries the H1 restriction primitives;
- admin-service at `1e8b777` *replaces* the old hard delete with the H1 saga;
- the GMB migration chain passes through the V1.1 migration `e4d1b6c3a5f8`.

So the release must follow the **H1 rollout procedure** (`docs/operations/runbook.md` §5.1, "Rollout procedure (H1)"), with the GMB steps placed inside it (§4 below). It also needs a decision on the Compose overlay transition (blocker **D3**). A GMB-and-admin-only release would need a separate release branch. That is an owner decision, not assessed here.

---

## 3. Deployment architecture overview

```
                         Internet
                            │  (only Nginx publishes host ports under docker-compose.prod.yml)
                         ┌──▼──┐
                         │nginx│  /api/v1/gmb → gmb-service   /api/v1/admin → admin-service
                         └──┬──┘  /api/v1/internal/* → NO location (internal only)
          sendlo-network    │
 ┌───────────────┬──────────┼─────────────────────────────┬────────────────────────┐
 │ admin-service │◄─────────┘                             │ gmb-service (API)      │
 │ (API)         │── HTTP + ADMIN_SERVICE_CREDENTIAL ────►│  /internal/gmb/fixes/… │
 │               │   + X-Admin-User-ID (GMB_SERVICE_URL)  │  /gmb/… owner routes   │
 └───────┬───────┘                                        └──────────┬─────────────┘
 ┌───────▼────────────────┐   same gmb image, different `command:` ──┤
 │ account-deletion-worker│   gmb-review-sync-worker  gmb-profile-retention-worker
 │ (admin image, NEW)     │   gmb-reply-automation-worker  gmb-post-retention-worker
 └────────────────────────┘   gmb-post-schedule-worker  gmb-post-series-worker
                              gmb-audit-worker  gmb-location-photo-worker
                              gmb-fix-worker (NEW: the ONLY Google writer for fixes)
        │                                   │                       │
  ┌─────▼─────┐   ┌────────┐   ┌──────────┐ │  ┌──────────────┐     ▼
  │ Postgres  │   │ Redis  │   │ RabbitMQ │ │  │ review-svc   │  Google OAuth /
  │ 1 DB,     │   │ ent.   │   │ (fix     │ │  │ (AI provider │  Business Profile APIs
  │ schema per│   │ cache, │   │ worker   │ │  │  config if   │  (only when flags on)
  │ service,  │   │ locks, │   │ unused)  │ │  │  remote AI)  │
  │ role      │   │ limits │   └──────────┘ │  └──────────────┘
  │ `sendlo`  │   └────────┘                │
  │ superuser │                    auth-service (restriction snapshot, when H1 enforcement on)
  └───────────┘
```

Facts **[V]**:
- **Host and project:** one Compose project, `sendlo`.
- **Images:** every service with `build:` gets its own image, built with `backend/` as the context.
- **Shared GMB environment:** all 10 GMB containers share `gmb-service/.env`, so the flags and resource-key secrets are identical across them. Settings are read once per process, so any change needs a restart.
- **Startup dependencies:**
  - `x-service-defaults` makes every service wait for healthy `postgres`, `redis` and `rabbitmq`;
  - auth-service also waits for `minio`;
  - there is **no** `depends_on` between application services.

  Ordering between applications is therefore entirely manual.
- **Migrations:** never automatic. No Dockerfile, entrypoint or `app/main.py` runs Alembic (`runbook.md` §2; `ci.yml` line 301).
- **Database:**
  - one database, `sendlo`, with one schema per service;
  - `infra/postgres/init-schemas.sql` creates schemas only, never roles;
  - every service connects as `sendlo`, the image's `POSTGRES_USER`, which is a superuser and owns every table (M1).
- **Admin-to-GMB trust:** gmb-service trusts any caller presenting `ADMIN_SERVICE_CREDENTIAL`. That value is the same in every service. The administrator identity is the bare `X-Admin-User-ID` header (M2).
- **gmb-fix-worker behaviour:**
  - it uses Postgres and Redis only (no RabbitMQ);
  - with `GMB_FIX_ENABLED=false`, each pass runs only `sweep()`: proposal expiry, content clearing at 30 days or less, metadata deletion at 12 months, and dead-lease recovery;
  - it then returns, with no Google call (`gmb_fix_worker.py:60-66`).
- **Health checks:**
  - **APIs:** Docker runs `curl -fsS localhost:8000/health`. `/health` is **always HTTP 200, even when degraded**, so container health never reflects a degraded dependency. Read `data.status` in the body.
  - **Workers:** Docker checks that `/tmp/worker_healthy` is less than 60 s old (liveness only).
  - **`/health` does not check the schema version.** Code running ahead of its migrations shows up only as runtime errors in the logs.
- **Startup guard (M2.1):** with either flag on and an invalid or missing resource-key config, the gmb **API refuses to start**. The fix worker logs CRITICAL, keeps reconciling and claims nothing. With both flags off, nothing is checked (`resource_key.py:243-248`).

---

## 4. Service deployment order

The order follows the H1 runbook. GMB-specific constraints are marked **[GMB]**. Every step is separately approved, and the release can stop safely after any step.

| # | Step | Notes |
|---|---|---|
| 0 | **Freeze.** No manual admin hard delete (`POST /admin/users/{id}/hard-delete`) until step 10 passes. `ACCOUNT_DELETION_ENABLED=false`, `GMB_FIX_ENABLED=false`, `GMB_SERVICES_FIX_ENABLED=false`. No flag changes during the release. | H1 runbook step 0. The old 6-step hard delete stays live until admin-service is replaced. |
| 1 | **Verify the real state** (authorised access): deployed SHA, image IDs and `alembic current` for every service (§7.1). | Never assume `219bdf8`. |
| 2 | **Backup and tag.** Verified Postgres backup. Tag every current image as the rollback target (§8). | |
| 3 | **Build** all images from `1e8b777a3e…`. No containers are recreated yet. | Migrations must run from the **new** image. |
| 4 | **Migrations**, from the new images (§7). Old code ignores every new table and column. | **[GMB]** The GMB chain must complete, through `a7e2c9d4b3f1`, before any new GMB container starts. |
| 5 | **auth-service** code. | H1 step 2 |
| 6 | **Gated services:** automation, instagram, notification, review, whatsapp, **gmb**, payment. Enforcement settings and probes follow the H1 runbook; enabling enforcement is an H1 decision with its own approval. | H1 step 3. **[GMB]** Order within GMB is below. |
| 6a | **[GMB]** `gmb-service` API first. Confirm `/gmb/health` reports `data.status: healthy` and the logs are clean. | With both flags off the API needs no resource-key secret. |
| 6b | **[GMB]** Existing GMB workers: review-sync, profile-retention, reply-automation, post-retention, post-schedule, post-series, audit, location-photo. | They query tables directly, so the schema must already be migrated. |
| 6c | **[GMB]** `gmb-fix-worker` (new) **last**. Expect `gmb_fix_worker.started` with `enabled: false` and no `resource_key_config_invalid` line. | Flags off: sweeps only, no Google call. |
| 7 | usage-service; webhook-service and analytics-service reachable from admin with the shared credential. | H1 step 4 |
| 8 | Re-probe the seven gated services. | H1 step 5 |
| 9 | **admin-service last:** API, then `account-deletion-worker` (new). | H1 step 6. **[GMB]** This makes the `/api/v1/admin/gmb/*` proxy routes live. They need the gmb-service from step 6a. |
| 10 | Smoke checks (§6 / §7.4). The hard-delete freeze stays until staging sign-off. | |

**Never in this release:**
- turning on `GMB_FIX_ENABLED` or `GMB_SERVICES_FIX_ENABLED` (P2.10 and P3.10 are separate release gates);
- turning on `ACCOUNT_DELETION_ENABLED`;
- running the H1 backfill.

---

## 5. Environment variable and secret checklist

Never commit values. Staging and production must use **different** secrets.

### 5.1 `gmb-service/.env` (shared by the API and all 10 GMB workers)

| Variable | Needed at deploy (flags off) | Needed before activation | Notes |
|---|---|---|---|
| `GMB_FIX_ENABLED` | **Set explicitly to `false`** | Owner approval (P2.10) | Default false. A restart applies any change. |
| `GMB_SERVICES_FIX_ENABLED` | **Set explicitly to `false`** | Owner approval (P3.10). Execution needs both flags. | Independent of the other flag |
| `GMB_FIX_RESOURCE_KEY_SECRETS` | Not required. **Recommended: leave empty** until activation. | **Required:** `v1:<urlsafe-b64 ≥32 random bytes>`, a dedicated secret (never `TOKEN_ENCRYPTION_KEY`), identical in every GMB container | Two-phase rotation. Never retire a version listed in `key_versions_in_use`, or the worker claims nothing. |
| `GMB_FIX_RESOURCE_KEY_CURRENT` | Not required | **Required**, e.g. `v1` | Must name a version in `_SECRETS` |
| `GMB_FIX_AI_PROVIDER` | `template` (default) | `remote` needs the review-service provider config and a `GMB_*_API_KEY` | `none` disables AI |
| `GMB_FIX_PROPOSALS_PER_LOCATION_PER_MONTH` | 20 (D6) | | |
| `GMB_FIX_CONTENT_RETENTION_DAYS` / `_METADATA_RETENTION_DAYS` | 30 / 365 (D4; the code caps them at these maxima) | Privacy decision (§10) | Sweeps run with flags off |
| `GMB_FIX_PROPOSAL_MAX_AGE_DAYS`, `_MAX_ATTEMPTS`, `_EDITS_PER_MINUTE_PER_LOCATION`, `_POLL_INTERVAL_SECONDS`, `_BATCH_SIZE`, `_CLAIM_TTL_SECONDS`, `_GENERATION_TIMEOUT_SECONDS`, `_PENDING_RECHECK_DAYS`, `_CREATE_RATE_LIMIT_PER_MINUTE`, `_AI_*` | Defaults acceptable | | Validated ranges in `config.py:719-764` |
| `ADMIN_SERVICE_CREDENTIAL` | **Must equal admin-service's value** | M2 binding (§10) | Shared by all services today |
| `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED`, `_AUTH_URL`, `_REFRESH_SECONDS`, `_MAX_STALENESS_SECONDS` | Per the H1 runbook | | H1 |
| `DATABASE_URL`, `REDIS_URL`, `RABBITMQ_URL` | Existing. Must match the root `.env` credentials if `docker-compose.prod.yml` is adopted. | | Redis holds the `entitlement:{user_id}` cache that P2 reads; that read **fails closed** when unavailable. |
| `TOKEN_ENCRYPTION_KEY`, `GMB_CLIENT_ID`, `GMB_CLIENT_SECRET`, `GMB_REDIRECT_URI`, `GMB_OAUTH_*`, `GMB_CONNECT_*_REDIRECT_URL`, `JWT_*`, `REVIEW_SERVICE_URL`, `MINIO_*` | Existing, unchanged | Consent-screen publication (§10) | |

### 5.2 `admin-service/.env` (API and `account-deletion-worker`)

| Variable | Notes |
|---|---|
| `GMB_SERVICE_URL` | `http://gmb-service:8000` (default). Used by the deletion saga and the new `/api/v1/admin/gmb/*` proxy. |
| `WEBHOOK_SERVICE_URL` | New (V1.1.3) |
| `ADMIN_SERVICE_CREDENTIAL` | Must equal the value in gmb, webhook, analytics, review and usage (and every gated service) |
| `ACCOUNT_DELETION_WORKER_*`, `ACCOUNT_DELETION_RETRY_*`, `ACCOUNT_DELETION_MAX_ATTEMPTS`, `_OVERDUE_GRACE_SECONDS`, `_STUCK_AFTER_SECONDS`, `_HEARTBEAT_STALE_SECONDS` | New. The `.env.example` defaults are acceptable. |

### 5.3 Root `.env` (Compose interpolation)

| Variable | Notes |
|---|---|
| `MINIO_ROOT_PASSWORD` | Required by the base file |
| `REDIS_PASSWORD`, `POSTGRES_PASSWORD`, `RABBITMQ_DEFAULT_USER`, `RABBITMQ_DEFAULT_PASS` | Required **only if** `docker-compose.prod.yml` is used. **Existing volumes ignore the Postgres and RabbitMQ values.** Changing real passwords needs `ALTER ROLE` / `rabbitmqctl` in a maintenance window, in step with every service `.env` (blocker D3). |
| `COMPOSE_FILE` | **Must not be set** on staging or production |

### 5.4 Migration-process environment

`SENDLO_ALLOW_DESTRUCTIVE_DOWNGRADE` **must not be set** in any deployment or migration shell. It is the only switch that lets downgrades of `4bb17dfc6184`, `d8a3f5c2e917` and `a7e2c9d4b3f1` run.

### 5.5 Secrets hygiene (pre-existing, not changed by this release)

`secrets/` contains committed credential material (two Apple `.p8` keys and a Firebase admin SDK JSON). AGENTS.md §12 records this. It is unrelated to GMB but relevant to the M2 credential discussion.

---

## 6. Migration execution plan

### 6.1 Chains required by `1e8b777`, assuming production is still at `219bdf8`'s heads **[V]** for the code, **[U]** for the database

| Service | Head at `219bdf8` | Upgrade path to `1e8b777` head |
|---|---|---|
| **gmb-service** | `d8b3f1a6c2e4` | `d8b3f1a6c2e4` → **`e4d1b6c3a5f8`** (V1.1 restriction snapshot) → `f7c2a9d4e1b6` (P2 fixes) → `4bb17dfc6184` (M2.2 resource keys) → `d8a3f5c2e917` (M2.5 resolutions and triggers) → `a7e2c9d4b3f1` (gate attribution) |
| **admin-service** | `e2b6a4d91f73` | `e2b6a4d91f73` → **`f8c2d6a1b4e9`** (deletion review permission) → **`b5d9e3a7c1f4`** (deletion worker) → `c9e2f4a7d815` (fix-resolution permissions) |
| auth-service | `7527306e842a` | → `d1f4a7c9e2b6` → `e3a9c5b1d7f2` → `f4b8d2c6a1e9` |
| payment-service | `a4c8e1f9d372` | → `b3e7d1c9a4f2` |
| usage-service | `a1f4c8e2b6d3` | → `c7d2e9f4a1b3` |
| notification-service | `c3d8f6a1b524` | → `e6f3d8e5c7b1` → `a7c3e9f1d2b5` |
| analytics-service | `a0e1c9f3b2d4` | → `c4f1a8e2d6b9` |
| automation-service | `d3a6f8c2b715` | → `e2b8d4a1c3f6` |
| instagram-service | `e8f2a4c6b910` | → `e3c9a5b2d4f7` |
| review-service | `b5d8f2a91c47` | → `e1a7c3f9b2d5` |
| whatsapp-service | `b7c4a1e8f2d9` | → `e5e2c7d4b6a9`. Earlier records **[P]** say the production `whatsapp` schema **does not exist**, so this service's whole chain would run from base. Decide separately. |
| webhook-service | `b7f2a5c8e913` | No change |

Each service has exactly one head at both revisions **[V]**.

**The brief's chains are therefore partial.** `f7c2a9d4e1b6` cannot apply without `e4d1b6c3a5f8`, and `c9e2f4a7d815` cannot apply without `f8c2d6a1b4e9` and `b5d9e3a7c1f4`. The real starting revisions must come from the database; **no production or staging migration version is assumed here.**

### 6.2 Procedure (per environment, under separate approval)

1. Read the state (authorised access, read-only), **for every service**:
   ```
   docker compose -f docker-compose.yml -f <overlay> exec <svc> alembic current
   ```
   Record the result. Stop if it differs from the expected start in §6.1, or shows more than one head, or an unknown revision.
2. Take a verified backup (`infra/backup/backup.sh` records the Alembic heads and image IDs), and check that the restore works.
3. From the **new** image, show the plan without applying it:
   ```
   docker compose ... run --rm --no-deps <svc> alembic history -r current:head
   alembic upgrade <start>:<target> --sql
   ```
4. Apply, from the new image, with an explicit target rather than `head`:
   ```
   docker compose ... run --rm --no-deps gmb-service alembic upgrade a7e2c9d4b3f1
   docker compose ... run --rm --no-deps admin-service alembic upgrade c9e2f4a7d815
   ```
   Do the same for the other services, to the heads in §6.1, in the order auth, payment, usage, notification, analytics, automation, instagram, review, (whatsapp), gmb, admin.
5. Re-check `alembic current` and confirm the objects exist. For GMB:
   - tables `gmb.account_restriction_snapshot`, `gmb_audit_fixes`, `gmb_audit_fix_events`, `gmb_audit_fix_resolutions`;
   - column `gmb_audit_fix_events.related_fix_id`;
   - index `uq_gmb_audit_fixes_executing_resource`;
   - the M2.5 triggers.

   For admin: the permission codes `gmb.fix_resolutions.read` and `.resolve`, with **zero** `role_permissions` rows.

Properties **[V]**:
- **Atomic per command.** Each `upgrade` command runs in **one transaction**: `env.py` uses a single `context.begin_transaction()`, Postgres DDL is transactional, and `transaction_per_migration` is not set. A failure leaves the schema at its starting revision.
- **Brief locks.** The GMB fix tables are new and empty (fixes were never deployed), so the column, CHECK and index work in `4bb17dfc6184` and `a7e2c9d4b3f1` takes only brief locks. `b5d9e3a7c1f4` alters the existing `admin.deletion_operations` and `deletion_operation_steps`; their size in production is **[U]**.
- **Role privileges.** `d8a3f5c2e917` creates PL/pgSQL functions and triggers. That needs the table owner or a superuser; today the app role is both. If M1 separates the roles first, run the migrations as the owner or migration role.
- **Old code is compatible with the new schema.** All new objects are new tables, nullable columns, new indexes, triggers on the new fix tables, and permission rows. Code at `219bdf8` never reads them. The fix FK to `gmb_locations` is `ON DELETE CASCADE`, and the triggers block only *protected* fixes, which cannot exist while flags are off. So migrating first, then deploying code, is safe. So is stopping after the migrations.

---

## 7. Checklists

### 7.1 Pre-deployment checklist

- [ ] Owner approves the **release scope** (full `main` incl. H1 + V1.1 + OAuth fix + P1–P3) or orders a separate release branch (D1).
- [ ] Owner approves the **Compose overlay transition** for the target host (D3): `docker-compose.prod.yml` vs the current override-based start, and the Redis password and credential plan.
- [ ] CI for the `main` push of `1e8b777` is **green** (GitHub Actions; not verifiable here).
- [ ] Migration test suites run green on a **disposable** database with `SENDLO_TEST_MIGRATION_DB_URL`, from `1e8b777` (CI skips them).
- [ ] Authorised read-only check of the target: deployed SHA, image IDs, `alembic current` for all 12 services, `whatsapp` schema present or absent, Compose files in use.
- [ ] Verified backup, plus a restore check. Current images tagged as rollback targets.
- [ ] `gmb-service/.env`: both flags present and `false`; resource-key secrets empty; `ADMIN_SERVICE_CREDENTIAL` equal everywhere.
- [ ] `admin-service/.env`: `GMB_SERVICE_URL` and `WEBHOOK_SERVICE_URL` present.
- [ ] `ACCOUNT_DELETION_ENABLED=false` on auth-service. Hard-delete freeze announced.
- [ ] `SENDLO_ALLOW_DESTRUCTIVE_DOWNGRADE` unset in every shell. `COMPOSE_FILE` unset on the host.
- [ ] Named operator to watch the logs (there are no metrics or alerts).
- [ ] Maintenance window agreed (the auth and admin migrations touch existing tables).

### 7.2 Staging validation checklist (flags OFF)

The prerequisite is a **hosted staging environment**, which **does not exist** (`ACCOUNT_DELETION_PRODUCTION_READINESS.md` line 242: "Hosted staging environment | does not exist | BLOCKED"; also `ACCOUNT_DELETION_FINAL_READINESS_AUDIT_2026-11-07.md`; no newer evidence). Staging also needs:
- fresh secrets;
- `docker-compose.prod.yml`;
- test-mode provider credentials;
- a Sendlo-owned test Google Business Profile.

1. **Migrations.** Run them per §6.2 from a database copy at the production starting revisions. Do this at least once from a restored production-shaped backup, so the upgrade path is proven on real data.
2. **Health.** All containers are `healthy`. `GET /gmb/health` and `/admin-service/health` show `data.status: healthy`; read the body, not the HTTP code.
3. **Fix worker.** `gmb-fix-worker` logs `gmb_fix_worker.started` with `enabled:false`, then passes and sleeps every `GMB_FIX_POLL_INTERVAL_SECONDS`. There are no `gmb_fix.*` errors and **no outbound Google traffic from the fix worker**.
4. **Owner fix routes (flags off).** P2 create returns `409 FIX_DISABLED`. The services options, create and approve routes return `409 SERVICES_FIX_DISABLED`.
5. **Admin.** `GET /api/v1/admin/gmb/fix-resolutions?state=unresolved`:
   - as SUPER_ADMIN → 200 with an empty list;
   - as a role without `gmb.fix_resolutions.read` → 403.

   An admin-service audit-log entry exists where it is expected.
6. **Internal route.** `/api/v1/internal/gmb/…` is unreachable through Nginx (404) and returns 401 without the credential from inside the network.
7. **Triggers on staging data** (synthetic rows, staging database only): an UPDATE or DELETE on `gmb_audit_fix_resolutions` is refused, and so is a pre-resolved INSERT.
8. **Existing GMB features (regression).** OAuth connect and reconnect, location discovery, review sync, scheduled posts, audits, photo upload. Expect `invalid_grant` handling from the OAuth fix: no 502 "unexpected response shape".
9. **H1 and V1.1** per their own runbooks: probes return `enabled/ready`, and the hard-delete preflight refuses while any probe fails. These are their own sign-offs.
10. **Rollback rehearsal** (§8) on staging, with the schema left at the new heads.
11. Record the evidence (logs, query outputs, SHAs) in a staging sign-off.

**Flags-on staging (P2.10 / P3.10)** is a later, separately authorised gate. It covers the owner reconnect, one live run on the test profile, the explicit `hasPendingEdits` validation, and the `gmb-services-fix-staging-runbook.md` §8 log-watch. It needs §10 activation blockers resolved first.

### 7.3 Production deployment checklist

- [ ] Staging sign-off for **this exact SHA**, covering §7.2 items 1–11.
- [ ] Every item in §7.1, for production.
- [ ] Hard-delete freeze in force. All three feature flags false.
- [ ] Backup taken **in the same window**, its location recorded, rollback images tagged.
- [ ] Migrations per §6.2. Stop at the first failure (atomic per service; nothing half-applied).
- [ ] Services in the order of §4, checking health and logs after each.
- [ ] Post-deploy: run §7.2 items 2–8 against production with real owner accounts. No flag changes.
- [ ] Watch logs for 24 h. Specific watch points:
  - `gmb_fix.*` errors;
  - `Traceback`;
  - admin `account-deletion-worker` heartbeat (`GET /api/v1/admin/deletion-requests/health`);
  - Redis and DB connection errors.
- [ ] Record the deployed SHA, image IDs and `alembic current` values in a production change record. Keep the freeze until H1's own sign-off.

### 7.4 Smoke checks after each service step

- `/<svc>/health` → `data.status: healthy`.
- `docker compose ps` shows the expected containers, including the new `gmb-fix-worker` and `account-deletion-worker`.
- No `Traceback`, `UndefinedTable`, `UndefinedColumn` or `resource_key_config_invalid` in the logs.

---

## 8. Code-only rollback procedure

Principle: **roll back code, never the schema.** The GMB migrations are forward-only by design. Their downgrades are refused, or they destroy data (§9).

1. **Before deploying**, tag every currently running image, for example `docker image tag sendlo-gmb-service sendlo-gmb-service:pre-1e8b777`, and the same for every service. Record the image IDs. Do not rely on rebuilding `219bdf8` later: its tree and the host's `.env` must be known.
2. **Keep both GMB flags `false`** throughout. A rollback is never a reason to change a flag.
3. **Order: the reverse of §4.**
   - **admin-service** (API and `account-deletion-worker`) first. Rolling admin back reinstates the **old 6-step hard delete**, so **re-freeze hard deletes first**. Stop and remove `account-deletion-worker`: it does not exist in the old Compose file, and it would otherwise run on as an orphan with the new image.
   - **gmb-fix-worker:** stop and remove it (`docker compose stop gmb-fix-worker` / `rm`). It does not exist at `219bdf8`. Left running on the new image, it keeps sweeping, which is harmless but not a clean rollback.
   - The other GMB workers, then the gmb-service API, then the remaining gated services, then auth-service last. The H1 runbook rollback notes apply: restore old auth code **before** any auth migration downgrade, and expect the hard delete to fail closed whenever a gated service's probe is missing.
4. **Recreate the services from the tagged images,** using the Compose files that match them. If Compose files are swapped, run `docker compose up -d --remove-orphans` only after confirming which containers it will remove.
5. **Leave the schema at the new heads.** Old code ignores every new object (§6.2).
6. **Verify:** health, logs, `alembic current` unchanged, and that no new GMB container is still running.
7. **If any fix rows exist** (impossible while flags were off, so confirm with a count), do not delete or edit them. Escalate.

---

## 9. Database migration recovery considerations

| Migration | Downgrade behaviour **[V]** | Recovery guidance |
|---|---|---|
| gmb `a7e2c9d4b3f1` | **Refused** unless `SENDLO_ALLOW_DESTRUCTIVE_DOWNGRADE=a7e2c9d4b3f1`. Drops `related_fix_id`, which destroys gate attribution. | Never. Roll back code; earlier code ignores the column. |
| gmb `d8a3f5c2e917` | **Refused** unless explicitly allowed. Drops the resolution history and every protection trigger. | Never in an environment where fixes have run. Roll back code. |
| gmb `4bb17dfc6184` | **Refused** unless explicitly allowed. Drops the resource-key and `manual_*` columns and constraints. | Never once a flag has been on. |
| gmb `f7c2a9d4e1b6` | **Not guarded.** Drops `gmb_audit_fixes` and `gmb_audit_fix_events`. | It can only be reached after the three guarded downgrades above. Treat it as destructive. |
| gmb `e4d1b6c3a5f8` | Not guarded. Drops `gmb.account_restriction_snapshot`. | V1.1 / H1 dependency: never while their code is deployed. |
| admin `c9e2f4a7d815` | Deletes both permission codes **and any grants** of them. | Only if no role was granted them. Grants are lost. |
| admin `b5d9e3a7c1f4` | Drops the worker heartbeat table and the claim and attempt columns. | Destroys deletion-worker state. Never while `account-deletion-worker` code is deployed. |
| admin `f8c2d6a1b4e9` | Removes a permission. | Low risk; same grant caveat. |
| Other services' snapshot and `purged_subjects` migrations | Drop their new tables | H1 runbook: downgrade only after the previous code is back. |

Further considerations:
- **Partial failure.** A failing `alembic upgrade` rolls back that service's whole run, so the version stays at the start. Re-run it after fixing the cause. Services already migrated stay migrated, and that is safe because old code ignores new objects.
- **Migrated, but code not deployed.** This state is safe to hold indefinitely.
- **Data loss on restore.** A backup restore is the only full undo. It loses every write since the backup, across **all** schemas (one database). Treat it as a last resort for corruption, never as a rollback tool. The restore drill passed on 2026-11-07 **[P]**.
- **Superuser bypass (M1).** Until M1 is fixed, anyone holding the app credential can disable the M2.5 triggers or set `session_replication_role = replica`. Recovery never uses those paths: `gmb-services-fix-staging-runbook.md` §7 forbids them.
- **Retention sweeps** run in every flag state. After activation, a long flags-off period can clear the content of `UNKNOWN` fixes, which then end `outcome_unverifiable_content_expired`. That is expected and fail-safe (runbook §2).

---

## 10. Outstanding blocker register

Classification:
- **Deployment blocker:** must be cleared before deploying `1e8b777`, with flags off.
- **Activation blocker:** must be cleared before either GMB flag is turned on in that environment.
- **Operational recommendation:** should be done; it does not gate.

None of these is resolved. No evidence of resolution was found.

| ID | Item | Class | Evidence and current state | What clears it |
|---|---|---|---|---|
| **D1** | Release scope: `main` carries H1, V1.1, the OAuth fix and P1–P3 (§2) | **Deployment blocker** | **[V]** git range. H1 deploy "not authorised" **[P]**. | Owner approves the full-release plan (§4) and the H1 rollout, or a separate release branch |
| **D2** | Real database migration state unknown, in staging and production | **Deployment blocker** | **[U]** | Authorised `alembic current` for all services (§6.2 step 1) |
| **D3** | Compose overlay transition. The host earlier ran with the auto-loaded override, no Redis auth and default Postgres and RabbitMQ credentials **[P]**. `main` renames the override and adds `docker-compose.prod.yml`, which needs `REDIS_PASSWORD` etc. | **Deployment blocker** | **[V]** repo / **[P]** host | Owner decision and a change plan: overlay choice, credential rotation in step with every `.env`, maintenance window |
| **D4** | No hosted staging environment | **Deployment blocker** (staging; production by extension) | Documented as absent (2026-11-07). No later evidence. | Provision staging (`prod.yml`, fresh secrets, test-mode providers, a test GBP) |
| **D5** | CI result for `1e8b777` unverified; migration and trigger tests skip in CI | **Deployment blocker** (CI green) + **Operational recommendation** (migration DB in CI) | **[V]** `ci.yml`; **[U]** run status | A green Actions run. Optionally add a disposable `SENDLO_TEST_MIGRATION_DB_URL` service to CI. |
| **M1** | Application DB role separation. Every service uses superuser `sendlo`, which owns all tables, so the M2.5 triggers stop ordinary SQL but not a credential holder. | **Activation blocker** | **[V]** `d8a3f5c2e917` docstring, `init-schemas.sql` (no roles). Not changed by this deploy. With flags off no protected row can exist, so the deploy does not depend on it. **Note:** earlier records call it a "deployment prerequisite". This audit reclassifies it as an activation blocker for the owner to confirm. | Non-superuser app role (no ownership, TRIGGER or DDL), a separate migration role, credentials rotated, evidence recorded |
| **M2** | Admin identity binding. gmb trusts `X-Admin-User-ID` from any holder of the shared `ADMIN_SERVICE_CREDENTIAL`, so the two-person rule proves only two different ids. | **Activation blocker** | **[V]** `deps.py:393`, runbook §3.3 trust model. The resolution routes go live at deploy but act only on W5 fixes. W5 needs `google_request_started_at IS NOT NULL`, which cannot occur with flags off. | An admin-only credential, or a signed admin identity assertion verified by gmb |
| **PR** | Privacy and retention: resolution history and protected fixes kept **indefinitely**; legal D1 retention period open; HMAC resource key stored under D4 | **Activation blocker** | **[V]** runbook §3.3 "legal/privacy decision is pending", `admin_purge_service.py:66` | Owner/legal decision, recorded, plus any code change it implies |
| **P3.10** | Google `hasPendingEdits` behaviour. If Google omits a false value, the post-resolution gate never clears. Strict read-back is unproven against real Google. | **Activation blocker** (services, and the P2 post-resolution gate) | **[V]** runbook §3.3 "Open question (P3.10)". No live validation performed. | Separately authorised read-only validation on the Sendlo test profile, with results recorded |
| **OA** | OAuth seven-day refresh-token expiry. The code fix `6d4cbfa` **ships in this release**. Consent-screen publishing status is **unverified** (owner, Google Console). | **Activation blocker** (P2.10 depends on it); also **Operational recommendation** for current production GMB, whose tokens die weekly regardless | **[P]** 2026-11-22 root cause | Owner publishes the OAuth app (Console evidence), then a reconnect survives 7 days |
| **MON** | No metrics or alerts for fixes; `/health` is always 200; worker checks are liveness only | **Activation blocker** (runbook §8 requires a named watcher); **Operational recommendation** for the deploy itself | **[V]** runbooks, `app_factory.py` | Alerts on `data.status`, container health, and the `gmb_fix.*` error and critical events, at minimum `claims_refused`, `reconcile_crashed`, `reconcile_defer_failed`, `manual_resolution_required`, `readback_mismatch`, `outcome_unverifiable` |
| **TP** | Two-person manual-resolution procedure | **Activation blocker** | **[V]** Procedure in runbook §3.3; permissions default to SUPER_ADMIN only. **[U]** At least two SUPER_ADMINs exist; admin-panel UI exists (the admin frontend is not in this repo). | Two named, trained resolvers; UI or documented API use; tie-in with the admin audit log; escalation owner named |
| **H1** | Admin hard-delete saga ships in this artifact | **Deployment blocker** (via D1: its rollout procedure and freeze must be approved) | **[P]** "deploy/backfill/staging not authorised"; Medium finding open (propagation wait vs max_staleness); backfill not run | Owner approval of the H1 rollout; staging sign-off before lifting the freeze |
| **P2.10** | P2 release step: deploy, owner reconnect, one live run on the test profile, flag on | **Activation blocker** | **[P]** needs separate approval | Separate authorisation after OA, MON, M1, M2 and PR |
| **AD** | Account-deletion dependencies. V1.1 code ships here: legal D1/D6 open, `review-service:customer-data` BLOCKED; findings F2 (deletion report miscounts services fixes), F3 and F4 open. | **Deployment blocker** for V1.1's own production prerequisites (via D1/D3); **Activation blocker** for `ACCOUNT_DELETION_ENABLED`; F2–F4 are **Operational recommendations** | **[P]** / **[V]** runbook §6 | V1.1 readiness sign-off; keep `ACCOUNT_DELETION_ENABLED=false`; fix or accept F2–F4 |
| **OR1** | Docker health hides degraded dependencies | **Operational recommendation** | **[V]** | Alert on the body's `data.status` |
| **OR2** | Committed credential material in `secrets/` | **Operational recommendation** (pre-existing) | **[V]** AGENTS.md §12 | Rotate and remove; separate decision |
| **OR3** | Local `main` branch stale at `5faaf80` | **Operational recommendation** | **[V]** | Build from the SHA; update local `main` when convenient (no push) |

---

## 11. Readiness verdicts

| Scope | Verdict | Reason |
|---|---|---|
| **Code artifact `1e8b777` with both flags off** | **Deployable in principle** | Migrations are additive and ordered; old code tolerates the new schema; no automatic migrations; flags-off startup needs no new secret; the fix worker makes no Google call; destructive downgrades are guarded. |
| **Staging deployment** | **NOT READY** | D1 (scope and H1 approval), D2 (state unknown), D3 (overlay and credentials), D4 (**no staging environment exists**), D5 (CI unverified). |
| **Production deployment** | **NOT READY** | Every staging blocker, plus no staging sign-off for this SHA. Production must not be the first environment to run these 20 migrations. |
| **Activation (`GMB_FIX_ENABLED` / `GMB_SERVICES_FIX_ENABLED`) in any environment** | **NOT READY** | M1, M2, PR, P3.10, OA, MON, TP and P2.10 are all open. Both flags must stay `false`. |

**Next decisions needed from the owner**, in order:
1. Release scope: full `main` vs a release branch (D1, H1).
2. The Compose overlay and credential plan for the target host (D3).
3. Provisioning a hosted staging environment (D4).
4. Authorised read-only access to read real migration state (D2).

Activation blockers are tracked separately and do not gate a flags-off deployment.

*This audit changed nothing outside this report file (untracked, uncommitted).*
