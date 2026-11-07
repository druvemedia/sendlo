# Sendlo V1.1 — Account Deletion: Consolidated Release-Readiness Review

> **Revised:** 2026-11-06 (D6 product decision implemented; analytics late-event guard and §5.7
> enforcement implemented) · **Repo HEAD:** `6d09f71` (all V1.1 work uncommitted in the working tree)
> **Scope:** code in this repository, local tests, documentation. No production system was accessed
> or changed. Nothing was committed or deployed. `ACCOUNT_DELETION_ENABLED` and
> `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED` are OFF everywhere.
> **Inputs:** [ACCOUNT_DELETION_FINAL_AUDIT.md](ACCOUNT_DELETION_FINAL_AUDIT.md) (spec §4–§5, status
> §8a), [runbook §5.1](../operations/runbook.md), [frontend ch15](../frontend-integration/15-account-deletion.md),
> [admin ch7](../admin-frontend-integration/07-account-deletion-review.md).
> **Release-candidate validation** (scenarios, measured propagation, baseline failures, staging
> plan): [ACCOUNT_DELETION_STAGING_VALIDATION.md](ACCOUNT_DELETION_STAGING_VALIDATION.md).

**Verdict:** **NO-GO** for public launch (flag ON). **Conditional GO** for a flag-OFF (dark)
deployment once the infrastructure conditions in §11.1 are met. This document does **not** certify
production readiness.

Evidence tags: **[V]** verified in this repo or a local test run · **[P]** verified in production
during the approved read-only Redis check (2026-11-05) · **[U]** unverified.

---

## 0. Product decision D6 (2026-11-06) — what "account deletion" now means

**Delete the account and remove its access. Preserve historical business, review and customer data.
Never let the deleted person, or a new account created with the same email or phone, access the old
data.**

| | Behaviour | Where enforced [V] |
|---|---|---|
| Account | Identity row removed **last** (after every other step); sessions and refresh tokens revoked; Apple grant revoked; avatar deleted | auth-service purge (`hard_delete`) |
| Login / API | Impossible after the purge (no user row); during PENDING/APPROVED/DELETING login and refresh are refused; access JWTs are ≤15 min and sessions were revoked ≥7 days before the purge | auth-service guards |
| Re-registration | Same email **and** same phone → a **new** user id; nothing linked to it | Ownership is keyed only on the auth UUID (review, GMB, billing, analytics). Test: `test_after_identity_purge_old_credentials_are_dead_and_re_registration_is_a_new_identity` |
| Google Business Profile | Grant revoked, credentials destroyed, `google_user_id` detached (`deleted-account:<row id>`), future automation cancelled; **all history and objects retained**. Reconnecting the same Google identity creates a **new** account row that inherits nothing | gmb-service step. Test: `test_reconnecting_the_same_google_identity_creates_a_new_account_and_inherits_nothing` |
| Review Collector | Collection stopped (businesses, locations, campaigns inactive → public pages 410); **nothing deleted** (images, context, AI attempts, sessions, feedback, generated reviews, handoffs retained); retention recorded with counts | `review-service` + `review-service:historical-retention` steps |
| Independent access | **None exists:** single-owner model, no sharing/teams/workspaces (verified: every owner query is `user_id == JWT sub`). No relationship invented | — |
| Super Admin | Unchanged existing permissions; no new browsing surface for retained records; nothing can reassign them | — |
| Retention period | **Open — D1.** Reported as "open" in every step result; never invented | step results, `deletion_copy` |

The V1.1.3 deletions of GMB rows/objects and Review Collector images, context versions and AI
attempts were **replaced** by retention (none ever ran in production). Instagram, WhatsApp,
automation, webhook events, notifications, usage and per-user analytics are still **deleted**, as
before; billing records are retained (D1).

---

## 1. Release-readiness matrix

| Area | Status | Local tests | Blocking for flag ON |
|---|---|---|---|
| Request lifecycle (7-day cancel, 14-day review, DB clock, atomic CAS, 409 on lost races) | **COMPLETE** | green [V] | — |
| Super Admin review API | **COMPLETE** (API) | green [V] | admin UI (B-05) |
| Worker (leases, fencing, backoff, dead letter, recovery, identity last) | **COMPLETE** | green [V] | pager (B-09) |
| D6 retention + access removal (review, GMB) | **COMPLETE** | green [V] | wording sign-off (B-03) |
| Re-registration isolation | **COMPLETE** | green [V] | — |
| Other cleanup (automation, webhook, Instagram, WhatsApp, notification, usage, analytics, avatar) | **COMPLETE** | green [V] | credential rollout (B-08) |
| Razorpay renewal protection + cancellation (verified with provider) | **COMPLETE in code** | faked provider [V] | live test-mode rehearsal (B-15) |
| Analytics late-event guard | **COMPLETE** | green incl. real race [V] | D1 for the tombstone (B-01) |
| §5.7 outbound enforcement (fallback, 6 services) | **COMPLETE in code**, flag OFF | green [V] | turning it on everywhere (B-11) |
| Email notifications (6 events, dedup, no false completion) | **COMPLETE** | green [V] | SMTP config, URL (B-07) |
| SMS notifications | **NOT STARTED** (blocked on DLT templates) | — | PO decision (B-06) |
| Public page (auth-served) | **COMPLETE** | green [V] | stable URL (B-07) |
| Creator app screens | **NOT STARTED** (`sendlo-frontend` web, `sendlo-mobile` app: no deletion code) | — | B-04 |
| Super Admin screens | **NOT STARTED** (repository not available locally) | — | B-05 |
| Production infrastructure (Redis without auth, default credentials, ports published but externally filtered) | **BLOCKED** | — | B-13, B-14 (also blocks flag-OFF deploy) |
| Production schema/config state, backups | **NOT VERIFIED** | — | B-16, B-17 (also block flag-OFF deploy) |
| Legal: D1, privacy policy, Play Data Safety, refund policy | **BLOCKED (legal)** | — | B-01, B-03, B-18 |

---

## 2. Unresolved-blocker register

Severity: **S1** blocks any production deploy · **S2** blocks flag ON · **S3** tracked, non-blocking.

| ID | Blocker | Sev | Owner | Status / path |
|---|---|---|---|---|
| B-01 | **D1 retention periods**: billing records, login attempts, audit receipts, backups, retained review/GMB history (D6), analytics tombstone hash | S2 | Legal | Open. Nothing invented; every step reports "open — D1". |
| B-02 | ~~D6 customer review data~~ | — | PO | **Resolved 2026-11-06** (retain + remove access) and implemented. |
| B-03 | Rejection-reason list, all user-facing wording, English-only acceptance | S2 | Legal | Open. Wording now describes D6 accurately (see §10). |
| B-04 | Creator app screens | S2 | App team | Contract: frontend ch15 (updated for D6). Checklist §3. |
| B-05 | Super Admin screens | S2 | Admin FE | Contract: admin ch7 (updated for D6). Checklist §4. |
| B-06 | SMS DLT templates (MSG91) | S2 or accept | PO / Ops | Email-only until templates are registered; not pretended. |
| B-07 | Public page hosting + stable URL | S2 | PO / Ops | Set `ACCOUNT_DELETION_PUBLIC_PAGE_URL`. |
| B-08 | Shared `ADMIN_SERVICE_CREDENTIAL` on every service (incl. webhook, analytics, gmb, review, usage) — now also used by the six outbound services to read the restriction snapshot | **S1** for the worker and enforcement | Ops | Mismatch fails closed (step DEAD + alert; enforcement UNKNOWN → outbound held). |
| B-09 | Pager routing: `account_deletion.alert`, `account_restriction.not_ready`, `raw_event.dropped_purged_subject` (info) | S2 | Ops | Not in repo. |
| B-10 | ~~Analytics late events~~ | — | Backend | **Resolved in code** (tombstone + advisory-lock guard). Tombstone retention = B-01. |
| B-11 | §5.7 enforcement switched ON in all six services, **before** `ACCOUNT_DELETION_ENABLED` | S2 | Ops | Code complete; flag OFF by default. |
| B-12 | Generic 401 for pending accounts at login | S3 | PO | App shows a status-page hint. |
| B-13 | **Production Redis without authentication** — bound on `0.0.0.0`/`[::]` **without authentication**; external IPv4 access filtered since at least 2026-09-20 by the `sendlo-r1` `DOCKER-USER` rules (`sendlo-docker-firewall.sh`, persisted by systemd); the unidentified `13.203.57.126` exception (since ≥2026-05-13) was **removed on 2026-11-07**; still reachable without a password from every process on the shared host | **S1** | Ops | §9. Enforcement does not depend on Redis; the missing password remains a security blocker. |
| B-14 | **Production loads `docker-compose.override.yml`** (Postgres, RabbitMQ, MinIO, all API ports published; external IPv4 filtered by `sendlo-r1`, nginx :8010 open) | **S1** | Ops | §9. |
| B-15 | Razorpay cancellation never exercised against the real provider | S2 | Backend / Ops | Staging test-mode rehearsal. |
| B-16 | Production migration state — **verified 2026-11-07**: auth `7527306e842a` and admin `e2b6a4d91f73` (V1.1 prerequisites present), webhook recovered to `b7f2a5c8e913`, **`whatsapp` schema absent** (must be migrated before V1.1 or the deletion worker's whatsapp step cannot complete) | **S1** | Ops | Whatsapp migrations need separate approval. |
| B-17 | No verified Postgres/MinIO backup + restore | **S1** | Ops | Before any migration. |
| B-18 | Privacy policy, Play Data Safety declaration, refund policy | S2 | Legal / PO | Must reflect D6 (data retained after deletion). |
| B-19 | Meta tokens destroyed locally, not revoked at Meta | S3 | PO / Legal | Disclosed; results say `not_supported_by_integration`. |
| B-20 | Content already published on Google stays on Google | S3 | PO | Disclosed; counted in results. |
| B-21 | At-least-once email (one duplicate possible) | S3 | — | Disclosed. |
| B-22 | Collector UNKNOWN behaviour = 503 for affected pages (fail closed) | S3 | PO | Confirm (final audit §5.7.6 [Open]). |
| B-23 | Enforcement lag (measured 15.3 s): a just-restricted user's action may proceed for ≤15 s, or ≤60 s from the last successful refresh while auth is unreachable; known restrictions are never lost | S3 | PO | Documented bounded window; RabbitMQ push channel not built. |
| B-24 | Soft-deleted accounts cannot use the public flow | S3 | PO | Unchanged. |
| B-25 | Manual admin hard-delete still runs inline; under D6 it now also retains GMB/review history | S3 | PO | Note in release notes. |

---

## 3. Creator app integration checklist

Contract: [frontend ch15](../frontend-integration/15-account-deletion.md).

- [ ] Entry point hidden when `GET /api/v1/auth/public/deletion-request/info` is 404.
- [ ] All wording rendered from `info` (summary now states that historical records are kept).
- [ ] Confirmation checkbox; password, or deletion OTP for Google/Apple-only accounts.
- [ ] On success: clear tokens, show `cancel_until` / `deadline_at` (countdown from `server_time`).
- [ ] Status and cancel via the public OTP flow or the hosted page; token in memory only.
- [ ] Cancel only when `can_cancel`; 409 → re-fetch and show the current status.
- [ ] `progress[]` states rendered exactly: `deleted`, `retained` ("kept as historical record — not
      accessible"), `access_revoked`, `failed` ("delayed — our team is on it"), `in_progress`,
      `pending`, `scheduled`, `blocked`.
- [ ] COMPLETED worded as "account deleted, access removed, some historical records kept" — never
      "all data deleted".
- [ ] No "restore my old data" flow after re-registration.
- [ ] Store: in-app initiation (Apple 5.1.1(v)); Play data-deletion URL = stable URL (B-07); Data
      Safety declaration states data retained after deletion (B-18).

## 4. Admin frontend integration checklist

Contract: [admin ch7](../admin-frontend-integration/07-account-deletion-review.md).

- [ ] Approve/reject SUPER_ADMIN only; list/detail/health `users.read`; retry `users.hard_delete`.
- [ ] Queue with status and `user_id` filters; overdue highlighting.
- [ ] Detail: events, decision metadata, steps with attempts/next retry/error/`result`.
- [ ] Step results for `gmb-service`, `review-service`, `review-service:historical-retention`,
      `payment-service` shown as **retained** (counts, decision, `retention_period: open — D1`).
- [ ] Approve copy: deletion cannot start before `cancel_until`.
- [ ] Reject: fixed select of 4 codes; internal note.
- [ ] 409 → re-fetch, no automatic retry.
- [ ] Suspend is a separate action.
- [ ] Health page incl. alerts; failed/retrying steps visible.
- [ ] No control that reassigns retained records or forces completion.

---

## 5. Database migration execution order

All migrations are **additive** [V]. Each was applied locally; `alembic check` shows no drift for any
new table (pre-existing index-name drift in some services is unrelated and unchanged).

| # | Service | Revision | Down | What | Notes |
|---|---|---|---|---|---|
| 0 | auth | `7527306e842a` | `c2e6f4a8d915` | user_identities (pre-V1.1) | Prerequisite; prod may lack it (B-16) |
| 1 | auth | `d1f4a7c9e2b6` | `7527306e842a` | deletion requests + events, `users.deletion_requested_at` | |
| 2 | auth | `e3a9c5b1d7f2` | `d1f4a7c9e2b6` | progress columns, notification outbox | |
| 0' | admin | `e2b6a4d91f73` | `b7e4f2a9c153` | review permissions (pre-V1.1) | Prerequisite |
| 3 | admin | `f8c2d6a1b4e9` | `e2b6a4d91f73` | review permission seed | |
| 4 | admin | `b5d9e3a7c1f4` | `f8c2d6a1b4e9` | worker columns, heartbeats | |
| 5 | analytics | `c4f1a8e2d6b9` | `a0e1c9f3b2d4` | `purged_subjects` | up/down/up tested |
| 6 | review | `e1a7c3f9b2d5` | `b5d8f2a91c47` | `account_restriction_snapshot` | |
| 7 | automation | `e2b8d4a1c3f6` | `d3a6f8c2b715` | same | |
| 8 | instagram | `e3c9a5b2d4f7` | `e8f2a4c6b910` | same | |
| 9 | gmb | `e4d1b6c3a5f8` | `d8b3f1a6c2e4` | same | |
| 10 | whatsapp | `e5e2c7d4b6a9` | `b7c4a1e8f2d9` | same | |
| 11 | notification | `e6f3d8e5c7b1` | `c3d8f6a1b524` | same | |

**Order:** backups → auth (0–2) → the six outbound services (6–11) and analytics (5) → admin (0'–4)
→ new API containers → `account-deletion-worker` last. Always migrate **from the new image**
(`docker compose run --rm --no-deps <svc> alembic upgrade head`). New code against an unmigrated
schema fails; old code ignores the new tables. The D6 changes need **no** migration (the GMB detach
uses the existing `google_user_id` column).

**Downgrade:** possible for all, but **never** after real deletion requests exist (drops request,
event, notification and tombstone tables). Roll back code instead.

---

## 6. Worker operational readiness checklist

Guarantees [V]: CAS transitions on the DB clock; `SKIP LOCKED` claims with fenced writes; lease
expiry recovery; exponential backoff → DEAD → SUPER_ADMIN re-arm; `DEPENDS_ON` ordering
(`review-service:historical-retention` after `review-service`; identity step last); forward-only;
COMPLETED only when every step is COMPLETED; completion confirmation retried; plan sync migrates
superseded never-run steps without discarding executed history.

- [ ] Worker deployed with the admin image tag; URLs + shared credential set (B-08).
- [ ] Defaults reviewed (lease 300 s, batch 50, retry 60 s–6 h, max attempts 10).
- [ ] Health shows `worker.running: true`; alerts routed (B-09).
- [ ] Staging: kill worker mid-operation → re-claim after lease; credential mismatch → DEAD + alert.
- [ ] `OPERATION_BLOCKED_ON_DEPENDENCY` treated as a fault (no step is blocked since D6).

## 7. Data cleanup verification checklist (staging, synthetic users only)

| Step | Expected after the request completes |
|---|---|
| automation, webhook, instagram, whatsapp, notification, usage | user rows/keys deleted; Meta revocation reported as unsupported |
| gmb-service | grant revoked; tokens/email/scope cleared; `google_user_id = deleted-account:<id>`; consents revoked, schedules/series/audit schedules cancelled, queued photos failed; **all history + MinIO objects retained**; `left_on_google` counted |
| review-service | businesses/locations/campaigns inactive (public page 410); **nothing deleted** |
| review-service:historical-retention | refuses while collection active; records retained counts, D6 decision, D1 open |
| payment-service | AUTO subscription cancelled at the provider (test mode); invoices/payments retained |
| analytics-service | personal raw events + per-user aggregates deleted; tombstone written; late event refused |
| auth avatar + identity | avatar deleted; identity removed last; login/refresh/old JWT fail |

Then: re-register with the same email and phone → new id, empty account; reconnect the same Google
account → new GMB account row, no old locations; progress shows `retained`/`access_revoked`;
COMPLETED email sent once, with the retained-data wording; no PII in logs.

## 8. Analytics late-event remediation — IMPLEMENTED

`analytics.purged_subjects(subject_hash, purged_at)` stores `sha256("sendlo-purged-subject:v1:" +
user_uuid)`. The purge takes the subject's advisory lock **exclusively**, writes the tombstone and
deletes the rows; every write path (`record`, `record_client_event`) takes the lock **shared**,
checks the tombstone and refuses (`raw_event.dropped_purged_subject`). An ingest racing the purge
either finishes first (and is deleted) or waits and is refused — covered by a real two-connection
test. DLQ replays at any later time are refused too.

**Accuracy:** the hash is **pseudonymous, not anonymous** — anyone holding the UUID (which survives
in D6-retained review/GMB/billing rows) can recompute it. It holds no email, phone, name or IP. Its
retention period is **D1 (open)**; deleting a row re-opens the gap for that user.

---

## 9. Security remediation plan: production Redis and exposed ports

Status after the 2026-11-07 read-only preflight: an **R1-equivalent firewall already exists** (`sendlo-r1`, since ≥2026-09-20, persisted by systemd); its unapproved Redis exception for `13.203.57.126` was **removed on 2026-11-07** with owner approval. R2–R4 are still **not executed** (each step needs separate approval):

| Phase | Action |
|---|---|
| R0 | External reachability test of every published port; firewall inventory; Redis client count (no values printed) |
| R1 | Host/cloud firewall: only 80/443 (+ SSH from admin IPs); `DOCKER-USER` chain |
| R2 | Stop loading `docker-compose.override.yml` in production (prod file publishing only nginx) |
| R3 | Redis `requirepass`/ACLs, `REDIS_URL` updated in every service in one window |
| R4 | Compromise review and secret rotation (RabbitMQ, MinIO, Postgres, `ADMIN_SERVICE_CREDENTIAL`, JWT secret) as warranted by R0 |

Account-restriction enforcement **no longer depends on Redis** (§5.7.8 fallback implemented), so R3 is
no longer a prerequisite for enforcement — but R1/R2 remain S1 for any deployment.

## 10. Legal and privacy sign-off checklist

- [ ] **D1** periods for every retained category (billing, login attempts, audit receipts, backups,
      D6-retained review/customer/GMB history, analytics tombstone).
- [x] **D6** decided by the product owner (retain, remove access, no inheritance) — **legal to
      confirm the lawful basis** for retaining third-party customer data after the account holder
      leaves, and the controller/processor position.
- [ ] Wording in `deletion_copy.py` (summary, categories, emails, public page) approved.
- [ ] Rejection grounds (4 codes) approved.
- [ ] Privacy policy states that historical records are retained after deletion and that a new
      account does not regain them.
- [ ] Play Data Safety declaration: "data deleted on request" must not be declared as total
      deletion; retained categories listed.
- [ ] Apple 5.1.1(v): in-app initiation + public URL.
- [ ] DPDP Act review (erasure obligations vs D6 retention; grievance contact).
- [ ] Refund policy (outside this process).
- [ ] English-only acceptance or translations.

---

## 11. Deployment and rollback plan (not authorised; each step needs approval)

### 11.1 Flag-OFF (dark) deployment — conditions

1. Production infrastructure exposure fixed (R1 at minimum; R2 planned).
2. Production migration state verified read-only (B-16).
3. PostgreSQL backup completed; MinIO backup completed; **restore tested** (B-17).
4. Shared service credentials configured on every service (B-08).
5. Staging deployment rehearsed: §5 order, §6 rehearsals, §7 verification with flags ON in staging.
6. Rollback procedure (§11.3) reviewed by on-call.
7. Commit/branch/review/CI of the V1.1 work (separately approved).

Steps: backup → build images → migrate auth → migrate analytics + six outbound services → recreate
those services → migrate admin → recreate admin → start worker → smoke (`/health`; deletion routes
404; `deletion-requests/health` ok; normal login, DMs, posts, WhatsApp, notifications unaffected
with enforcement OFF) → soak ≥48 h.

### 11.2 Public launch — conditions

D1 legally resolved · D6 implementation verified in staging · creator app integration complete ·
Super Admin UI complete · stable public URL · privacy policy approved · Play Data Safety completed ·
analytics late-event guard deployed (done in code) · enforcement ON in all six services and
verified (fallback; Redis not required) · pager routing · email/SMS decision · Razorpay test-mode
rehearsal · full integration tests passing in staging. **A green backend test suite alone does not
authorise launch.**

Launch order: set URL/contact/retention notice → `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED=true` on
the six services, verify `account_restriction.not_ready` is silent → `ACCOUNT_DELETION_ENABLED=true`
→ release apps → watch daily for 14 days.

### 11.3 Rollback

- Code: redeploy previous images; migrations stay (old code ignores them).
- Deletion flag OFF: no new requests; open requests continue (do not stop the worker while requests
  exist).
- Enforcement flag OFF: outbound actions resume for everyone, **including restricted users** — only
  if enforcement itself misbehaves, and only with PO approval.
- Never downgrade migrations once real requests exist. Purges are irreversible; restoring a backup
  would undo users' deletions and is a legal decision.

---

## 12. GO / NO-GO

| Release | Recommendation |
|---|---|
| Public launch (flag ON) | **NO-GO** — D1, wording, privacy policy, Data Safety, both frontends, URL, pager and SMS decision outstanding. |
| Flag-OFF deploy | **Conditional GO** after §11.1 (infrastructure S1 items first). |
| Production-ready claim | **Not made.** |

## 13. Decisions required from the product owner

1. D1 retention periods (with legal), including for D6-retained history and the analytics tombstone.
2. Confirm D6 wording with legal (lawful basis for retaining customer data after the account goes).
3. Wording and rejection-reason sign-off; English-only or translations.
4. SMS: register DLT templates (and approve a small SMS phase) or accept email-only.
5. Public URL and hosting.
6. Approve R0 (read-only) and then R1–R4 production security windows.
7. Approve the read-only production migration-state check, backups and a restore test.
8. Collector behaviour when restriction state is UNKNOWN (503 now) — confirm.
9. Accept the bounded enforcement lag (≤15 s; ≤60 s from the last successful refresh if auth is down) or approve the RabbitMQ push channel.
10. Pager owner and tool.
11. Login wording for pending accounts; soft-deleted accounts self-requesting deletion.
12. Accept disclosed limitations (Google content stays, Meta tokens not revoked at Meta, duplicate
    email possible, manual hard-delete inline).
13. Release path: commit to a branch + staging rehearsal → flag-OFF deploy → launch, each separately.
