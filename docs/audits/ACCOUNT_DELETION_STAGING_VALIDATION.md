# Sendlo V1.1 — Account Deletion: Release-Candidate Validation (pre-staging)

> **Date:** 2026-11-06 · **HEAD:** `6d09f71` (V1.1 uncommitted in the working tree)
> **Environment:** local Docker stack only (Postgres, Redis, RabbitMQ, MinIO, real auth-service
> container), synthetic data only. **No production system was accessed.** No deployment, no commit,
> no flag change: `ACCOUNT_DELETION_ENABLED` and `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED` are OFF
> (tests that exercise enforcement inject an enabled gate or a stub; the services' own default stays OFF).
> Companion documents: [final audit](ACCOUNT_DELETION_FINAL_AUDIT.md),
> [release readiness](ACCOUNT_DELETION_RELEASE_READINESS.md).

**Recommendation:** ready to **begin staging validation** once the staging prerequisites in §6.1 are
in place. **Not ready for public launch** (§9).

---

## 1. Verification scenarios → evidence

All results are from local runs on 2026-11-06. "Real" = real Postgres/Redis/MinIO and, where stated,
the real auth-service container; external providers (Google, Meta, Razorpay, SMTP) are faked at
their boundary.

| # | Scenario | Result | Evidence (test or measurement) |
|---|---|---|---|
| 1 | Lifecycle: 7-day cancel to the exact boundary, 14-day auto-approval, early approval waits for day 7, atomic transitions, 409 on lost races, duplicate submit → one row | **PASS** | auth `test_account_deletion_lifecycle.py`, `_concurrency.py`, `_api.py`; admin e2e `test_worker_drives_the_real_lifecycle_by_the_database_clock` |
| 2 | Delete an account → historical data remains | **PASS** | review `test_stop_collection_retains_everything_and_deletes_nothing`, `test_retention_record_…`; gmb `test_d6_revokes_and_destroys_access_but_retains_all_history_and_objects` (rows **and** MinIO objects) |
| 3 | Deleted identity cannot authenticate (login by email/phone, refresh, old access JWT) | **PASS** | auth `test_after_identity_purge_old_credentials_are_dead_and_re_registration_is_a_new_identity` |
| 4 | Same email + phone re-registration inherits nothing | **PASS** | same auth test (new id, no request); review `test_a_new_identity_never_sees_the_retained_records…` (404 / empty list); gmb `test_reconnecting_the_same_google_identity_creates_a_new_account_and_inherits_nothing` |
| 5 | Authorised administrative access | **PASS** (existing permissions only) | admin e2e health 403 for FINANCE / 200 for ANALYST; approve/reject SUPER_ADMIN-only (V1.1.1 RBAC tests); retry refuses BLOCKED; retained records are not reassignable and no new admin browsing surface exists (by design) |
| 6 | All six outbound services reject/defer for restricted accounts | **PASS** | automation (match suppressed), instagram (`MetaCallGuard`: DM given up, no Meta call), gmb (scheduled post + auto-reply excluded, rows untouched), whatsapp (send stays QUEUED, no Meta call), notification (delivery stays PENDING), review (public page 410) |
| 7 | auth-service unavailable | **PASS** | Measured with the real container stopped (§2): no restricted user ever answered ALLOW; state became UNKNOWN; nothing answered ALLOW after UNKNOWN. Unit: `test_no_snapshot_and_auth_down_is_unknown_never_allow`, wrong credential → UNKNOWN |
| 8 | Propagation latency | **MEASURED** | §2 |
| 9 | UNKNOWN never becomes ALLOW | **PASS** | gate tests (no snapshot, stale beyond 60 s, unreadable table); per-service UNKNOWN tests in gmb, whatsapp, notification, instagram (deferred via retry), review (503) |
| 10 | Analytics events cannot recreate purged personal data | **PASS** | analytics `test_late_and_replayed_events_for_a_purged_user_are_refused` (late, DLQ replay, payload-only, client events), `test_an_ingest_racing_the_purge_never_survives_it` (real two-connection race) |
| 11 | Worker never completes with an outstanding operation | **PASS** | admin `test_status_rule_never_reports_completed_while_anything_is_outstanding`, `test_a_blocked_dependency_is_never_run_and_never_completes`, e2e `test_a_blocked_dependency_keeps_the_real_request_in_deleting`, `test_d6_full_plan_completes_with_the_real_identity_purge_last` |
| 12 | Worker recovery | **PASS** | `test_worker_killed_after_claiming_is_taken_over_only_after_lease_expiry`, `test_two_workers_competing_for_one_operation_run_each_step_exactly_once`, `test_repeated_step_execution_is_harmless_and_recorded_once`, `test_graceful_shutdown_…`, `test_max_attempts_dead_letters_alerts_and_super_admin_rearm_recovers`, `test_superseded_blocked_step_is_replaced_not_stranded` |
| 13 | Review-service 503 when restriction state is unknown | **PASS** | `test_public_collector_http_contract_when_restricted_or_unknown` (HTTP: restricted → 410 `CAMPAIGN_INACTIVE`; UNKNOWN → 503 `TEMPORARILY_UNAVAILABLE`) |
| 14 | Notification retry and duplicate delivery | **PASS** | `test_failed_send_backs_off_by_db_clock_then_succeeds`, `test_max_attempts_dead_letters_and_is_counted`, `test_two_concurrent_dispatchers_send_each_notice_once`, `test_dispatch_sends_once_…`, `test_completed_notice_is_never_sent_for_a_request_that_is_not_completed`; a crash between SMTP accept and marking SENT can still produce **one** duplicate (documented at-least-once) |

---

## 2. Restriction propagation window (measured)

Real local auth container + review-service's real snapshot table and gate, refresh 15 s, staleness
60 s, polling every 0.25 s, synthetic user, three runs:

| Measurement | Result |
|---|---|
| Restriction created → gate answers RESTRICTED | 15.33 s, 15.37 s, 15.36 s |
| Restriction lifted → gate answers ALLOW | 15.33 s, 15.37 s, 15.31 s |
| auth-service stopped: restricted user ever ALLOW | **never** |
| auth-service stopped: state → UNKNOWN | after 67.5 s from the stop (= 60 s after the last successful refresh, plus polling) |
| ALLOW returned after UNKNOWN | **never** |

**Precise bound (corrects the earlier "15 s + 60 s" wording):** a newly created restriction can be
missed for at most `ACCOUNT_RESTRICTION_REFRESH_SECONDS` (15 s) while auth-service is reachable, and
for at most `ACCOUNT_RESTRICTION_MAX_STALENESS_SECONDS` (60 s) **from the last successful refresh**
while it is not. A restriction already known is never lost. Both values are configurable; lowering
the refresh increases auth-service read load (one tiny indexed query per service per interval).
Measured in staging again before launch (§6.2 step 9).

---

## 3. Test results (exact, local)

Full suites after all V1.1 work (2026-11-06):

| Service | Result | vs V1.1.3 baseline |
|---|---|---|
| auth-service | 421 passed | 0 failures (baseline 402 passed) |
| admin-service | 286 passed, 73 failed | **identical** 73 failures (same as unchanged HEAD) |
| review-service | 567 passed, 5 failed, 2 skipped | **identical** 5 failures |
| gmb-service | 4043 passed, 92 failed, 20 skipped, 1 error | **identical** 92 failures + 1 error; the extra timezone failure is **fixed** |
| analytics-service | 76 passed, 2 failed | identical 2 |
| automation-service | 299 passed | 0 |
| instagram-service | 366 passed | 0 |
| whatsapp-service | 378 passed | 0 |
| notification-service | 313 passed | 0 (after installing `h2` in the local test venv; 5 APNs tests need `httpx[http2]`, which the service's own requirements provide) |
| shared-lib | 230 passed | 0 |

Focused V1.1 suites (fresh run after restarting the local stack): auth 72 + 41, admin 47 (incl. the
real-auth e2e), review 13, gmb 41, analytics 5, instagram 4, automation 3, whatsapp 11, notification
2 — **all passed**.

### 3.1 Baseline failures — documented causes (all pre-existing, environment-only)

Every one of these fails identically on the unchanged HEAD in the same local environment; none
involves account deletion code.

| Service | Count | Cause |
|---|---|---|
| admin-service | 73 | Downstream services not running locally or holding a different `ADMIN_SERVICE_CREDENTIAL` → `401 UNAUTHORIZED` / `502` (payment, review, notification at :8024, usage, features, plans, subscriptions, dashboard, users, legacy hard-delete saga) |
| gmb-service | 63 | `AI provider configuration is currently unavailable` (no local AI provider config) — post-series service/worker/races/idempotency/auto-approval/topic/C2 |
| gmb-service | 6 | Windows host: `time.tzset` missing (2), SIGTERM shutdown tests (4) |
| gmb-service | ~23 | Knock-on/flaky in the same AI-dependent suites (`assert 2 == 1`, loop closed, C2 `retry` vs `discarded`) and a content-length setting (`1000 == 700`) |
| review-service | 5 | Windows host: SIGTERM / `add_signal_handler` `NotImplementedError` (4), one event-loop-closed flake |
| analytics-service | 2 | Committed aggregation rows left on 2026-06-02 by an earlier run (`assert 2 == 1`) |

CI runs on Linux with full service configuration; these must be re-checked there (§6.1).

### 3.2 GMB timezone failure — fixed (test only)

`tests/test_gmb_post_series_api.py::test_invalid_create_requests_are_422[start_date = yesterday]`
computed "today" with the runner's local `date.today()` while every payload uses
`time_zone="UTC"`; the service compares `start_date` with today **in the series timezone**. On an IST
host the local date runs a day ahead from 00:00 to 05:30 IST, so "yesterday" was valid in UTC.
Fix: `TODAY = datetime.now(timezone.utc).date()`. **No product code changed.** The file passes 25/25, including a run at 00:02 IST on 2026-11-07, when the IST date was a day ahead of UTC — the exact condition that broke it.

---

## 4. Migration dependency order

Prerequisites (may be missing in production — verify read-only first): auth `7527306e842a`, admin
`e2b6a4d91f73`.

```
auth:          c2e6f4a8d915 → 7527306e842a* → d1f4a7c9e2b6 → e3a9c5b1d7f2
analytics:     a0e1c9f3b2d4 → c4f1a8e2d6b9
review:        b5d8f2a91c47 → e1a7c3f9b2d5
automation:    d3a6f8c2b715 → e2b8d4a1c3f6
instagram:     e8f2a4c6b910 → e3c9a5b2d4f7
gmb:           d8b3f1a6c2e4 → e4d1b6c3a5f8
whatsapp:      b7c4a1e8f2d9 → e5e2c7d4b6a9
notification:  c3d8f6a1b524 → e6f3d8e5c7b1
admin:         b7e4f2a9c153 → e2b6a4d91f73* → f8c2d6a1b4e9 → b5d9e3a7c1f4
(* prerequisite)
```

All seven new migrations (analytics + six snapshot tables) are additive single-table creates; all
were applied, downgraded (analytics) and re-applied locally; `alembic check` shows no drift for any
new table. No cross-schema dependency exists, but **code** ordering does: auth (snapshot endpoint,
copy) before the six services' new code; the six services and analytics before admin's worker.

---

## 5. Remaining blockers

**Infrastructure (S1 — block any deployment):** production Redis has no authentication (external
IPv4 filtered by `sendlo-r1`; the `13.203.57.126` exception was removed 2026-11-07); production loads
`docker-compose.override.yml` (ports published, externally filtered except nginx :8010); default
Postgres/RabbitMQ credentials; production `whatsapp` schema absent; no *scheduled* backups (a verified
backup and an isolated restore drill exist, 2026-11-07); shared `ADMIN_SERVICE_CREDENTIAL` consistency
unverified.

**Legal:** D1 retention periods (billing, login attempts, audit receipts, backups, D6-retained
history, analytics tombstone); legal confirmation of the D6 retention basis for third-party
customer data; wording and rejection-reason sign-off; privacy policy; Play Data Safety declaration;
refund policy; English-only.

**Frontend:** creator app screens (web + mobile) per ch15; Super Admin screens per ch7; stable public
deletion URL and hosting.

**Operational:** pager routing (`account_deletion.alert`, `account_restriction.not_ready`); SMS
decision (DLT templates); Razorpay test-mode rehearsal; enforcement switched on in all six services
before deletion; staging measurement of propagation; on-call trained on runbook §5.1.

---

## 6. Staging deployment checklist

### 6.1 Prerequisites
- [ ] V1.1 committed on a branch and reviewed; CI green on Linux (re-check §3.1 baselines there).
- [ ] Staging is isolated from production (own DB, Redis, RabbitMQ, MinIO, secrets); **no**
      published infra ports; Redis with a password.
- [ ] Staging secrets: one shared `ADMIN_SERVICE_CREDENTIAL` on every service; SMTP to a test inbox;
      Google/Meta/Razorpay **test** credentials only.
- [ ] Synthetic accounts only — never production customer data.
- [ ] Postgres + MinIO snapshot of staging taken before migrating.

### 6.2 Rollout (staging)
1. Build all changed images from the branch.
2. `alembic upgrade head` from the new images in §4 order (prerequisites first); `alembic current` each.
3. Recreate auth-service; then analytics and the six outbound services; then admin-service; start
   `account-deletion-worker` last.
4. Smoke with **both flags OFF**: every `/health` healthy; deletion routes 404; outbound features
   (DM, WhatsApp send, GMB post/reply, notification, review page) behave exactly as before.
5. Turn `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED=true` on the six services; confirm no
   `account_restriction.not_ready` and unchanged behaviour for unrestricted users.
6. Turn `ACCOUNT_DELETION_ENABLED=true` on staging auth-service only.
7. Run every scenario in §1 end to end through the real APIs (time-shift the request with SQL in
   staging to day 7 / 14, as the local e2e tests do).
8. Re-register with the same email and phone; reconnect the same Google test account; confirm no
   inheritance.
9. Measure propagation (target ≤ refresh interval) and stop auth-service for 2 minutes to confirm
   UNKNOWN → defer/503 and recovery.
10. Kill the worker mid-operation; confirm lease takeover and completion.
11. Razorpay test-mode: AUTO subscription cancelled and verified; renewal protection inside the window.
12. Sign-off: QA, backend, ops, PO.

### 6.3 Rollback (staging and later production)
- Code: redeploy previous images; migrations stay (old code ignores the new tables).
- `ACCOUNT_DELETION_ENABLED=false`: new requests stop; **keep the worker running** so open requests
  are not stranded.
- `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED=false`: only if enforcement itself misbehaves (it lifts
  restrictions for everyone) — PO approval required.
- Never downgrade migrations once real requests exist; purges are irreversible.

---

## 7. Infrastructure remediation checklist (production; each step separately approved)

- [ ] R0 read-only: external reachability test of every published port; firewall inventory; Redis
      client count (no values printed); `docker compose ls` / files actually in use.
- [ ] R1 firewall: only 80/443 (+ SSH from admin IPs), including the `DOCKER-USER` chain.
- [ ] R2 production compose without `docker-compose.override.yml`; infra `expose` only; operator
      access via SSH tunnel to `127.0.0.1`.
- [ ] R3 Redis `requirepass`/ACLs; `REDIS_URL` updated on every service in one window.
- [ ] R4 compromise review; rotate RabbitMQ, MinIO, Postgres, `ADMIN_SERVICE_CREDENTIAL`, JWT secret
      as warranted.
- [ ] Read-only `alembic current` for every service; reconcile with §4.
- [ ] Backups of Postgres and MinIO with a **tested restore**.
- [ ] Pager routing for the alert codes above.

---

## 8. (intentionally left blank — see §6/§7 for actions)

## 9. Final GO / NO-GO

| Target | Decision | Conditions |
|---|---|---|
| Begin **staging** validation | **GO** | §6.1 prerequisites (isolated staging, secrets, synthetic data, CI green, commit approved) |
| **Production** flag-OFF deployment | **NO-GO until** §7 R1–R2, migration-state check, backups + restore, credential rollout, and a passed staging run |
| **Public launch** (flags ON) | **NO-GO** | legal (D1, D6 basis, wording, privacy policy, Data Safety), both frontends, stable URL, pager, SMS decision, Razorpay rehearsal, staging sign-off |

Production readiness is **not** claimed. Every production action requires separate approval.
