# Account Deletion — Final Audit and Minimal Implementation Plan

| | |
|---|---|
| **Status** | AUDIT ONLY. Proposed specification. **No implementation is authorized.** |
| **Date** | 2026-11-05 |
| **Baseline** | Code audited at `main` @ `219bdf86c0af7bb1010c8680d89497676b7384d9`. Both audit reports were committed by the owner in `6d09f71` ("updated the docs for account delete", docs only, no code change). This revision is based on `6d09f710534a7dc21cb1327d47e9e0f24fd6efdf` with a clean working tree. |
| **Supersedes** | Corrects and narrows [`ACCOUNT_DELETION_AUDIT.md`](ACCOUNT_DELETION_AUDIT.md), which is left unmodified. Corrections are listed in §3. |
| **Method** | Static source re-verification. No services run, no database queried, no `secrets/` opened, no tests executed. *Correction (2026-11-05 revision):* for the Redis topology check (§5.7), the `REDIS_URL` line of each local, git-ignored `*/.env` file was read and reduced to host, port, DB number and a credentials-present flag. No other `.env` content and no credential values were read or printed. Earlier versions of this report said no `.env` was opened. That was true when written, but no longer is. |
| **Revisions** | 2026-11-05 (a): early-approval race rules (§4.8). 2026-11-05 (b): Redis topology findings and restriction-cache design (§5.7); §5.5, §6, §7, §8 and §9 updated to match. No blocker, decision or gate was removed or weakened. |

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
| D6 | Customer reviews and feedback: delete vs anonymize | **Resolved by the product owner (2026-11-06): neither.** Account deletion removes the account and its access; historical reviews, customer feedback, review/business records, business context, AI review records and GMB history are **retained**, and neither the deleted identity nor a new account with the same email/phone may access or inherit them. Retention *periods* remain D1 (open). Implemented: see §8a. |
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

**Restriction enforcement:** *revised 2026-11-05; the full design is in §5.7.*

The earlier wording proposed a per-user Redis key, `account_restricted:{user_id}`, written or cleared by auth-service. That wording is **superseded**: under it, a missing key would have read as "unrestricted", which fails open after a flush, eviction or partial rebuild. §5.7 replaces it with a database-sourced restriction set, a readiness epoch, and a lost-update-safe rebuild. A missing entry never by itself means a user is unrestricted.

Enforcement still applies at **outbound side-effect points only**, in the six outbound-action services (§5.7.1):
- automation-service: comment matching (`comment-consumer`);
- instagram-service: Instagram DM and workflow send (`automation-matched-consumer`, `workflow-worker`, `dm-delivery-worker`);
- gmb-service: GMB reply automation, scheduled post and series publish (`gmb-reply-automation-worker`, `gmb-post-schedule-worker`, `gmb-post-series-worker`);
- whatsapp-service: the `whatsapp-outbound-worker`;
- review-service: the public collector (shows "unavailable");
- notification-service: campaign audience and dispatch (`notification-dispatch-worker`).

When enforcement readiness can't be established, these points defer (or reject) the action and alert (§5.7.5). Access JWTs keep the ≤15-minute window on API routes, which is documented and unchanged.

*Prerequisite:* production Redis topology is **unverified** (§5.7.2). The read-only checks proposed in §5.7.9 must pass before P4 relies on Redis. Otherwise use the fallback in §5.7.8.

### 5.6 Public web page

A static, Sendlo-branded page (app name visible, works without the app) calling the public endpoints, with the same status/cancel view. **Hosting is [U]**: the frontend isn't in this repo; nginx static or the web app team. Its URL goes into the Play Console Data safety form and the app's account settings.

### 5.7 Restriction enforcement: Redis topology and cache design (added 2026-11-05)

Labels used in this section:
- **[Repo]**: repository observation;
- **[Prod?]**: unverified production assumption;
- **[Design]**: proposal, not implemented;
- **[Open]**: decision needed.

Nothing in this section has been implemented.

#### 5.7.1 What the repository shows [Repo]

| Observation | Source |
|---|---|
| All 12 services set `REDIS_URL` to host `redis`, port `6379`, DB `0`, with no credentials. This holds in every committed `*/.env.example` and every local, git-ignored `*/.env`. Only host, port and DB were parsed; no value was printed. | `*/.env.example`; local `*/.env` |
| `REDIS_URL` isn't set in compose. Each service loads its own `env_file`. The code default is `redis://localhost:6379/0`. | `docker-compose.yml` `env_file` entries; `shared-lib/sendlo_shared/config/__init__.py:56` |
| One Redis server: `redis:7-alpine`, AOF on (`--appendonly yes`), `expose: 6379` (internal network only). No password or ACL, no `maxmemory`, no `maxmemory-policy`. Redis defaults to no memory limit and `noeviction`. | `docker-compose.yml:78-93` |
| The development override publishes 6379 to the host | `docker-compose.override.yml:20-22` |
| The platform **already depends on a shared keyspace**. Five cross-service caches are written by one service and read by others: `capability:`, `entitlement:`, `instagram_account`/`instagram_status:`, `watermark:`, and the WhatsApp account cache. Between them, all 12 services reference at least one. | `shared-lib/sendlo_shared/cache/*.py` |
| Existing caches are disposable views with rebuild scripts. The capability gate **fails closed** on a miss, but is enforced only on automation-service API routes, never in workers. | `shared-lib/sendlo_shared/capabilities.py:12-16,53-57`; `automation-service/app/api/deps.py:87`; `auth-service/app/workers/rebuild_capability_cache.py`; `instagram-service/app/workers/rebuild_instagram_account_cache.py` |
| Docs describe "one Redis instance", with production started as `docker compose -f docker-compose.yml` | `docs/architecture/00-current-state.md:23`; `docs/operations/runbook.md:35-36` |
| The repo has no production deployment definitions (no Kubernetes, Terraform, production compose or production env files) | `git ls-files` |
| No existing key uses an `account_restriction` prefix | grep of `*/app`, `shared-lib` |
| The six outbound-action services and their worker images | `docker-compose.yml` `dockerfile:` entries (see the §5.5 list) |

#### 5.7.2 Production status [Prod?]

**Not verified:**
- that production uses this compose file and these env templates;
- that every production container's `REDIS_URL` resolves to the same host and DB;
- `maxmemory`, `maxmemory-policy` and AOF;
- whether a password or ACL exists;
- whether 6379 is published on the production host.

Production's working comment-to-DM flow depends on the shared webhook ↔ instagram cache. That *suggests* at least those two services share a keyspace in production, but it is inference, not verification, and it says nothing about gmb, review, whatsapp or notification. The read-only checks in §5.7.9 await approval.

#### 5.7.3 Principles [Design]

1. **The database is the source of truth.** A user is restricted if and only if they have an `auth.account_deletion_requests` row in `PENDING`, `APPROVED` or `DELETING` (mirrored by `users.deletion_requested_at`). Redis is only an enforcement cache.
2. **A missing per-user entry never, by itself, means "unrestricted".** Absence is meaningful only while readiness is proven (§5.7.5).
3. **No TTL on any restriction data**, including the readiness marker.
4. **Separate from the capability cache:** its own prefix, readiness, writer (auth-service only) and rebuild. It must not be merged into `CapabilityCacheEntry`. A capability miss blocks every user's gated API and would couple two lifecycles.

#### 5.7.4 Data layout [Design]

| Key | Type | Meaning |
|---|---|---|
| `account_restriction:v1:users` | SET of user IDs | Restricted users. One set instead of per-user keys, so a rebuild can swap atomically (`RENAME`) and verification can read the whole, tiny set. |
| `account_restriction:v1:ready` | string `<epoch>:<built_at>` | Present only after a complete, verified build that no concurrent mutation invalidated |
| `account_restriction:v1:seq` | integer | Incremented (`INCR`) by every mutation (incremental write or withdrawal) |
| `account_restriction:v1:lock` | string token, `SET NX PX` | Single-rebuilder lock, released only by its holder (compare-and-delete) |

#### 5.7.5 Reader contract [Design]

One shared-lib function per outbound action does a single round trip (one Lua script or `MULTI`: `GET ready`, `SISMEMBER users`). It returns:

| Redis state | Result | Behaviour |
|---|---|---|
| `ready` present, user is a member | `RESTRICTED` | Skip or defer the action. No external call is made. |
| `ready` present, user not a member | `ALLOW` | Proceed |
| `ready` absent, or Redis error or timeout | `UNKNOWN` | Optional authoritative fallback: internal `GET /internal/users/{id}/restriction` on auth-service (a DB read), with a short timeout. If that also fails: defer (re-queue with backoff) or reject (the public collector returns 503 "temporarily unavailable"). Always emits `account_restriction.not_ready` and alerts. |

**`UNKNOWN` never becomes `ALLOW` without an authoritative confirmation.**

#### 5.7.6 Writer, withdrawal, rebuild and verification [Design]

**Incremental write** (auth-service, on submit, cancel, reject or complete):
1. Commit the database transition first (the source of truth).
2. `MULTI`: `SADD` or `SREM` the user, then `INCR seq`.
3. If step 2 fails, attempt `MULTI DEL ready; INCR seq` (a withdrawal), alert, and request a rebuild. The user's API call still succeeds, because the database already committed. If Redis is unreachable, readers are already returning `UNKNOWN`.

**Readiness is withdrawn** when:
- the rebuilder starts;
- an incremental write fails;
- verification finds drift;
- an operator issues a withdraw command.

Withdrawal is always `DEL ready` plus `INCR seq`, so any rebuild already in flight aborts.

**Rebuild** (one runner: a small reconciler loop in auth-service, which owns the database):
1. Acquire `lock` (`SET NX PX 60000` with a random token). Anyone else exits.
2. `DEL ready` (withdraw). Readers now go `UNKNOWN`.
3. Read `seq` as `s0`.
4. Read the authoritative restricted set from Postgres in one `REPEATABLE READ` snapshot.
5. Write it to a temporary set `account_restriction:v1:build:<token>`.
6. Run one Lua script, atomically: **if** `seq == s0` **and** `lock == token`, then `RENAME` the temporary set to `users` and `SET ready <new epoch>`. Otherwise, delete the temporary set and return "retry".
7. On "retry", repeat from step 3, a bounded number of times. If the attempts are exhausted, **stay withdrawn** (fail closed) and alert.
8. Release `lock` with compare-and-delete.

**Why no action proceeds incorrectly during a flush or partial rebuild:**
- `ready` is only ever set atomically with a set built from a database snapshot taken after `s0` was read.
- Any mutation after `s0` (incremental write or withdrawal) changes `seq` and aborts the swap. So no update is lost, and a partial set is never published.
- During a rebuild, `ready` is absent, so readers get `UNKNOWN`, never a partially written set.
- A `FLUSHDB` or a Redis restart without persistence removes `ready` together with the set, so readers get `UNKNOWN` until the reconciler rebuilds.

**Periodic verification** (every 60 s, interval **[Open]**), only while `ready` is present:
- Compare `SMEMBERS users` with the database set (both tiny) and check that `ready`'s epoch equals the reconciler's last published epoch.
- On any difference: withdraw, alert, then rebuild.
- On startup, always do a full rebuild. If `ready` is missing, rebuild.

**Residual fail-open windows**, each bounded by the verification interval and alerted:
- (a) a client deliberately removing a member while leaving `ready` in place (§5.7.7);
- (b) eviction under a misconfigured `allkeys-*` policy (excluded by a §5.7.9 pass criterion);
- (c) an incremental write where neither the `SADD` nor the withdrawal landed. This needs Redis to be reachable for readers but not for auth-service at that moment.

These residual windows are separate from the API-side ≤15-minute access-token window, which is unchanged.

**Required Redis properties [Prod?]:**
- `maxmemory-policy` must be `noeviction` or `volatile-*`. Restriction keys have no TTL, so `volatile-*` never evicts them. **`allkeys-*` makes Redis unsuitable.**
- AOF is recommended. Without persistence, a restart comes back empty (`ready` absent), which is safe but pauses outbound actions until the rebuild finishes.

**Blast radius:** while readiness is withdrawn or Redis is down, every user's outbound actions take the auth-service fallback or are deferred. Rebuilding a set this small should take milliseconds. Redis loss already degrades auth, OTP and rate limits platform-wide (`docs/operations/runbook.md:210`).

**[Open]:**
- Should the customer-facing review collector fail closed (503 for every business) when both `UNKNOWN` and the fallback fail, or take some other documented behaviour?
- The fallback endpoint's timeout and rate limit.

#### 5.7.7 Tampering risk and mitigations

**Risk [Repo]:** Redis has no authentication. Any container on `sendlo-network` (every service and worker) can do the following, and so can anything on the host if 6379 is published there:
- `SREM` a restricted user;
- forge or delete `ready`;
- `FLUSHDB`.

A compromised or buggy service could therefore lift enforcement. This is the same exposure the existing capability and entitlement caches already have. Login and refresh refusal is enforced from the database (§5.2) and is unaffected.

**Mitigations [Design], none implemented:**
- **Redis ACLs:**
  - auth-service gets an ACL user that can write `account_restriction:*`;
  - every other service gets read-only commands (`GET`, `SISMEMBER`) on that prefix;
  - `FLUSHALL`, `FLUSHDB`, `KEYS`, `CONFIG` and `DEBUG` are disabled for application users.

  This puts per-service credentials into all 12 `REDIS_URL` values: a deployment change requiring sign-off **[Open]**.
- **No published port:** production must not publish 6379. Verify via §5.7.9.
- **Detection:** periodic verification catches removed members and forged or stale epochs within the interval. Alert on every withdrawal, drift event and unexpected epoch.
- **Defense in depth:** the purge eventually removes the data regardless. Redis tampering can only allow outbound actions during the pending window.

#### 5.7.8 Fallback if production Redis is not shared [Design]

**Option A (recommended fallback): event plus a durable local table.**
- auth-service publishes a new additive event, `AccountRestrictionChangedEvent {user_id, restricted, restriction_version, occurred_at}`.
- **It must go through a transactional outbox.** auth-service currently publishes inside the request (`docs/operations/runbook.md:208`), so a broker outage could otherwise lose the event.
- Each of the six outbound-action services gets an additive table `restricted_users(user_id PK, restricted, restriction_version, updated_at)`. Its consumer applies an event only if `restriction_version` is greater than the stored one, which makes it idempotent and tolerant of out-of-order delivery.
- **Replay and rebuild:** on consumer start and on demand, page through an authoritative snapshot from a new auth endpoint, `GET /internal/account-restrictions`, and upsert it. Then record `enforcement_synced_at`.
- **Propagation delay:** normally seconds of consumer lag, during which a just-restricted user's action could proceed. Readers treat enforcement as `UNKNOWN` (defer) if the consumer heartbeat or last sync is older than N minutes **[Open]**. Alert on lag.
- **Cost:** 6 additive migrations, 6 consumers and an auth outbox. There's no Redis dependency and no availability coupling to auth-service.

**Option B: an internal HTTP check to auth-service per outbound action.**
- The least code, and it's the same endpoint used as the §5.7.5 fallback.
- It caches only `RESTRICTED` results, never `ALLOW`.
- It adds a network hop and latency to every outbound action, plus load on auth-service proportional to action volume.
- **Availability coupling:** if auth-service is down, all outbound automation is deferred.

#### 5.7.9 Proposed production read-only checks (awaiting approval, not run)

1. Establish which compose project and configuration production actually runs: the working directory, `-f` files, and project name, via `docker compose ls` and the host's deploy procedure. **Don't assume the repository files are what's deployed.**
2. `docker compose -p <project> -f <confirmed files> ps --services`.
3. For auth-service and the six outbound-action services, print **only** the parsed hostname, port and DB number from inside each container. For example: `docker compose exec -T <svc> python -c "import os,urllib.parse as u;p=u.urlparse(os.environ.get('REDIS_URL','redis://localhost:6379/0'));print(p.hostname,p.port,(p.path or '/0').lstrip('/') or '0')"`. Never env files, full URLs or credentials.
4. On the Redis container: `redis-cli CONFIG GET maxmemory`, `CONFIG GET maxmemory-policy`, `CONFIG GET appendonly`, and `INFO keyspace` (key counts only). If ACLs are enabled, any credentials stay in the operator's own environment and are never printed. **No `KEYS`, `SCAN`, `GET`, `FLUSH*`, `CONFIG SET` or any write.**
5. Whether 6379 is published on the host: `docker compose port redis 6379`, or the `ps` output.

**Pass criteria:**
- all seven services resolve to the same host, port and DB;
- `maxmemory-policy` is `noeviction` or `volatile-*`;
- AOF status recorded, ideally on;
- 6379 not published publicly.

**If any criterion fails, use §5.7.8.** If the deployment identity or the required permissions can't be established safely, stop and report what's missing.

---

## 6. Implementation sequence (after explicit approval only)

| Phase | Scope | Safety requirements | Key tests |
|---|---|---|---|
| **P1** Purge completeness (also fixes today's admin hard delete) | Five new purges, B1a credential wiring, MinIO deletes, GMB refresh-token revocation, payment cancel-on-purge, new saga order | Additive only. Each purge idempotent. Revocation fails closed except "already revoked". No exposure to creators. | Per-service integration: purge then repeat purge is a no-op. Results report retained counts. Saga with 11 steps completes. A partial failure retries to completion. |
| **P2** Saga hardening and worker | One-open-operation guard, `deletion_request_id`, admin-service worker, backoff retry, stuck-operation recovery, alerts | Worker claims with `SKIP LOCKED`. Heartbeat. | Two concurrent starts → one operation. Killed mid-run → resumed. Overdue alert fires. |
| **P3** Request lifecycle | auth table and column, creator and public endpoints, OTP, internal transitions, restriction, notifications, billing-at-submission rule, B8 restore guard, B9 registration fix | Feature flag off by default. CAS transitions. No `user_id` in creator inputs. Generic public responses. | Own-account only. Duplicate submit → one row. Cancel before and after `cancel_until`. Reject only with an allowed code and only before the deadline. Auto-approve at the deadline. Early approval waits for day 7. Restore → `409`. Soft-deleted email re-registration → `409`, not 500. Renewal inside the window → cancelled at submission. |
| **P4** Enforcement | Restriction set, readiness epoch, reconciler and reader checks (§5.7), or the §5.7.8 fallback if production Redis fails §5.7.9 | **Gated on the §5.7.9 production checks passing, which need separate approval.** Fail closed on outbound actions: `UNKNOWN` never becomes `ALLOW` without authoritative confirmation. Separate from the capability cache. No TTL. | A restricted user's queued DM, WhatsApp send, GMB reply and post are deferred. Collector returns unavailable. Cancel lifts the restriction. **`FLUSHDB` → readers `UNKNOWN` → fallback or defer → rebuild → `ALLOW` only after `ready` returns.** A mutation during a rebuild aborts the swap (no lost update). A partial temporary set is never visible. Forced write failure → readiness withdrawn. Verification detects a removed member within one interval. Restart without AOF → safe pause, then rebuild. |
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
   - shared Redis topology. The repository shows one shared instance, DB 0, for all 12 services (§5.7.1), but **production is unverified** (§5.7.2). Checks are proposed in §5.7.9, awaiting approval;
   - Redis `maxmemory-policy`, AOF, password/ACL, and whether 6379 is published in production;
   - existing duplicate or stuck `deletion_operations`;
   - backup retention;
   - public page hosting;
   - actual token TTLs;
   - production role grants.
9. **Restriction-enforcement design choices [Open] (§5.7):**
   - the verification interval;
   - the fallback endpoint's timeout;
   - the public collector's behaviour when enforcement is `UNKNOWN`;
   - whether to adopt Redis ACLs, which means per-service credentials across 12 services;
   - the event-consumer freshness threshold if the §5.7.8 fallback is used.

---

## 8. Recommendation

**NO-GO for a store-facing launch. CONDITIONAL GO to start implementation of P1 and P2 once you approve.**

- P1 and P2 are internal and additive. They depend on no open legal decision except the review-service customer-data step (D6), which can ship as "businesses, campaigns and images only, customer data pending" without the saga reporting `COMPLETED` for that step until D6 is decided.
- P3 to P5 can proceed in parallel with legal review, behind a disabled feature flag.
- **P4 must not rely on Redis** until the §5.7.9 production read-only checks have been approved, run and passed. If they fail, P4 uses the §5.7.8 fallback.
- **The flag must not be enabled, and the app must not be submitted**, until D1 and D6 are decided, the privacy policy and Data safety declaration are published, and P1 to P5 have passed their tests.

---

## 8a. Implementation status (Sendlo V1.1) — living record

| Phase | Status | Notes |
|---|---|---|
| **V1.1.1** Request lifecycle, Super Admin review, restriction, bypass guards, B9 | **COMPLETE in code, local tests green — flag OFF, not deployed** (2026-11-05) | auth `d1f4a7c9e2b6`, admin `f8c2d6a1b4e9`. auth-service 389/389 tests pass locally (57 new). admin-service: 15 new tests pass; full-suite failures identical to unchanged HEAD in the same local environment (pre-existing local env gaps, not code). |
| **V1.1.2** Deletion worker | **COMPLETE in code, local tests green — not deployed** (2026-11-05) | admin `b5d9e3a7c1f4`; new Compose service `account-deletion-worker` (admin-service image). auth-service 397/397 locally (8 new). admin-service: 26 new tests pass (incl. 5 end-to-end against the real auth container); full-suite failures identical to unchanged HEAD in the same local env. Process-level SIGTERM shutdown verified in a local container (exit 0, heartbeat marked stopped). Unimplemented cleanup is modelled as **BLOCKED steps** (`V1_1_3_DEPENDENCIES` in `account_deletion_worker_service.py`): a request that reaches DELETING today stays DELETING (operation BLOCKED, alert `OPERATION_BLOCKED_ON_DEPENDENCY`) and is never reported COMPLETED until V1.1.3 removes those dependencies. |
| **V1.1.3** Cleanup | **PARTIALLY COMPLETE — 6 of 7 former BLOCKED steps implemented and tested locally; review-service customer data legally BLOCKED (D6); not deployed** (2026-11-05) | Implemented: webhook-service events purge (by the user's Instagram account ids + WhatsApp phone-number ids, resolved before those services purge), gmb-service purge (Google grant revoked first, all GMB rows in FK order, 3 buckets strictly), usage-service purge (ledger, periods, Redis counters), analytics-service purge (raw events incl. email/phone/IP payloads, per-user aggregates; anonymous platform totals retained with reason), Razorpay AUTO cancellation verified with the provider (deletion phase + §4.5 renewal-protection sweep for PENDING/APPROVED), avatar objects (strict, also on the manual hard-delete path). review-service: owner-side cleanup only (collection deactivated, images strictly deleted, context + AI attempts deleted); **customer data and the rows it cascades from stay until D6** → step `review-service:customer-data` BLOCKED, so no request can reach COMPLETED today. Shared-lib gained additive strict storage deletes. No new migrations. |
| **V1.1.4** User & admin experience | **COMPLETE for what this repository can hold — local tests green, flag OFF, not deployed** (2026-11-06) | auth `e3a9c5b1d7f2` (progress columns + `account_deletion_notifications` outbox). Email notifications for SUBMITTED/APPROVED/REJECTED/CANCELLED/DELETING/COMPLETED: enqueued in the winning transition's transaction, unique per (request, event), leased dispatcher with backoff and dead letter, status-checked at send time (no stale/false notice; COMPLETED only for a truly COMPLETED request), contact copy erased after the final notice. Per-category `progress[]` on every request view, reported by the worker (`deleted`/`retained` only when every step of the category completed). Single source of wording `deletion_copy.py`, `GET /public/deletion-request/info`, configurable retention notice (no periods). Hosted public page `GET /api/v1/auth/public/deletion` (nonce CSP, in-memory token). Admin list `user_id` filter, `NOTIFICATION_DEAD_LETTER` alert. App/admin UIs: integration contracts only (no frontend in this repo) — `docs/frontend-integration/15-account-deletion.md`, `docs/admin-frontend-integration/07-account-deletion-review.md`; runbook §5.1. |
| **V1.1-D6** Retention model + late events | **COMPLETE in code, local tests green — flag OFF, not deployed** (2026-11-06) | Product decision D6 implemented: review-service steps now stop collection and record retention (nothing deleted; new step `review-service:historical-retention` replaces the never-run `review-service:customer-data`, migrated by plan sync); gmb-service revokes the Google grant, destroys credentials, detaches the Google identity (`google_user_id = deleted-account:<id>`, so a re-registered user reconnecting the same Google account gets a NEW row and inherits nothing) and cancels future automation, retaining all history and objects. Requests can now reach COMPLETED (identity removed last). Progress states add `access_revoked` and `failed`. Analytics late-event guard: `analytics.purged_subjects` tombstone (migration `c4f1a8e2d6b9`) + advisory-lock race protection on every raw-event write path. |
| §5.7 outbound-action enforcement | **COMPLETE in code via the §5.7.8 fallback (not Redis), local tests green — enforcement flag OFF, not deployed** (2026-11-06) | Shared `sendlo_shared.account_restrictions` gate + per-service `account_restriction_snapshot` table (6 additive migrations) refreshed from auth `GET /internal/account-restrictions`. Enforced at: automation match, instagram `MetaCallGuard` (all Meta calls), GMB post schedule + reply automation workers, WhatsApp outbound worker, notification dispatch, review public collector. UNKNOWN fails closed. Deviation from Option A: snapshot pull only (no RabbitMQ push), bounded lag ≤15 s (measured 15.3 s), or ≤60 s from the last successful refresh while auth is down. Production Redis is still without authentication (externally filtered; see `PRODUCTION_READONLY_PREFLIGHT_2026-11-07.md`), an infrastructure blocker independent of this. |

Known V1.1.4 limitations (deliberate, documented):
- **No SMS notices.** MSG91 (the only SMS path) requires a DLT-registered template per message; only the OTP template exists. Phone-only accounts receive no deletion notices until templates are registered and wired.
- **No creator-app or admin-panel screens yet.** Correction (2026-11-07): the creator **web** app is `druvemedia/sendlo-frontend` (local `C:\Project\sendlo-frontend`, `043d23a`, 2026-10-21) and the creator **mobile** app is `druvemedia/sendlo-mobile` (`26e0b48`, 2026-11-07); neither contains account-deletion code yet. No Super Admin panel repository is available locally. The contracts above are what those repos must build. The hosted page is the only UI shipped.
- **Public URL and hosting** are a release decision: set `ACCOUNT_DELETION_PUBLIC_PAGE_URL` (emails carry no link while it is empty); store listings need a stable URL.
- **Legal wording pending:** retention periods (D1), customer review data (D6) and the rejection-reason list remain open; the retention notice is configurable and states no periods. Translations: English only.
- Delivery is at-least-once: a crash between SMTP accept and marking SENT can cause one duplicate email.
- Soft-deleted accounts still cannot use the public flow (V1.1.1 limitation stands).

Known V1.1.3 limitations / provider facts (deliberate, documented):
- ~~Customer review data (D6) is not handled~~ — **superseded 2026-11-06** by the D6 product decision (retain + remove access; see the V1.1-D6 row above). Note also that the V1.1.3 deletions of GMB rows/objects and Review Collector images, context versions and AI attempts were **replaced** by retention under D6; nothing had run in production.
- **Content already published to Google** (posts, review replies) is left on the Business Profile and counted in the step result (`left_on_google`) — unpublishing is open policy (§7 item 3); nothing claims it was removed.
- **Meta tokens:** the Instagram Login and WhatsApp (manually entered System User token) integrations have no token-revocation call in this codebase; tokens are destroyed locally and results say `meta_token_revocation: not_supported_by_integration`. Instagram's Meta webhook unsubscribe remains best-effort (failures counted).
- **Retained by design, period pending legal (D1):** payments, invoices and paid subscriptions (recorded in the payment step's `retained`); analytics `daily_platform_metrics` (anonymous totals); `auth.login_attempts`; admin audit / deletion receipts (UUIDs only).
- **Analytics consumer lag:** events published by the cancellation/payment steps are purged by the later analytics step; an event still queued in RabbitMQ when analytics runs could land afterwards (narrow window, user-id only payload).
- **Deployment requirement:** webhook-, analytics-, gmb-, review- and usage-service must share admin-service's `ADMIN_SERVICE_CREDENTIAL`; a mismatch fails closed (401 → step retries → dead letter + alert), never a false success. admin-service needs `GMB_SERVICE_URL`/`WEBHOOK_SERVICE_URL` (defaults match Compose).

Known V1.1.2 limitations (deliberate, documented):
- **Update H1 (2026-11-24):** the manual hard delete now runs the full shared `STEP_PLAN` (the P1 row's "also fixes today's admin hard delete" had not been carried over to its `_SERVICE_ORDER` until then), locks the account first, deletes the identity only after every other step is COMPLETED, and refuses concurrent starts. Review fixes the same day: it refuses to run unless account-restriction enforcement is confirmed in all six gated services, waits for the lock to propagate before cleanup, serialises retries per operation, and auth-service keeps a deleted id restricted for a bounded tombstone window. Final-review fixes (same day): Instagram connect/callback/refresh and media sync, WhatsApp connect and reply queueing, the Instagram token/profile/media-URL refresh workers, and the user write routes of automation-, notification- and review-service refuse restricted accounts (fail closed); the self-service deletion worker confirms enforcement in all six services before any DELETING transition or cleanup. Consolidated-review fixes (2026-11-25): payment-service is the seventh gated service (no new order, mandate, renewal or plan change; webhooks cancel instead of activating; terminal rows are never revived), every GMB owner action is gated, and usage-service drops late events for purged users. Inbound webhooks after deletion (M-2) are a documented design awaiting decisions (`H1_WEBHOOK_EVENT_RETENTION_DESIGN.md`). Routes not covered and in-flight work are listed in the runbook (*What the restriction covers*): this is not full D6 protection for every write path. It still runs inline in the HTTP request with no scheduled retries (B7), and operations created before H1 need a separately authorised backfill. See `operations/runbook.md` §5.1.
- The pre-existing **manual** `POST /admin/users/{id}/hard-delete` (USER_HARD_DELETE) still runs its saga inline in the HTTP request with no scheduled retries (B7 for that path). *Superseded in part by H1 (2026-11-24):* it now takes a per-operation claim and refuses concurrent starts and retries; it is still inline and retried only by an explicit `POST /operations/{id}/retry`. Users with an open deletion request are already refused (V1.1.1 guard).
- Alerting is structured logs (`account_deletion.alert`, `alert=<code>`) plus `GET /api/v1/admin/deletion-requests/health`; the repo has no alert-routing or Prometheus wiring (`sendlo_shared.metrics` is a no-op), so ops must route those logs/endpoint to a pager.
- While V1.1.3 is missing, a DELETING request runs 5 of the 6 existing purges (automation, instagram, notification, payment rows, whatsapp — the auth identity step stays gated) and then waits BLOCKED: partial, forward-only cleanup. The flag stays OFF until V1.1.3 ships.

Known V1.1.1 limitations (deliberate, documented):
- An account an admin has **soft-deleted** cannot use the public flow (lookups exclude soft-deleted users), so it cannot self-request deletion. Needs a product decision.
- Pending-account login keeps the generic `401` (§7 item 7 still open).
- Access tokens stay valid for ≤15 min on services other than auth-service (auth-service's own JWT routes refuse a pending account immediately).

## 9. Actions not performed

- No application code, migrations, API contracts, configuration, deployment files or existing documentation were modified. **The only file written is this report.** The first audit file is unchanged.
- No migrations, deployments, restarts, commits or pushes. No production or local data accessed. No secrets opened. Local `*/.env` files were read **only** for their `REDIS_URL` line, reduced to host, port, DB and a credentials flag, with nothing printed (see Method).
- **No production command has been run.** The §5.7.9 checks are proposals awaiting separate approval. Production Redis topology remains unverified.
- No tests executed. Items marked [I] need test confirmation.
- Implementation has not started and won't start without your explicit approval in a separate message.
