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
| `401` | `UNAUTHORIZED` | Missing/expired/invalid admin token | Clear token, redirect to `/login` (Chapter 1.5) |
| `403` | `FORBIDDEN` | Current admin lacks the required permission | "You don't have access to this" — should be rare if UI gating (Chapter 2.2) works, but always handle it as the final authority |
| `404` | `NOT_FOUND` | Resource (user/plan/admin) doesn't exist | "Not found" empty state, or redirect back to the list |
| `409` | `CONFLICT` | Duplicate (email/slug already exists), or bootstrap-already-done | Surface the message inline on the form, don't treat as a generic error toast |
| `422` | `VALIDATION_ERROR` | Bad request body/query params | Map `errors[].field` to form fields where possible |
| `429` | `RATE_LIMITED` | Too many login/bootstrap attempts from this IP | "Too many attempts, wait a minute" — see Chapter 1.4's per-IP note |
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
| Login | `POST /auth/login` | none (pre-auth) | See Chapter 1.4/1.5 |
| Bootstrap (one-off, likely not in main nav) | `POST /auth/bootstrap` | none (pre-auth, secret-gated) | See Chapter 1.4 |
| Dashboard / Overview | `GET /dashboard/overview`, `/users`, `/revenue`, `/messaging`, `/channels`, `/growth` | `dashboard.read` | Period selector drives all six; consider tabs rather than one giant page |
| Users list + detail | `GET /users`, `GET /users/{id}` | `users.read` | Read-only — no edit/suspend actions, see Chapter 3.7 |
| Plans list + create/edit | `GET /plans`, `POST /plans`, `PATCH /plans/{id}` | `plans.read` / `plans.write` | The one write surface — build the repricing warning from Chapter 3.3 into the edit form |
| Subscriptions list | `GET /subscriptions` | `subscriptions.read` | Read-only; join user/plan client-side (Chapter 4.4) |
| Payments list | `GET /payments` | `payments.read` | Read-only; join user/plan client-side (Chapter 4.5) |
| Admin management | `GET /admins`, `POST /admins`, `PATCH /admins/{id}/active`, `POST/DELETE /admins/{id}/roles` | `admins.manage` / `roles.manage` | Chain create → assign-role (Chapter 2.4); confirm before self-modification (Chapter 2.5) |
| Roles reference (could be inline in Admin management rather than standalone) | `GET /roles` | `roles.manage` | Read-only catalog for populating the role multi-select |
| Audit log | `GET /audit-logs` | `audit_logs.read` | Label accurately per the audit report §2 — admin-identity actions only, not a full platform audit trail |

**Explicitly do not build**: user suspend/ban/edit, subscription cancel/refund, payment refund-issuing,
custom role creation/editing, any cross-service ("what did payment-service's own audit log record")
view — see `ADMIN_BACKEND_AUDIT_REPORT.md` §7 for the full confirmed-out-of-scope list.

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

- [ ] Read [`ADMIN_BACKEND_AUDIT_REPORT.md`](../ADMIN_BACKEND_AUDIT_REPORT.md) in full — several UX
      decisions (no password reset, no refresh flow, the audit-log scope gap) should shape the design
      before any screens are built, not be discovered after.
- [ ] Confirm the isolated auth/token layer (Chapter 1.3) — no shared storage key or Axios instance with
      any creator-facing app in the same monorepo.
- [ ] 401 handling is "clear + redirect to login," with **no** refresh-token interceptor logic at all
      (Chapter 1.5) — verify this by actually letting a token expire (or hand-editing the JWT's `exp`
      claim in a dev token) rather than assuming it from the code.
- [ ] `/me`'s `permissions` array is the single source of truth for both route guards and UI element
      gating (Chapter 2.2) — no hardcoded role→permission table anywhere in the frontend.
- [ ] Create-Admin flow chains `POST /admins` → `POST /admins/{id}/roles` and communicates the
      zero-permission interim state if the two calls are ever split across screens (Chapter 2.4).
- [ ] Plan pricing-edit UI explicitly warns that changes are forward-only, not retroactive for existing
      AUTO subscribers (Chapter 3.3).
- [ ] Subscriptions/Payments screens resolve `user_id`/`plan_id` to human-readable names client-side —
      confirm the batching/caching strategy for `GET /users/{id}` and `GET /plans` doesn't produce an
      N+1 request storm on a full page of rows (Chapter 4.4/4.5).
- [ ] Audit Logs screen's copy/empty-state matches its real scope (admin-identity actions only — Chapter
      3.8), not "all admin activity."
- [ ] Error handling branches on `error_code`/status (Chapter 5.1), not on message text.
- [ ] Enum-backed dropdowns/filters use the values documented in Chapter 3/4 (`BillingInterval`:
      `MONTHLY`/`YEARLY`/`ONE_TIME`; `SubscriptionStatus`: `PENDING`/`TRIAL`/`ACTIVE`/`PAST_DUE`/
      `CANCELLED`/`EXPIRED`; `PaymentStatus`: `CREATED`/`AUTHORIZED`/`CAPTURED`/`FAILED`/`REFUNDED`) —
      re-verify against `payment-service/app/models/enums.py` if payment-service has changed since this
      doc set was generated, since those enums are owned by a different service.
