# Unified Notifications (Mobile Push + In-App) — Audit

> **Status:** audit only. No application code, migrations, environment variables, preferences or user data
> were changed. No push notification was sent.
> **Date:** 2026-12-22
> **Revisions audited:**
>
> | Repo | Branch | Commit |
> |---|---|---|
> | backend | `origin/main` | `df451b0` |
> | website `sendlo-frontend` | `main` | `2efa699` |
> | mobile `sendlo-mobile` | `main` | `37817bf` |
>
> The separate mobile analytics checkout no longer exists. It was merged into `sendlo-mobile`.
>
> **Method:**
> - Static reading of all three repos.
> - Read-only checks on production: unauthenticated HTTP requests, `docker ps`, environment variable *names and
>   presence only*, `SELECT` counts inside `BEGIN READ ONLY … ROLLBACK`, and log greps.
> - **Not done:** the notification-service test suite was **not run** for this audit. No device test was done.
>
> **Legend:** **PASS** = meets the requirement. **PARTIAL** = some of it works. **FAIL** = exists but is
> wrong or unsafe. **NOT IMPLEMENTED** = absent.

---

## 0. Executive summary

The backend notification **platform** is solid and live. It already has:
- PostgreSQL outbox and delivery log, in-app feed, device-token registry and channel preferences
- three push providers (APNs, FCM v1, Web Push)
- a RabbitMQ consumer, a scheduled poller and a dispatch worker
- an admin-only internal API

The public Nginx routing problem seen earlier is **fixed**: public requests now reach FastAPI and get 401.

What is missing is almost everything **around** the platform:

1. **Only one event produces notifications.** Of the 17 RabbitMQ events the consumer binds,
   `workflow_step.failed` is the only one that produces anything (plus 3 scheduled checks). Production has
   seen just **2 in-app notifications ever**, and none since 2026-09-18.
2. **Push does not work anywhere.**
   - Production has no APNs, FCM or VAPID credentials.
   - The mobile app has `expo-notifications` installed but never imports it, and it has no plugin, no FCM
     file wiring and no APNs entitlement.
   - The website has no service worker.
   - Production has 0 device tokens.
3. **The dispatch worker processes all channels in one transaction with no exception isolation.**
   - One unexpected provider exception rolls back the whole tick and crash-loops the worker. That blocks
     in-app and email too.
   - It can also **re-send emails** that already went out in the rolled-back tick.
4. **Device-token lifecycle gaps.**
   - Nothing unregisters on logout.
   - Nothing stops one physical token from being registered to two users.
   - There is no validation and no clean-up.
5. **Preferences are channel-only.** There are no categories, and no MANDATORY or security tier is in use.
   Every production template is OPTIONAL.
6. **3 of 4 seeded `action_url`s 404 on the website**, and 2 of 4 push deep links have no matching mobile
   route.
7. **The website polls every 30 s.** There is no real-time channel. A reusable WebSocket pattern already
   exists in whatsapp-service.
8. **1 message sits in `notification_events.dlq`.** It failed with a pydantic validation error on
   2026-12-21 and has not been investigated.

---

## 1. Architecture

```
                        ┌───────────────────────────── producers (RabbitMQ topic exchange: sendlo.events) ─────────────────────────────┐
                        │ auth-service · instagram-service · automation-service · webhook-service · gmb-service · payment-service ·   │
                        │ review-service (outbox)                                                                                       │
                        └──────────────────────────────────────────────┬────────────────────────────────────────────────────────────────┘
                                                                       │ 17 routing keys bound
                                                                       ▼
 ┌──────────────────────────────────────────────── notification-service (4 containers) ─────────────────────────────────────────────────┐
 │                                                                                                                                       │
 │  notification-event-consumer ──► RulesEngine.handle_event ──(only workflow_step.failed has an extractor)──┐                          │
 │       queue notification_events, DLQ notification_events.dlq                                              │                          │
 │                                                                                                           ▼                          │
 │  notification-scheduled-poller ──► scheduled checks (sub expiring / usage / IG token expiring) ──► notification_deliveries (OUTBOX,  │
 │       + campaign materialisation                                                                    status PENDING, dedup indexes)    │
 │                                                                                                           │                          │
 │  notification-dispatch-worker  (poll 15 s, batch 50, ONE transaction for EMAIL+IN_APP+PUSH) ◄──────────────┘                          │
 │       ├─ EMAIL   ──► SMTP (smtp.gmail.com)                                     [live]                                                │
 │       ├─ IN_APP  ──► in_app_notifications row (idempotent on delivery_id)       [live]                                                │
 │       └─ PUSH    ──► one row per valid device_tokens row                                                                              │
 │                     ├─ IOS     ──► ApnsProvider        (HTTP/2, api[.sandbox].push.apple.com)   [no credentials in prod]          │
 │                     ├─ ANDROID ──► AndroidPushProvider (FCM HTTP v1, service-account OAuth)       [no credentials in prod]          │
 │                     └─ WEB     ──► WebPushProvider     (VAPID, pywebpush)                         [no credentials in prod]          │
 │                                                                                                                                       │
 │  notification API (FastAPI) ── /api/v1/notifications/*  (creator JWT)                                                                 │
 │                             ── /api/v1/internal/*       (admin/service auth; NOT routed by public Nginx)                             │
 └───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────┘
            ▲  HTTPS (api.sendlo.app → sendlo-nginx → notification_service upstream)
            │
   ┌────────┴─────────┐                      ┌──────────────────────────┐
   │ Website (Next 15) │  polls unread-count  │ Mobile (Expo SDK 58)     │  in-app feed only; no push code
   │ bell + popover    │  every 30 s          │ /activity inbox + badge  │
   └───────────────────┘                      └──────────────────────────┘
```

Data stores: PostgreSQL schema `notification` (Alembic head `f4d9a2b6e5c1`, matches production). Redis is not
used by notification-service.

---

## 2. Database schema, migrations, retention

### 2.1 Tables

| Table | Purpose | Key columns / constraints | Indexes |
|---|---|---|---|
| `in_app_notifications` | the user's feed | `user_id`, `notification_key`, `delivery_id` FK (no `ondelete`), `title(200)`, `body`, `icon_url`, `action_url(500)`, `is_read`, `read_at`, `created_at` | `ix_in_app_notifications_user_unread (user_id, is_read, created_at)`; partial unique `ux_in_app_notifications_delivery_id` |
| `device_tokens` | push registry | `user_id`, `platform` (IOS/ANDROID/WEB), `device_id(255)`, `credential` JSONB, `is_valid`, `last_used_at` | unique `uq_device_tokens_user_device (user_id, device_id)`. **No uniqueness on the token itself** |
| `notification_preferences` | one row per user | `marketing_opt_in` (default false), `optional_channels` JSONB (default `{"email":true,"push":true,"in_app":true}`) | PK / user unique |
| `notification_deliveries` | outbox + delivery log | `recipient_user_id`, `channel`, `status`, `attempts`, `next_attempt_at`, `variables` JSONB snapshot, `device_token_id` FK (no `ondelete`), template version | `ux_…_event_dedup` (non-PUSH), `ux_…_push_device_dedup`, 2× campaign dedup, `ix_…_status_retry`, `ix_…_recipient_created` |
| `notification_rules` | event/scheduled → template → channels | `trigger_type` EVENT/SCHEDULED_CHECK, `trigger_source`, `condition`, `channels` JSONB, `enabled` | — |
| templates / template versions | content per channel | `category` (AUTHENTICATION/ONBOARDING/AUTOMATION/BILLING/PRODUCT/SECURITY/SYSTEM), `preference_tier` (MANDATORY/OPTIONAL/MARKETING) | — |
| campaigns, purged_subjects, restriction tables | admin campaigns, H1 purge guard, account-restriction gate | — | — |

### 2.2 Migrations

Chain: `c8a1e5f3d942 → f3a1c8e2b479 → d6b2f4a9e173 → e1a7c9d4f286 → f4b8e1a7d395 → c3d8f6a1b524 → e6f3d8e5c7b1 → a7c3e9f1d2b5 → f4d9a2b6e5c1` (head).

| # | Finding | Result |
|---|---|---|
| M-1 | Production schema is at head `f4d9a2b6e5c1` | **PASS** |
| M-2 | Runbook still says notification head is `c3d8f6a1b524` | **FAIL** (doc drift) |
| M-3 | Retention: there is no purge job or TTL for `in_app_notifications` or `notification_deliveries`. The delivery log stores `variables` snapshots, which can be personal data, forever | **NOT IMPLEMENTED** |
| M-4 | `in_app_notifications.delivery_id` and `notification_deliveries.device_token_id` FKs have no `ondelete`. Deleting a device token that has delivery history fails, or needs manual nulling, unless the code handles it | **PARTIAL** (check `delete_for_user` against FK behaviour before retention work) |

### 2.3 Production data (counts only, read-only, 2026-12-22)

| Item | Value |
|---|---|
| device_tokens | 0 |
| in_app_notifications | 2 (1 unread), 2026-08-21 … 2026-09-18, keys `workflow_failed`, `subscription_expiring_soon` |
| notification_deliveries | 4 (EMAIL SENT 2, IN_APP SENT 2) |
| notification_preferences | 4 rows (1 marketing opt-in) |
| rules | 4, all enabled |
| templates | 13 (includes one admin "test" EMAIL template) |
| campaigns | 0 |
| purged_subjects | 0 |
| template tiers | **all OPTIONAL** (categories AUTOMATION, BILLING, PRODUCT). No MANDATORY or SECURITY template exists |

---

## 3. APIs and authentication

### 3.1 Creator API (`/api/v1/notifications`, bearer JWT)

| Method & path | Auth dependency | Notes | Result |
|---|---|---|---|
| `GET /notifications?page&page_size` | `get_current_user_id` | page ≥ 1, size 1–100, offset pagination + `count(*)` | **PASS** (scaling: see §12) |
| `GET /notifications/unread-count` | current user | — | **PASS** |
| `POST /notifications/read-all` | current user | bulk UPDATE scoped to user | **PASS** |
| `GET /notifications/{id}` | current user | scoped by user, 404 otherwise | **PASS** |
| `POST /notifications/{id}/read` | current user | scoped by user | **PASS** |
| `GET /notifications/preferences` | current user | — | **PASS** |
| `PATCH /notifications/preferences` | `get_unrestricted_user_id` | merges keys; unknown key → 422 | **PASS** |
| `POST /notifications/device-tokens` | unrestricted user | upsert on `(user_id, device_id)` | **PARTIAL** (no validation, see S-3) |
| `DELETE /notifications/device-tokens/{id}` | current user | hard delete, scoped by user | **PASS** |
| `GET /notifications/device-tokens` (list my devices) | — | — | **NOT IMPLEMENTED** |
| delete / archive a notification | — | — | **NOT IMPLEMENTED** |
| real-time stream (WS/SSE) | — | — | **NOT IMPLEMENTED** |
| rate limiting on any notification route | — | none in the service | **NOT IMPLEMENTED** |

### 3.2 Internal API (`/api/v1/internal/*`)

- Templates, rules, deliveries, campaigns, dashboard and users all use `build_admin_service_auth_dependency`.
- The restriction-status router is also under `/internal`.
- The admin view of devices uses `DeviceTokenResponse`, which **excludes `credential`**. **PASS**
- Public Nginx has no `/api/v1/internal` location. A live request returns the Nginx 404. **PASS**

### 3.3 Tenant / user ownership

| # | Finding | Result |
|---|---|---|
| O-1 | Every feed, read, preference and device query is scoped by the JWT `user_id`. There is no client-supplied user id anywhere | **PASS** |
| O-2 | Account-restriction gate: restricted users cannot change preferences or register devices, but can read, mark read and delete devices. The dispatcher skips restricted recipients and only sends admin rows to them | **PASS** |
| O-3 | Purged-subjects guard (H1) is checked before both rules-engine insert and dispatch | **PASS** |
| O-4 | **Cross-user token leak.** Uniqueness is only `(user_id, device_id)`. If user A signs out (no unregister, see MOB-8) and user B signs in on the same phone, both rows hold the same APNs/FCM token, so **A's notifications appear on B's session**. The handbook tells clients to DELETE before logout, but no client does | **FAIL** |

---

## 4. Providers and delivery flow

### 4.1 Flow

1. An event or scheduled check matches an enabled rule.
2. For each channel, `_dispatch_channel_for_recipient` checks, in order: purged subject, template exists,
   published version exists, then `_is_suppressed`:
   - MANDATORY is never suppressed
   - MARKETING requires `marketing_opt_in`
   - OPTIONAL follows `optional_channels[channel]`
3. A `notification_deliveries` row is inserted, PENDING and deduplicated. PUSH gets **one row per valid
   device**.
4. The dispatch worker polls every 15 s and claims up to 50 due rows per channel. Retries use backoff
   `[0, 60, 300, 1800, 7200]` s, and after 5 attempts the row is FAILED.
5. A non-retryable push result sets `device_tokens.is_valid = false`.
6. The push data payload is `{deep_link, image_url, notification_key}`.

### 4.2 Provider findings

| # | Finding | Result |
|---|---|---|
| P-1 | APNs provider: HTTP/2 (`h2` installed in the prod image), ES256 provider JWT, topic = bundle id, and the permanent reasons BadDeviceToken, Unregistered and DeviceTokenNotForTopic invalidate the token | **PASS** (logic) |
| P-2 | APNs signs a **new provider JWT on every request** (`app/providers/apns.py:55`). Apple expects the token to be reused for 20–60 min and returns `TooManyProviderTokenUpdates` when it is refreshed too often. This would hit as soon as volume exists | **FAIL** |
| P-3 | `APNS_USE_SANDBOX` is one global flag, with no per-token environment. Dev-client builds (sandbox tokens) and TestFlight/App Store builds (production tokens) cannot both work against one backend. A mismatch fails as `BadDeviceToken` and **invalidates the token** | **PARTIAL** |
| P-4 | APNs payload has no `badge`, `thread-id`, `apns-collapse-id`, `apns-push-type` review or category, so the app icon badge is not kept in sync | **PARTIAL** |
| P-5 | FCM v1: service-account OAuth token cached, and the permanent statuses UNREGISTERED, NOT_FOUND, SENDER_ID_MISMATCH and INVALID_ARGUMENT invalidate the token | **PASS** |
| P-6 | FCM message has **no Android `notification.channel_id` and no `priority`**. Android 8+ then uses the default "Miscellaneous" channel, and the app cannot let users control the channel | **PARTIAL** |
| P-7 | Web Push via pywebpush in `asyncio.to_thread`; 404 and 410 invalidate. Only `WebPushException` is caught, so any other error escapes (see D-1) | **PARTIAL** |
| P-8 | Credentials in production: `APNS_*`, `FCM_*` and `VAPID_*` are **all unset** (names checked, values not read). `APNS_USE_SANDBOX=true`. SMTP is configured | **NOT IMPLEMENTED** (push is not live) |
| P-9 | Tracked credential files in git: backend `secrets/AuthKey_*.p8` (2 files; whether they are APNs or Sign in with Apple keys is unknown) and a Firebase Admin SDK service-account JSON for project `sendlo-5398d`. Contents not printed. **These must be rotated and removed from git before they are used as push credentials.** Mobile `google-services.json` is tracked too. It is a client config and normally ships in apps, but its API key should be restricted by app and SHA in Google Cloud | **FAIL** (credential hygiene) |
| P-10 | Retries: 5 attempts with exponential backoff, then FAILED. Transient vs permanent errors are classified per provider | **PASS** |

### 4.3 Dispatch robustness (checklist 11: can push failures block persistence?)

| # | Finding | Result |
|---|---|---|
| D-1 | `_dispatch_tick` runs EMAIL, IN_APP and PUSH inside **one** `session_scope()` transaction, and `run_forever` has **no try/except** around the tick (`app/workers/notification_dispatch_worker.py:35-62`). Any exception a provider does not convert into a `ProviderResult` takes down the tick. Examples: `jwt.encode` on a malformed APNs key, or a non-`WebPushException` from pywebpush. When that happens: (a) the tick rolls back, including that tick's in-app rows; (b) the worker process exits and restarts in a loop; (c) **the same rows are retried every restart, so one poisoned PUSH row blocks all in-app and email delivery**. A push failure can therefore block in-app persistence | **FAIL** |
| D-2 | Because emails are sent inside the transaction before it commits, a rollback after an email was sent marks it PENDING again and **re-sends it** on the next tick | **FAIL** |
| D-3 | In the normal path, a push provider *result* (success or failure) never blocks in-app: each channel is its own delivery row, and in-app is written by its own row | **PASS** |
| D-4 | Due rows are selected without `FOR UPDATE SKIP LOCKED`. This is safe with exactly one dispatch worker, but **scaling to two workers would double-send**. Nothing documents this | **PARTIAL** |
| D-5 | No `SENDING` marker before an external call, so a crash between the provider call and commit re-sends (at-least-once). This is accepted in the code comments for EMAIL and IN_APP. For PUSH, a duplicate on screen is user-visible | **PARTIAL** |

---

## 5. RabbitMQ consumers, idempotency, duplicates

| # | Finding | Result |
|---|---|---|
| R-1 | Consumer `notification-event-consumer`: queue `notification_events`, dead-letter `notification_events.dlq`, bound to 17 routing keys: `user.registered`, `auth.security_event`, `instagram_account.connected`, `instagram_status.changed`, `workflow_step.failed`, `workflow.completed`, `payment.succeeded`, `payment.failed`, `payment.refunded`, `payment.dispute_created`, `subscription.created`, `subscription.activated`, `subscription.renewed`, `subscription.cancelled`, `subscription.expired`, `trial.started`, `trial.ended` | **PASS** (wiring) |
| R-2 | `_VARIABLE_EXTRACTORS` contains **only** `workflow_step.failed`. `handle_event` returns early for the other 16 bound events, which are acknowledged and dropped. `_CONDITION_MATCHERS` is empty | **NOT IMPLEMENTED** (16 of 17) |
| R-3 | Idempotency comes from DB unique indexes (event dedup, push-per-device dedup, campaign dedup) plus the in-app `delivery_id` unique index. The consumer does not use Redis dedup (`redis_client=None`). Redelivery cannot create duplicate rows | **PASS** |
| R-4 | **1 `handler_failed`** on 2026-12-21 15:26 UTC: pydantic `model_validate` failed, most likely shared-lib event-schema skew between a producer and this consumer's image. **1 message is in `notification_events.dlq`**. It was not opened, because it may contain user data. It needs investigation, and any replay needs approval | **FAIL** (open) |
| R-5 | Scheduled checks dedup per cycle (`subscription_expiring_soon`, `usage_threshold_reached`, `instagram_token_expiring_soon`) | **PASS** |

---

## 6. Event producer / consumer matrix

"Producer" was verified by scanning `git ls-files` across services, not from docs.

| Requirement (E) | Event(s) emitted today | Producer | Bound by notification consumer | Rule / extractor | Result |
|---|---|---|---|---|---|
| New reviews | `gmb.review.discovered` (`user_id`, gmb ids, `is_new`; **no rating, no text**; also fires on review **change** and on the **initial backfill** of first sync) | gmb-service | no | no | **NOT IMPLEMENTED** (producer exists; needs first-sync suppression + rating lookup) |
| Review-page funnel (Sendlo review links) | `review.private_feedback_submitted`, `review.review_collected`, `review.review_generated`, `review.review_generation_failed`, … (carry `business_id` / `location_id` / `campaign_id`, **no `user_id`**) | review-service (outbox) | no | no | **NOT IMPLEMENTED** (needs business → owner resolution; `private_feedback_submitted` is the valuable one) |
| AI replies generated / published / failed (GMB) | **none** | — | — | — | **NOT IMPLEMENTED: missing producer** |
| Automation completion | `workflow.completed` (status COMPLETED/FAILED/SKIPPED) | instagram-service | yes | no | **PARTIAL** (bound, dropped) |
| Automation failure | `workflow_step.failed` | instagram-service | yes | **yes**: rule `workflow_failed` → EMAIL + IN_APP + PUSH | **PASS** (only working event). Link problem: see LNK-1 |
| Instagram connect | `instagram_account.connected` | instagram-service | yes | no | **NOT IMPLEMENTED** (bound, dropped) |
| Instagram disconnect / token expired | `instagram_status.changed` (`connected`, `token_expired`) | instagram-service | yes | no | **NOT IMPLEMENTED** (bound, dropped). The scheduled IG-token-expiring check works |
| GMB disconnect | `gmb.status.changed` (only when a grant is retired) | gmb-service | no | no | **NOT IMPLEMENTED** |
| Post publish / schedule / failure (GMB posts) | **none** | — | — | — | **NOT IMPLEMENTED: missing producer** |
| Comments / DM automation | `comment.received`, `automation.matched`, `dm.sent`, `public_reply.sent` | automation / webhook / instagram | no | no | **NOT IMPLEMENTED**. These are high-volume; do **not** notify per event. At most a digest |
| WhatsApp automation outcomes | inbound `whatsapp_message.*` only; no outcome event | webhook-service | no | no | **NOT IMPLEMENTED: missing producer** |
| QR campaigns | `review.*` events tied to `campaign_id`; `link.clicked` is defined but **has no producer** | review-service | no | no | **NOT IMPLEMENTED** |
| Payments | `payment.succeeded` / `failed` / `refunded` / `dispute_created` | payment-service | yes | no | **NOT IMPLEMENTED** (bound, dropped) |
| Subscriptions / trials | `subscription.created` / `activated` / `renewed` / `cancelled` / `expired`, `trial.started` / `ended`, `entitlement.changed`, `plan.free_changed` | payment-service | yes (first 7) | no | **NOT IMPLEMENTED** (bound, dropped). The scheduled sub-expiring check works |
| Usage threshold | scheduled check | notification-service | n/a | yes | **PASS** (link problem LNK-1) |
| Account / security | `auth.security_event` (PHONE_CHANGED, SESSIONS_REVOKED, LOGIN_FAILED, GOOGLE_LINKED, GOOGLE_UNLINKED); `user.registered` | auth-service | yes | no | **NOT IMPLEMENTED**. The docstring says nothing consumes it; auth-service sends its own security emails directly |
| Account deletion | **none** | — | — | — | **NOT IMPLEMENTED: missing producer** (and a notification would hit a purged subject; needs design) |

**New producers needed:**
- `gmb.reply.generated`, `gmb.reply.published`, `gmb.reply.failed`
- `gmb.post.published`, `gmb.post.scheduled`, `gmb.post.failed`
- (optional) GMB photo / auto-fix outcome events
- WhatsApp automation outcome events

---

## 7. Nginx routing and CORS (checklist 6)

All checks were live, unauthenticated, against `https://api.sendlo.app` on 2026-12-22.

| # | Check | Observed | Result |
|---|---|---|---|
| N-1 | **Earlier issue: public requests returned 404/405 while direct requests returned 401** | `GET /api/v1/notifications`, `GET …/unread-count`, `GET …/preferences`, `POST …/device-tokens` and `POST …/read-all` all return **401** with the FastAPI envelope `Missing bearer token` through Nginx. `location /api/v1/notifications { proxy_pass http://notification_service; }` is present | **PASS (fixed)** |
| N-2 | Health | `/notification-service/health` → 200 healthy | **PASS** |
| N-3 | Internal routes not public | `/api/v1/internal/...` → Nginx 404 | **PASS** |
| N-4 | CORS preflight from `https://app.sendlo.app` | 200, `allow-origin` echoed, credentials allowed, `authorization` header allowed (shared-lib `CORSMiddleware`) | **PASS** |
| N-5 | Production `CORS_ORIGINS` includes `http://localhost:3000` | dev origin allowed in production | **FAIL** (low) |
| N-6 | WebSocket location for a notification stream | none (only `location = /api/v1/whatsapp/realtime/stream`, `proxy_read_timeout 3600s`) | **NOT IMPLEMENTED** (needed for Phase 3) |
| N-7 | Rate limiting at Nginx for notification routes | none | **NOT IMPLEMENTED** |

---

## 8. Mobile status (`sendlo-mobile`, Expo SDK 58, bundle `com.sendlo.mobile`)

### 8.1 Native and EAS configuration

| # | Item | Observed | Result |
|---|---|---|---|
| MOB-1 | Expo SDK / RN | `expo ~58.1.4`, RN 0.88.2, expo-router | **PASS** |
| MOB-2 | Bundle / package | iOS `bundleIdentifier` and Android `package` = `com.sendlo.mobile`; scheme `sendlo`; EAS `projectId` set; owner `druve` | **PASS** |
| MOB-3 | `expo-notifications` | dependency `~58.1.12` installed, but **not in `plugins` and not imported anywhere** | **NOT IMPLEMENTED** |
| MOB-4 | Android Firebase | `google-services.json` tracked (project `sendlo-5398d`, package matches) but **`android.googleServicesFile` is not set**, so prebuild/EAS does not wire it | **NOT IMPLEMENTED** |
| MOB-5 | iOS APNs capability | no `aps-environment` entitlement, no push capability config; EAS credentials need a push key for the app id | **NOT IMPLEMENTED** |
| MOB-6 | EAS profiles | base / development (dev client) / preview (APK) / production; submit production. A sandbox-vs-production APNs split is needed per profile (see P-3) | **PARTIAL** |
| MOB-7 | Android notification channel, icon, colour | not configured | **NOT IMPLEMENTED** |

### 8.2 Push (requirement A)

| Requirement | Status | Result |
|---|---|---|
| FCM / APNs token (native, via `getDevicePushTokenAsync`; the backend does **not** use the Expo push service) | no code | **NOT IMPLEMENTED** |
| Permission timing | no prompt anywhere | **NOT IMPLEMENTED** |
| Token registration / refresh (`addPushTokenListener`) | no code (`src/lib/device.ts` gives a stable `device_id` that can be reused) | **NOT IMPLEMENTED** |
| Multiple devices | backend supports N devices per user | **PASS** (backend) |
| Invalid token clean-up | backend sets `is_valid=false`; nothing deletes rows or re-registers | **PARTIAL** |
| Foreground / background / terminated handling | no `setNotificationHandler` or listeners | **NOT IMPLEMENTED** |
| Tap opens the correct screen | no `addNotificationResponseReceivedListener` / `getLastNotificationResponseAsync`. Deep links: see LNK-2 | **NOT IMPLEMENTED** |
| Logout unregisters the token (MOB-8) | `src/store/session.tsx` `signOut` calls logout, clears tokens and the cache; **no device-token delete** | **NOT IMPLEMENTED** (and see O-4) |

### 8.3 In-app centre (requirement B)

| Requirement | Where | Result |
|---|---|---|
| Inbox | `src/app/activity.tsx` (SectionList) | **PASS** |
| Unread count / badge | home `(tabs)/index.tsx` badge → `/activity`. No app-icon badge | **PARTIAL** |
| Read / unread, mark one, mark all | `src/hooks/use-notifications.ts` mutations + invalidate | **PASS** |
| History / pagination | infinite query, 25 per page | **PASS** |
| Pull to refresh | `RefreshControl` | **PASS** |
| Empty / loading / error states | skeleton, error with retry, empty state | **PASS** |
| Deep links | `src/hooks/use-open-notification.ts` opens only `/…` paths that pass `isRouteVisible`. Absolute web URLs, such as the `workflow_failed` `action_url`, are **ignored silently** | **PARTIAL** |
| Preferences screen | none on mobile | **NOT IMPLEMENTED** |

---

## 9. Website status (`sendlo-frontend`, Next 15 / React 19)

| # | Requirement (C) | Observed | Result |
|---|---|---|---|
| WEB-1 | Bell + unread badge | `src/components/layout/topbar.tsx`; badge caps at 99+ | **PASS** |
| WEB-2 | Dropdown | popover shows page 1 only (25 items); mark read on click; mark all | **PARTIAL** |
| WEB-3 | Inbox / history page, load more | none | **NOT IMPLEMENTED** |
| WEB-4 | Real-time updates | `useUnreadCount` polls every **30 s** (`refetchInterval: 30_000`); no WS/SSE. Production nginx log: 96× `unread-count` 200 in 96 h | **NOT IMPLEMENTED** (polling works as a fallback) |
| WEB-5 | No duplicates on reconnect | not applicable yet; React Query refetch replaces the list, so no duplicates today | **PASS** (today) |
| WEB-6 | `action_url` used as a raw `<a href>` with no scheme allowlist. Only admins write templates, but a `javascript:` URL in a template would run in every recipient's session | **FAIL** (defence in depth) |
| WEB-7 | Settings: marketing toggle + channel toggles. The push toggle says "Browser/app push notifications", but there is no web push | **PARTIAL** (misleading label) |
| WEB-8 | Web Push (service worker, VAPID subscribe, register `WEB` device) | none | **NOT IMPLEMENTED** (decision needed: is web push wanted?) |
| WEB-9 | Tests for the bell | none (only e2e mocks) | **NOT IMPLEMENTED** |

### Links and deep links (both clients)

**LNK-1 (website, FAIL):** 3 of 4 seeded `action_url`s point at routes that do not exist.

| Seeded `action_url` | Website route exists? |
|---|---|
| `/billing` | yes |
| `/usage` | **no** |
| `/settings/instagram` | **no** |
| `/automations/{id}` | **no** |

**LNK-2 (mobile, FAIL):** 2 of 4 push deep links have no matching route.

| Seeded push `deep_link` | Mobile route exists? |
|---|---|
| `sendlo://billing` | yes |
| `sendlo://usage` | yes |
| `sendlo://settings/instagram` | **no** (the app uses `/connected-accounts`) |
| `sendlo://automations/{id}` | **no** (the app uses `/instagram/automations`) |

---

## 10. Preferences (requirement D, checklist 9)

| # | Finding | Result |
|---|---|---|
| PR-1 | The backend is authoritative: suppression is decided at insert time in the rules engine, not by clients | **PASS** |
| PR-2 | Push on/off: `optional_channels.push` | **PASS** |
| PR-3 | Per-category preferences (e.g. reviews on, automation off): the model is channel-only | **NOT IMPLEMENTED** |
| PR-4 | Transactional / security kept apart from promotional: the tier model supports it (MANDATORY / OPTIONAL / MARKETING), but **no template uses MANDATORY**, and security notices are sent by auth-service outside this service | **PARTIAL** |
| PR-5 | Defaults: email, push and in-app are on (opt-out); marketing is off (opt-in) | **PASS** |
| PR-6 | Mobile preferences UI | **NOT IMPLEMENTED** |

---

## 11. Security findings (checklist 10 and general)

| # | Finding | Severity | Result |
|---|---|---|---|
| S-1 | Logs, last 96 h, all 4 notification containers: 0 hits for token, credential, key or authorization patterns. Only 401 warnings | — | **PASS** |
| S-2 | API responses (creator and admin) never return `credential` | — | **PASS** |
| S-3 | `RegisterDeviceTokenRequest{platform: str, device_id: str, credential: dict}` has no length limits and no per-platform shape check. A `device_id` longer than 255 → DB error (500). An arbitrary JSON blob is stored. There is no per-user device cap, so storage can be inflated | Medium | **FAIL** |
| S-4 | Cross-user token reuse on a shared device (O-4) | High | **FAIL** |
| S-5 | Session revoke (`auth.security_event` SESSIONS_REVOKED) and phone change do not invalidate device tokens, so push keeps going to revoked sessions | Medium | **FAIL** |
| S-6 | Tracked credential files in git (P-9) | High | **FAIL** |
| S-7 | Raw `href` from `action_url` (WEB-6) | Low | **FAIL** |
| S-8 | No rate limiting on the notification API (N-7); `POST /device-tokens` is the main target | Low | **NOT IMPLEMENTED** |
| S-9 | Dev CORS origin in production (N-5) | Low | **FAIL** |
| S-10 | Push payload content: titles and bodies come from templates and can include business names. Lock-screen privacy should be considered for security-category pushes (no codes or amounts) | — | design note |

---

## 12. Indexes, pagination, races, scaling (checklist 12)

| # | Finding | Result |
|---|---|---|
| X-1 | Feed and unread queries use `ix_in_app_notifications_user_unread (user_id, is_read, created_at)` | **PASS** |
| X-2 | Offset pagination + `count(*)` on every list call; cost grows with history (no retention, M-3) | **PARTIAL** (fine at current volume; move to keyset `(created_at, id)` with retention) |
| X-3 | `mark_all_read` is one bulk UPDATE; a notification arriving during it stays unread, which is correct | **PASS** |
| X-4 | Outbox claim without `SKIP LOCKED` (D-4) | **PARTIAL** |
| X-5 | Website polling at 30 s per open tab is about 2,880 requests per tab per day. A real-time signal removes most of this | **PARTIAL** |
| X-6 | One push row per device per event is fine, but there is no per-user rate or collapse policy for bursts (e.g. 50 reviews in a backfill) | **NOT IMPLEMENTED** |

---

## 13. Missing functionality (consolidated)

1. **Event coverage.**
   - Extractors and rules for the 16 bound-but-dropped events.
   - Bindings for `gmb.review.discovered`, `gmb.status.changed` and selected `review.*` events.
   - New producers for GMB reply and post outcomes.
2. **Dispatch isolation:** one transaction per channel or per row; the tick wrapped in error handling;
   poison-row quarantine; `SKIP LOCKED`.
3. **Device lifecycle:**
   - validation and caps
   - one physical token belongs to one user
   - list my devices
   - logout and session-revoke unregister
   - `last_used_at` written
   - stale clean-up
   - APNs environment per token
4. **APNs:** provider JWT cache; badge; collapse id.
5. **FCM:** Android channel id and priority.
6. **Retention** for the in-app feed and the delivery log.
7. **Categories** in preferences and on in-app rows, so feeds can be filtered and pushes can be muted per
   category.
8. **Correct links:** a single route map for website paths and mobile deep links.
9. **Mobile:** the full push integration (§8.2), a preferences screen, an app-icon badge.
10. **Website:**
    - a real-time refetch signal
    - an inbox page with load more
    - an `action_url` allowlist
    - an honest push label (or web push)
11. **DLQ** investigation; schema-skew guard.
12. **Credentials:** rotate and remove tracked keys; provision push credentials through the environment only.

---

## 14. Implementation phases (proposed; each phase needs separate approval)

Each phase ships behind flags, has its own tests, and is verified before the next starts.

**Phase 0: Hardening (backend only, no new features)**
- Dispatch: per-channel `session_scope`, try/except per row and per tick, quarantine a row after an
  unexpected exception (FAILED with a reason), `FOR UPDATE SKIP LOCKED` claiming. Fixes D-1, D-2, D-4.
- APNs provider JWT cached for about 50 min (P-2).
- FCM Android `channel_id` + priority (P-6).
- Device tokens:
  - request validation (length, per-platform credential shape)
  - a cap per user
  - on register, **invalidate the same token on other users' rows** (O-4)
  - `GET /notifications/device-tokens`
  - write `last_used_at`
- Retention worker: in-app 180 d read / 365 d any, delivery log 90 d. Values are a decision for the owner.
- Fix the seeded `action_url`s and deep links to real routes (data migration or admin template edit;
  needs approval).
- Rate limiting on `POST /device-tokens`.
- Investigate the DLQ message; fix the schema skew; replay only with approval.
- Runbook head correction.

**Phase 1: Event coverage (backend)**
- Extractors and rules, each with a template, tier and category:

  | Event | Tier |
  |---|---|
  | `instagram_status.changed` (disconnect, token expired) | OPTIONAL |
  | `instagram_account.connected` | OPTIONAL, in-app only |
  | `payment.failed` | MANDATORY BILLING |
  | `payment.succeeded`, `payment.refunded` | OPTIONAL |
  | `subscription.activated` / `cancelled` / `expired`, `trial.ended` | BILLING |
  | `auth.security_event` (PHONE_CHANGED, SESSIONS_REVOKED, GOOGLE_LINKED / UNLINKED) | MANDATORY SECURITY, in-app + push. No LOGIN_FAILED push (abuse / noise) |
  | `workflow.completed` | only status FAILED, or a daily digest |

- Reviews: bind `gmb.review.discovered`, notify only when `is_new` and the location's first sync is complete.
  This needs either a rating field on the event (producer change) or a lookup. Add
  `review.private_feedback_submitted` with business → owner resolution.
- New producer events in gmb-service: reply generated/published/failed, post published/scheduled/failed.
- Burst control: collapse per user, key and time window.
- On `auth.security_event` SESSIONS_REVOKED or PHONE_CHANGED, invalidate device tokens (S-5).

**Phase 2: Preferences by category**
- Migration: `notification_preferences.category_overrides` JSONB, e.g.
  `{"REVIEWS": {"push": false}}`. MANDATORY ignores overrides.
- Category column on `in_app_notifications`, so the feed can filter and clients can show an icon per
  category.
- API: extend `GET` / `PATCH /preferences` in a backwards-compatible way.
- Website settings UI by category; mobile preferences screen.

**Phase 3: Website real time + inbox**
- Reuse the whatsapp-service pattern: `POST /notifications/realtime/ticket` (30 s, single use) →
  `WS /api/v1/notifications/realtime/stream`. The dispatcher publishes a Redis "refetch" signal after
  committing an in-app row. REST stays the source of truth, which gives no duplicates on reconnect.
- New Nginx exact-match location with upgrade headers and `proxy_read_timeout 3600s`.
- Website: `/notifications` inbox page (load more), `action_url` allowlist (relative paths and
  `https://app.sendlo.app` only), polling kept as a fallback at 120 s while the socket is down.
- Web push only if the owner wants it (VAPID keys, service worker, permission UX). Otherwise relabel the
  toggle "App push notifications".

**Phase 4: Mobile push**
- `app.json` / `app.config.ts`: `expo-notifications` plugin (icon, colour, default channel),
  `android.googleServicesFile`, iOS push entitlement through EAS credentials (`aps-environment` development
  or production per profile).
- Permission prompt after sign-in at a meaningful moment (e.g. after the first automation or connection),
  never at cold start. Android 13+ runtime permission.
- `getDevicePushTokenAsync()` → `POST /notifications/device-tokens` (native token; the stable `device_id`
  from `src/lib/device.ts`), sent on launch/foreground and through `addPushTokenListener`.
- `setNotificationHandler` (foreground), `addNotificationResponseReceivedListener` +
  `getLastNotificationResponseAsync` (background and terminated tap) → router, using the route map from
  Phase 0. App-icon badge set from the unread count.
- Logout: `DELETE /notifications/device-tokens/{id}` **before** `POST /auth/logout`.
- New store builds (EAS) after approval.

**Phase 5: Credentials and rollout**
- Rotate the Firebase service account and the APNs key (P-9), remove them from git, and keep the
  replacements only in the production `.env` (owner action).
- Set the environment variables (§15) in a staging stack first.
- Enable per platform with flags: Android first (internal testing track), then iOS TestFlight, then
  production.

---

## 15. Required migrations and environment variables

### 15.1 Migrations (none created by this audit)

| Phase | Migration | Notes |
|---|---|---|
| 0 | `device_tokens`: `token_hash` (sha256 of the provider token) + unique partial index on valid rows, `apns_environment` (`sandbox`/`production`, nullable), `app_version`, `last_seen_at` | enables O-4 and P-3 fixes; backfill none (0 rows in prod) |
| 0 | `notification_deliveries`: index on `created_at` for retention; `ondelete SET NULL` for `device_token_id` | — |
| 0 | `in_app_notifications`: index on `created_at` for retention; `ondelete SET NULL` for `delivery_id` | — |
| 0 / 1 | data migration (or admin edits) for template `action_url` / `deep_link` and the new rules/templates | needs approval; touches seeded data |
| 2 | `notification_preferences.category_overrides` JSONB default `{}`; `in_app_notifications.category` (nullable, then backfilled from the template) | — |

### 15.2 Environment variables (names only; values are owner-provided, never committed)

| Variable | Service | Phase | Note |
|---|---|---|---|
| `FCM_PROJECT_ID` | notification | 5 | `sendlo-5398d` or a new project |
| `FCM_SERVICE_ACCOUNT_JSON` | notification | 5 | **rotated** key, sender-only role |
| `APNS_KEY_ID`, `APNS_TEAM_ID`, `APNS_AUTH_KEY_CONTENT` | notification | 5 | **new** .p8 key |
| `APNS_BUNDLE_ID` | notification | 5 | `com.sendlo.mobile` |
| `APNS_USE_SANDBOX` | notification | 5 | becomes a fallback only once tokens carry `apns_environment` |
| `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY`, `VAPID_SUBJECT` | notification | 3 (optional) | only if web push is approved |
| `NEXT_PUBLIC_VAPID_PUBLIC_KEY` | website | 3 (optional) | public key only |
| new flags, e.g. `NOTIFICATIONS_PUSH_ENABLED`, `NOTIFICATIONS_REALTIME_ENABLED`, `NOTIFICATION_RETENTION_ENABLED` | notification | 0–5 | default off |
| `REDIS_URL` | notification | 3 | for real-time signals (Redis has no auth on the prod host; see the host note) |
| `CORS_ORIGINS` | all | 0 | remove `http://localhost:3000` from production (owner change) |

---

## 16. Test plan

Rule: every new public endpoint gets integration tests. Tests run against a **disposable database**
(`DATABASE_URL` always set explicitly, never the dev or prod DB). Providers are mocked. **No real pushes**
are sent until the Phase 5 staging step, and only with approval.

**Backend (pytest, notification-service)**
1. Baseline: run the existing suite first and record the result. It was not run for this audit.
2. Dispatch isolation:
   - a PUSH provider raises `RuntimeError` → IN_APP and EMAIL in the same tick still commit
   - the row is quarantined
   - the worker loop survives
   - an email is not re-sent
3. Concurrency: two dispatch workers over the same 100 rows → each row is sent exactly once (`SKIP LOCKED`).
4. APNs JWT: N sends within 50 min → 1 signature; after expiry → refresh.
5. Device tokens:
   - validation (422 for an oversize `device_id` or a wrong credential shape)
   - cap reached → 409
   - user B registers A's token → A's row is invalidated
   - list returns no `credential`
   - delete by a non-owner → 404
   - restricted user → 403 on register
6. Rules: one test per new extractor. Each checks the variables, the tier suppression matrix
   (MANDATORY ignores opt-out, MARKETING needs opt-in), dedup on redelivery, a purged subject (no row), and
   a malformed payload (goes to the DLQ, no crash).
7. Reviews: first-sync backfill → 0 notifications; a new review after sync → 1; a changed review → 0.
8. Preferences: category override PATCH merges, rejects unknown categories, defaults unchanged for
   existing rows.
9. Retention: rows past the TTL are deleted in batches; unread rows inside the window are kept.
10. Real time: ticket single-use and expiry, a WS connection without a ticket refused, a signal published
    after commit only.
11. Nginx (Phase 3): config test in the compose stack; WS upgrade through Nginx; `/internal` still 404.

**Website (vitest + Playwright, never built while the user's dev server runs)**
- Bell: badge count, 99+, mark one, mark all, `action_url` allowlist (`javascript:` → not rendered as a
  link).
- Inbox page pagination.
- WS reconnect leads to a refetch with no duplicate items.
- Settings category toggles.

**Mobile (Jest)**
- Token registration on sign-in and on token refresh.
- Permission denied leads to no registration and no crash.
- Logout calls DELETE before logout.
- Notification tap routing for every route in the map, including unknown routes (safe fallback).
- Foreground handler.
- Preferences screen.

**Staging (Phase 5, approval required)**
- Dev-client build with sandbox APNs + a test FCM project → one test user, one device per platform.
- Foreground, background and terminated tap.
- Token rotation (reinstall).
- Logout and login as another user on the same device → no cross-delivery.

---

## 17. Deployment and rollback plan

**Order (each step approved separately; no staging environment exists today, so the staging stack is
a prerequisite for Phase 5)**

1. Rotate credentials (owner) and remove the tracked key files from git (history clean-up is a separate
   decision).
2. Backend release:
   - Back up the `notification` schema.
   - `alembic upgrade head` for notification-service only.
   - Deploy the 4 notification containers.
   - All new flags stay **off**.
   - Verify health, the 401 behaviour, `/internal` 404 and an unchanged consumer queue depth.
3. Enable Phase 0 behaviour (dispatch isolation is not flagged; retention is flagged, enabled after a
   dry-run count).
4. Enable Phase 1 rules one at a time through admin-service `PATCH /api/v1/admin/notifications/rules/{rule_id}`
   (`{"enabled": true}`; procedure and approvals in `PHASE1_EVENTS.md`, "Activation"). Watch delivery
   counts and the DLQ for 24 h each.
5. Website deploy (manual pm2 on the production host; no auto-deploy from main).
6. Mobile builds through EAS → internal testing / TestFlight → store review → production.
7. Set the push environment variables and turn on `NOTIFICATIONS_PUSH_ENABLED`: Android first, then iOS.

**Rollback**

| Problem | Action |
|---|---|
| A rule misbehaves | disable that rule (`enabled=false`); its PENDING deliveries can be marked SUPPRESSED by an approved query |
| Push problems | flag `NOTIFICATIONS_PUSH_ENABLED=false`; in-app and email are unaffected |
| Real-time problems | flag off; the website falls back to polling |
| Backend regression | redeploy the previous image. Migrations are additive (new nullable columns and indexes), so the old code runs on the new schema. `alembic downgrade` only if necessary, after a backup |
| Mobile | push code is gated by the server flag plus the permission prompt, so a bad build is neutralised server-side while a fix ships |

---

## 18. Checklist summary

| # | Checklist item | Result |
|---|---|---|
| 1 | Tables / migrations / retention | PARTIAL (schema PASS, retention NOT IMPLEMENTED, runbook drift) |
| 2 | Every API with its auth | PASS (gaps: list devices, rate limits) |
| 3 | Tenant / user ownership | PARTIAL (queries PASS; cross-user token reuse FAIL) |
| 4 | Providers and retries | PARTIAL (APNs JWT per request FAIL; no credentials) |
| 5 | RabbitMQ consumers, idempotency, duplicates | PARTIAL (idempotency PASS; 16 of 17 events dropped; 1 DLQ message) |
| 6 | Nginx routing and CORS | PASS (earlier 404/405 fixed); dev origin in prod FAIL (low) |
| 7 | Mobile token registration, permissions, lifecycle | NOT IMPLEMENTED |
| 8 | Website UI and WebSocket/SSE | PARTIAL (bell PASS; real time NOT IMPLEMENTED) |
| 9 | Preferences and defaults | PARTIAL (channels PASS; categories NOT IMPLEMENTED) |
| 10 | Logs for token / credential exposure | PASS (logs); FAIL (tracked key files in git) |
| 11 | Push failures blocking persistence | FAIL (single-transaction tick, no isolation) |
| 12 | Indexes, pagination, races, scaling | PARTIAL |
