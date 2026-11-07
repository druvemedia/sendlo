# Sendlo V1.1 Account Deletion — Final Readiness Audit (2026-11-07)

> Scope: account deletion only (Meta/Instagram/WhatsApp webhook delivery out of scope). Read-only
> inspection and local tests. **No commit, push, deployment, production migration, flag change or
> infrastructure change.** Evidence: [F] verified fact · [I] inference · [B] blocked.
> "Linux CI" below means a faithful local reproduction of `.github/workflows/ci.yml` in Linux
> containers, not GitHub Actions. No hosted staging exists; the earlier "staging" was a local
> isolated simulation.

**Final status: READY FOR COMMIT** (pending your approval and the recommended pre-commit items in §D).
**Not** ready for hosted staging until a hosted environment exists (§E). **Not** ready for production
approval (§F).

## Phase 1 — Repository and Git

| Item | Finding |
|---|---|
| Branch / HEAD | `main` @ `70a3ebf`, tracking `origin/main`, **0 ahead / 0 behind** [F] |
| Remote branches | `origin/main` only [F] |
| `70a3ebf` | "feat(account-deletion): complete V1.1 lifecycle, worker and data retention", Druve Media, 2026-11-06 02:31 +0530, parent `6d09f71`; already on `origin/main` (pushed outside this session) [F] |
| Staged | none [F] |
| Uncommitted | 26 modified, 1 deleted (`docker-compose.override.yml` → renamed `docker-compose.dev.yml`), 13 untracked: Compose split + prod overlay, gate pool fix, outbox-worker fix, CI MinIO fix for gmb, three test fixes, backup/restore scripts, audit documents [F] |
| Secrets in tracked/untracked files | none [F] |

## Phase 2 — Implementation audit

| # | Area | Status | Evidence |
|---|---|---|---|
| 1 | Request creation, deletion OTP | **Complete** | auth suites; public OTP never reveals account existence |
| 2 | Password / OTP re-verification | **Complete** | in-app password or deletion OTP; reset codes rejected |
| 3 | 7-day cancellation (DB clock, exact boundary) | **Complete** | lifecycle + concurrency suites |
| 4 | 14-day auto-approval | **Complete** | worker + e2e |
| 5 | Super Admin approve/reject (closed reasons, SUPER_ADMIN only) | **Complete (API)** | admin RBAC + API suites |
| 6 | Atomic transitions, races, duplicate requests | **Complete** | CAS updates, partial unique index, 409 on lost races |
| 7 | Worker: leases, fencing, retries, DLQ, re-arm, crash recovery | **Complete** | unit + e2e; local staging kill-mid-step takeover after 300 s lease |
| 8 | D6 historical retention | **Complete**, with caveat below | review + gmb retention tests; staging lifecycle |
| 9 | Session / refresh / Apple-grant / identity revocation (identity last) | **Complete** | auth purge tests; staging login 401 after deletion |
| 10 | Same email/phone re-registration isolation | **Complete** | new UUID; review 404; GMB reconnect creates a new account row |
| 11 | Restriction enforcement, 6 services | **Complete in code, flag OFF** | per-service suites; measured ≤15 s, fail-closed |
| 12 | Analytics late-event protection | **Complete** | tombstone + advisory-lock race test |
| 13 | Public deletion page | **Complete (backend)** | flag-gated, nonce CSP, in-memory token |
| 14 | Email notifications + retries | **Complete** | dedupe, backoff, DLQ, no false completion |
| 15 | Creator app integration | **NOT STARTED in the apps** | `sendlo-frontend` (`043d23a`) and `sendlo-mobile` (`26e0b48`) exist locally with **no** deletion code [F] |
| 16 | Super Admin frontend | **NOT AVAILABLE** | no admin-panel repository found locally [F] |
| 17 | Migrations + ordering | **Complete** | single head per service, additive, clean install verified |
| 18 | Monitoring / health / recovery | **Partial** | health endpoint, alert log codes, runbook; **no pager routing** |

**D6 caveat [F]:** gmb-service's existing compliance workers (`post_content_retention_worker`,
`profile_retention_worker`, review `content_retention_expires_at`) clear **Google-sourced content**
once Google's storage-duration limits pass. After an account is deleted, sync stops and that content
expires on Google's schedule. D6 retention of GMB history is therefore **bounded by Google's API
terms**. Sendlo-collected review data (review-service) is unaffected. Needs product/legal awareness,
not a code change.

## C. Bugs and security issues

| ID | Severity | Finding | Status |
|---|---|---|---|
| C1 | HIGH (fixed) | Gate deadlocked the request DB pool under load | Fixed (dedicated pool); Linux CI and local staging green |
| C2 | MEDIUM | With enforcement ON, the dedicated gate pool was `pool_size=2, max_overflow=2` in ~8–9 gated processes → ~16–18 idle and up to ~36 peak extra Postgres connections. Production used 68/100 at the preflight | **Fixed by F1** (1 + 1 → ≤ ~9 idle / ~18 peak; uncommitted) |
| C3 | CRITICAL (prod) | Redis has no authentication and is reachable from every process on a shared host | Open — infrastructure |
| C4 | HIGH (prod) | Postgres superuser and RabbitMQ admin use committed defaults | Open — infrastructure |
| C5 | HIGH (prod) | Production `whatsapp` schema does not exist; the deletion worker's whatsapp step (and the webhook step's id resolution) would fail → steps dead-letter → **no deletion could complete** | Open — needs the whatsapp migrations (separate approval) |
| C6 | MEDIUM (prod) | `whatsapp-outbound-worker` is defined in the deployed Compose file but was not running at the preflight | Open — infrastructure |
| C7 | LOW | One gmb SIGTERM test is timing-sensitive: failed once under heavy load, passed 5/5 when re-run on Linux | Test flake, not a regression |

## D. Required before commit

1. **Your commit approval** (and a branch/PR rather than direct `main`, recommended).
2. Approved and **applied 2026-11-07 (uncommitted)**:
   - **F1** (`shared-lib/sendlo_shared/account_restrictions.py`): `_DedicatedSessions` default to
     `pool_size=1, max_overflow=1`. Effect: ≤ ~9 idle / ~18 peak gate connections. Fail-closed
     behaviour unchanged (exhaustion still → UNKNOWN). Risk: low; rerun the gate and enforcement
     suites.
   - **F2** (docs): correct statements that "no frontend repository exists". The creator web and
     mobile repos exist (`druvemedia/sendlo-frontend`, `druvemedia/sendlo-mobile`) but contain no
     deletion code; the Super Admin panel repo is not available locally. Also align
     `ACCOUNT_DELETION_RELEASE_READINESS.md` with the corrected Redis exposure history and the
     removed `13.203.57.126` exception.
3. The uncommitted CI fix (gmb MinIO step) must be committed for real GitHub CI to pass the D6 GMB tests.

## E. Required before hosted staging

1. Commit (§D), then real GitHub Actions green.
2. A hosted staging environment (does not exist): `docker-compose.prod.yml`, fresh secrets, Redis
   password, private infra, synthetic data only.
3. Test-mode credentials: Razorpay, SMTP test inbox (MSG91 only if SMS is in scope).
4. Run the documented rehearsal there (migrations from clean, flags OFF smoke, enforcement ON,
   propagation, auth outage, worker kill, backup/restore, rollback).

## F. Required approvals before production

| Kind | Item |
|---|---|
| Infrastructure | Redis auth; Postgres/RabbitMQ credential rotation; move to `docker-compose.prod.yml` (stop publishing ports); per-service credential consistency check (**[B] this audit's read-only hash comparison was denied by the session permission policy**) |
| Data | whatsapp schema migrations; V1.1 migrations; backup before each |
| Operations | pager routing and on-call; container resource limits; DB connection headroom (after F1) |
| Frontend | creator web + mobile deletion screens; Super Admin panel screens |
| Legal / product | D1 retention periods (incl. D6-retained history, analytics tombstone); D6 legal basis + GMB caveat; completion/rejection wording; rejection reasons; privacy policy; Play Data Safety; refund policy; English-only; public URL |
| SMS | email-only is technically sufficient (all notices go by email; no flow depends on SMS). Acceptability for phone-only accounts is a **product decision** |
| Final | explicit production deployment authorisation |

## G. Migration execution order (production today)

Production state [F, preflight + recovery]: auth `7527306e842a`, admin `e2b6a4d91f73` (both V1.1
prerequisites present), webhook `b7f2a5c8e913` (recovered today), **whatsapp schema absent**.

1. Backup (verified tooling exists).
2. auth → `d1f4a7c9e2b6` → `e3a9c5b1d7f2`
3. **whatsapp → full upgrade from empty (existing 7 migrations) → `e5e2c7d4b6a9`**
4. analytics → `c4f1a8e2d6b9`; review → `e1a7c3f9b2d5`; automation → `e2b8d4a1c3f6`;
   instagram → `e3c9a5b2d4f7`; gmb → `e4d1b6c3a5f8`; notification → `e6f3d8e5c7b1`
5. admin → `f8c2d6a1b4e9` → `b5d9e3a7c1f4`
6. Code: auth first, then the six outbound services and analytics, then admin, worker last.

All V1.1 migrations are additive; never downgrade once real deletion requests exist.

## H. Test results (exact)

**Linux CI reproduction of the current working tree (2026-11-07):**

| Job | Result |
|---|---|
| shared-lib | 230 passed |
| ai-lib | 149 passed |
| auth-service | 421 passed |
| instagram-service | 366 passed |
| automation-service | 299 passed |
| webhook-service | 98 passed |
| payment-service | 353 passed |
| analytics-service | 78 passed |
| usage-service | 53 passed |
| gmb-service | 4134 passed, 20 skipped, **1 failed** (`test_gmb_post_schedule_worker_shutdown` SIGTERM timing; re-run 5×: **5/5 passed**) |
| notification-service | 313 passed |
| review-service | 577 passed, 2 skipped |
| whatsapp-service | 378 passed |
| admin-service (with 9 live siblings) | 359 passed |

**New failures introduced by V1.1: 0.** The earlier Windows "baseline failures" (73 admin, 5 review,
92 gmb, 2 analytics) do not occur on Linux: environment, platform or test-data causes, now fixed or
classified.

Earlier evidence still valid: clean-DB migrations for all 12 services (local staging); local isolated
staging lifecycle, propagation (min 14.69 / avg 15.16 / max 15.28 s), auth-outage fail-closed (503 at
≈60 s, never ALLOW), worker kill + lease takeover, rollback test; production backup + isolated
restore drill.

## I. Deployment sequence and rollback

As in `ACCOUNT_DELETION_PRODUCTION_READINESS.md` §8 and §10, with the §G order. Key rollback
rules (tested locally): code rollback is schema-safe; **do not roll auth-service back below V1.1
once any deletion request exists** (re-opens login for pending accounts and breaks the worker and
gates); never downgrade migrations with live requests; deletion flag OFF keeps the worker running;
enforcement flag OFF only with explicit approval.

## J. Final status

**READY FOR COMMIT** — subject to your approval, ideally with F1 and F2.

**Answer to "Can we safely commit, move to hosted staging, and eventually deploy to production?"**

- **Commit: yes**, once you approve. The working tree is coherent and green on Linux CI; no V1.1
  regression was found. Apply F1 (connection-pool sizing) and F2 (doc corrections) first, or
  immediately after.
- **Hosted staging: not yet.** The code is ready to go there, but no hosted staging environment,
  test-mode credentials or real GitHub CI result exist yet.
- **Production: not yet.** What remains:
  1. production security fixes (Redis auth, default credentials, published ports);
  2. the production whatsapp schema (otherwise no deletion can complete);
  3. connection headroom (F1);
  4. creator web + mobile and Super Admin screens;
  5. pager routing;
  6. the legal/product decisions (D1, D6 basis incl. the GMB caveat, wording, privacy policy, Data
     Safety, SMS stance);
  7. a passed hosted-staging rehearsal and your explicit authorisation.
