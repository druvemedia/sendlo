# 5. Screens, Errors & Environment Checklist

## 5.1 The error envelope, and how to branch on it

Every non-2xx response uses the same envelope shape as success (`success:false`, `data:null`), with two
distinct `errors[]` shapes depending on what failed — unwrap and branch on `status_code` + `error_code`
(inside `errors[0]`), not on message text (messages are for display, not for logic).

**Domain errors** (permission, not-found, conflict, rate-limit, upstream failure) — `errors` is
`[{code, message}]`:
```jsonc
{ "success": false, "message": "Missing required permission: plans.write", "data": null,
  "errors": [{ "code": "FORBIDDEN", "message": "Missing required permission: plans.write" }], "metadata": null }
```

**Validation errors** (`422`, malformed request body/query) — `errors` is a list of field-level entries:
```jsonc
{ "success": false, "message": "Validation failed", "data": null,
  "errors": [{ "field": "body.amount", "message": "Input should be greater than or equal to 0", "type": "greater_than_equal" }],
  "metadata": null }
```

| HTTP status | `error_code` | Meaning here | Suggested UI handling |
|---|---|---|---|
| `401` | `UNAUTHORIZED` | Missing/expired/invalid access token, **or** a refresh call itself failed | On any API route: attempt one refresh-and-retry (Chapter 1.4/1.5) before giving up. On the `/auth/refresh` call's own `401`: refresh has definitively failed — clear both tokens, redirect to `/login` |
| `403` | `FORBIDDEN` | Current admin lacks the required permission | "You don't have access to this" — should be rare if UI gating (Chapter 2.2) works, but always handle it as the final authority |
| `404` | `NOT_FOUND` | Resource (user/plan/admin) doesn't exist | "Not found" empty state, or redirect back to the list |
| `409` | `CONFLICT` | Duplicate (email/slug already exists), bootstrap-already-done, or a last-Super-Admin protection trip (Chapter 2.5) | Surface the message inline on the form, don't treat as a generic error toast |
| `422` | `VALIDATION_ERROR` | Bad request body/query params, a weak password (Chapter 1.10), a wrong/expired reset code, or "password reset required" on login (Chapter 1.7) | Map `errors[].field` to form fields where possible; the login-specific "reset required" case gets its own message + link to the forgot-password flow, not a generic validation error |
| `429` | `RATE_LIMITED` | Too many login/refresh/bootstrap/password-reset attempts from this IP | "Too many attempts, wait a minute" — see Chapter 1.7's per-IP note |
| `502` | `EXTERNAL_SERVICE_ERROR` | admin-service couldn't reach (or got an unexpected response from) auth-service/payment-service/analytics-service | Generic "something's wrong upstream, try again shortly" — not the admin's fault, don't imply a permission or input problem |
| `500` | — | Unhandled backend exception | Generic error state, consider logging client-side for later reporting |

A `401`/`403` surfaced through the `502 EXTERNAL_SERVICE_ERROR` path (i.e. `admin-service`'s own service
credential being rejected by a downstream service) is a **deployment misconfiguration**, not a per-request
condition — see the audit report §5. If you ever see this in practice, it means every request to that
resource type is broken, not just this one; consider a distinct "service unavailable" banner rather than a
per-row error state.

## 5.2 Suggested screen list, mapped to endpoints

Not a mandate — organize navigation however fits, but every screen below maps to a real, complete backend
surface, and nothing here requires an endpoint that doesn't exist.

| Screen | Endpoints | Permission | Notes |
|---|---|---|---|
| Login | `POST /auth/login` | none (pre-auth) | See Chapter 1.4/1.7; route a `password_reset_required` `422` to the forgot-password flow |
| Forgot / reset password | `POST /auth/password/forgot`, `POST /auth/password/reset` | none (pre-auth, OTP-gated) | See Chapter 1.7; a successful reset ends in a forced re-login, not a same-session continuation |
| Bootstrap (one-off, likely not in main nav) | `POST /auth/bootstrap` | none (pre-auth, secret-gated) | See Chapter 1.7 |
| Dashboard / Overview | `GET /dashboard/overview`, `/users`, `/revenue`, `/messaging`, `/channels`, `/growth` | `dashboard.read` | Period selector drives all six; consider tabs rather than one giant page |
| Users list + detail | `GET /users`, `GET /users/{id}` | `users.read` | **Correction — no longer read-only.** See the lifecycle row below. |
| User lifecycle actions (on the detail screen) | `PATCH /users/{id}`, `PATCH /users/{id}/status`, `DELETE /users/{id}`, `POST /users/{id}/restore`, `GET`/`PUT`/`DELETE /users/{id}/entitlement-overrides` | `users.update` / `users.suspend` / `users.delete` (**`ADMIN`-only**) / `users.restore` / `subscriptions.read` + `.write` | New, not in an earlier revision of this checklist — see Chapter 3.2a/3.2b. Build the action set off the user's *current* state (Active/Suspended/Deleted), not a flat always-visible button row — a Deleted user only offers Restore |
| Plans list + create/edit/lifecycle | `GET /plans`, `POST /plans`, `PATCH /plans/{id}`, `POST /plans/{id}/duplicate`, `PATCH /plans/{id}/archive`, `PATCH /plans/{id}/restore`, `DELETE /plans/{id}` | `plans.read` / `plans.write` / `plans.delete` | Build the pricing-edit warning (Chapter 3.3) into the edit form. Duplicate/archive/restore/delete are new (Chapter 3.3) — remember `archived_at` does **not** hide a plan from the creator catalog by itself, and `DELETE` only succeeds on a never-subscribed plan (route to "Archive instead" on its `409`) |
| Subscriptions list + entitlement override editor + cancel | `GET /subscriptions`, `GET`/`PUT`/`DELETE /subscriptions/{id}/entitlement-overrides` (deprecated alias — prefer the user-keyed route above), `POST /subscriptions/admin-assign`, `POST /subscriptions/{id}/cancel` | `subscriptions.read` (list + view override) / `subscriptions.write` (edit override, admin-assign, cancel — **SUPER_ADMIN only** by default seed data) | List is read-only; join user/plan client-side (Chapter 4.4). **Correction — cancel+refund is now real** (Chapter 3.4) — `refund: true` only actually refunds if there's a captured payment to refund; show "Cancelled, refund initiated" not "Refunded," since completion is confirmed later via webhook |
| Payments list | `GET /payments` | `payments.read` | Read-only; join user/plan client-side (Chapter 4.5). Still no standalone "refund this payment" action outside of subscription cancel — see the out-of-scope note below |
| Feature catalog | `GET /features`, `POST /features`, `PATCH /features/{id}`, `PATCH /features/{id}/status` | `features.read` / `features.write` (**`ADMIN`-only**) | New, not in an earlier revision of this checklist — see Chapter 3.10. This is what the Plan/Subscription-override `features` editor should be built against instead of a free-text JSON box; no `DELETE` exists, only `status: DEPRECATED` |
| Usage (per-user + platform) | `GET /usage/{user_id}`, `GET /usage/platform` | `usage.read` | Only 4 of 9 plan-limit metrics are queryable — see Chapter 3.9. Reasonable placement: a tab on the User detail screen (per-user) plus a Dashboard tab or standalone screen (platform aggregate) |
| Admin management | `GET /admins`, `POST /admins`, `PATCH /admins/{id}/active`, `POST /admins/{id}/force-password-reset`, `POST/DELETE /admins/{id}/roles` | `admins.manage` / `roles.manage` | Chain create → assign-role (Chapter 2.4); confirm before self-modification and before force-password-reset (Chapter 1.8, 2.5); handle the last-Super-Admin `409` distinctly |
| Roles reference (could be inline in Admin management rather than standalone) | `GET /roles` | `roles.manage` | Read-only catalog for populating the role multi-select |
| Audit log | `GET /audit-logs` | `audit_logs.read` | Covers every mutation across Users/Plans/Subscriptions/Features alongside admin-identity actions — see Chapter 3.8's full action table; still not a full cross-service audit trail |
| Notification dashboard | `GET /notifications/dashboard/overview`, `/channels`, `/health` | `notifications.read` | New — see Chapter 6.8. `dashboard/health`'s provider-configured booleans are all currently `false` in every environment (no real push credentials wired anywhere as of this writing) |
| Template list + editor + version history | `GET`/`POST /notifications/templates`, `GET`/`POST /notifications/templates/{id}/versions`, `.../publish`, `.../rollback`, `.../preview`, `.../test-send` | `notifications.read` (list/detail/preview) / `notifications.write` (everything else) | New — see Chapter 6.3/6.4. Test-send is EMAIL-only and synchronous; content shape depends on channel |
| Rules list + editor | `GET`/`POST /notifications/rules`, `PATCH /notifications/rules/{id}` | `notifications.read` / `notifications.write` | New — see Chapter 6.5. `trigger_type=SCHEDULED_CHECK` filter doubles as the "Scheduled notifications" view; no delete, only `enabled: false` |
| Delivery log + retry | `GET /notifications/deliveries`, `GET /notifications/deliveries/{id}`, `POST /notifications/deliveries/{id}/retry` | `notifications.read` / `notifications.write` (retry) | New — see Chapter 6.6. `campaign_id` filter doubles as the "campaign recipients" view; a retry's `200` means re-queued, not delivered |
| Campaigns list + builder + send/cancel | `POST /notifications/campaigns/estimate`, `GET`/`POST /notifications/campaigns`, `GET /notifications/campaigns/{id}`, `POST /notifications/campaigns/{id}/send`, `.../cancel` | `notifications.write` (build/estimate/create) / **`notifications.send`, SUPER_ADMIN-only** (send/cancel) | New — see Chapter 6.7. **Gate the Send/Cancel buttons on `notifications.send` specifically, not on `notifications.write`** — this is the one screen in the whole panel where write-access does not imply the primary action's access |
| Notification-scoped audit log (optional — could be a filtered view of the main Audit log screen instead) | `GET /notifications/audit-logs` | `notifications.read` | New — see Chapter 6.9. Distinct permission from the main Audit log screen's `audit_logs.read` — useful for roles (e.g. `FINANCE`/`SUPPORT`) that have the former but not the latter |

**Explicitly do not build**: permanent user ban (only suspend/delete-and-restore exist, no irreversible
ban state), a standalone "refund any payment" action on the Payments screen (refund only exists bundled
into subscription cancel, Chapter 3.4), custom role creation/editing, any cross-service ("what did
payment-service's own audit log record") view — see `ADMIN_BACKEND_AUDIT_REPORT.md` §7 for the current
confirmed-out-of-scope list (its own second revision notice flags which items from an earlier version are
now stale, same as the corrections in this row set).

## 5.3 Pagination — do not build one generic component blindly

Most list endpoints share the same shape (`page`/`page_size` request params, `metadata: {page, page_size,
total}` response), but `GET /plans` is unpaginated (bare array, `metadata: null`) and `GET /admins`/
`GET /audit-logs` support no filters at all. Build your pagination hook/component to treat `metadata` as
possibly `null` (fall back to "showing all N results, no pagination controls") rather than assuming every
list response carries page info.

## 5.4 Environment variables to set up

| Variable | Value |
|---|---|
| Admin API base URL | `http://<host>/api/v1/admin` (or `http://localhost:8021/api/v1/admin` for local dev against a bare `admin-service`) |
| — | No public/publishable key equivalent to Razorpay's `RAZORPAY_KEY_ID` is needed here — this app never talks to a payment provider directly, only to `admin-service` |

There is no client-side secret to configure — the admin JWT is obtained via login, not embedded at build
time.

## 5.5 Pre-build checklist

- [ ] Read [`ADMIN_BACKEND_AUDIT_REPORT.md`](../ADMIN_BACKEND_AUDIT_REPORT.md) in full — the revision
      notice at the top matters: the two headline gaps from the first pass (no refresh flow, invisible
      plan audit) are now fixed, but the residual-access-token-window and two-separate-audit-records
      behaviors they were replaced with still need to shape the design.
- [ ] Confirm the isolated auth/token layer (Chapter 1.3) — no shared storage key or Axios instance with
      any creator-facing app in the same monorepo.
- [ ] A real refresh-and-retry flow is built and tested under actual concurrency, not just read as code —
      two tabs (or two parallel API calls) hitting an expired access token at once must trigger exactly
      one `POST /auth/refresh`, with every other caller awaiting the same in-flight result (Chapter 1.4/1.5).
      Confirm this by actually letting a token expire (or hand-editing a dev token's `exp` claim) with
      multiple requests in flight, not by inspecting the code alone.
- [ ] Refresh-token reuse (a stale token presented twice) is verified to force a real logout, and the app
      recovers cleanly (redirect to `/login`, no stuck loading state) rather than looping (Chapter 1.5).
- [ ] `/me`'s `permissions` array is the single source of truth for both route guards and UI element
      gating (Chapter 2.2) — no hardcoded role→permission table anywhere in the frontend.
- [ ] Create-Admin flow chains `POST /admins` → `POST /admins/{id}/roles` and communicates the
      zero-permission interim state if the two calls are ever split across screens (Chapter 2.4).
- [ ] Force-password-reset and last-Super-Admin-protected actions (deactivate, revoke `SUPER_ADMIN`) have
      real confirmation steps, and their `409`s are handled with a specific message, not a generic error
      toast (Chapter 1.8, 2.5, 3.6).
- [ ] Plan pricing-edit UI explicitly warns that changes are forward-only, not retroactive for existing
      AUTO subscribers (Chapter 3.3).
- [ ] Subscriptions/Payments screens resolve `user_id`/`plan_id` to human-readable names client-side —
      confirm the batching/caching strategy for `GET /users/{id}` and `GET /plans` doesn't produce an
      N+1 request storm on a full page of rows (Chapter 4.4/4.5).
- [ ] Audit Logs screen's copy/empty-state matches its real scope (Chapter 3.8's full action table,
      including `plan.create`/`plan.update` now) — still not a full cross-service audit trail.
- [ ] Error handling branches on `error_code`/status (Chapter 5.1), not on message text — including the
      `password_reset_required` login case, which is a `422`, not a `401`.
- [ ] Enum-backed dropdowns/filters use the values documented in Chapter 3/4 (`BillingInterval`:
      `MONTHLY`/`YEARLY`/`ONE_TIME`; `SubscriptionStatus`: `PENDING`/`TRIAL`/`ACTIVE`/`PAST_DUE`/
      `CANCELLED`/`EXPIRED`; `PaymentStatus`: `CREATED`/`AUTHORIZED`/`CAPTURED`/`FAILED`/`REFUNDED`) —
      re-verify against `payment-service/app/models/enums.py` if payment-service has changed since this
      doc set was generated, since those enums are owned by a different service.
