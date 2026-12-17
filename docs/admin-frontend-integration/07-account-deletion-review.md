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

A worker heartbeat whose `last_pass_error_code` starts with `restriction:` (H1, 2026-11-24) means the last pass
started no deletion and ran no cleanup. A gated service didn't confirm account-restriction enforcement, for one
of these reasons:
- `restriction:RESTRICTION_ENFORCEMENT_INACTIVE`: enforcement is off;
- `restriction:RESTRICTION_ENFORCEMENT_UNAVAILABLE`: the service is unreachable, not ready or an old deployment;
- `restriction:NOT_CONFIGURED`: no guard is wired.

Requests wait, still APPROVED, and the next pass retries by itself. Show it as degraded and point to the runbook.

**Retry a step**: `POST /operations/{operation_id}/retry {service}`

- This re-arms a FAILED or DEAD step.
- A **BLOCKED** step returns 409 (none exists today).

**Manual hard delete** (`POST /users/{user_id}/hard-delete`, operation `type: USER_HARD_DELETE`; changed by H1,
2026-11-24). It runs inline and answers `202` with the operation.

- `steps[]` lists, in order: `auth-service:deletion-lock`, `account-restrictions:propagation`, then the same
  steps as a request-driven deletion
  (automation, webhook, instagram, whatsapp, gmb, review ×2, notification, usage, payment ×2, analytics,
  avatar), then `auth-service` (the identity) last.
- The lock step signs the user out everywhere and blocks login before any cleanup. Nothing is deleted by it.
- The propagation step waits (**about 75 s** by default; it was 20 s) until no service can still act for the account.
  The call is therefore slow: allow it 5 minutes, show progress, and poll `GET /operations/{id}` if the request times out.
  Don't send it again: a second start is refused (409) and names the running operation.
- A step can now be `BLOCKED` on a manual hard delete. It means "not attempted: waiting for" the steps named in
  `error` (`error_code: PREREQUISITES_INCOMPLETE`). It is not a failure of that step.
- If any step fails, the operation is `PARTIALLY_FAILED`, the identity step stays `BLOCKED` and the account
  stays locked. Show "deletion incomplete — account locked, not deleted".
- Retry the **FAILED** step (not the blocked ones). A successful retry runs everything it was blocking and
  can complete the operation. Retrying a `BLOCKED` step returns 409.
- 409 on the hard-delete call: an open self-service deletion request exists, another hard delete for the
  same user is still in progress, or `RESTRICTION_ENFORCEMENT_INACTIVE` (deletion protection is switched off
  in a service — an operations fix, not retryable from the UI). 503 `RESTRICTION_ENFORCEMENT_UNAVAILABLE`:
  try again later. Neither creates an operation.
- 409 on retry: the operation is already being run (wait and refresh), or the same enforcement errors.
- 409 on retry with "older deletion plan": the operation predates H1 and can't be completed from the UI.

**Steps under D6 (2026-11-06).** `gmb-service` revokes Google access, destroys credentials and
detaches the Google identity, but **retains** the business history. `review-service` stops
collection (deletes nothing). `review-service:historical-retention` verifies collection is stopped
and records the retained counts with the decision text and `retention_period: open — D1`. Show these
step results as "retained", never as deleted. Old operations that still hold the never-run
`review-service:customer-data` step are migrated automatically (the step is replaced, not forced).

**GMB step result.** `left_on_google.description_fixes` and `left_on_google.services_fixes`, each
`{applied, accepted_pending_google, outcome_unknown}`, count business descriptions and services Sendlo wrote, or may have
written, to Google. They stay on Google. Present `outcome_unknown` as "may have been published", never as "not
published". `description_fixes_note` is now `fixes_note`, and `retained.objects` is an object (`logos`,
`location_photos`, `post_images`), no longer a string.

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
