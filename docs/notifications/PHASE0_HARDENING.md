# Unified Notifications — Phase 0 hardening

> **Status (2026-12-22):** implemented locally on backend branch `feature/unified-notifications`.
> Not pushed, not deployed, migrations not applied to any shared or production database, every new
> behaviour that can be switched is OFF by default. Audit: [UNIFIED_NOTIFICATION_AUDIT.md](UNIFIED_NOTIFICATION_AUDIT.md).
> Route map: [NOTIFICATION_ROUTE_MAP.md](NOTIFICATION_ROUTE_MAP.md).

Scope: backend (`notification-service`) only. No new event rules or templates, no category
preferences, no website or mobile changes, no web push, no credentials.

## 1. Dispatch reliability (audit D-1, D-2, D-4, D-5)

```
notification-dispatch-worker tick
 ├─ restriction set (once per tick)
 ├─ for channel in EMAIL, IN_APP, PUSH          ← a failing channel is logged; the next still runs
 │    └─ up to NOTIFICATION_DISPATCH_BATCH_SIZE times:
 │         ┌ transaction ─────────────────────────────────────────────┐
 │         │ SELECT … FOR UPDATE SKIP LOCKED LIMIT 1   (claim one row) │
 │         │ render → provider → mark SENT / retry / FAILED → COMMIT   │
 │         └───────────────────────────────────────────────────────────┘
 │         on an unexpected exception: ROLLBACK that row only, then in a NEW transaction
 │         mark it FAILED "quarantined: unexpected <ExceptionType> during dispatch"
 └─ a failing tick is logged; the loop sleeps and continues
```

- **One transaction per row.** An email that was sent is committed SENT before the next row is
  touched, so a later push failure can no longer roll it back and cause a resend. An in-app row is
  committed with its own delivery.
- **Concurrent workers.** `FOR UPDATE SKIP LOCKED` lets several dispatch replicas run: each claims a
  different row. Rows a tick has already handled are excluded for the rest of that tick (a row left
  PENDING, e.g. by the purged-subject guard, is not re-claimed in a loop).
- **Poison rows.** Quarantined rows are FAILED and never retried automatically; an admin can retry
  one (`POST /internal/deliveries/{id}/retry`). The stored reason names only the exception type.
- **Provider errors** no longer carry `str(exc)` (APNs, FCM, Web Push), which can embed the device
  token or endpoint URL. A bad APNs key, a malformed FCM service account or an unexpected pywebpush
  error is a retryable *result*, never an exception and never a reason to invalidate the device.
- **Idempotency** is unchanged: the outbox dedup indexes, and the in-app unique `delivery_id`.

**Remaining at-least-once case (documented, accepted):** if the process dies after a provider
accepted a message and before that row's transaction commits, the row is still PENDING and is sent
again. In-app writes are idempotent; an email or push can arrive twice. Closing it would need a
committed SENDING marker plus a reaper for rows stuck in SENDING; not done.

SMTP errors stored `str(exc)` in `last_error` (it can include the recipient address). Fixed in Phase 2
(E2): a failed SMTP send now records only a category and the exception class, plus the SMTP reply code
when there is one, e.g. `smtp rejected: SMTPRecipientRefused (SMTP 550)`. The categories are
`timeout`, `authentication`, `connection`, `rejected` and `unknown`. Rows written before the fix keep
their old text.

## 2. APNs and FCM

| Change | Detail |
|---|---|
| APNs provider token cache | Reused for `APNS_PROVIDER_TOKEN_TTL_SECONDS` (default 3000 = 50 min, allowed 1200–3500). Dropped on `ExpiredProviderToken` / `InvalidProviderToken`. One cache per process (the providers are singletons). |
| Per-device APNs environment | `device_tokens.apns_environment` = `sandbox` / `production`, sent at registration. Dispatch passes it to the provider, which picks `api.sandbox.push.apple.com` or `api.push.apple.com`. `APNS_USE_SANDBOX` is only the fallback for a device registered without one. |
| APNs headers | `apns-priority: 10` added. |
| FCM Android | `android.priority` = `FCM_ANDROID_PRIORITY` (default `high`), `android.notification.channel_id` = `FCM_ANDROID_CHANNEL_ID` (default `sendlo_default`). The mobile app must create that channel (Phase 4); until then Android uses its default channel. |

No credentials were configured and nothing was sent; all provider tests mock the HTTP boundary.

## 3. Device-token security

| Rule | How |
|---|---|
| Strict request validation | `platform` IOS/ANDROID/WEB; `device_id` 1–255 of `[A-Za-z0-9._:-]`; IOS `{device_token: 64–200 hex}`; ANDROID `{registration_token: 20–4096 of [A-Za-z0-9_:-.]}`; WEB `{endpoint, keys:{p256dh, auth}, expirationTime?}` with an **https endpoint on a known browser push service** (FCM, Mozilla, Windows, Apple), because the server POSTs to it; no extra keys; optional `apns_environment` (IOS only) and `app_version`. 422 otherwise; the error never echoes the token. |
| One valid row per physical token | `token_hash` = sha256 of the provider token (APNs lower-cased). Partial unique index `(platform, token_hash) WHERE is_valid`. Registering a token held by another user (or the same user under another device id) invalidates the older row first. A shared phone no longer receives the previous account's pushes. |
| Device cap | `NOTIFICATION_MAX_DEVICES_PER_USER` (default 10). Excess rows are deleted, invalid ones first, then the least recently seen; the device that just registered is always kept. |
| List my devices | `GET /api/v1/notifications/device-tokens` (JWT). Own rows only, valid or not; never `credential` or `token_hash`. |
| `last_seen_at` / `last_used_at` | Set on every registration / every successful push. |
| Rate limit | `POST /device-tokens`: `NOTIFICATION_DEVICE_REGISTER_RATE_LIMIT_PER_MINUTE` (default 10) per user, Redis fixed window, after the account-restriction check (403 first). **Fails open** if Redis is unreachable (registration keeps phones receiving pushes; the device cap still bounds storage). Honours `ENABLE_RATE_LIMIT`. |
| Session revocation | `auth.security_event` `SESSIONS_REVOKED` or `PHONE_CHANGED` (both sign other devices out) invalidates all of the user's devices. A still-signed-in device re-registers on its next launch. `LOGIN_FAILED`, `GOOGLE_*` do nothing. M-A Phase 2 (off until auth-service's `SESSION_REVOCATION_EVENTS_ENABLED`): each row records its session, a phone change keeps the device of the session that made it, a first number added switches nothing off, and `auth.session_revoked` covers logout, refresh-token reuse, suspension and deletion ([PUSH_SESSION_VALIDATION.md](PUSH_SESSION_VALIDATION.md#phase-2-registrations-bound-to-sessions)). |
| Session check (M-A Phase 1, 2026-12-24) | Off by default (`DEVICE_REGISTRATION_SESSION_CHECK_ENABLED`). On: registration asks auth-service whether the access token's session is still active before writing and again before committing (401 `SESSION_INACTIVE`, 503 when auth-service can't answer; nothing stored). A per-user lock makes the revocation above wait for a registration in flight (always on). Push is delivered only with this switch on. [PUSH_SESSION_VALIDATION.md](PUSH_SESSION_VALIDATION.md). |
| Logout | Until M-A Phase 2 is on, auth-service publishes no event on logout, so the client must `DELETE /notifications/device-tokens/{id}` **before** `POST /auth/logout` (it can find `{id}` by its `device_id` via the new GET). Phase 4 implements this on mobile. Keep doing so with Phase 2 on: `auth.session_revoked` is durable (stored with the revocation and retried) but not instant. |
| Unregister keeps history | `notification_deliveries.device_token_id` is now `ON DELETE SET NULL`; before this, deleting a device that had delivery history failed on the foreign key. |

Ownership and restriction rules are unchanged: every query is scoped by the JWT user; register is
refused for a restricted account; list and delete still work for one.

## 4. Retention

| Record | Kept | Measured from |
|---|---|---|
| In-app notification, read | 180 days | `created_at` |
| In-app notification, unread | 365 days at most | `created_at` |
| Delivery record (`notification_deliveries`) in a terminal status (SENT, DELIVERED, FAILED, BOUNCED, SUPPRESSED) | 90 days | `created_at` |
| Delivery record still PENDING or SENDING | **not deleted** at any age | — |

- Worker `notification-retention-worker` (new Compose service). `NOTIFICATION_RETENTION_ENABLED=false`
  by default: it idles. When enabled, `NOTIFICATION_RETENTION_DRY_RUN=true` (default) only counts.
- Batched: `NOTIFICATION_RETENTION_BATCH_SIZE` rows per transaction (`FOR UPDATE SKIP LOCKED`),
  at most `NOTIFICATION_RETENTION_MAX_BATCHES_PER_TICK` per pass. Each batch commits alone, so a
  stopped sweep resumes where it left off; a failing batch ends that pass and is retried next sweep.
- FKs: `in_app_notifications.delivery_id` is now `ON DELETE SET NULL`, so a delivery record ageing
  out (90 d) keeps the user's notification (up to 365 d).
- Logs: counts, cutoffs, batch count and duration only.
- One-shot: `python -m app.workers.notification_retention_worker --once` prints the counts as JSON
  (dry run). `--once --delete` deletes, and still requires both flags.

### Retention requirements check (before implementation)

| Possible requirement | Finding | Exception? |
|---|---|---|
| Billing / tax | Payments, subscriptions and invoices live in payment-service. Notification records are messages about billing, not billing records. | None |
| Security | Security notices and their evidence are sent and stored by auth-service (security emails, `LoginAttempt`); notification-service holds no security events. | None |
| Account deletion | Account-deletion notices use auth-service's own `account_deletion_notifications` outbox. The H1 purge already removes a user's notification data; retention only shortens. | None |
| Legal policy | No stated legal retention period exists for notification data; decision D1 of the account-deletion audit ("exact periods are open (legal)") still applies to the platform as a whole. | Flag for legal review before enabling |
| Operational | PENDING/SENDING delivery rows are never deleted (deleting one would silently drop a message). | Documented exception |

Effects to know before enabling (no exception implemented, the approved periods are used as given):
- **Campaign reports** count statuses from delivery records, so a campaign older than 90 days shows
  zero counts afterwards (production has 0 campaigns today).
- **Scheduled-check dedup** relies on the delivery row existing. A condition that stays true for
  more than 90 days (e.g. a still-connected Instagram account whose token expired) can notify again
  once per 90 days.
- A redelivered RabbitMQ event older than 90 days could notify again (practically impossible).

## 5. Safe notification links

See [NOTIFICATION_ROUTE_MAP.md](NOTIFICATION_ROUTE_MAP.md). In-app links are stored as safe relative
paths, push deep links only as `sendlo://<safe path>`, email buttons only on the app origin;
anything else is dropped at render time (dispatch and admin preview). Migration `c9a4d7e2f6b8`
republishes the five seeded templates with broken links; `dashboard_url` now points at `/instagram`.

## 6. Dead-letter message of 2026-12-21

Investigated from redacted metadata only (log key names, the pydantic model name, field path and
error type, image build dates, queue depths). The message payload was **not** read, and the queue was
not touched.

- `notification_events.dlq` holds 1 message (no other queue in the broker has a dead letter).
- Consumer log 2026-12-21 15:26:31 UTC: `rabbitmq.consume.handler_failed`, `1 validation error for
  UserRegisteredEvent`, field `email`, `string_type` ("Input should be a valid string").
- Cause: **deployment skew**. auth-service was redeployed 2026-12-21 15:21 UTC with the current
  shared-lib (Task 13: `email: str | None`, a phone-only sign-up publishes `email: null`). The
  notification containers were built 2026-12-17 with the older shared-lib (`email: str`).
- Fix: already on `main` in shared-lib (`cc5b5eb`); it reaches production when notification-service
  is rebuilt. Regression tests: a phone-only `user.registered` parses and is a no-op here, and every
  bound routing key has an event schema.
- The message is harmless to replay (notification-service has no rule for `user.registered`) or to
  discard; either needs separate approval, after notification-service runs the current shared-lib.
  Phase 2 E3 adds the tool for this: `notification_dlq_tool inspect` shows its event id without the
  payload, and `replay --event-id` moves only that message ([runbook §5.8](../operations/runbook.md)).
  The tool has no discard command; discarding still needs its own approval.
- Lesson: a shared-lib event-schema change must be followed by rebuilding **every consumer** of that
  event, not only the producer (see §8 step 1).

Also seen: queue `gmb_review_discovered_events` had 13 ready messages (not a dead-letter queue;
outside notification-service; not investigated).

## 7. Migrations

| Revision | Kind | Upgrade | Downgrade |
|---|---|---|---|
| `b5e2c8f1a9d3` | schema (+ a backfill) | `device_tokens` gets `token_hash`, `apns_environment`, `app_version`, `last_seen_at` (all nullable). Backfills `token_hash` from each row's credential (same rule as the code). Where two valid rows share a token, all but the most recently updated get `is_valid = false` (never deleted). Creates `ux_device_tokens_valid_token_hash`. Recreates `fk_notification_deliveries_device_token_id` and `fk_in_app_notifications_delivery_id` with `ON DELETE SET NULL`. Adds `ix_notification_deliveries_created_at`, `ix_in_app_notifications_created_at`. | Drops the indexes and columns; restores both FKs without `ON DELETE`. Rows invalidated by the duplicate step stay invalid (clients re-register). |
| `c9a4d7e2f6b8` | data | For each of five seeded templates whose published version is still the seeded one with the seeded link: archives it and publishes a new version (fixed id, next version number) with the corrected link. Skips templates an admin has republished. Re-running is a no-op. | Where the new version is still published: re-publishes the seeded version, archives the new one, and deletes it if no delivery references it. |

Production on 2026-12-22: 0 device tokens, 4 deliveries, 2 in-app rows; plain `CREATE INDEX` is fine.
Old code runs on the new schema (new columns nullable, FKs only relaxed), so the migration can run
before the deploy.

## 8. Deployment and rollback (each step needs separate approval)

1. Rebuild **all four** notification images (API + event consumer + scheduled poller + dispatch
   worker) from the release commit; this also brings the current shared-lib (fixes the DLQ cause).
2. Back up the `notification` schema. Run `alembic upgrade head` for notification-service from the
   new image (`docker compose run --rm --no-deps notification-service alembic upgrade head`).
   Check `alembic current` = `c9a4d7e2f6b8`.
3. Deploy the four containers plus `notification-retention-worker` (it idles: flag off).
4. Verify: `/notification-service/health`; public routes still 401 without a token, `/api/v1/internal`
   still 404; dispatch worker logs show ticks and no `row_failed`; the consumer's DLQ depth unchanged.
5. Later, separately approved: decide the DLQ message (replay or discard); enable retention in
   **dry-run** and read its counts; only then consider `NOTIFICATION_RETENTION_DRY_RUN=false`.

New environment variables (names and defaults only; none secret, none required — the defaults are
safe): `APNS_PROVIDER_TOKEN_TTL_SECONDS=3000`, `FCM_ANDROID_CHANNEL_ID=sendlo_default`,
`FCM_ANDROID_PRIORITY=high`, `NOTIFICATION_MAX_DEVICES_PER_USER=10`,
`NOTIFICATION_DEVICE_REGISTER_RATE_LIMIT_PER_MINUTE=10`, `NOTIFICATION_EMAIL_LINK_EXTRA_ORIGINS=` (empty),
`NOTIFICATION_RETENTION_ENABLED=false`, `NOTIFICATION_RETENTION_DRY_RUN=true`,
`NOTIFICATION_RETENTION_READ_IN_APP_DAYS=180`, `NOTIFICATION_RETENTION_UNREAD_IN_APP_DAYS=365`,
`NOTIFICATION_RETENTION_DELIVERY_DAYS=90`, `NOTIFICATION_RETENTION_BATCH_SIZE=500`,
`NOTIFICATION_RETENTION_MAX_BATCHES_PER_TICK=20`, `NOTIFICATION_RETENTION_POLL_INTERVAL_SECONDS=3600`.
`REDIS_URL` is already set for the notification API in production.

**Rollback.** Redeploy the previous images; the schema stays (old code ignores the new columns, and
`SET NULL` FKs only relax). Retention: set `NOTIFICATION_RETENTION_ENABLED=false` (deleted rows do not
come back; restore from the backup in step 2 if needed). Templates: `alembic downgrade b5e2c8f1a9d3`
re-publishes the seeded versions; `alembic downgrade f4d9a2b6e5c1` removes the schema change (read
§7 first). Client impact of a rollback: device registration accepts loose payloads again.

## 9. Tests

New: `tests/test_unified_notifications_phase0_{validation,providers,db,worker,retention,api}.py`;
updated: renderer, device-token API and rules-engine tests (links now restricted). The worker,
retention, consumer and API tests use real committed transactions and remove their own rows. Run
them only against a disposable database (`DATABASE_URL` set explicitly).

Results 2026-12-22 (throwaway local Postgres 16, a fresh database per run, no Redis, no RabbitMQ):

| Run | Code | Result |
|---|---|---|
| Baseline | `c75fa6e` (= `origin/main` + the audit doc) | 321 passed, 4 errors |
| Phase 0 | working tree of this branch | 453 passed, 4 errors |

The 4 errors are the same in both runs: `test_notification_routes_deletion_restriction.py` flushes a
local Redis, and none was running. They are environmental, not regressions.

Also checked: migrations upgrade → downgrade → upgrade clean; the SQL token-hash backfill equals the
Python hash and invalidates the older duplicate; the concurrency test fails when `SKIP LOCKED` is
removed (on a scratch copy), so it really detects double sends. Two defects were found and fixed by
these tests before commit: a bulk invalidation not reaching objects already loaded in the session
(`synchronize_session="fetch"`), and a delete batch exceeding its limit (ids are now selected first).
