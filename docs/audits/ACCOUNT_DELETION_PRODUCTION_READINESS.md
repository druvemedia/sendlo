# Sendlo V1.1 — Production Readiness Remediation & Release Certification

> **Date:** 2026-11-07 · **HEAD:** `70a3ebf` on `main` (= `origin/main`) · remediation below is
> **uncommitted** in the working tree. **No production system was accessed, changed, migrated,
> restarted or deployed.** Both production feature flags (`ACCOUNT_DELETION_ENABLED`,
> `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED`) are OFF in every committed default and every local
> `.env`; they were turned on **only** inside an isolated local staging copy (§8). No secret value
> appears in this document.
>
> Statuses: **PASS** verified with evidence · **FAIL** verified failure · **BLOCKED** needs access,
> approval or an external dependency · **NOT TESTED** not executed · **NOT APPLICABLE** justified.
>
> "Staging" below means an **isolated staging-like Compose project on the release engineer's
> machine** (`sendlo-stg`, production overlay, fresh random secrets, synthetic data, Linux
> containers). It is **not** a hosted staging environment, which does not exist yet.

---

## 1. Executive summary

V1.1 is **technically ready to move to a real staging environment**, and the codebase now contains
the configuration needed to remove the production security blockers. It is **not authorised for
production deployment** and **not ready for public launch**: production infrastructure has not been
remediated (requires your approval and host access), real CI on GitHub was not observable, legal
and product decisions are open, both frontends are missing, and pager routing is untested.

Remediation in this round found and fixed **five real defects**:

| # | Defect | Severity | Fix | Evidence |
|---|---|---|---|---|
| 1 | Production auto-loaded `docker-compose.override.yml`, publishing Postgres, Redis, RabbitMQ (+ management), MinIO and every API port; Redis had no password; base file hard-codes Postgres/RabbitMQ dev credentials | Critical | Dev overlay renamed `docker-compose.dev.yml` (never auto-loaded); new `docker-compose.prod.yml` (Redis auth, `noeviction`, credentials from env) | Merged config publishes only nginx (§3); staging Redis `NOAUTH` without password (§3) |
| 2 | Restriction gate **deadlocked the request DB pool** under load (40 concurrent public-page loads → 40/40 timeouts, `QueuePool limit … reached`) | High (availability) | In-process snapshot + single-flight refresh + dedicated small gate pool; fail-closed rules unchanged | Staging: 40 and 80 concurrent → all 410, zero pool errors (§9) |
| 3 | Webhook outbox worker **restart loop**: a failed first broker connect or any failed pass exited the process | Medium | Connect retry with capped backoff; failed pass logged and backed off | `test_outbox_worker_resilience.py` 4/4; outbox suites 14/14 |
| 4 | **Real CI would fail** the V1.1 GMB purge tests: CI never gave gmb-service MinIO credentials (`SignatureDoesNotMatch`) | Medium (CI) | gmb-service added to CI's MinIO step | Linux CI gmb 4135/4135 (§7) |
| 5 | Backup MinIO step would **silently back up zero buckets** (MinIO image has no `awk`/`find`) | High (DR) | Pure-shell bucket parsing + per-bucket copied-vs-live count check | Staging backup/restore verified 2 buckets / 6 objects (§6) |

Plus two pre-existing test defects fixed (GMB audit test hard-coded to an October clock; analytics
tests contaminated by randomly-dated committed rows) and the earlier GMB timezone test.

---

## 2. Git baseline (Stage A)

| Item | Value | Status |
|---|---|---|
| Branch / HEAD | `main` / `70a3ebf2f80d…` | — |
| Remote | `main...origin/main` (in sync) — `70a3ebf` **is on `origin/main`** | — |
| `70a3ebf` author / committer | Druve Media, 2026-11-06 02:31:23 +0530 (both) | — |
| Parent | `6d09f71` | — |
| Contents | 175 files, 14 services + docs, the 11 expected V1.1 migrations | PASS |
| Secrets tracked | none (`.env`, keys, credentials not in the commit or tracked files) | PASS |
| GitHub Actions result for `70a3ebf` | not observable (`gh` not installed, private repo) — and per defect #4 it would have failed gmb-service | BLOCKED |

**Uncommitted remediation (this round):** `.env.example`, `.github/workflows/ci.yml`, `README.md`,
`docker-compose.yml` (comment), `docker-compose.ci.yml` (comments), `docker-compose.override.yml`
→ **renamed** `docker-compose.dev.yml`, new `docker-compose.prod.yml`, new `infra/backup/{backup,restore}.sh`,
`shared-lib/sendlo_shared/account_restrictions.py`, the six `*/app/core/account_restriction.py`,
`webhook-service/app/workers/outbox_worker.py`, tests (`webhook…/test_outbox_worker_resilience.py`,
`review…/test_account_restriction_gate.py`, `review…/test_account_restriction_collector_http.py`,
`gmb…/test_gmb_audit2.py`, `gmb…/test_gmb_post_series_api.py`,
`analytics…/test_daily_metrics_repository.py`), docs (runbook, CI, nginx, frontend setup, audits,
this file, `ACCOUNT_DELETION_STAGING_VALIDATION.md`).

**Local-dev impact:** plain `docker compose up` now publishes only nginx. Developers add
`COMPOSE_FILE=docker-compose.yml;docker-compose.dev.yml` (`:` on Linux/macOS) to the root `.env`, or pass
both `-f` files. Your local `backend/.env` was **not** edited.

---

## 3. Security remediation evidence

### 3.1 Root cause of production exposure
Docker Compose auto-loads `docker-compose.override.yml` when no `-f` is given. The file was committed
and therefore present on the production host. **Fixed in the repository** (rename + production
overlay). **Not applied to production** (BLOCKED — needs approval).

### 3.2 Port exposure matrix

| Service | Intended | Base + prod overlay (merged config) | Staging actual (`docker ps`) | Production actual |
|---|---|---|---|---|
| nginx | public 80/443 (TLS in front) | `0.0.0.0:${NGINX_HTTP_PORT}` | `0.0.0.0:18080`, `[::]:18080` | [P] `:8010` published and **reachable from the internet** (plain HTTP); host TLS vhost `api.sendlo.app` fronts it |
| Postgres 5432 | private | not published | not published | [P] published (override loaded); external IPv4 **filtered** by `sendlo-r1` |
| Redis 6379 | private, auth | not published, `requirepass` | not published, `NOAUTH` without password | [P] bound on `0.0.0.0`/`[::]` **without authentication**; external IPv4 access filtered since at least 2026-09-20 by the `sendlo-r1` `DOCKER-USER` rules (`sendlo-docker-firewall.sh`, persisted by systemd); the unidentified `13.203.57.126` exception (since ≥2026-05-13) was **removed on 2026-11-07**; still reachable without a password from every process on the shared host |
| RabbitMQ 5672/15672 | private | not published | not published | [P] published (override); external IPv4 filtered |
| MinIO 9000/9001 | private | not published | not published | [P] published (override); external IPv4 filtered |
| 12 APIs 8015–8026 | private (via nginx) | not published | not published | [P] published (override); external IPv4 filtered |
| 30+ workers | private | not published | not published | not published |

IPv6: Docker publishes on both `0.0.0.0` and `[::]`; with only nginx published, both families expose
nginx only. Production (read-only preflight 2026-11-07): ufw default-deny plus the `sendlo-r1` `DOCKER-USER` rules filter external IPv4; external IPv6 not testable from the auditor's network (ufw6 rules indicate blocked).

### 3.3 Redis
| Check | Staging result | Status |
|---|---|---|
| Unauthenticated client | `NOAUTH Authentication required.` | PASS |
| Authenticated client | `PONG` | PASS |
| Password in process command line / container `Args` | absent / absent (written to a container-private config file) | PASS |
| Password in container environment | present (same model as MinIO's root password) | accepted risk, documented |
| `maxmemory-policy` / AOF | `noeviction` / `yes` | PASS |
| All services connect with the password (`REDIS_URL=redis://:…@redis:6379/0`) | 50/50 containers healthy | PASS |
| Clients use `ConnectionPool.from_url` (password in URL supported, no host parsing elsewhere) | code review | PASS |
| ACLs per service (§5.7.7) | not implemented | NOT TESTED (optional hardening) |
| Production Redis | no authentication; externally filtered; `13.203.57.126` exception removed 2026-11-07 | **BLOCKED** (Redis password pending) |

### 3.4 Other infrastructure
| Item | Finding | Status |
|---|---|---|
| Postgres/RabbitMQ credentials | base file hard-codes `sendlo/sendlo`; prod overlay requires env values. Existing production volume ignores init env → in-place `ALTER ROLE` / `rabbitmqctl change_password` needed | BLOCKED (production action) |
| Webhook outbox-worker restart loop | code defect fixed (§1 #3); production restart loop itself not observed | PASS (code) / BLOCKED (prod confirmation) |
| WhatsApp outbound worker | correctly defined; local dev container stale (no `DATABASE_URL`, fell back to the shared `localhost` default); staging container healthy | PASS — risk: shared settings default silently to `localhost` when `DATABASE_URL` is missing |
| RabbitMQ health, queues, DLQ | all consumers healthy in staging; DLQ machinery covered by existing tests; definitions exported in backups | PASS (staging) |
| MinIO bucket policies / encryption / lifecycle | not reviewed in production; buckets created on first use | NOT TESTED |
| Restart policies | `unless-stopped` everywhere | PASS |
| Healthchecks | every API and worker | PASS (50/50 healthy in staging) |
| Resource limits | none on any container | **FAIL** (open; sizing needs production metrics) |
| Single points of failure | one host; single Postgres, Redis, RabbitMQ, MinIO; no replicas, no off-host backup | open risk |

---

## 4. Migration matrix

| Service | Migrations | Heads | Missing parents | V1.1 revisions | Destructive op in V1.1 `upgrade()` | Clean install (staging, from image) | Linux CI `upgrade head` |
|---|---|---|---|---|---|---|---|
| auth | 7 | 1 `e3a9c5b1d7f2` | none | d1f4a7c9e2b6, e3a9c5b1d7f2 | none | PASS (7 steps) | PASS |
| analytics | 2 | 1 `c4f1a8e2d6b9` | none | c4f1a8e2d6b9 | none | PASS | PASS |
| review | 17 | 1 `e1a7c3f9b2d5` | none | e1a7c3f9b2d5 | none | PASS | PASS |
| automation | 12 | 1 `e2b8d4a1c3f6` | none | e2b8d4a1c3f6 | none | PASS | PASS |
| instagram | 20 | 1 `e3c9a5b2d4f7` | none | e3c9a5b2d4f7 | none | PASS | PASS |
| gmb | 34 | 1 `e4d1b6c3a5f8` | none | e4d1b6c3a5f8 | none | PASS | PASS |
| whatsapp | 7 | 1 `e5e2c7d4b6a9` | none | e5e2c7d4b6a9 | none | PASS | PASS |
| notification | 7 | 1 `e6f3d8e5c7b1` | none | e6f3d8e5c7b1 | none | PASS | PASS |
| admin | 16 | 1 `b5d9e3a7c1f4` | none | f8c2d6a1b4e9, b5d9e3a7c1f4 | none | PASS | PASS |
| payment / usage / webhook | 12 / 1 / 7 | 1 each | none | — | — | PASS | PASS |

Prerequisites: auth `7527306e842a` (create `user_identities` + index) and admin `e2b6a4d91f73`
(insert review permissions) are **required** (V1.1 revisions descend from them) and **additive** in
`upgrade()`; their deletes are only in `downgrade()`. Order and downgrade limits: unchanged from
`ACCOUNT_DELETION_STAGING_VALIDATION.md` §4 — never downgrade once real deletion requests exist.
Upgrade from the *production* schema: **BLOCKED** (production `alembic current` unknown).

---

## 5. Test results

### 5.1 Linux CI reproduction (Stage C)
Faithful reproduction of `.github/workflows/ci.yml` on Linux (`python:3.13` runner container,
CI-checkout copy of the working tree with no `.env` files, fresh isolated Compose project per job,
CI's own throwaway credentials, runner `localhost` forwarded to the job's services). **Not GitHub
Actions.**

| Job | Result | Exit |
|---|---|---|
| shared-lib | 230 passed | 0 |
| ai-lib | 149 passed | 0 |
| auth-service | 421 passed | 0 |
| instagram-service | 366 passed | 0 |
| automation-service | 299 passed | 0 |
| webhook-service | 98 passed | 0 |
| payment-service | 353 passed | 0 |
| analytics-service | 78 passed | 0 |
| gmb-service | 4135 passed, 20 skipped (after fixes #4 and the audit-clock test) | 0 |
| notification-service | 313 passed | 0 |
| review-service | 572 passed, 2 skipped | 0 |
| whatsapp-service | 378 passed | 0 |
| admin-service (with all 9 siblings running) | 359 passed | 0 |
| usage-service | 53 passed | 0 |

**Baseline failures re-classified with evidence:** the Windows-local "73 admin / 5 review / 92 gmb
+1 error / 2 analytics" failures **do not occur on Linux CI**. admin and review: environment
(local credential mismatch / Windows signals). gmb: the 63 "AI provider configuration unavailable"
and Windows `tzset`/SIGTERM failures are environment; **5 were real on Linux** (4 CI MinIO
configuration = defect #4; 1 test time bomb, fixed). analytics: **test-data contamination**
(random-date committed rows), fixed with relative counts — passes even with the contaminating rows
present.

**After the Linux run**, the restriction gate was rewritten (defect #2). Re-verified by: all six
enforcement suites locally (review 13, instagram 4, automation 3, gmb 5, whatsapp 11, notification 2
— all PASS) and the Linux staging rehearsal (§8–9). **The full Linux suites were not re-run after
that change → NOT TESTED** (Docker Desktop stopped on the workstation). Re-run before merge.

### 5.2 Focused suites (local, this round)
Webhook outbox 14/14 · analytics 78/78 · gate + collector HTTP 13/13 · six enforcement suites PASS.

---

## 6. Backup and restore evidence (staging)

Tooling: `infra/backup/backup.sh` (pg_dump custom format verified with `pg_restore --list`; MinIO
mirrored via S3 API with copied-vs-live object check; RabbitMQ definitions; Redis RDB; metadata;
exact row/object counts; SHA256SUMS; `INCOMPLETE` marker until success) and `restore.sh` (refuses
INCOMPLETE, checksum mismatch, or a non-empty target; verifies every count).

| Test | Result | Status |
|---|---|---|
| Interrupted / failed backup | failed run left `INCOMPLETE`, exit ≠ 0; restore refused it (exit 2) | PASS |
| Backup | 12 s; 118 tables / 582 rows; 2 buckets / 6 objects; 422 KB | PASS |
| Integrity | `pg_restore --list` OK; SHA256SUMS verified by restore | PASS |
| Restore into a separate clean project | 47 s incl. infra start; **every** table row count and bucket object count matched | PASS |
| Restore into a non-empty target | refused ("118 application tables") | PASS |
| Services start on restored data | auth, review, admin healthy; FK joins intact (14 steps ↔ operation, campaign → location → business, 12 Alembic tables) | PASS |
| RPO / RTO observed (synthetic scale) | RPO = backup time; RTO ≈ 1 min at this size — **not representative of production volume** | partial |
| Automated schedule, off-host copy, retention, encryption at rest | not configured | **BLOCKED** (ops decision + host access) |
| Production backup | none verified | **BLOCKED** |

---

## 7. Account deletion & D6 retention (re-verification)

All covered by passing suites (Linux CI + local) and, where marked, by the staging rehearsal.

| Area | Status | Evidence |
|---|---|---|
| Password and OTP deletion flows, 7-day cancel, 14-day review, atomic transitions | PASS | auth suites (Linux 421/421) |
| Worker lease, crash recovery, retry, dead letter, re-arm, identity last | PASS | admin suites; **staging: worker killed mid-step, takeover after the 300 s lease, request COMPLETED, interrupted step re-run once (idempotent), all others once** |
| Session, refresh-token, Apple-grant revocation | PASS | auth suites |
| Public page security (CSP, no-store, framing) | PASS (backend) | V1.1.4 tests; hosting/URL BLOCKED |
| Email delivery, retry, duplicates | PASS (logic) | suites; staging rows queued and retrying (no SMTP in staging) |
| Razorpay cancellation | PASS with faked provider | test-mode rehearsal **BLOCKED** (no test credentials here) |
| GMB reconnection isolation, review retention, analytics late events | PASS | suites; **staging full lifecycle** |
| Same-email re-registration isolation | PASS | suites; staging (new id sees no businesses) |
| Alternate access paths for a deleted identity | PASS | identity row removed; JWT/refresh/login 401; no route keyed by email/phone/Google identity grants access (D6 audit) |
| **Staging full lifecycle** | PASS | COMPLETED 33 s after time shift; 14/14 steps; identity gone; login 401; business retained (inactive); page 410 |

---

## 8. Staging release rehearsal (Stage E)

| Step | Result | Status |
|---|---|---|
| 1–6 Deploy in order: build images, migrate all 12 services on a clean DB from images, start everything (worker last) | 50/50 containers healthy | PASS |
| 7 Smoke with both flags OFF | health 200 via nginx; deletion API 404; internal routes 404 via nginx | PASS |
| 8 Enforcement ON (six services) | gmb, whatsapp, notification workers fetched snapshots from real auth; no `not_ready` | PASS |
| 9 Propagation + fail-closed | §9 | PASS |
| 10 Deletion ON in staging auth | `info` 200 | PASS |
| 11 Full deletion scenario | §7 | PASS |
| 12–13 Worker termination + lease takeover | §7 | PASS |
| 14 auth-service outage | §9 | PASS |
| 15 Razorpay test mode | no test credentials | BLOCKED |
| 16 Backup restoration | §6 | PASS |
| 17 Rollback | §10 | PASS (with critical rules) |
| 18 Staging sign-off | requires you | **BLOCKED** |
| Hosted staging environment | does not exist | **BLOCKED** |

Not exercised in staging (covered by unit/integration tests only): instagram and automation
enforcement (needs Meta webhook traffic), notification campaign to a restricted user, GMB publishing
to real Google.

---

## 9. Restriction propagation measurements

| Run | Path | Restrict min / avg / max (s) | Lift min / avg / max (s) |
|---|---|---|---|
| Local gate (2026-11-06) | real auth container + gate | 15.33 / 15.35 / 15.37 | 15.31 / 15.34 / 15.37 |
| Staging, before fix #2 | in-app request → real public page over HTTP | 4.12 / 12.94 / 15.39 | 14.67 / 15.28 / 15.62 |
| Staging, after fix #2 | same | 14.69 / 15.16 / 15.28 | 15.24 / 15.24 / 15.25 |

Worst case observed with auth up: **15.62 s**. Auth-service stopped (both runs): page stayed 410
(restricted) until UNKNOWN at **62.4–66.4 s** after the stop (≈ 60 s after the last successful
refresh) → **503**; **never 200**; recovered to 410 within 1 s of auth returning. Process restart:
unreachable ~2 s, then 410 immediately from the durable snapshot. Concurrent refresh: 40 and 80
simultaneous loads → all 410 (after fix #2). DB failure: unit-tested (unreadable table + auth down →
UNKNOWN; unreadable table + auth up → correct authoritative answer). **Enforcement is not
instantaneous**; the bound is ≤ 15 s (refresh) and ≤ 60 s from the last refresh during an auth outage.

---

## 10. Rollback evidence

Previous-release images built from `6d09f71` (parent of V1.1) and run against the V1.1-migrated
staging database:

| Check | Result |
|---|---|
| Previous auth / review health on new schema | 200 healthy, no errors |
| Login and `/me` with previous auth | 200 / 200 |
| Retained D6 data after rollback | intact |
| Previous auth: deletion worker routes, restriction snapshot route | **404 / 404** |
| Previous review: retention step route | 404 |
| **Login of an account with an open deletion request** | **previous auth 200 (V1.1 auth 401)** |

**Rollback matrix**

| Component | Rollback to pre-V1.1 image | Rule |
|---|---|---|
| auth-service | schema-safe, but **re-opens login for pending-deletion accounts**, breaks the worker, and makes every gate UNKNOWN (outbound actions held platform-wide while enforcement is ON) | **Forbidden once any deletion request exists** or while enforcement is ON, unless you approve a specific recovery plan |
| review / gmb / outbound services | schema-safe; gates and D6 steps disappear → restricted users' actions resume; worker steps for that service fail and dead-letter | Only with enforcement and deletion OFF and no open requests |
| admin-service / worker | schema-safe; stops processing requests (users' 7/14-day commitments slip; overdue alerts) | Avoid while requests are open |
| analytics | schema-safe; late-event guard disappears | Acceptable short-term; re-purge after |
| Migrations | stay in place; never downgrade once real requests exist | — |
| Flags | deletion OFF keeps the worker running (no stranded requests); enforcement OFF lifts restrictions for everyone — never an automatic rollback step | PO approval |
| Previous images retrievable | built locally from `6d09f71`; production previous images/tags **not inventoried** | BLOCKED |

---

## 11. External integrations

No staging credentials exist for any external provider; no real SMS, payment, Google, Meta, APNs or
email action was triggered.

| Integration | Required config (names only) | Staging credential | Safe test-mode test | Status |
|---|---|---|---|---|
| MSG91 OTP / SMS | `MSG91_*` (auth) | none | none | BLOCKED (OTP template only; DLT templates for deletion notices not registered) |
| Email (SMTP) | `SMTP_*` (auth, notification) | none | queued notices retried in staging | BLOCKED |
| Razorpay | `RAZORPAY_*` (payment) | none | faked in tests | BLOCKED (test-mode keys needed) |
| Google OAuth / GMB | `GOOGLE_*`, `TOKEN_ENCRYPTION_KEY` (gmb) | none | faked; revocation classifier unit-tested | BLOCKED |
| Meta / Instagram / WhatsApp | `META_*`, `INSTAGRAM_*`, `WHATSAPP_*`, webhook verify/app secrets | none | faked | BLOCKED |
| APNs / FCM | `APNS_*`, `FCM_*` (notification) | none | provider tests PASS (Linux) | BLOCKED |
| AI providers | via review-service admin config | none | faked | BLOCKED |
| MinIO / Redis / RabbitMQ / Postgres | `MINIO_*`, `REDIS_URL`, `RABBITMQ_URL`, `DATABASE_URL` | staging-generated | staging | PASS |

Webhook signature verification and provider retry behaviour are covered by existing service suites
(Linux CI PASS); not re-audited in this round → NOT TESTED as a fresh review.

---

## 12. Frontend readiness

Correction (2026-11-07): the creator **web** app is `druvemedia/sendlo-frontend` (local `C:\Project\sendlo-frontend`, `043d23a`, 2026-10-21) and the creator **mobile** app is `druvemedia/sendlo-mobile` (`26e0b48`, 2026-11-07); neither contains account-deletion code yet. No Super Admin panel repository is available locally.
Contracts: `docs/frontend-integration/15-account-deletion.md`,
`docs/admin-frontend-integration/07-account-deletion-review.md`; checklists in
`ACCOUNT_DELETION_RELEASE_READINESS.md` §3–§4. **BLOCKED** — creator web and mobile screens are not
built; the Super Admin repository and its owner are needed. Stable public deletion URL, HTTPS, CSP in front of the real domain: **BLOCKED** (hosting
decision). The auth-served page's own CSP/caching/framing headers: PASS (tests).

---

## 13. Legal and product decision register (all BLOCKED until the authorised owner approves)

| # | Decision | Owner | Status |
|---|---|---|---|
| L1 | D1 retention periods (billing, login attempts, audit receipts, backups, D6-retained history, analytics tombstone) | Legal | BLOCKED |
| L2 | Legal basis for retaining customers' and business data after the owner deletes (D6) | Legal | BLOCKED |
| L3 | Privacy-policy wording (retention after deletion; no inheritance by new accounts) | Legal / PO | BLOCKED |
| L4 | Google Play Data Safety declaration | PO / Legal | BLOCKED |
| L5 | Refund-policy wording | PO / Legal | BLOCKED |
| L6 | Deletion completion and rejection wording (`deletion_copy.py`) | Legal / PO | BLOCKED |
| L7 | Permitted rejection reasons (4 codes) | Legal | BLOCKED |
| L8 | SMS: register DLT templates or accept email-only | PO | BLOCKED |
| L9 | English-only or translations | PO | BLOCKED |
| L10 | Stable public deletion URL and hosting | PO / Ops | BLOCKED |
| L11 | Customer-facing notices (if any) for retained review data | Legal | BLOCKED |
| P1 | Review page 503 when restriction state is UNKNOWN | PO | BLOCKED (kept as implemented) |
| P2 | Accept the ≤15 s / ≤60 s enforcement window | PO | BLOCKED |
| P3 | Production security windows R0–R4 | PO / Ops | BLOCKED |

Engineering-only tasks are listed in §15, not here.

---

## 14. Monitoring and on-call readiness

| Signal | Source today | Status |
|---|---|---|
| Deletion requests, transitions, overdue | `GET /admin/deletion-requests/health`, `account_deletion.alert` logs | implemented; routing NOT TESTED |
| Worker heartbeat, stale leases, retries, dead letters, failed steps | same (`WORKER_NOT_RUNNING`, `OPERATION_STALE_CLAIM`, `OPERATION_DEAD_LETTER`, …) | implemented; routing NOT TESTED |
| Restriction snapshot age / auth availability | `account_restriction.not_ready`, `snapshot_unreadable`, `snapshot_store_failed` logs | implemented (logs only); no metric → NOT TESTED |
| Outbound actions blocked by restriction | per-service logs (`*_deferred_restriction_unknown`, `match_suppressed_account_restricted`) | implemented; no counter |
| Notification failures | `notifications_dead` in health, `NOTIFICATION_DEAD_LETTER` | implemented |
| Webhook outbox failures | `outbox_worker.pass_failed`, `broker_connect_failed` (new) | implemented |
| RabbitMQ queue depth / DLQ | `dlq.depth` logs per consumer | implemented |
| Redis / DB health | `/health` per service (always HTTP 200, body status) | implemented |
| Backup success / restore verification | script exit codes + `INCOMPLETE` marker | implemented; no scheduler |
| Log hygiene | new log lines carry ids, codes and counts only (reviewed) | PASS |
| Alert routing, pager, escalation, on-call rota | none in the repository | **BLOCKED** — needs a tool and owners; **pager readiness not claimed** |

---

## 15. Remaining risks and engineering tasks

1. Apply the production configuration (override removal, prod overlay, Redis/Postgres/RabbitMQ
   credentials, firewall) — **production action, approval required**.
2. Re-run the full Linux suites after the gate fix (§5.1) and observe real GitHub Actions on the
   branch.
3. Container resource limits (sizing from production metrics).
4. Shared settings default to `localhost` when `DATABASE_URL`/`REDIS_URL` are missing — consider
   failing fast (behaviour change; separate approval).
5. Automated, off-host, encrypted backups with retention; production restore drill.
6. Metrics/alert routing and on-call rota.
7. Hosted staging environment with test-mode provider credentials.
8. Single-host single points of failure.

---

## 16. Release decision

| Gate | Decision | Basis |
|---|---|---|
| 1. Local implementation readiness | **PASS** | all fixes verified locally |
| 2. Linux CI readiness | **PASS with caveat** | 14/14 jobs green in a faithful local Linux reproduction; not re-run after the gate fix; real GitHub Actions not observed |
| 3. Staging readiness | **PASS (local isolated staging)** / **BLOCKED (hosted staging)** | §8; hosted staging, provider test mode and sign-off missing |
| 4. Production infrastructure readiness | **FAIL / BLOCKED** | fixes exist in the repo but are not applied; production state unverified |
| 5. Legal / product approval | **BLOCKED** | §13 |
| 6. Production deployment authorisation | **NOT GRANTED** | requires your explicit approval after gates 2–5 |
| 7. Public launch authorisation | **NOT GRANTED** | requires all gates plus frontends, URL, pager, legal sign-off |

**Technical readiness is not permission to deploy.** Nothing in this document authorises a
production action.
