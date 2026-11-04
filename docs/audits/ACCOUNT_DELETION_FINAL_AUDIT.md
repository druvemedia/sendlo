# Account Deletion — Final Audit and Minimal Implementation Plan

| | |
|---|---|
| **Status** | AUDIT ONLY. Proposed specification. **No implementation is authorized.** |
| **Date** | 2026-11-05 |
| **Baseline** | `main` @ `219bdf86c0af7bb1010c8680d89497676b7384d9`, unchanged since the first audit. Working tree clean apart from the untracked `docs/audits/ACCOUNT_DELETION_AUDIT.md` (2026-11-04) and this file. |
| **Supersedes** | Corrects and narrows [`ACCOUNT_DELETION_AUDIT.md`](ACCOUNT_DELETION_AUDIT.md), which is left unmodified. Corrections are listed in §3. |
| **Method** | Static source re-verification. No services run, no database queried, no `.env`/`secrets/` opened, no tests executed. |

Evidence labels:
- **[C]** confirmed in code at the cited location;
- **[I]** inferred from code, not executed;
- **[U]** unknown from the repository (production, legal, or external).

---

## 1. Product decisions: resolved vs open

| # | Decision | Status |
|---|---|---|
| D1 | Retain only legally or legitimately required data | **Direction resolved.** Exact periods are **open (legal)**. |
| D2 | 14-day Super Admin review deadline | Resolved |
| D3 | Auto-approve permanent deletion at the deadline | Resolved |
| D4 | Rejection only on predefined legal or security grounds | Resolved in principle. **The reason list itself is open** (proposal in §4.4). |
| D5 | 7-day user cancellation with identity verification; access restricted at submission | **Resolved (owner, 2026-11-05):** the user keeps the right to cancel for the full 7 days, even after an early Super Admin approval. Transition and race rules are in §4.8. |
| D6 | Customer reviews and feedback: delete vs anonymize | **Open (legal / third-party privacy)**. Blocks the review-service purge step from being finalized (§2, B1). |
| D7 | Razorpay: stop recurring billing promptly; refunds separate | Resolved, with the timing rule in §4.5. **Refund policy is open.** |

---

## 2. Confirmed blockers (re-verified against code)

| ID | Blocker | Evidence | Status |
|---|---|---|---|
| **B1** | Five services hold user data but have **no purge endpoint**, and the saga never calls them | Saga order `admin-service/app/services/user_deletion_service.py:68-75` (6 services). No purge route in `gmb-service`, `review-service`, `usage-service`, `analytics-service`, or `webhook-service` (grep of `*/app`). | **Confirmed** |
| B1a | `webhook-service` and `analytics-service` have **no admin-service credential dependency at all**; `usage-service` has one | `get_admin_service_caller` present only in `usage-service/app/api/deps.py` among the five | **Confirmed (new)** |
| **B2** | GMB Google grant never revoked on account deletion. User-initiated disconnect **keeps the encrypted tokens** and revokes only the *access* token. | `gmb-service/app/services/oauth_service.py:108-122` `GmbOAuthService.disconnect`. `gmb-service/app/repositories/gmb_account_repository.py:93-95` sets only `connected=False`. `gmb-service/app/services/google_client.py:582` `revoke_token`. Tokens at `gmb-service/app/models/gmb_account.py:45-56`. | **Confirmed. Disconnect behaviour is new.** |
| B2a | Instagram: purge only unsubscribes webhooks (best-effort), no token revocation. WhatsApp: no revocation API (documented). Content already published to Google or Meta (GMB posts, review replies, DMs) is not addressed anywhere. | `instagram-service/app/services/admin_purge_service.py:47-72`; `whatsapp-service/app/services/admin_purge_service.py:1-21` | Confirmed. **Published-content policy is open.** |
| **B3** | MinIO objects never deleted on account deletion: avatars (`avatars` bucket), GMB post images, GMB logos, GMB location photos (three buckets), review business logos and welcome images. Single-object delete helpers already exist. | `auth-service/app/services/avatar_storage.py:47`; `gmb-service/app/core/config.py:423,434,452`; `gmb-service/app/services/image/photo_storage.py:61` `delete`; `review-service/app/services/business_image_service.py:111` `delete_previous`. No storage call in `auth-service/app/services/admin_user_service.py:189-215`. | **Confirmed** |
| **B4** | Billing: the purge never cancels a Razorpay AUTO subscription. `payments`, paid `subscriptions`, and `invoices` are retained without a documented period. | `payment-service/app/services/admin_purge_service.py:39-52`. The cancel primitive exists at `razorpay_provider.py:179` `cancel_subscription`; the service method is `subscription_service.py:411`. | **Confirmed** |
| B4a | **Charge during the pending window.** Razorpay renews AUTO subscriptions on its own schedule. Sendlo's "cancel at period end" only tells Razorpay *after* `current_period_end` has passed, on a 300 s sweep. A renewal date inside the 14-day window would be charged unless Sendlo acts at submission. | `payment-service/app/workers/subscription_worker.py:1-12,115-128`; `subscription_repository.py:278-289` (`current_period_end <= now`); `config.py:76-77` | **Confirmed (new)** |
| **B5** | Restriction is not enforced outside auth-service: access JWTs are stateless (15 min default), and **no user-lifecycle event exists** | `shared-lib/sendlo_shared/security/dependencies.py:21-51`; `shared-lib/sendlo_shared/config/__init__.py:66-71`; event registry `shared-lib/sendlo_shared/event_bus/events.py` (no suspend or delete event) | **Confirmed** |
| **B6** | Background workers keep acting for restricted users. Only some GMB queries even check `GmbAccount.connected`; nothing checks user status. | `gmb-service/app/repositories/gmb_location_repository.py:158,200` (only `connected` filters found). Workers listed in `docker-compose.yml:238-882`. The review public collector `review-service/app/api/v1/public/collector.py:37,91` has no owner-status check. | **Confirmed** |
| **B7** | Saga robustness gaps: <ul><li>no guard against two concurrent operations for one user;</li><li>runs inline in the HTTP request (6 calls × 10 s timeout);</li><li>nothing recovers an operation left `IN_PROGRESS`;</li><li>retries are manual only;</li><li>**admin-service has no worker infrastructure at all**;</li><li>no concurrency tests exist.</li></ul> | `user_deletion_service.py:102-130,214-232`; `admin-service/app/core/config.py:75`; per-write commits `deletion_operation_repository.py:37-49` (good); no `admin-service/app/workers/`; tests `admin-service/tests/test_user_hard_delete_saga.py`, `test_user_deletion_service.py` (no concurrency case) | **Confirmed** |
| **B8** | Restore and activate bypass: `users.restore` and `users.suspend` (activate) are held by **ADMIN, SUPPORT and OPERATIONS**. Nothing would stop them reviving an account the user asked to delete. | `admin-service/alembic/versions/e6a2c9f3d817_control_plane_permissions.py:14,52-58`; routes `admin-service/app/api/v1/users.py:82,114` → `auth-service/app/services/admin_user_service.py:128,169` | **Confirmed. Wider than first reported.** |
| **B9** | Re-registration with a soft-deleted account's email or phone: both duplicate checks exclude soft-deleted rows. `create_verified_user` then hits the unique index. No `IntegrityError` handling exists, so the generic handler returns **500** after OTP verification. | `auth-service/app/services/auth_service.py:206-212` (`register_start`), `:264-269` (`register_add_identifier`), `:292` (`register_set_password`); unique indexes `auth-service/app/models/user.py:76-78`; generic handler `shared-lib/sendlo_shared/exceptions/handlers.py:77-89` | **Confirmed by code path [I: not executed]** |
| **B10** | No in-app entry point, public web resource, request status, cancellation, or completion notification exists | Creator routes `auth-service/app/api/v1/auth.py:78-486` (no deletion route); documented absent in `docs/frontend-handbook/15-mobile-integration.md:443-460` and `18-not-implemented.md:19` | **Confirmed** |
| **B11** | No privacy policy, retention schedule or Data safety declaration exists in the repository. Analytics stores **full event payloads including email, phone and login IP**. Webhook-service stores full raw Meta payloads (third-party DM and comment text) with no retention job. | `git ls-files` has no privacy or terms file. `analytics-service/app/repositories/raw_event_repository.py:46` (`properties=event.model_dump()`), `UserRegisteredEvent` email/phone `events.py:416-420`, `UserLoggedInEvent.ip_address` `events.py:430`, `analytics-service/app/services/event_mapper.py:83-87`. `webhook-service/app/models/event.py:1-8`. | **Confirmed (analytics upgraded from [I] to [C])** |

Already in place and reusable [C]:
- account states and sign-in rejection: `auth_service.py:357,384-397,1066`;
- session revocation: `admin_user_service.py:128-167`;
- Apple token revocation that fails closed: `admin_user_service.py:199-215`;
- SUPER_ADMIN-only `users.hard_delete` and per-step saga state and retry: `operations.py:38-56`;
- immediately committed admin audit log: `admin-service/app/models/admin_audit_log.py`;
- OTP service with an internal reuse precedent: `auth-service/app/api/v1/internal_otp.py`;
- email and SMS notice senders: `auth-service/app/services/email_sender.py:76` `send_security_notice`;
- a Redis-backed cross-service cache precedent: `sendlo_shared.cache.instagram_account`, used by webhook-service (`webhook-service/app/models/event.py:10-14`);
- single-owner data model (no workspaces), so **no shared-record deletion risk today**.

---

## 3. Inaccuracies and omissions in the first audit

| # | First audit said | Correction |
|---|---|---|
| 1 | "ADMIN holds `users.delete`/`users.restore`" | `users.restore` and `users.suspend` are also held by **SUPPORT and OPERATIONS** (`e6a2c9f3d817…:14,55,58`). Only `users.delete` is ADMIN-only. |
| 2 | Analytics IP storage "[I]" | **Confirmed.** It also stores **email and phone** from `UserRegisteredEvent`. |
| 3 | GMB: "never revoked by any admin path" | Also: user-initiated **disconnect keeps the encrypted refresh token in the DB** and revokes only the access token (which fails if expired). |
| 4 | Razorpay: "cancel the provider subscription in the purge" | Insufficient. A renewal can fall inside the pending window. Billing must be acted on **at submission** when the renewal date is near (§4.5). |
| 5 | Purge endpoints "need no schema change" | True, but **webhook-service and analytics-service lack the admin credential dependency** entirely. The webhook purge needs the user's `instagram_user_id`s, which only exist before the instagram step runs. |
| 6 | "New `account-deletion-worker` (admin-service)" | Didn't note that **admin-service has no worker infrastructure**. This is its first worker (pattern exists elsewhere: `run_forever` + `sendlo_shared.health.run_heartbeat`). |
| 7 | Completion notice via notification-service `contact-info` | Simpler: auth-service already sends email and SMS notices itself (`email_sender.py:76`). No notification-service change is needed. |
| 8 | "Saga across all 11 services" vs "12 services affected" | **11 saga steps** (6 existing + 5 new). admin-service orchestrates but isn't a step. |
| 9 | Separate `GET /auth/me/deletion-request` for status | Not usable: sessions are revoked at submission. Status must go through the OTP-verified public flow (§5.1). |
| 10 | Proposed `ON_HOLD`-like flexibility and grace configuration | Dropped. The approved decisions fix 7 and 14 days, and disablement is a separate axis (§4.3). |
| 11 | Line references | Spot-checked. `admin_user_service.py`, `internal_users.py`, `users.py` and `operations.py` references are accurate. |

---

## 4. Minimal user journey and state machine

### 4.1 Journey

1. **In-app** (logged in): "Delete account" → confirm, with re-verification by password, or by OTP for Google/Apple-only accounts → request created.
2. **Web** (no app): public page → enter email or phone → OTP → "Delete my account" → request created.
3. **Immediately on submission:**
   - account restricted (login and refresh refused, all sessions revoked);
   - outbound automation paused;
   - billing protected (§4.5);
   - email/SMS confirmation sent with the scheduled date, the cancellation deadline, the retained-data summary, and a status/cancel link.
4. Super Admin sees the request in a new **Deletion requests** list in the admin panel and can: **Approve**, **Reject** (allowed reason only), or **Disable account** (existing suspend).
5. With no decision by day 14, the request is auto-approved.
6. The worker runs the saga. **Completed** only when every step has succeeded or recorded its legally justified retention. A final notice is sent.

### 4.2 Request states (one table, 6 states)

```text
                   user cancels (OTP)  [only while now < cancel_until]
        ┌───────────────────────────────────────────────► CANCELLED  (access restored*)
        │
 submit ─► PENDING ──Super Admin reject (allowed reason, now < deadline_at)──► REJECTED (access restored*)
        │
        ├──Super Admin approve (any time before deadline)──┐
        └──now >= deadline_at, no decision (system)────────┤
                                                           ▼
                                                       APPROVED
                                                           │ worker, once now >= cancel_until
                                                           ▼
                                                       DELETING ──every step COMPLETED──► COMPLETED
                                                         ▲   │
                                                         └───┘ failed steps auto-retried with backoff;
                                                               alert after N failures; never terminal-failed

 * "access restored" = deletion restriction lifted. An admin suspension (is_active=false) is a separate
   axis and stays in force until an admin activates the account.
```

**Timing rules:**

| Rule | Definition |
|---|---|
| Window start | `requested_at` = server time at commit of the request row |
| `cancel_until` | `requested_at + 7 days`. User cancellation allowed while `now < cancel_until`. **No user cancellation after that.** The user is told this at submission and in every notice. |
| `deadline_at` | `requested_at + 14 days`. Super Admin decisions are accepted while `now < deadline_at`. |
| Early approval | Recorded as `APPROVED` immediately, but it **never shortens the cancellation window**: deletion can't start before `cancel_until`, and `APPROVED → CANCELLED` stays allowed until then. Confirmed by the owner (D5). Race rules in §4.8. |
| Rejection | Only from `PENDING`, before `deadline_at`, with a reason code from the fixed list (§4.4). Once approved, the request can't be rejected. |
| Final outcome | Every request reaches `CANCELLED`, `REJECTED` or `COMPLETED`. `PENDING` can't outlive `deadline_at` plus one sweep interval while the worker runs. |

### 4.3 "Temporarily disable" (Super Admin)

- This is the **existing suspend action** (`PATCH /admin/users/{id}/status`, `users.suspend`). It is **not** a request transition: the request stays `PENDING`, and its `deadline_at` and auto-approval are unaffected.
- It only matters if the request later ends as `CANCELLED` or `REJECTED`. The account then stays disabled until an admin activates it, and the user is told so in the cancellation or rejection notice.
- It therefore can't be used to park a deletion request indefinitely.

### 4.4 Proposed rejection reason codes (fixed list, for legal confirmation)

- `LEGAL_HOLD` (court order or regulator request)
- `ACTIVE_FRAUD_OR_ABUSE_INVESTIGATION`
- `OPEN_PAYMENT_DISPUTE` (chargeback in progress)
- `REQUESTER_IDENTITY_NOT_VERIFIED`

Unpaid balance, "retention offer" and similar business reasons are not allowed. A free-text internal note is optional and must contain no PII. The user is notified with the reason category.

### 4.5 Razorpay timing (D7, answers "exactly when")

Facts [C]:
- Razorpay charges AUTO renewals on its own cycle.
- Sendlo's `cancel_at_period_end` only reaches Razorpay *after* `current_period_end` (B4a).
- Deletion can execute as late as `deadline_at` plus one sweep interval.

Rule:

| When | Action |
|---|---|
| **At submission** | For each non-terminal AUTO subscription with `provider_subscription_id`: if `current_period_end < deadline_at + 1 day`, call `cancel_subscription(cancel_at_cycle_end=False)` **now**. This is the only point that reliably prevents a charge inside the window. Otherwise, set nothing at Razorpay yet. |
| **At `APPROVED → DELETING`** (never before `cancel_until`) | Cancel every remaining non-terminal AUTO subscription immediately (`cancel_at_cycle_end=False`). *Corrected 2026-11-05:* this was "at APPROVED". Cancelling billing on an early approval would make a user who later withdraws their request lose their subscription, which undermines the full 7-day right. The at-submission rule above already covers every renewal before `deadline_at + 1 day`. |
| **Purge step** | Idempotent re-check that nothing is still active at Razorpay before reporting the payment step `COMPLETED`. |
| **MANUAL renewal mode** | No provider action needed (no mandate). |

User consequence: if a user cancels the request after an early billing cancellation, they must resubscribe. This is disclosed at submission. Razorpay's pause/resume API would avoid that, but it **isn't implemented in Sendlo** [C] and its availability for this account is [U]. Treat it as an optional later improvement.

Separately noted: the existing period-end enforcement (cancel only *after* period end) may itself race Razorpay's renewal for ordinary user cancellations. It's out of scope here and should be checked with payment-service owners.

### 4.6 Robustness rules

- **Deadline enforcement with a worker down:** all deadlines are stored timestamps, never in-memory timers. The sweep is a catch-up query (`status='PENDING' AND deadline_at <= now()`), so a restarted worker processes everything overdue on its first pass. A heartbeat plus an alert fires when any request is `PENDING` past `deadline_at + 1h`, or `APPROVED` past `max(cancel_until, approved_at) + 1h`. The admin list highlights overdue rows.
- **Partial failure:** the request stays `DELETING` and the operation `PARTIALLY_FAILED`. The worker retries failed steps with exponential backoff (for example 5 min → 6 h cap) and alerts after N attempts. A step only reaches `COMPLETED` when its purge succeeds and returns any retained categories explicitly (for example `payments_retained`). The user is told "deletion in progress"; there is no user-facing failed state.
- **Repeated submissions:** a partial unique index allows one open request per user (`PENDING`, `APPROVED`, `DELETING`). A second in-app submit returns the existing request. Public `start` always responds generically.
- **Concurrency:** every transition is a compare-and-set (`UPDATE … WHERE id=:id AND status=:expected`). The loser gets `409`. One deletion operation per request (unique `deletion_request_id`), and the worker claims requests with `FOR UPDATE SKIP LOCKED`.
- **Retries of purge steps:** already idempotent [C]. The new purges must be too.

### 4.7 Notifications

All sent by auth-service `EmailSender`/`SmsSender`, best-effort and logged with no PII:

| Event | Content |
|---|---|
| Submitted | Restriction notice, `cancel_until`, `deadline_at`, retained data, billing effect, status/cancel link |
| Cancelled | Access restored, or "still disabled by an administrator" |
| Rejected | Reason category, access status, support contact |
| Disabled (admin suspend while pending) | Request still proceeds on schedule |
| Approved / scheduled | Deletion start date |
| Completed | Sent to the contact captured encrypted on the request row, which is then nulled |

### 4.8 Early approval: transition and race rules (owner-confirmed intent, 2026-11-05)

**Principle:** the only point of no return is the `APPROVED → DELETING` transition, and that transition is impossible before `cancel_until`. An approval is a decision, not an execution.

**R1. One clock.** Every time comparison uses the **database clock** (`now()` inside the transition's `UPDATE`), never the API or worker host clock. `requested_at`, `cancel_until` (`requested_at + interval '7 days'`) and `deadline_at` (`+ 14 days`) are computed once in SQL at insert, stored as `timestamptz`, and never recomputed.

**R2. Transitions as single conditional `UPDATE`s.** Each transition is the commit point of its action. Zero rows updated means the caller lost: it re-reads the row and returns `409` with the current status.

| Transition | Actor | Condition (in the `WHERE` clause) |
|---|---|---|
| `PENDING → CANCELLED` | user (OTP token) | `status = 'PENDING' AND now() < cancel_until` |
| `APPROVED → CANCELLED` | user (OTP token) | `status = 'APPROVED' AND now() < cancel_until` |
| `PENDING → APPROVED` | Super Admin | `status = 'PENDING' AND now() < deadline_at` |
| `PENDING → APPROVED` | system | `status = 'PENDING' AND now() >= deadline_at` |
| `PENDING → REJECTED` | Super Admin | `status = 'PENDING' AND now() < deadline_at` (reason code required) |
| **`APPROVED → DELETING`** | worker | `status = 'APPROVED' AND now() >= cancel_until`. Commits **before** any saga step or billing call. |
| `DELETING → COMPLETED` | worker | `status = 'DELETING'` and the linked operation `COMPLETED` |

**R3. Why cancel and execution can't both win.**
- The cancel condition (`now() < cancel_until`) and the start condition (`now() >= cancel_until`) are mutually exclusive on the same clock.
- Both are row-level `UPDATE`s on the same row, so Postgres serialises them. Under READ COMMITTED, the second writer re-evaluates its `WHERE` against the committed row and updates nothing.
- Outcome: either the cancel commits first (the worker later sees `CANCELLED` and does nothing), or `DELETING` commits first (the cancel gets `409 "deletion already started"`).
- **Boundary:** at exactly `cancel_until`, cancellation is closed and execution may start. Users see the exact `cancel_until` timestamp in their own time zone in every notice.

**R4. Admin approve vs user cancel.** Whichever `UPDATE` commits first wins.
- Cancel first: the approval gets `409` and the panel shows `CANCELLED`.
- Approve first: the user can still cancel (`APPROVED → CANCELLED`) until `cancel_until`. The superseded approval stays in `admin_audit_log` and on the row (`decided_by_admin_id`, `decided_at`), so the history is complete.

**R5. Admin reject vs user cancel.** Both are allowed from `PENDING`, and the first commit wins. Either way the deletion restriction is lifted. The loser gets `409` and the user gets one notice for the winning outcome.

**R6. No side effects before `DELETING`.** No purge call, Razorpay cancellation (other than the at-submission renewal rule in §4.5), token revocation or object deletion runs while the request is `PENDING` or `APPROVED`. The worker performs these only after its `DELETING` `UPDATE` has committed. If the worker crashes after that commit, the request is resumed from `DELETING`, never rolled back to `APPROVED`.

**R7. No bypass of the window.**
- The existing `POST /admin/users/{id}/hard-delete` returns `409` while the user has any open request (`PENDING`, `APPROVED` or `DELETING`): the request flow owns that deletion.
- Admin restore is also refused (§5.1).
- Suspend/disable remains allowed and doesn't affect the window (§4.3).

**R8. Notices.** An early approval sends "Approved. Deletion begins at `<cancel_until>`. You can still cancel until then." A cancellation after approval sends the normal cancellation notice. `DELETING` sends nothing extra; the completion notice follows.

**R9. Required tests (P3).**
- Approve on day 1, then cancel on day 6 → `CANCELLED`, no saga, no billing call.
- Cancel at `cancel_until − 1s` → succeeds.
- Cancel at `cancel_until` → `409`.
- Approve and cancel concurrently (both orders forced) → exactly one wins, with a consistent audit trail.
- Cancel concurrently with the worker's `DELETING` transition → exactly one wins, and no purge step runs if the cancel wins.
- The worker never transitions before `cancel_until` even when its own host clock is skewed forward (use DB time).
- Hard-delete on a user with an open request → `409`.
- Worker killed after `DELETING` commits → resumes and completes.

---

## 5. Minimal changes required (specification only)

### 5.1 API

**auth-service, creator (JWT):**
- `POST /api/v1/auth/me/deletion-request`, body `{password? | otp_code?, reason?}`. Derives the user only from `sub`. Rate limited. `202`, or `200` with the existing open request.

**auth-service, public** (no JWT; OTP-gated; rate-limited per IP and identifier; generic responses):
- `POST /api/v1/auth/public/deletion-request/otp` `{identifier}`
- `POST /api/v1/auth/public/deletion-request/verify` `{identifier, code}` → short-lived, single-purpose `deletion_token`
- `GET /api/v1/auth/public/deletion-request` (token) → status, dates, `can_cancel`
- `POST /api/v1/auth/public/deletion-request` (token) → create (the web path)
- `POST /api/v1/auth/public/deletion-request/cancel` (token) → `PENDING|APPROVED → CANCELLED` while `now < cancel_until`

**auth-service, internal** (`get_admin_service_caller`, not in nginx): list/get, `approve`, `reject`, `mark-deleting`, `complete`, `due` (sweep queries).

**admin-service:**
- `GET /admin/deletion-requests` and `GET /admin/deletion-requests/{id}`: `users.read`
- `POST /admin/deletion-requests/{id}/approve` and `POST /admin/deletion-requests/{id}/reject`: new permission **`users.deletion_requests.review`**, zero grants, so SUPER_ADMIN only
- "Disable" reuses the existing `PATCH /admin/users/{id}/status`

**Guards on existing routes** (behaviour change, additive error):
- `POST /admin/users/{id}/restore` → `409` while a deletion request is `PENDING`, `APPROVED` or `DELETING`.
- `POST /admin/users/{id}/hard-delete` → `409` while a deletion request is `PENDING`, `APPROVED` or `DELETING`, so the 7-day window can't be bypassed (§4.8 R7).
- `PATCH …/status` activate doesn't lift the deletion restriction (separate column, so no change needed).

**Login:** after successful credential verification, a pending-deletion account gets `403 ACCOUNT_DELETION_PENDING` with a pointer to the status page. *Open: keep the generic 401 instead.*

### 5.2 Database (additive only)

| Service | Change |
|---|---|
| auth | Table `account_deletion_requests`: `id`, `user_id` (FK **ON DELETE SET NULL**), `status`, `channel`, `requested_at`, `cancel_until`, `deadline_at`, `decided_at`, `decided_by_admin_id`, `decided_by_system`, `rejection_reason_code`, `completed_at`, `notify_contact_encrypted`, `deletion_operation_id`. Partial unique index on open statuses. |
| auth | Column `users.deletion_requested_at` (nullable), checked in `_reject_if_inactive`, `login` and `refresh`. Kept separate from `is_active`, so admin activate or suspend can't lift or conflate it. |
| auth | Registration duplicate checks include soft-deleted rows, plus `IntegrityError` → `409` (B9). Code change, no schema change. |
| admin | Permission seed `users.deletion_requests.review`. `deletion_operations.deletion_request_id` (nullable, unique). Pre-migration read-only check for duplicate open operations per target before adding any partial unique index [U]. |

### 5.3 Super Admin UI (smallest addition)

One new list page ("Deletion requests", filter by status, overdue badge) and one detail page with:
- dates and countdowns;
- the linked operation's step table (reusing the existing operation response);
- three buttons: **Approve**, **Reject** (reason dropdown), **Disable account** (existing endpoint).

The existing "Restore" button shows the `409` explanation.

### 5.4 Worker

One new process, `account-deletion-worker` (admin-service, same image; new compose service). One loop:
1. auto-approve overdue `PENDING` requests;
2. commit `APPROVED → DELETING` (DB-clock condition `now() >= cancel_until`, §4.8), then start the saga, including billing cancellation;
3. retry failed steps with backoff;
4. call auth `complete` when the operation is `COMPLETED`;
5. emit overdue and failed metrics.

The existing synchronous `POST /admin/users/{id}/hard-delete` stays, gaining the one-open-operation guard.

### 5.5 Saga coverage and enforcement

**New purge endpoints** (idempotent, `get_admin_service_caller`):

| Service | Purge |
|---|---|
| gmb | Revoke the **refresh** token (treat Google's `invalid_token` as already revoked; other failures fail the step), delete all rows, delete objects in 3 buckets |
| review | Businesses, campaigns, images. **Customer reviews/feedback per D6, pending legal.** |
| usage | Ledger and periods |
| analytics | `raw_events` by `actor_id`/`workspace_id`, plus per-workspace aggregates |
| webhook | Events by the `instagram_user_id`s returned in the instagram step's `result` |

**Changed purges:**
- auth: delete the avatar object;
- payment: cancel any remaining AUTO subscription.

**Order:** automation → instagram → webhook → gmb → review → notification → usage → analytics → payment → whatsapp → auth.

**Restriction enforcement:** on submission (and on cancel or reject), auth-service writes or clears a Redis key `account_restricted:{user_id}`, mirroring the existing `sendlo_shared.cache.instagram_account` pattern. A small shared-lib helper is checked at **outbound side-effect points only**:
- Instagram DM and workflow send;
- GMB reply automation, scheduled post and series publish;
- WhatsApp outbound worker;
- review public collector (show "unavailable");
- notification campaign audience.

These checks fail closed (defer the job) if Redis is unreachable. Access JWTs keep the ≤15-minute window, documented. *Prerequisite [U]: confirm production services share the Redis instance; otherwise use a RabbitMQ event instead.*

### 5.6 Public web page

A static, Sendlo-branded page (app name visible, works without the app) calling the public endpoints, with the same status/cancel view. **Hosting is [U]**: the frontend isn't in this repo; nginx static or the web app team. Its URL goes into the Play Console Data safety form and the app's account settings.

---

## 6. Implementation sequence (after explicit approval only)

| Phase | Scope | Safety requirements | Key tests |
|---|---|---|---|
| **P1** Purge completeness (also fixes today's admin hard delete) | Five new purges, B1a credential wiring, MinIO deletes, GMB refresh-token revocation, payment cancel-on-purge, new saga order | Additive only. Each purge idempotent. Revocation fails closed except "already revoked". No exposure to creators. | Per-service integration: purge then repeat purge is a no-op. Results report retained counts. Saga with 11 steps completes. A partial failure retries to completion. |
| **P2** Saga hardening and worker | One-open-operation guard, `deletion_request_id`, admin-service worker, backoff retry, stuck-operation recovery, alerts | Worker claims with `SKIP LOCKED`. Heartbeat. | Two concurrent starts → one operation. Killed mid-run → resumed. Overdue alert fires. |
| **P3** Request lifecycle | auth table and column, creator and public endpoints, OTP, internal transitions, restriction, notifications, billing-at-submission rule, B8 restore guard, B9 registration fix | Feature flag off by default. CAS transitions. No `user_id` in creator inputs. Generic public responses. | Own-account only. Duplicate submit → one row. Cancel before and after `cancel_until`. Reject only with an allowed code and only before the deadline. Auto-approve at the deadline. Early approval waits for day 7. Restore → `409`. Soft-deleted email re-registration → `409`, not 500. Renewal inside the window → cancelled at submission. |
| **P4** Enforcement | Redis restriction key and side-effect checks | Fail closed on outbound actions | A restricted user's queued DM, WhatsApp send, GMB reply and post are deferred. Collector returns unavailable. Cancel lifts the restriction. |
| **P5** Admin API and UI, public page, docs | Admin endpoints and permission, admin UI, web page. Update `15-mobile-integration.md` §15.12, `18-not-implemented.md`, `01-authentication.md`, `00-current-state.md`, `09-security-tenancy.md`, admin docs. | ADMIN, SUPPORT and OPERATIONS get `403` on approve/reject | RBAC matrix. End-to-end in staging: app request → day-14 auto-approve (time-shifted) → completed → final email. |
| **P6** Launch | Privacy policy and retention disclosure, Data safety form, store submission, flag on | Legal sign-off on D1, D6 and reason codes | Production smoke with a test account only |

Regression: the full existing suites (including both saga test files and the auth soft-delete tests). CI already runs on real Postgres, Redis, RabbitMQ and MinIO.

---

## 7. Decisions that must remain explicitly unresolved

1. **Retention periods** for payments, invoices, login attempts, admin audit, analytics aggregates and backups (legal; tax law; India DPDP Act 2023 and Rules, and any GDPR exposure). This report gives no legal advice.
2. **Customer reviews and private feedback** in review-service: delete vs anonymize (D6). Also webhook-stored third-party DM and comment text.
3. **Content already published** to Google (posts, review replies) and Meta: leave in place and disclose, or attempt to unpublish.
4. **Refund policy** on deletion (D7).
5. **The final rejection-reason list** (§4.4).
6. ~~Early approval semantics~~: **resolved 2026-11-05.** The user keeps the full 7 days, with rules in §4.8.
7. **Pending-account login response:** `403 ACCOUNT_DELETION_PENDING` vs generic `401`.
8. **Production facts [U]:**
   - shared Redis topology;
   - existing duplicate or stuck `deletion_operations`;
   - backup retention;
   - public page hosting;
   - actual token TTLs;
   - production role grants.

---

## 8. Recommendation

**NO-GO for a store-facing launch. CONDITIONAL GO to start implementation of P1 and P2 once you approve.**

- P1 and P2 are internal and additive. They depend on no open legal decision except the review-service customer-data step (D6), which can ship as "businesses, campaigns and images only, customer data pending" without the saga reporting `COMPLETED` for that step until D6 is decided.
- P3 to P5 can proceed in parallel with legal review, behind a disabled feature flag.
- **The flag must not be enabled, and the app must not be submitted**, until D1 and D6 are decided, the privacy policy and Data safety declaration are published, and P1 to P5 have passed their tests.

---

## 9. Actions not performed

- No application code, migrations, API contracts, configuration, deployment files or existing documentation were modified. **The only file written is this report.** The first audit file is unchanged.
- No migrations, deployments, restarts, commits or pushes. No production or local data accessed. No `.env` or secrets opened.
- No tests executed. Items marked [I] need test confirmation.
- Implementation has not started and won't start without your explicit approval in a separate message.
