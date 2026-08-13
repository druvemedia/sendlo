# 3. API Reference

All paths below are relative to `/api/v1/admin` (see Chapter 1.2 for base URLs). Every response is wrapped
in the standard envelope — see Chapter 5.1 before reading the "data" shapes below, which show only the
`data` field's contents unless noted. Auth routes (`bootstrap`, `login`, `refresh`, `logout`,
`password/forgot`, `password/reset`, `me`) are covered in full in Chapter 1.7 and not repeated here.

Legend: 🔒 = requires a valid admin access token. Permission codes are exact strings from Chapter 2.

## 3.1 Dashboard — `/dashboard/*`

🔒 + `dashboard.read` on all six routes. Thin passthrough to `analytics-service`'s
`/platform-analytics/*` — admin-service adds RBAC only, never recomputes anything, so any discrepancy
between what's documented here and what the backend returns is analytics-service's own responsibility
(check `analytics-service/app/services/platform_analytics_service.py` if a number looks wrong).

**Shared query params on every route below:**

| Param | Type | Default | Notes |
|---|---|---|---|
| `period` | string | `last_7_days` | One of: `today`, `yesterday`, `last_7_days`, `last_30_days`, `this_week`, `last_week`, `this_month`, `last_month`, `custom`. Anything else → `422`. |
| `date_from` | string (`YYYY-MM-DD`) | — | **Required** when `period=custom`; ignored otherwise. Omitting it with `period=custom` → `422`. |
| `date_to` | string (`YYYY-MM-DD`) | — | Same as `date_from`. |

Every "metric block" below (`{value, previous_period, growth_pct}`) compares the requested period against
the immediately-preceding period of equal length — e.g. `last_7_days` compares against the 7 days before
that. `growth_pct` is `null` if the previous period's value was `0`/`null` (can't compute a percentage
change from nothing).

### `GET /dashboard/overview`
```jsonc
{
  "dau": 142, "wau": 512, "mau": 1830,
  "new_users": { "value": 37, "previous_period": 29, "growth_pct": 27.59 },
  "mrr": { "value": 184500.0, "previous_period": 171200.0, "growth_pct": 7.77 },
  "arr": { "value": 2214000.0, "previous_period": 2054400.0, "growth_pct": 7.77 },
  "messages_sent": { "value": 48210, "previous_period": 44900, "growth_pct": 7.37 }
}
```

### `GET /dashboard/users`
```jsonc
{
  "dau": 142, "wau": 512, "mau": 1830, "mau_growth_pct": 5.2,
  "new_users": { "value": 37, "previous_period": 29, "growth_pct": 27.59 }
}
```
`dau`/`wau`/`mau` are counts of distinct active workspaces over the trailing 1/7/30 days **ending on**
`date_range.date_to` — not a sum over the requested period, so a `period=last_30_days` request still
returns a 1-day `dau` and a 7-day `wau` anchored to the period's end date, alongside the 30-day `mau`. Label
these three distinctly in the UI (they're point-in-time-anchored, not period-summed like `new_users`).

### `GET /dashboard/revenue`
```jsonc
{
  "mrr": { "value": 184500.0, "previous_period": 171200.0, "growth_pct": 7.77 },
  "arr": { "value": 2214000.0, "previous_period": 2054400.0, "growth_pct": 7.77 },
  "arpu": { "value": 100.8, "previous_period": 98.2, "growth_pct": 2.65 },
  "paid_subscribers": { "value": 1830, "previous_period": 1744, "growth_pct": 4.93 },
  "new_mrr": { "value": 12400.0, "previous_period": 9800.0, "growth_pct": 26.53 },
  "churned_mrr": { "value": 3100.0, "previous_period": 4200.0, "growth_pct": -26.19 },
  "net_new_mrr": { "value": 9300.0, "previous_period": 5600.0, "growth_pct": 66.07 },
  "payment_success_rate_pct": 94.2
}
```
`mrr`/`arr`/`arpu`/`paid_subscribers` are **gauge** metrics (latest value as of the period's end date,
never summed) — `new_mrr`/`churned_mrr`/`net_new_mrr` are **flow** metrics (summed across the period). Don't
render them with the same chart type by default; a gauge's daily series would be misleading as a bar chart
the way a flow metric's is appropriate for. `payment_success_rate_pct` is `null` if there were zero payment
attempts in the period.

### `GET /dashboard/messaging`
```jsonc
{
  "messages_sent": { "value": 48210, "previous_period": 44900, "growth_pct": 7.37 },
  "automation_executions": { "value": 12040, "previous_period": 11200, "growth_pct": 7.5 },
  "workflow_completion_rate_pct": 91.4,
  "trend_messages_sent": [
    { "date": "2026-08-05", "value": 6890.0 },
    { "date": "2026-08-06", "value": 7120.0 }
  ]
}
```
`trend_messages_sent` covers every day in the requested range inclusive, zero-filled for days with no
activity — safe to feed directly into a line/bar chart without gap-filling client-side.

### `GET /dashboard/channels`
```jsonc
{ "channels": [ { "channel": "instagram", "messages_sent": 48210.0, "automation_executions": 12040.0 } ] }
```
Currently always a single `"instagram"` entry (or `"unknown"` for unattributed rows) — the shape is
deliberately channel-agnostic on the backend so a future WhatsApp/Facebook channel appears with zero schema
change. Render as a generic per-channel table/breakdown, not a hardcoded "Instagram stats" card.

### `GET /dashboard/growth`
```jsonc
{
  "new_users": { "value": 37, "previous_period": 29, "growth_pct": 27.59 },
  "mau_growth_pct": 5.2,
  "mrr": { "value": 184500.0, "previous_period": 171200.0, "growth_pct": 7.77 },
  "net_new_mrr": { "value": 9300.0, "previous_period": 5600.0, "growth_pct": 66.07 },
  "messages_sent": { "value": 48210, "previous_period": 44900, "growth_pct": 7.37 }
}
```
A consolidated cross-cutting subset of the above four routes, meant for one "Growth" tab — it does not
carry any field not already available from `overview`/`users`/`revenue`/`messaging`.

## 3.2 Users — `/users/*`

🔒 + `users.read`. Read-only. See Chapter 4.2 for the full `UserResponse` shape.

### `GET /users`
Query: `page` (int, default `1`), `page_size` (int, default `25`, max `100`), `search` (string, optional —
free-text, forwarded as-is to auth-service; matches on whatever `UserRepository.list_page`'s search
implementation covers, likely name/email/phone — treat as an opaque search box, not a field-specific
filter).

Response `data`: `UserResponse[]`. `metadata`: `{page, page_size, total}`.

### `GET /users/{user_id}`
`user_id` is a UUID. Response `data`: a single `UserResponse`, **including soft-deleted users**
(`include_deleted=True` on the backend lookup) — a user who deleted their own account will still resolve
here with whatever their `is_active` value was; there is no separate "deleted" flag exposed in
`UserResponse` itself (see Chapter 4.2), so don't assume every returned user is currently a live account.
`404 NOT_FOUND` if the UUID doesn't exist at all.

## 3.3 Plans — `/plans/*`

The one resource with a write surface in this MVP. `POST`/`PATCH` here now also write to admin-service's
own `admin_audit_log` (success **and** failure) via `PlanAdminService` — see the audit report §2 for what
this does and doesn't give you on the Audit Logs screen (it's a separate record from payment-service's own
audit log, correlated only by an internal `action_id`, not merged or joined anywhere in the API).

### `GET /plans`
🔒 + `plans.read`. **Not paginated** — returns the full catalog every time, no `page`/`page_size` params,
`metadata` is always `null` on this route specifically (unlike every other list route). Response `data`:
`InternalPlanResponse[]` (Chapter 4.3), includes inactive plans (`active: false`) — filter client-side if
you only want to show live plans somewhere.

### `POST /plans`
🔒 + `plans.write`. Creates a new plan. `extra="forbid"` on the request body — an unrecognized field is a
`422`, not a silent drop.

```jsonc
// Request — required: slug, name, amount, billing_interval. Everything else has a default.
{
  "slug": "pro-monthly", "name": "Pro", "description": "For growing creators",
  "amount": 99900, "currency": "INR", "billing_interval": "monthly",
  "trial_days": 7, "active": true,
  "allow_auto_subscription": true, "allow_manual_payment": true, "customizable": false,
  "limits": { "automations": 50 }, "features": { "priority_support": true }, "display": { "badge": "Popular" }
}
```
`amount` is an integer in the smallest currency unit (paise for INR — `99900` = ₹999.00), matching
Razorpay's convention; don't treat it as a float/rupee value anywhere in the UI. `billing_interval` must be
one of `MONTHLY`, `YEARLY`, `ONE_TIME` (`payment-service/app/models/enums.py::BillingInterval`) — anything
else is a `422`. `409 CONFLICT` if `slug` already exists. Response `data`: the created
`InternalPlanResponse`.

### `PATCH /plans/{plan_id}`
🔒 + `plans.write`. `plan_id` is a UUID. **Deliberately excludes `slug` and `billing_interval`** — sending
either is a `422` (`extra="forbid"`), not a silent no-op, because both are structural identity fields only
settable at creation time.

```jsonc
// Request — every field optional, send only what changed
{ "amount": 129900, "features": { "priority_support": true, "custom_branding": true } }
```

**Read this before building the pricing-edit form**: changing `amount`/`currency` does **not**
retroactively reprice any existing auto-renewing (`AUTO`) subscriber — Razorpay has no live-reprice
operation, and renewal charges always come from whatever Razorpay's webhook reports, never from the current
`Plan.amount`. The backend transparently clears the plan's cached Razorpay-side `provider_plan_id` when
either field changes, so the *next* AUTO checkout mints a fresh Razorpay Plan at the new price — but anyone
already subscribed keeps renewing at their original price indefinitely. **Show this as an explicit warning
in the pricing-edit UI** ("this only affects new subscribers — existing subscribers keep their current
price") rather than letting an admin assume a price change is retroactive. `404 NOT_FOUND` for an unknown
`plan_id`. Response `data`: the updated `InternalPlanResponse`.

## 3.4 Subscriptions — `/subscriptions`

🔒 + `subscriptions.read` for the two read routes below. **Correction — this section previously said
"no cancel/refund route exists" and stopped there; that's still true for cancel/refund specifically, but
two other real mutation routes exist**, gated by a separate `subscriptions.write` permission (granted
only to `SUPER_ADMIN` by default — see [Chapter 2.1](02-rbac-and-permissions.md#roles--permissions-as-seeded)).

### `GET /subscriptions`
Query: `page`, `page_size` (same defaults as Users), `status` (optional — must be one of `PENDING`,
`TRIAL`, `ACTIVE`, `PAST_DUE`, `CANCELLED`, `EXPIRED` (`payment-service/app/models/enums.py::SubscriptionStatus`)
or `422 VALIDATION_ERROR`. Note `renewal_mode` in the response (`AUTO`/`MANUAL`) is a **separate** field
from `status` — a subscription is `AUTO`/`MANUAL` *and* `ACTIVE`/`TRIAL`/etc. at the same time; don't
conflate the two into one filter/badge).

Response `data`: `InternalSubscriptionResponse[]` (Chapter 4.4). `metadata`: `{page, page_size, total}`.

### `GET /subscriptions/{subscription_id}/entitlement-overrides` — new, not previously documented
🔒 + `subscriptions.read`. `subscription_id` is a UUID path param. Returns the subscription's current
override, or `null` in `data` if none has ever been set (not a `404`) — a subscription with no override
simply uses its plan's own `limits`/`features` untouched. Response `data`:
`EntitlementOverrideResponse | null` (Chapter 4.4a).

### `PUT /subscriptions/{subscription_id}/entitlement-overrides` — new, not previously documented
🔒 + `subscriptions.write` (**SUPER_ADMIN only** by default seed data). Sets (creating or replacing
wholesale) a per-subscription override — this is **not** a merge-patch of an existing override; sending
`{ limits_override: { accounts: 10 } }` when a prior override also had `features_override` set will
**wipe** the `features_override` half unless you resend it too. Build the edit form to always submit both
halves together, pre-filled from the current `GET`.

```jsonc
// Request
{
  "limits_override": { "accounts": 10, "monthly_messages": -1 },  // -1 = unlimited, 0 = disabled — same
                                                                     // convention as Plan.limits itself
  "features_override": { "branding": { "watermark": { "enabled": false } } },
  "note": "Negotiated deal, Aug 2026 — 10 accounts, unlimited messages, no watermark"
}
```
Only the keys present here are overridden — any key **absent** from `limits_override`/`features_override`
falls back to the subscription's plan's own value untouched (override wins per-key, not per-object).
`note` is free-text, never interpreted server-side, purely for the Admin Panel's own display/audit
context — always show it prominently on the Subscriptions detail screen so a future admin understands
*why* a deal-specific override exists. Response `data`: the updated `EntitlementOverrideResponse`
(Chapter 4.4a), `message: "Entitlement override set"`.

### `DELETE /subscriptions/{subscription_id}/entitlement-overrides` — new, not previously documented
🔒 + `subscriptions.write`. Removes the override entirely (deletes the row, doesn't zero it) — the
subscription's plan defaults apply again with nothing left behind. **Not an error if no override
existed** — response `data: { deleted: false }`, `message: "No entitlement override existed"` in that
case, vs. `data: { deleted: true }`, `message: "Entitlement override removed"` when one actually was
removed. Branch your success toast on `data.deleted`, not just the `200` status, if you want to tell an
admin the delete was a genuine no-op.

### `POST /subscriptions/admin-assign` — new, not previously documented
🔒 + `subscriptions.write`. Directly assigns a plan to a user **with no Razorpay checkout involved at
all** — the manual-Enterprise-deal path.
```jsonc
// Request
{ "user_id": "...", "plan_id": "..." }
```
`404 NOT_FOUND` (`"Plan not found"`) if `plan_id` doesn't exist. **`409 CONFLICT`
(`SubscriptionAlreadyExists`) if the user already has a non-terminal subscription** — this route only
creates a brand-new one, it never replaces/upgrades an existing active/trial/past-due subscription; the
target user must have none (i.e. be on the implicit Free tier, or have only `CANCELLED`/`EXPIRED`
subscriptions) before this succeeds. The created subscription is always `status: "ACTIVE"`,
`renewal_mode: "MANUAL"`, one full billing period starting immediately — there is no trial period on
this path regardless of the plan's own `trial_days`. Response `data`: `InternalSubscriptionResponse`
(Chapter 4.4) for the newly-assigned subscription, `message: "Plan assigned"`. **There is no "unassign,"
"revert," or "change the plan on an existing manually-assigned subscription" endpoint** — the
entitlement-override endpoints above only layer limit/feature *deltas* on top of whatever plan the
subscription already has, they don't change `plan_id` itself. If a manually-assigned subscriber needs a
genuinely different plan later, that's a backend/data change today, not something this API surface
supports — don't build a "change plan" action against this endpoint expecting it to update an existing row.

## 3.5 Payments — `/payments`

🔒 + `payments.read`. Read-only, all users, no refund-issuing route exists.

### `GET /payments`
Query: `page`, `page_size`, `status` (optional — one of `CREATED`, `AUTHORIZED`, `CAPTURED`, `FAILED`,
`REFUNDED` (`payment-service/app/models/enums.py::PaymentStatus`) or `422`).

Response `data`: `InternalPaymentResponse[]` (Chapter 4.5). `metadata`: `{page, page_size, total}`.

## 3.6 Admins — `/admins/*`

Managing admin-service's own admin accounts. Two different permission codes gate this group — see Chapter
2.4 for why they're deliberately split.

### `GET /admins`
🔒 + `admins.manage`. Query: `page`, `page_size`. Response `data`: `AdminUserResponse[]` (Chapter 4.1).
`metadata`: `{page, page_size, total}`.

### `POST /admins`
🔒 + `admins.manage`. Creates an admin with **no roles** — see Chapter 2.4, plan the follow-up
`assignRole` call as part of the same UI flow. `password` is validated against the strength policy in
Chapter 1.10.

```jsonc
// Request
{ "email": "new.admin@sendlo.com", "name": "New Admin", "password": "at-least-8-chars-1-letter-1-digit" }
```
`409 CONFLICT` if the email already exists. `422` for a weak password (Chapter 1.10). Response `data`: the
created `AdminUserResponse` (`roles: []`, `password_reset_required: false`).

### `PATCH /admins/{target_admin_id}/active`
🔒 + `admins.manage`. `target_admin_id` is a UUID.

```jsonc
// Request
{ "is_active": false }
```
Deactivation is checked on the target's **next refresh attempt** (`AdminAuthService.refresh` re-reads
`admin_user.is_active` on every call and rejects with `401` if it's now `false`), so it takes effect within
one access-token lifetime (`ACCESS_TOKEN_EXPIRE_MINUTES`, 15 min by default) even though the admin's
`admin_sessions` row itself isn't explicitly revoked by this route — the currently-valid access token, if
any, still works for its own remaining short lifetime, same residual-window caveat as logout (§1.6). Their
next full login attempt is also blocked (`AdminAuthService.login` checks `is_active`). `404 NOT_FOUND` for
an unknown ID. **`409 CONFLICT`** ("Cannot deactivate the last active Super Admin") if the target is the
platform's sole remaining active `SUPER_ADMIN` (Chapter 2.5) — handle this distinctly from a generic
conflict. Response `data`: the updated `AdminUserResponse`.

### `POST /admins/{target_admin_id}/force-password-reset`
🔒 + `admins.manage`. No request body. Sets `password_reset_required=true` on the target and immediately
revokes **all** of their active sessions (`admin_sessions` rows) — any device they're logged in on is
signed out on its next API call, and their next login attempt with the old password will succeed the
credential check but then be rejected per Chapter 1.7's login failure modes, directing them into the
`/password/forgot` → `/password/reset` flow. Build a real confirmation step in the UI before firing this —
see Chapter 1.8. `404 NOT_FOUND` for an unknown ID. Response `data`: the updated `AdminUserResponse`
(`password_reset_required: true`), `message: "Password reset required for this admin"`.

### `POST /admins/{target_admin_id}/roles`
🔒 + `roles.manage`. Assigns a role by exact name.
```jsonc
{ "role": "SUPPORT" }
```
`422 VALIDATION_ERROR` for an unknown role name. Idempotent-ish (re-assigning an already-held role doesn't
error — confirm current behavior in `RbacRepository.assign_role` if this matters for your UI's optimistic
update logic). Response has no `data` payload, just `{success:true, message:"Role assigned"}`.

### `DELETE /admins/{target_admin_id}/roles/{role_name}`
🔒 + `roles.manage`. `role_name` is a path segment, exact match. `422` for an unknown role name; no error
if the admin didn't hold that role to begin with (revoking a non-held role is a no-op, not a `404`).
**`409 CONFLICT`** ("Cannot revoke SUPER_ADMIN from the last active Super Admin") if `role_name` is
`SUPER_ADMIN` and the target is the platform's sole remaining active Super Admin (Chapter 2.5). Response:
`{success:true, message:"Role revoked"}`, no `data`.

## 3.7 Roles — `/roles`

### `GET /roles`
🔒 + `roles.manage`. Read-only catalog — see Chapter 2.1.
```jsonc
{
  "roles": [ { "id": "...", "name": "SUPER_ADMIN", "description": null } /* ...6 total */ ],
  "permissions": [ { "id": "...", "code": "dashboard.read", "description": "View the platform dashboard/analytics overview" } /* ...11 total, corrected from an earlier "9 total" — see Chapter 2 */ ]
}
```
`description` on roles is currently always `null` for every seeded role (not populated by the init
migration) — don't build a UI that depends on it being present; use the `name` alone, or a
frontend-maintained lookup table of human-readable blurbs if you want descriptive copy.

## 3.8 Audit Logs — `/audit-logs`

### `GET /audit-logs`
🔒 + `audit_logs.read`. Read-only view of **admin-service's own** audit trail only — see the audit
report's §2 before building this screen. Plan mutations are now included (as of the Phase 1.1 hardening
pass), but the underlying domain-level before/after state for a plan change still lives only in
payment-service's own `payment.audit_log`, unreachable from this endpoint — see the `plan.create`/
`plan.update` entries below for exactly what you do get.

Query: `page`, `page_size`.
```jsonc
[
  {
    "id": "...", "admin_user_id": "...", "action": "admin.login",
    "target_type": "admin_user", "target_id": "...", "payload": {}, "created_at": "2026-08-12T09:30:00+00:00"
  }
]
```
`admin_user_id` is `null` only for the one `admin.bootstrap_super_admin` entry that predates any admin
account existing. The complete set of `action` values you'll ever see, as of this backend version:

| `action` | `target_type` | `payload` shape |
|---|---|---|
| `admin.bootstrap_super_admin` | `admin_user` | `{}` |
| `admin.login` | `admin_user` | `{}` |
| `admin.create` | `admin_user` | `{email, name}` |
| `admin.set_active` | `admin_user` | `{previous_is_active, is_active}` |
| `admin.assign_role` | `admin_user` | `{role}` |
| `admin.revoke_role` | `admin_user` | `{role}` |
| `admin.password_reset` | `admin_user` | `{method: "self_service"}` |
| `admin.force_password_reset` | `admin_user` | `{}` |
| `plan.create` | `plan` | `{action_id, service: "payment-service", requested?, after?, success, error?}` |
| `plan.update` | `plan` | `{action_id, service: "payment-service", requested_changes, after?, success, error?}` |
| `subscription.entitlement_override.set` | `subscription` | `{action_id, service: "payment-service", requested?, after?, success, error?}` — new, not previously documented |
| `subscription.entitlement_override.delete` | `subscription` | `{action_id, service: "payment-service", success, error?}` — new, not previously documented |
| `subscription.admin_assign` | `subscription` | `{action_id, service: "payment-service", user_id, plan_id, after?, success, error?}` — new, not previously documented |

For `plan.create`/`plan.update` and all three new `subscription.*` rows above: `success: false` entries
have `error` (the downstream failure message) and no `after`; `success: true` entries have `after` (the
resulting object) and no `error` — same shared pattern `EntitlementOverrideAdminService` deliberately
copied from `PlanAdminService`. `target_id` is `null` for a *failed* `plan.create` (no plan was ever
created to attach an ID to) but populated for every other row. Render `payload` as a generic
key/value/JSON viewer rather than a rigid per-action layout — there's no schema contract across actions
beyond "it's a JSON object," and the table above only
describes current, not guaranteed-future, shapes.

## 3.9 Usage — `/usage` — new, not previously documented

🔒 + `usage.read`. Read-only, proxies `usage-service`'s own `/api/v1/internal/usage/*`. No `subscriptions.write`-style mutation exists here at all — this router only ever reads.

### `GET /usage/platform`
No params. Aggregate consumption across **every** user for the current billing period — no per-user
limit concept (different users are on different plans, so there's no single number to compare "used"
against platform-wide). Response `data`: `PlatformMetricSummary[]`, always exactly 4 entries (one per
queryable usage metric — see below).
```jsonc
[
  { "metric": "monthly_messages", "label": "Messages (Total)", "unit": "messages", "used": 184213,
    "period_start": "2026-08-01T00:00:00Z", "period_end": "2026-09-01T00:00:00Z" }
  // ...monthly_dm, monthly_comments, automation_runs
]
```

### `GET /usage/{user_id}`
`user_id` is a UUID path param (the same id as `auth.users.id` / the creator JWT `sub` claim — resolve a
human-readable email/name for display via `GET /admin/users/{user_id}` separately, this endpoint returns
none). Response `data`: `UsageMetricSummary[]` — **the exact same shape and exact same 4 metrics** a
creator's own `GET /usage` (usage-service, creator-facing) returns for themselves, just for a `user_id`
an admin supplies instead of one resolved from a JWT.
```jsonc
[
  { "metric": "monthly_messages", "label": "Messages (Total)", "unit": "messages",
    "used": 812, "limit": 1000, "remaining": 188,
    "period_start": "2026-08-01T00:00:00Z", "period_end": "2026-09-01T00:00:00Z" }
  // ...monthly_dm, monthly_comments, automation_runs
]
```

**Only 4 of the platform's 9 plan-limit metrics are queryable through this router or any other** —
`monthly_messages`, `monthly_dm`, `monthly_comments`, `automation_runs`. The other 5 (`accounts`,
`automations`, `workflow_steps`, `message_templates`, `active_workflows` — point-in-time resource
counts) have **no summary endpoint anywhere in this backend**, admin-facing or creator-facing. If a
"how many automations does this user have" admin screen is needed, it has to be derived from a separate
call this admin surface doesn't currently proxy (there is no `admin-service` route for automation-service
at all today) — flag this as a real gap to backend rather than assuming a workaround exists. `limit: -1`/
`remaining: -1` means unlimited, same convention as everywhere else in this backend's usage system — see
[`../frontend-integration/10-usage-service.md`](../frontend-integration/10-usage-service.md) for the full
creator-facing contract this admin surface mirrors.
