# 07. Account deletion review: Super Admin panel (Sendlo V1.1.4)

> Added 2026-11-06. Backend contract for the admin panel (a separate repository, not available
> locally as of 2026-11-07). The panel screens are **not** in this repository. Spec: `docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md`.
> While `ACCOUNT_DELETION_ENABLED=false` on auth-service (the current state), the list is
> empty and the actions return 404.

## 7.1 Permissions

| Action | Permission | Roles |
|---|---|---|
| List, detail, health | `users.read` | any role holding it (ANALYST, SUPPORT, …) |
| Approve, reject | `users.deletion_requests.review` | **SUPER_ADMIN only** (granted to no other role) |
| Retry or re-arm a step | `users.hard_delete` | SUPER_ADMIN |
| Temporarily disable account | `users.suspend`, via the existing `PATCH /admin/users/{id}/status` | unchanged |

**Suspending is not a deletion decision.** It leaves the request, the user's 7-day
cancellation window and the 14-day deadline untouched. Keep it as a separate button with
separate wording.

## 7.2 Screens and calls (prefix `/api/v1/admin`)

**Queue**: `GET /deletion-requests?status=&user_id=&page=&page_size=`

- `status` ∈ `PENDING|APPROVED|DELETING|COMPLETED|CANCELLED|REJECTED` (anything else → 422).
- `user_id` (V1.1.4) shows one user's history. Use it on the user-detail page.
- Highlight the rows flagged `is_review_overdue` / `is_start_overdue`.

**Detail**: `GET /deletion-requests/{id}`: an `AdminDeletionRequestView` plus `operation`.

- Request fields: the public view (including `progress[]`), plus `user_id`,
  `decided_by_admin_id`, `decided_by_system`, `rejection_note`, `user_reason`, the overdue
  flags, and `events[]` (`from_status`, `to_status`, `actor_type` USER/ADMIN/SYSTEM,
  `actor_id`, `reason_code`, `created_at`).
- `operation` is null until deletion starts. After that it holds:
  - `status`.
  - `steps[]`: `service`, `status` PENDING/RUNNING/COMPLETED/FAILED/DEAD/BLOCKED, `attempts`,
    `next_attempt_at`, `attempted_at`, `completed_at`, `error_code`, `error`, and `result`
    (counts, plus `retained` where data is kept).
- Show "retained" data, such as billing records, explicitly. It is kept, not deleted.

**Approve**: `POST /deletion-requests/{id}/approve`

- Confirmation copy must say: *"Deletion will not start before {cancel_until}, and the user
  can still cancel until then."*
- **409** = someone else decided first, the user cancelled, or auto-approval won. The body's
  `errors[0].message` is the current status. Re-fetch and show it, and never retry blindly.

**Reject**: `POST /deletion-requests/{id}/reject {reason_code, note?(≤2000)}`

- `reason_code` is exactly one of `LEGAL_HOLD`, `ACTIVE_FRAUD_OR_ABUSE_INVESTIGATION`,
  `OPEN_PAYMENT_DISPUTE`, `REQUESTER_IDENTITY_NOT_VERIFIED`. Anything else returns 422. This
  is a closed list pending legal confirmation, so render it as a fixed select.
- The `note` is internal and never sent to the user. The user's email contains only the
  reason text.

**Pipeline health**: `GET /deletion-requests/health`. Counts only, with no PII:

- `worker.running` and the heartbeat.
- `requests`: per-status counts, including `notifications_pending` and `notifications_dead`.
- `operations`, `steps`.
- `alerts[]` `{code, count}`.

The full code list is in the runbook. `OPERATION_BLOCKED_ON_DEPENDENCY` should not occur since
D6 (no step is blocked any more); treat it as a fault. `NOTIFICATION_DEAD_LETTER` means a user email
failed 8 times.

**Retry a step**: `POST /operations/{operation_id}/retry {service}`

- This re-arms a FAILED or DEAD step.
- A **BLOCKED** step returns 409 (none exists today).

**Steps under D6 (2026-11-06).** `gmb-service` revokes Google access, destroys credentials and
detaches the Google identity, but **retains** the business history. `review-service` stops
collection (deletes nothing). `review-service:historical-retention` verifies collection is stopped
and records the retained counts with the decision text and `retention_period: open — D1`. Show these
step results as "retained", never as deleted. Old operations that still hold the never-run
`review-service:customer-data` step are migrated automatically (the step is replaced, not forced).

**Retained records.** Retained review, GMB and billing rows stay keyed to the deleted user id. No
admin UI may reassign them to another account. Admin access to them follows the existing
permissions only; this release adds no new browsing surface.

## 7.3 Rules the UI must keep

- Never show a request as completed unless `status == COMPLETED`, and word COMPLETED as
  "account deleted, access removed, historical records retained".
- Show all timestamps alongside the server's `server_time`, not the browser's clock, when
  displaying "deadline in…".
- Never display or log the user's email or phone from other screens next to deletion
  actions. The deletion endpoints deliberately don't return them.
