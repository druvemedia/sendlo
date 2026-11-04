# Account Deletion — Existing Implementation & Production Impact Audit

| | |
|---|---|
| **Status** | PROPOSED — audit and report only. **Implementation is not authorized** until the owner explicitly approves. |
| **Date** | 2026-11-04 |
| **Repository** | `C:\Project\sendlo\backend` |
| **Starting Git state** | Branch `main`, HEAD `219bdf86c0af7bb1010c8680d89497676b7384d9` ("updated the swager and added audit of refersh token"), up to date with `origin/main`, **working tree clean**. No concurrent changes were observed (re-checked just before writing this file). The ignored local files (`.env`, per-service `.env`, `__pycache__`, `.pytest_cache`, `.venv_test`) were not read or touched. |
| **Method** | Static source inspection only. No services were run, no database was queried, no production system was contacted. Policy text comes from the official Apple and Google pages, fetched on 2026-11-04. |
| **Related findings** | This report expands finding **F-03** in [`backend-documentation-coverage.md`](backend-documentation-coverage.md) §190 ("No creator self-service account deletion… P1 (mobile release)"). |

Evidence labels used throughout:
- **[C] Confirmed**: read directly in source at the cited line.
- **[I] Inferred**: follows from the confirmed code but hasn't been checked with a test or by running the code.
- **[U] Unknown**: can't be determined from the repository (production data or configuration, legal decisions).

---

## 1. Executive summary and readiness verdict

**Verdict: NOT READY. Store-compliant self-service deletion requires new backend work. About 40% of the needed machinery already exists and should be reused, not rebuilt.**

What already exists, and is good:
- auth-service has a coherent account-state model (`is_active` + `deleted_at`). It has admin soft-delete, restore, suspend, and hard-delete. Login, Google sign-in, Apple sign-in, and refresh all reject suspended or soft-deleted accounts [C].
- admin-service has a **SUPER_ADMIN-only, audited, cross-service hard-delete saga** (`users.hard_delete`). It has durable per-step state, per-step retry, and idempotent purge endpoints in 6 services. It revokes Apple refresh tokens before deleting the identity row [C].
- Every data-owning table is scoped to a single `user_id`. No workspace or team membership exists, so **deleting one user cannot remove another user's data** today [C].

What blocks a compliant feature:
1. **No user-facing deletion request exists at all** — no endpoint, table, state, or web form [C]. This is a store-release blocker for both Apple and Google Play.
2. **The existing hard-delete saga is incomplete.** It never calls **gmb-service, review-service, usage-service, analytics-service, or webhook-service**, none of which has a purge endpoint [C]. A "completed" hard delete today **leaves the user's Google Business Profile OAuth tokens (refresh token included, not revoked), GMB locations, reviews, posts, photos, and review-collector businesses and collected customer reviews** in place, along with MinIO objects (avatar, GMB photos, business images) [C/I].
3. **Hard delete doesn't cancel a live Razorpay AUTO subscription** [C]. A deleted user could keep being charged.
4. **Nothing outside auth-service learns that an account was suspended or deleted.** There is no user-lifecycle event. About 30 background workers and consumers (GMB reply automation, post scheduling, review sync, Instagram workflows/DMs, WhatsApp outbound, and others) keep acting for a restricted account until its data is purged [C/I].
5. **Saga concurrency and robustness gaps.** There is no guard against duplicate concurrent operations. The saga runs inline inside one HTTP request, and there is no reconciler for an operation left `IN_PROGRESS` [C].
6. **Likely latent bug [I]:** a soft-deleted user's email or phone passes the registration "already exists" check but is still held by the unique index. This is expected to surface as an unhandled `IntegrityError` (HTTP 500) at `/register/set-password`.

**Policy position (detail in §4):** a super-admin review step can be made compatible with both stores, but **only** under these conditions:
- the review is bounded in time and communicated to the user;
- access is restricted immediately;
- rejection is limited to narrow, documented grounds;
- the request ends in **real deletion or anonymization** — soft deletion alone is explicitly non-compliant for Google Play.

An open-ended "admin may approve whenever, or never" gate is **not** compliant.

---

## 2. Existing implementation findings

### 2.1 Account model and states (auth-service)

| Item | Location | Finding |
|---|---|---|
| `User` model | `auth-service/app/models/user.py:22-79` | [C] Columns: `name`, `email`, `phone`, `password_hash`, `google_id`, `email_verified_at`, `phone_verified_at`, `avatar_url`/`avatar_source`, `is_active` (L65), `deleted_at` (L70). Unique indexes on `lower(email)`, `phone`, `google_id` (L76-78) **include soft-deleted rows**. |
| Cross-service FK policy | `auth-service/app/models/user.py:1-10` | [C] No cross-schema FKs: every other service stores a bare `user_id`. Database cascades therefore **cannot** propagate deletion. Each service must purge itself. |
| `sessions` | `auth-service/app/models/session.py:31` | [C] Same-schema FK `ON DELETE CASCADE`. Holds the refresh-token hash, device, IP and user agent. |
| `user_identities` | `auth-service/app/models/user_identity.py:33,50` | [C] FK `ON DELETE CASCADE`. Holds the Apple refresh token, Fernet-encrypted, kept specifically for revocation. |
| `login_attempts` | `auth-service/app/models/login_attempt.py` | [C] No FK, keyed by identifier string (email/phone). **Deliberately retained** on hard delete (`user_repository.py:205-218`). No TTL or retention period is visible [I]. |
| State machine | `auth-service/app/services/admin_user_service.py:9-22` (module docstring) | [C] ACTIVE ⇄ SUSPENDED; ACTIVE/SUSPENDED → DELETED; DELETED → ACTIVE (restore). No "pending deletion" state. |

Actual semantics of the fields:
- `is_active=False, deleted_at=NULL` → **suspended**. Reversible. Sessions are revoked (`admin_user_service.py:128-153`).
- `deleted_at` set (always with `is_active=False`, `user_repository.py:173-185`) → **soft-deleted**. The row, PII, and email/phone uniqueness are all kept. Reversible via restore (`user_repository.py:187-194`). Apple tokens are **not** revoked (`admin_user_service.py:199-215`, docstring).
- Row absent → **hard-deleted**. Sessions and identities cascade. Login attempts remain.

### 2.2 Authentication paths

| Path | Location | Finding |
|---|---|---|
| Password login | `auth_service.py:326-382` | [C] Looks the user up excluding soft-deleted rows (L346-350). Checks `is_active` (L357). Generic 401. |
| Shared guard | `auth_service.py:384-397` `_reject_if_inactive` | [C] Rejects `deleted_at` or `!is_active` with the generic message. Used by the Google (L433-453, 501-507), Apple (L602-605, 649-653, 697-700) and L774 paths. |
| Refresh | `auth_service.py:1032-1066` | [C] Rejects a revoked session (L1047-1049) and a missing or inactive user (L1065-1067). Refresh-token reuse revokes the session. |
| Access-token validation (all services) | `shared-lib/sendlo_shared/security/dependencies.py:21-51` | [C] **Stateless JWT check only.** No user-status or revocation lookup. Default access TTL is **15 min** and refresh TTL **30 days** (`shared-lib/sendlo_shared/config/__init__.py:66-71`). After suspension or deletion, existing access tokens stay valid until they expire on every service except auth-service `/auth/me`. This is documented in `docs/frontend-handbook/15-mobile-integration.md:417`. |
| Registration duplicate check | `auth_service.py:197-212` | [C] Uses `get_by_email`/`get_by_phone` with the default `include_deleted=False`. A soft-deleted user's identifier **passes** this check. |
| Registration completion | `auth_service.py:274-292` | [C] Calls `create_verified_user` with no `IntegrityError` handling, and there's no global `IntegrityError` handler in `sendlo_shared` [C]. **[I]** For a soft-deleted identifier this is expected to fail at the unique index with a 500, *after* OTP verification. |
| User-facing account routes | `auth-service/app/api/v1/auth.py:78-486` | [C] Profile, avatar, password, email/phone change, sessions, `revoke-all`, logout, and Google/Apple unlink. **No delete-account route.** |

### 2.3 Admin control plane (admin-service)

| Item | Location | Finding |
|---|---|---|
| Permission gate | `admin-service/app/api/deps.py:133-145` `require_permission` | [C] Effective-permission check per request. |
| SUPER_ADMIN semantics | `admin-service/app/services/rbac_service.py:11,18-24` | [C] SUPER_ADMIN implicitly holds **every** permission code, including future ones. |
| Default role grants | `admin-service/alembic/versions/f3a8c2d1e6b9_init.py:44-54` | [C] `roles.manage`/`admins.manage` are seeded only to SUPER_ADMIN. `roles.py` exposes only `GET` (no role-permission editing API). Last-SUPER_ADMIN removal is guarded (`admin_management_service.py:63-69,119-120`). **[U]** Production role grants may differ from the seed. |
| Soft delete | `admin-service/app/api/v1/users.py:100-111` → auth `internal_users.py:134-144` | [C] Permission `users.delete`. Held by **ADMIN** (not SUPER_ADMIN-only) per `users.py:104-106`. Requires a reason. Audited as `user.deleted`. |
| Restore | `users.py:114-121` → `internal_users.py:147-156` | [C] Permission `users.restore`. |
| Hard delete (saga) | `users.py:124-158` → `admin-service/app/services/user_deletion_service.py:102-130` | [C] Permission `users.hard_delete`, granted to zero roles, so SUPER_ADMIN only (`alembic/versions/d3b7f92c460a_user_hard_delete_permission.py`). Reason required. Returns 202 with the operation. |
| Saga order | `user_deletion_service.py:68-75` | [C] automation → instagram → notification → payment → whatsapp → **auth (last)**. |
| Saga state tables | `admin-service/app/models/deletion_operation.py:41-70` | [C] `admin.deletion_operations` (type, `target_id`, status, initiator, reason, `action_id`) and `admin.deletion_operation_steps` (per-service status/error/result). |
| Status/retry | `admin-service/app/api/v1/operations.py:38-56` | [C] `GET` uses `users.read`. `retry` uses `users.hard_delete`. Retry skips completed steps (`user_deletion_service.py:214-232`). |
| Audit log | `admin-service/app/models/admin_audit_log.py:26-38` | [C] Append-only design. `target_id` is a user UUID. `payload` JSONB contains the free-text `reason`. `admin_user_id` FK is `ON DELETE SET NULL`. Commits immediately (`audit_log_repository.py:1-9,42`). |
| Admin rate limits | `admin-service/app/api/deps.py:87-90` | [C] Only login, bootstrap, refresh and password reset. User lifecycle routes are not rate limited (acceptable for admin routes). |

### 2.4 Purge coverage, per service

| Service | Purge endpoint | What it deletes / retains | Covered by saga? |
|---|---|---|---|
| auth-service | `internal_users.py:159-173` → `admin_user_service.py:189-215` | Revokes Apple token (fails closed), revokes sessions, deletes the user row (cascading sessions and identities). **Retains** `login_attempts`. **Doesn't delete the avatar object in MinIO** (no storage call in `admin_user_service.py`) [C]. | Yes (last) |
| automation-service | `internal_automation.py:68-79` → `admin_purge_service.py:45-56` | Automations, workflows, workflow steps, message templates. | Yes |
| instagram-service | `internal_instagram_account.py:112-125` → `admin_purge_service.py:47-72` | Best-effort webhook unsubscribe, then accounts, executions, steps, message deliveries. | Yes |
| notification-service | `internal_users.py:53-66` → `admin_purge_service.py:60-73` | In-app notifications, deliveries, device tokens, preferences. Campaign definitions retained. | Yes |
| payment-service | `internal_subscription_overrides.py:154-168` → `admin_purge_service.py:39-52` | Deletes entitlement overrides and never-paid subscriptions. **Retains** `payments` and paid `subscriptions`. **Doesn't cancel the provider subscription** (`subscription.provider_subscription_id`, `models/subscription.py:36`; cancel capability exists at `razorpay_provider.py:179` and `subscription_service.py:411` but isn't called) [C]. `invoices` (`models/invoice.py:22`) are not addressed by the purge [C]. | Yes |
| whatsapp-service | `internal_whatsapp_account.py:21-33` → `admin_purge_service.py:60-89` | Outbound sends, messages, conversations, accounts, and the Redis account cache. No Meta-side token revocation is possible (documented). | Yes |
| **gmb-service** | **None** | `gmb_accounts` (encrypted Google **access + refresh tokens**, `models/gmb_account.py:33-56`), locations, reviews, posts and series, schedules, audits, audit actions/schedules, consents, `oauth_state`, owner services, business context, photos (MinIO, `services/image/photo_storage.py`), generation attempts. A revocation helper exists (`services/google_client.py:582`, used by user-initiated `disconnect`, `services/oauth_service.py:108-122`) but no purge exists. | **No** |
| **review-service** | **None** | `businesses` (`models/business.py:29`), locations, campaigns, question sets, review sessions, **generated reviews and private feedback from the business's own customers (third-party personal data)**, handoffs, outbox, business images in MinIO (`services/business_image_service.py`). | **No** |
| **usage-service** | **None** | `usage_ledger`, `usage_period` (`models/usage_ledger.py:30`, `usage_period.py:28`). | **No** |
| **analytics-service** | **None** | `raw_events` with **verbatim event payloads** and `workspace_id` = user id (`models/raw_event.py:52-75`). Daily per-workspace aggregates. `UserLoggedInEvent` carries `ip_address` (`shared-lib/.../events.py:423`) [I: whether it's stored depends on the consumer's subscription]. | **No** |
| **webhook-service** | **None** | Raw inbound webhook `events` keyed by `instagram_user_id` (`models/event.py:50`). | **No** |
| admin-service | n/a | `admin_audit_log`, `deletion_operations` hold a user UUID plus a free-text reason. | n/a |

### 2.5 Workers, caches and integrations that keep operating

- **No user-lifecycle event exists.** The event registry (`shared-lib/sendlo_shared/event_bus/events.py`) has `UserRegisteredEvent`, `UserLoggedInEvent`, `AuthSecurityEvent` and `CapabilityChangedEvent`, but nothing for suspend, delete or restore [C]. A grep for `UserDeleted|UserSuspended|AccountDeleted` returns nothing [C].
- **No worker checks account status** [C]. The `is_active`/`deleted_at` matches under `*/app/workers` refer to entity-level flags such as workflow steps and posts, not users. Affected long-running processes in `docker-compose.yml`:
  - gmb-service: `gmb-review-sync-worker`, `gmb-reply-automation-worker`, `gmb-post-schedule-worker`, `gmb-post-series-worker`, `gmb-audit-worker`, `gmb-location-photo-worker`, plus two retention workers.
  - instagram/automation: `comment-consumer`, `automation-matched-consumer`, `workflow-worker`, `dm-delivery-worker`, `token-refresh-worker`, `profile-refresh-worker`, `media-url-refresh-worker`.
  - whatsapp-service: `whatsapp-inbound-consumer`, `whatsapp-outbound-worker`.
  - payment-service: `subscription-worker`, `payment-outbox-worker`.
  - notification-service: `notification-*`.
  - analytics/usage: `analytics-*`, `usage-event-consumer`.

  **[I]** A suspended or soft-deleted user's GMB auto-replies, scheduled posts, Instagram DM automations and token refreshes continue until a hard delete purges the data. For gmb-service, that never happens today.
- **Public surfaces:** review-service's public collector (`api/v1/public/collector.py:37,91`) serves pages by `public_token` with no owner-status check [C/I]. A deleted user's QR pages would keep collecting customer reviews.
- **Redis:** capability and watermark caches (`automation-service/app/workers/capability_cache_consumer.py`, `instagram-service/app/workers/watermark_cache_consumer.py`). Only whatsapp-service's purge clears its own cache. **[U]** Whether other per-user keys exist with TTLs wasn't fully enumerated.

### 2.6 Documentation, privacy and contracts

- Self-service deletion is explicitly documented as **not implemented**:
  - `docs/frontend-handbook/15-mobile-integration.md:443-460`
  - `docs/frontend-handbook/18-not-implemented.md:19`
  - `docs/frontend-integration/01-authentication.md:345-347`
  - `docs/architecture/09-security-tenancy.md:100-101`
  - `docs/architecture/00-current-state.md:298`
- The admin frontend contract documents soft-delete and hard-delete (`docs/admin-frontend-integration/02-rbac-and-permissions.md:33`, `03-api-reference.md`).
- **No privacy policy, data-retention schedule or deletion notice exists in the repository** [C]. `backend-documentation-coverage.md:175` notes "No single cross-service retention matrix". The frontend and mobile clients aren't in this repo (`AGENTS.md` §3) [U].

---

## 3. Confirmed gaps, risks and unresolved questions

### 3.1 Security and workflow assessment (Phase 2 questions)

| # | Question | Answer today | Risk |
|---|---|---|---|
| 1 | Users can request deletion only for themselves? | N/A — no endpoint. Proposed design derives the user from JWT `sub` only (§7). | — |
| 2 | Can a user act on someone else's request? | N/A. Must use no path/body `user_id` on creator routes. | Design rule |
| 3 | Can a normal admin do super-admin actions? | Hard delete: **no** (`users.hard_delete` is SUPER_ADMIN-only) [C]. Soft delete and restore: **yes, by design** (ADMIN holds `users.delete`/`users.restore`) [C]. An ADMIN can therefore **restore** an account a user asked to delete. | **High** once self-service exists: restore must be blocked for user-requested deletions |
| 4 | Duplicate requests? | Saga: **two concurrent `hard-delete` calls create two operations running interleaved**. No unique constraint or lock (`user_deletion_service.py:102-130`) [C]. Purges are idempotent, so data damage is limited, but auth (the "point of no return") may run while another operation's earlier step is still in flight. | Medium |
| 5 | Atomic and safe approval/rejection? | Not applicable yet. The saga isn't atomic (by design) and runs **synchronously in the request**: up to 6 calls × 10 s timeout (`config.py:75`) [C]. If the client or proxy drops mid-run, the operation stays `IN_PROGRESS` with no reconciler [I]. | Medium |
| 6 | Pending deletion restricts access? | No pending state exists. Suspension and soft delete restrict login and refresh [C], **not** workers or integrations [C/I], and **not** live access tokens for ≤15 min [C]. | **High** |
| 7 | Sessions, tokens, Google accounts? | Sessions revoked on suspend, soft delete and hard delete [C]. Apple token revoked only on hard delete [C]. **GMB Google OAuth grant is never revoked by any admin path** [C]. Instagram: webhook unsubscribe only (best-effort) [C]. | **High** |
| 8 | Failed cleanup, retries, partial deletion? | Per-step status and retry exist [C]. Retry is manual only, with no alerting or reconciler [C/I]. | Medium |
| 9 | Delete vs anonymize vs retain? | Only payments are explicitly retained, plus login attempts and admin audit. No written retention matrix exists [C]. | **High (compliance)** |
| 10 | Could shared or business data be removed? | **No**: all data is single-owner by `user_id` today [C]. Becomes a real risk when workspaces arrive (ADR "tenancy backfill"). | Low now, flag for future |
| 11 | Does the audit survive deletion without excess PII? | `admin_audit_log` and `deletion_operations` keep a UUID plus free-text reason [C]. No email or name is copied in [C]. The reason text may contain PII if admins write it in [I]. | Low–Medium |
| 12 | Notifications, status, support? | None for deletion. notification-service can email/SMS through `/internal/users/{id}/contact-info` (`internal_users.py:61-77`), but the contact must be captured **before** the auth row is purged. | Medium |

### 3.2 Additional confirmed risks

- **R1 Billing after deletion** [C]: a paid AUTO subscription survives the purge with no Razorpay cancel.
- **R2 Third-party OAuth grants** [C]: the Google Business Profile refresh token stays stored and valid after a "completed" hard delete. This conflicts with Apple's and Google's expectations on associated data and with Google API user-data norms.
- **R3 Third-party end-customer data** [C]: review-service stores customers' reviews and private feedback for the deleting business owner. Deletion policy for this data is undefined.
- **R4 MinIO objects** [C/I]: avatar, GMB photos and business images are not removed by any purge.
- **R5 Re-registration 500** [I]: see §2.2.
- **R6 Backups** [U]: purged rows persist in Postgres and MinIO backups until those age out. The backup retention period isn't documented in the repo.
- **R7 Admin restore after self-deletion** [C]: see Q3.
- **R8 Hard delete of an active, unrestricted user** [C]: `start()` doesn't require prior soft delete. Workers act during the saga, and sessions are revoked only at the final step.

### 3.3 Unresolved questions for the owner, legal and product

1. **Legal basis and jurisdiction.** Sendlo appears to be India-based. The obligations under India's DPDP Act 2023 / DPDP Rules, plus any GDPR exposure for non-Indian users, need confirmation by counsel. This report doesn't give legal advice.
2. **Retention periods.** These need setting for payments/invoices (tax law), login attempts, admin audit and backups.
3. **Review SLA and auto-approve.** What is the maximum review time? Does an unreviewed request auto-proceed at the deadline? (Recommended: yes, §4.3.)
4. **Rejection grounds.** Which reasons are allowed (for example a legal hold, active fraud or chargeback investigation, or unverifiable identity)?
5. **Grace period.** Should there be a user cancellation window, for example 7 days, and can it run concurrently with the review?
6. **Customer reviews.** Should review-collector customer data be deleted with the owner, or retained or anonymized?
7. **GMB/Instagram content already published to Google or Meta.** Should Sendlo attempt to unpublish it, or only delete local copies? (Recommended: local only, plus disclosure.)
8. **Production facts** in §5.4.

---

## 4. Apple App Store and Google Play policy assessment

Sources fetched 2026-11-04:
- [Apple — Offering account deletion in your app](https://developer.apple.com/support/offering-account-deletion-in-your-app/) (Guideline 5.1.1(v))
- [Google Play — Understanding account deletion requirements](https://support.google.com/googleplay/android-developer/answer/13327111)
- [Google Play — User Data policy](https://support.google.com/googleplay/android-developer/answer/10144311)

### 4.1 Policy requirements (quoted or closely paraphrased)

| Requirement | Apple | Google Play |
|---|---|---|
| In-app initiation | "must also let people initiate deletion of their account within the app" | "readily discoverable option to initiate app account deletion from within your app" |
| Outside-app path | Link to the website only if completion happens there | **Required:** "web link resource where users can request app account deletion", usable without reinstalling the app. Declared in the Data safety form. |
| Deactivation enough? | "only offering to temporarily deactivate or disable an account is insufficient" | "Temporary account deactivation, disabling, or 'freezing'… does not qualify as account deletion" |
| Associated data | "delete the entire account record, along with associated personal data", including user-generated content shared with others | "you must also delete the user data associated with that app account" |
| Manual processes and timing | A manual process taking "a reasonable amount of time" is acceptable if you "inform the person how long it will take… and provide a confirmation when the deletion is complete" | "complete their requests within a reasonably quick period of time"; "let users know what to expect" |
| Support flows | Apps outside "highly regulated industries… should not require" phone, email, chat or other support flows | — |
| Friction | Confirming intent is fine; "unnecessarily difficult" fails review | — |
| Retention | Tell people what "will and won't be retained" when legally required | May retain for "security, fraud prevention or regulatory compliance"; "must clearly inform users about your data retention practices" |
| Sign in with Apple | "use the Sign in with Apple REST API to revoke user tokens" | — |
| Subscriptions | Explain billing and cancellation. Scheduling deletion at subscription end is allowed only with an immediate option too. | — |

### 4.2 Assessment of the requested design

- **Soft deletion alone is non-compliant** (both stores, explicit). The workflow must end in hard deletion or irreversible anonymization of personal data.
- **Super-admin approval is not forbidden in itself.** It counts as a "manual process", which Apple permits within a reasonable time and with communication. It **becomes non-compliant** if:
  - (a) it has no bounded deadline;
  - (b) admins can reject for discretionary or business reasons ("retention" offers, unpaid balance);
  - (c) the user must contact support to progress;
  - (d) the user isn't told the expected timeline and doesn't get a completion confirmation.
- **Flagged incompatibility:** the brief says "Approval initiates the… soft-deletion workflow". If approval is the *only* route to deletion and a super admin never acts, the request never completes. **That is incompatible.** Mitigation: an SLA deadline with auto-approval (§4.3).
- **Existing Apple revocation is compatible** and must stay in the path. GMB Google OAuth revocation must be **added**.
- **Billing:** payments go through Razorpay, not in-app purchase. Apple's subscription guidance targets IAP. Even so, the user must be told about billing, and the AUTO subscription must be cancelled at Razorpay (R1).

### 4.3 Recommended workflow (keeps super-admin review, store-safe)

1. The user requests deletion in-app (authenticated, with re-confirmation) **or** through the public web form (identity proven by email or phone OTP).
2. **Immediately:** create the request (`PENDING_REVIEW`), revoke all sessions, block login and refresh, and publish an `account.restricted` event so workers pause. Show the user: the expected completion date (proposed: ≤ **14 days** total, owner to confirm), what will be retained and why, the billing consequences, and how to cancel during the grace window.
3. **Review window** (proposed ≤ 7 days): a super admin may **approve** (deletion starts now) or **reject** only for an enumerated reason (legal hold, active fraud/chargeback investigation, identity not verifiable for a web request). Rejection restores access and notifies the user with the reason category.
4. **Deadline:** an unreviewed request **auto-approves** (system actor, audited).
5. **Execution:** the existing saga, extended to all services, runs in a background worker. It ends with the auth purge and a completion notice to the contact captured at request time.
6. **Retention:** only the documented minimum (payments/invoices for tax, a minimal deletion receipt, anti-fraud identifier hashes if the owner approves), disclosed in the privacy policy and the in-app notice.

---

## 5. Production impact and migration analysis

### 5.1 Schema changes (all additive)

| Service | Change | Type |
|---|---|---|
| auth-service | New table `auth.account_deletion_requests` (§6.1) and nullable `users.deletion_requested_at` (fast login/refresh guard) | Additive. Revision 6 on top of 5 existing. |
| admin-service | New permission seed `users.deletion_requests.review` (zero grants → SUPER_ADMIN implicit). Add a nullable `deletion_request_id` to `deletion_operations`. Optionally add a partial unique index allowing one non-terminal operation per `target_id`. | Additive. Revision 15. |
| gmb-service, review-service, usage-service, analytics-service, webhook-service | No schema change needed for purge (deletes by existing `user_id`/`workspace_id`/`instagram_user_id` indexes). **[I]** Some purges may need new indexes for efficient deletion. Verify per table. | Possibly additive indexes |
| shared-lib | New events `AccountRestrictedEvent`, `AccountRestoredEvent`, `AccountDeletionCompletedEvent` | Additive event types |

No existing column, endpoint or event changes meaning. `is_active`/`deleted_at` semantics are preserved (`AGENTS.md` §3).

### 5.2 Affected components (from source inspection)

- **12 services, all affected:** auth, admin, automation, instagram, notification, payment, whatsapp, gmb, review, usage, analytics, webhook.
- **5 new purge endpoints:** gmb, review, usage, analytics, webhook.
- **2 changed purges:** payment (cancel the provider subscription); auth (MinIO avatar).
- **About 30 worker/consumer processes** would need to honour the restriction event, or be confirmed harmless.
- **Shared JWT dependency:** optional change (§6.4).

### 5.3 Risk to existing behaviour

| Area | Risk | Mitigation |
|---|---|---|
| Authentication | A new `deletion_requested_at` check in login and refresh could lock out users if set wrongly | Feature flag, unit tests, only set by the request service |
| GMB | Purge revokes Google grants and is irreversible | Only after approval or deadline; dry-run counts in the step `result` |
| Billing | Cancelling Razorpay is irreversible; refund policy not defined | Cancel-at-period-end vs immediate is an owner decision; payment rows retained |
| Workers | Pausing on an event: a missed event means work continues | Workers also check a cached per-user restriction flag (fail-safe), with reconciliation on purge |
| Admin clients | Admin frontend gets new endpoints; existing ones unchanged | Additive only. Restore blocked for user-requested deletions (new 409 on an existing route = **behaviour change, needs sign-off**) |
| Mobile and web clients | New endpoints only; login returns 401/403 for pending accounts | New `error_code` documented. Generic message kept to avoid enumeration (decision needed) |

### 5.4 Production facts that cannot be established (no production access used)

- How many users are currently soft-deleted or suspended, and whether any hard-delete operations have run in production or are stuck `IN_PROGRESS`.
- Whether Apple Sign-In is enabled in production, and how many users have GMB accounts, Instagram accounts, AUTO subscriptions, or review-collector businesses.
- Actual `ACCESS_TOKEN_EXPIRE_MINUTES` / `REFRESH_TOKEN_EXPIRE_DAYS` values.
- Postgres and MinIO backup schedule and retention.
- Nginx proxy read timeout on admin routes (affects the synchronous saga).
- Whether production role grants match the seed (who holds `roles.manage`).
- The published privacy policy text (not in the repository).

Suggested **read-only** checks, if authorized (aggregate counts only, no PII):
- `SELECT count(*) FROM auth.users WHERE deleted_at IS NOT NULL;`
- `SELECT status, count(*) FROM admin.deletion_operations GROUP BY 1;`
- `SELECT count(*) FROM gmb.gmb_accounts WHERE connected;`

### 5.5 Configuration and deployment

- New settings:
  - `ACCOUNT_DELETION_ENABLED` (flag, default off)
  - `ACCOUNT_DELETION_REVIEW_SLA_HOURS`
  - `ACCOUNT_DELETION_GRACE_HOURS`
  - the public web-form URL
  - auth-service ↔ admin-service service credentials (already exist)
  - gmb-service and review-service need `ADMIN_SERVICE_CREDENTIAL` wiring if not already present [U]
- A new worker process, `account-deletion-worker` (admin-service), in `docker-compose.yml`.
- Nginx: public routes for the new creator endpoints under existing `/api/v1/auth/` (no change expected [I]). The web form is a static page plus OTP endpoints.

### 5.6 Backup, rollback, monitoring and recovery

- **Rollback:** every migration is additive with a working `downgrade`. Turning the feature flag off disables new requests. In-flight requests stay readable. **Executed purges cannot be rolled back.** This is why the purge sits behind approval or a deadline.
- **Backups:** document that deleted data persists in backups for N days and is not restored into live systems (a restore runbook must re-apply completed deletions from `deletion_operations`).
- **Monitoring:** metrics and alerts for:
  - requests past their SLA;
  - operations `PARTIALLY_FAILED` or `IN_PROGRESS` for more than 1 h;
  - per-service purge failure rate;
  - Google/Apple revocation failures.
- **Recovery:** a reconciler retries failed steps with backoff and escalates after N attempts.

---

## 6. Recommended data model and state transitions

### 6.1 `auth.account_deletion_requests` (proposed)

| Column | Notes |
|---|---|
| `id` UUID PK | |
| `user_id` UUID FK → `users.id` **ON DELETE SET NULL** | So the request (the deletion receipt) survives the purge |
| `status` | `PENDING_REVIEW`, `APPROVED`, `REJECTED`, `CANCELLED`, `IN_PROGRESS`, `COMPLETED`, `FAILED` |
| `channel` | `app` / `web` |
| `requested_at`, `review_deadline_at`, `decided_at`, `completed_at` | |
| `decided_by_admin_id` (nullable) / `decided_by_system` bool | Auto-approval is attributable |
| `rejection_reason_code` (enum) + `rejection_note` (internal, PII-free guidance) | |
| `user_reason` (optional, short, deleted or nulled at completion) | |
| `notify_contact_encrypted` (EncryptedString, nulled after the completion notice) | Lets the completion confirmation be sent after the auth row is gone |
| `deletion_operation_id` (nullable) | Link to the admin saga |
| `idempotency_key` | |
| **Partial unique index** on `(user_id) WHERE status IN ('PENDING_REVIEW','APPROVED','IN_PROGRESS')` | Exactly one open request per user, enforced by the DB |

### 6.2 State diagram

```text
                    user cancels (grace window)
          ┌──────────────────────────────────────────────┐
          │                                              ▼
 [request] ──► PENDING_REVIEW ──super admin reject──► REJECTED ──► account access restored, user notified
                   │    │
                   │    └──deadline passes (system)──┐
                   │                                 ▼
                   └──super admin approve──────► APPROVED
                                                     │ worker picks up (row-locked)
                                                     ▼
                                                IN_PROGRESS ──all steps OK──► COMPLETED ──► completion notice;
                                                     │   ▲                                contact nulled
                                                     │   │ auto-retry / SUPER_ADMIN retry
                                                     ▼   │
                                                   FAILED (partial; escalated, never silently abandoned)

 Account restriction: applied at request; lifted only on REJECTED / CANCELLED.
 Admin "restore" is refused while a user-initiated request is in any non-terminal state or COMPLETED.
```

All transitions are implemented as `UPDATE … WHERE id=:id AND status=:expected` (compare-and-set) or `SELECT … FOR UPDATE`. A losing concurrent approve or reject gets `409`.

### 6.3 Data disposition matrix (proposal for owner and legal sign-off)

| Data | Action |
|---|---|
| User row, identities, sessions, avatar (MinIO) | Delete (Apple and **Google GMB** tokens revoked first) |
| Instagram, WhatsApp, automation, notification data | Delete (existing purges) |
| GMB accounts, tokens, locations, reviews, posts, photos, audits, consents | **New purge:** revoke the Google grant, then delete; delete MinIO objects |
| Review-collector businesses, campaigns, customer reviews and feedback, images | **New purge:** delete (pending decision Q6) |
| Usage ledger and periods | Delete, or aggregate-anonymize (no PII) |
| Analytics raw events | Delete by `workspace_id`/`actor_id`; keep anonymous aggregates |
| Webhook raw events | Delete by the user's `instagram_user_id`s, captured before the instagram purge |
| Payments, invoices, paid subscriptions | **Retain** for the statutory period (legal to confirm); cancel the provider subscription |
| Login attempts | Retain for a short fixed TTL (for example 90 days) or hash identifiers — add a retention job |
| Admin audit log, deletion request/operation | Retain UUID-only receipts; no name, email or phone |
| Backups | Age out per the documented backup retention |

### 6.4 Access-token window

**Option A (recommended for v1):** accept the ≤15 min window and document it. Workers are paused via the event.

**Option B:** add a Redis "restricted user" set checked in `sendlo_shared` `build_current_token_dependency`. That makes revocation instant platform-wide, but it touches every service's hot path and is a cross-cutting change needing explicit sign-off.

---

## 7. Proposed API contracts and authorization rules

All responses use the existing envelope `{success, message, data, errors, metadata}` under `/api/v1`.

### 7.1 Creator (auth-service, creator JWT)

| Method & path | Auth | Behaviour |
|---|---|---|
| `GET /auth/me/deletion-request` | JWT | Current request status, `expected_completion_at`, retained-data summary. `404` if none. |
| `POST /auth/me/deletion-request` | JWT + **recent re-auth** (password, or OTP for OAuth-only accounts) | Body `{confirm: true, reason?}`, plus `Idempotency-Key` header. `user_id` is **only** from `sub`. `202` with the request. A duplicate open request returns the existing one (`200`), never a second row. Revokes all sessions. Rate limit: shared `rate_limit` (for example 3/hour/user). |
| `DELETE /auth/me/deletion-request` | — | **Not possible after restriction** (sessions revoked). Cancellation happens through the web or login flow below. |
| `POST /auth/deletion-request/cancel` | Short-lived `deletion_cancel_token` issued when a pending user proves credentials at login (login returns `403`, `error_code=ACCOUNT_DELETION_PENDING`) | Cancels only while `PENDING_REVIEW` and within grace. Restores access. |

### 7.2 Public web resource (Google Play requirement)

| Method & path | Notes |
|---|---|
| `POST /auth/public/deletion-request/start` | `{identifier}`. Always returns a generic `202` (no account enumeration). Sends an OTP only if an active account exists. IP and identifier rate-limited. |
| `POST /auth/public/deletion-request/verify` | `{identifier, code}` creates the same request as in-app with `channel=web`. |

It also needs a static, app-branded page reachable without the app, linked from the Play Data safety form.

### 7.3 Admin (admin-service, admin JWT → auth-service internal routes)

| Method & path | Permission | Notes |
|---|---|---|
| `GET /admin/deletion-requests?status=` | `users.read` | List. No PII beyond what `users.read` already exposes. |
| `GET /admin/deletion-requests/{id}` | `users.read` | Includes the linked operation steps. |
| `POST /admin/deletion-requests/{id}/approve` | **`users.deletion_requests.review`** (new, zero grants → SUPER_ADMIN only) | CAS `PENDING_REVIEW→APPROVED`. Audited. Enqueues the saga. `409` if no longer pending. |
| `POST /admin/deletion-requests/{id}/reject` | same | `{reason_code, note}`. `reason_code` must be from an allowed enum. Audited. Notifies the user. |
| `POST /admin/operations/{id}/retry` | `users.hard_delete` (existing) | Unchanged. |
| `POST /admin/users/{id}/restore` (existing) | `users.restore` | **New guard:** `409` if a user-initiated deletion is open or completed. Behaviour change needs sign-off. |

Internal auth-service routes (`/internal/deletion-requests/*`) use `get_admin_service_caller` and are not exposed by nginx, matching `internal_users.py`.

### 7.4 Audit requirements

Every create, cancel, approve, reject, auto-approve, step result and completion is recorded:
- in `admin_audit_log` for admin and system actions;
- on the request row for user actions;
- with a shared `action_id` correlation ID across services.

Audit entries contain no email, phone or name.

---

## 8. Test strategy and rollout/rollback plan

Per the standing rule, **integration tests are required for every new public endpoint**, with phase-by-phase verification.

| Layer | Tests |
|---|---|
| Unit | State-machine transitions (all valid and invalid, CAS losers). Login/refresh/Google/Apple rejection for pending accounts. Each new purge service (idempotent second call = no-op, counts in result). Payment purge calls cancel exactly once. GMB purge revokes before delete and fails closed on revoke error. |
| Integration (real Postgres/Redis/RabbitMQ/MinIO, existing CI) | Creator request → sessions revoked → refresh 401. Duplicate request → single row. Approve → saga across **all 11** services → COMPLETED → auth row gone, request row kept with `user_id NULL`. Reject → access restored. Deadline → auto-approve. Partial failure → retry → COMPLETED. Web OTP flow. |
| Security | User A can't read or cancel user B's request. A creator JWT is rejected on admin and internal routes. ADMIN (non-super) gets `403` on approve/reject. A service credential can't reach creator routes. Enumeration: identical public responses for unknown and known identifiers. Rate limits enforced. |
| Concurrency | Two parallel approvals → one `200`, one `409`. Parallel approve and reject. Parallel saga retry. Two parallel requests → one row (unique index). |
| Regression | Full existing suites, especially `admin-service/tests/test_user_hard_delete_saga.py`, `test_user_deletion_service.py`, `test_users_api.py`, auth soft-delete/restore tests. A registration test for a soft-deleted email (R5). |

**Rollout:**
1. Additive migrations and events, flag off.
2. New purge endpoints, wired into the **admin** saga only. Validate in staging, which also fixes the existing hard-delete gaps.
3. Workers honour the restriction event.
4. Creator and admin endpoints behind the flag; internal dogfood.
5. Web form, privacy policy and in-app copy.
6. Enable in production, then submit to the stores.

**Rollback:** flag off, plus migration `downgrade`. Already completed deletions are permanent by design.

---

## 9. Ordered remediation plan

| # | Priority | Item | Depends on |
|---|---|---|---|
| 1 | **P0 (decision)** | Owner and legal: retention matrix (§6.3), SLA, auto-approve, rejection reasons, grace period, customer-review disposition, Razorpay cancel/refund policy | — |
| 2 | **P0** | Add purge endpoints for **gmb-service (including Google token revocation and MinIO)**, review-service, usage-service, analytics-service and webhook-service; add them to `_SERVICE_ORDER`. Fixes the existing admin hard delete as well. | 1 (review data) |
| 3 | **P0** | payment-service purge: cancel the provider subscription. auth purge: delete the MinIO avatar. | 1 |
| 4 | **P1** | Saga hardening: run in a worker, not inline; one open operation per target; stuck-operation reconciler; alerts | — |
| 5 | **P1** | Lifecycle events and worker pause on restriction (GMB automation and posting, Instagram/WhatsApp outbound, public review collector) | — |
| 6 | **P1** | `account_deletion_requests` table, creator endpoints, admin review endpoints, new permission, audit, notifications | 1, 4 |
| 7 | **P1** | Public web deletion resource plus Play Data safety declaration | 6 |
| 8 | **P1** | Privacy policy, in-app disclosure copy, frontend/mobile docs (`15-mobile-integration.md` §15.12, `18-not-implemented.md`, `01-authentication.md`, `00-current-state.md`, `09-security-tenancy.md`) | 1, 6 |
| 9 | **P2** | Fix R5: registration duplicate check should include soft-deleted rows and handle `IntegrityError` → `409` | — |
| 10 | **P2** | Restore guard for user-initiated deletions; login-attempt retention job | 6 |
| 11 | **P3 (optional)** | Instant access-token revocation (§6.4 Option B) | Sign-off |

---

## 10. Actions not performed

- No source code, tests, migrations, existing documentation, environment files or deployment configuration were modified. **The only file created is this report.**
- No branch, commit, push, deploy, service restart or feature-flag change.
- No migrations run. No accounts deleted. No OAuth grants revoked. No production or local data read or mutated. No database queries of any kind.
- No `.env` files or `secrets/` contents were opened or printed. No credentials, tokens or user data appear in this report.
- No tests were executed. Findings marked [I] are inferences that tests should confirm.
- No legal advice is given. Policy statements reflect the cited official pages as fetched on 2026-11-04.
- Implementation has **not** started and won't start without the owner's explicit approval.
