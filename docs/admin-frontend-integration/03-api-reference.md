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

🔒 + `users.read` for the two read routes below. **Correction — this section previously said "Read-only,"
that's no longer true.** The Admin Control Plane project added four real lifecycle mutations (§3.2a) plus
user-keyed entitlement overrides (§3.2b), gated by four new permission codes (Chapter 2). See Chapter 4.2
for the full `UserResponse` shape.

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

### 3.2a User lifecycle mutations — `PATCH`/`DELETE .../users/{id}` — new, not previously documented

Every route below proxies to `auth-service`'s own `/api/v1/internal/users/*` and — unlike the two `GET`
routes above — is recorded in admin-service's own `admin_audit_log` on both success **and** failure (same
audited-mutation pattern as Plans). auth-service itself does not maintain a competing admin audit trail
for these; the response you get back **is** the "after" state the audit entry stores.

**The state model** (two independent-but-ordered axes on the existing `User.is_active`/`deleted_at`
columns — no new schema on the auth-service side):
```
ACTIVE  --suspend-->  SUSPENDED  --activate-->  ACTIVE
ACTIVE  --delete -->  DELETED
SUSPENDED --delete--> DELETED
DELETED --restore-->  ACTIVE   (is_active AND deleted_at both reset together)
```
**A deleted account cannot be suspended or reactivated directly — it must be restored first.** Build the
Users detail screen's action set off the user's *current* state, not a flat button row: a `DELETED` user
should show only "Restore," never "Suspend"/"Activate," which will `409` if attempted directly.

#### `PATCH /users/{user_id}`
🔒 + `users.update`. Body: `{ name?: string, phone?: string }` — **narrow allow-list, deliberately**. There
is no way to edit `email`, `password`, `google_id`, or `avatar_url` through this route or any other admin
route; don't build form fields for them. `422` if both fields are omitted ("No editable fields provided")
or `name` is blank after trimming. `409 CONFLICT` if `phone` collides with a different (including
soft-deleted) account. Editing `phone` resets `phone_verified` to `false` server-side (same as the
creator's own self-service phone-change flow) — show this as a side effect in the confirmation, not a
surprise. Response `data`: the updated `UserResponse`.

#### `PATCH /users/{user_id}/status`
🔒 + `users.suspend` — **one permission, one route, gates both directions of the toggle.** Body:
`{ is_active: boolean, reason?: string }`. `409 CONFLICT` ("Cannot change status of a deleted user;
restore the account first") if the target is currently `DELETED`. `409 CONFLICT` also if the user is
already in the requested state (suspending an already-suspended user, or vice versa) — this is not
idempotent like Plans' archive/restore; check current state client-side before offering the action to
avoid a needless round trip. **Suspending revokes every one of the user's live sessions immediately** (no
already-issued refresh token can extend access, and the next refresh attempt fails); an already-issued
*access* token keeps validating for its own short remaining lifetime (≤15 min by default) — the same
bounded window every other suspension/logout mechanism in this backend accepts. **Reactivating does
NOT restore old sessions** — the user must log in fresh. `message` in the response is `"User activated"`
or `"User suspended"` depending on `is_active` — safe to toast verbatim.

#### `DELETE /users/{user_id}`
🔒 + `users.delete` — **the one lifecycle action `SUPPORT`/`OPERATIONS` do not hold**, only `ADMIN` and
`SUPER_ADMIN`. Body: `{ reason: string }` — **required, non-empty** (`422` otherwise, unlike the optional
`reason` on suspend). Soft-delete: `409 CONFLICT` if already deleted. Also revokes every live session
immediately, same as suspend. Build a real confirmation step requiring the reason before submitting —
this is explicitly the "hard to reverse" action in this permission set (see Chapter 2.1).

#### `POST /users/{user_id}/restore`
🔒 + `users.restore`. No body. `409 CONFLICT` ("User is not deleted") if the target isn't currently
deleted. **Sessions stay revoked** — restoring an account undoes the delete flag, not the session
revocation; the user logs in fresh, exactly like reactivating from suspension.

### 3.2b User-keyed entitlement overrides — `.../users/{id}/entitlement-overrides` — new, not previously documented

> **This is now the PRIMARY entitlement-override contract** — per `EntitlementOverrideAdminService`'s own
> docstring, prefer these over the subscription-keyed routes in §3.4 for new work. The two are equivalent
> underneath (same `SubscriptionEntitlementOverride` row, resolved via the user's current subscription),
> but this path works for a **free-tier user with zero subscriptions** — there is no subscription
> prerequisite here, unlike reaching the same row through a `subscription_id`.

🔒 `GET` needs `subscriptions.read`; `PUT`/`DELETE` need `subscriptions.write` (**`SUPER_ADMIN` only** by
default seed data — see Chapter 2.1). Identical request/response shapes and the exact same "PUT replaces
both objects wholesale, not a merge-patch" behavior as §3.4's subscription-keyed versions — see
[`EntitlementOverrideResponse`](04-data-models-typescript.md#44a-entitlement-overrides--payment-serviceappschemasinternal_adminpyentitlementoverrideresponse)
for the shape. Build the override editor on the User detail screen against **this** path, not the
Subscription detail screen's path, unless you specifically need to key off a particular historical
subscription.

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

### `POST /plans/{plan_id}/duplicate` — new, not previously documented
🔒 + `plans.write` (same code as create/update — duplicating isn't gated by `plans.delete`). Body:
`{ new_slug: string, new_name: string }`. Clones every configuration field (`limits`, `features`,
`display`, `amount`, `trial_days`, etc.) from the source plan — **never** clones the source's cached
Razorpay `provider_plan_id`; a fresh one is created lazily on the clone's first real checkout, same as any
newly-created plan. `409 CONFLICT` if `new_slug` collides with an existing plan. `404 NOT_FOUND` if the
source `plan_id` doesn't exist. Response `data`: the new `InternalPlanResponse`. Use this to seed a
pricing experiment or a negotiated variant off an existing plan without retyping every `limits`/`features`
key by hand.

### `PATCH /plans/{plan_id}/archive` / `PATCH /plans/{plan_id}/restore` — new, not previously documented
🔒 + `plans.delete` (both directions, one permission code — same "archive/restore/delete all share one
code" reasoning as the Chapter 2 migration note). No body on either. **Idempotent** — archiving an
already-archived plan (or restoring an already-active one) is a silent no-op, `200` either way, not a
`409`. `404 NOT_FOUND` for an unknown `plan_id`. Response `data`: the updated `InternalPlanResponse`
(check the new `archived_at` field — see Chapter 4.3).

> **Read this before wiring "Archive" to hide a plan from checkout — it does not, by itself.**
> `archived_at` and the pre-existing `active` boolean are two **independent** fields. The creator-facing
> `GET /plans` catalog filters only on `active: true` — archiving a plan does not remove it from that
> catalog, does not stop new checkouts against it, and does not affect existing subscribers at all. If the
> intent is "stop anyone from subscribing to this plan," you also need `PATCH /plans/{id}` with
> `{ active: false }`, as a **separate** call. Treat `archived_at` as an Admin Panel–only lifecycle/
> display tag (e.g. "hide from the default plans list in this UI") until/unless product decides it should
> also drive creator-facing catalog visibility — that would be a backend behavior change, not something
> to fake client-side by filtering `archived_at` out of a creator-facing view yourself.

### `DELETE /plans/{plan_id}` — new, not previously documented
🔒 + `plans.delete`. No body. **Hard delete** — the row is actually removed, not soft-deleted like a user.
**`409 CONFLICT`** if any subscription, at any status (including long-terminated `CANCELLED`/`EXPIRED`
ones), has ever referenced this plan as its `plan_id` **or** a scheduled `pending_plan_id` — the response
message includes the reference count and suggests archiving instead
(`"Cannot delete plan '<slug>': referenced by N subscription(s). Archive it instead."`). In practice this
means: **delete only works for a plan that was created and never actually used.** Design the Plans list
screen to offer "Delete" prominently only for brand-new/unused plans, and treat the `409` as an expected,
recoverable outcome (route the admin to "Archive instead," don't just surface a raw error). `404
NOT_FOUND` for an unknown `plan_id`. Response `data`: `{ deleted: true }`.

## 3.4 Subscriptions — `/subscriptions`

🔒 + `subscriptions.read` for the read routes below. **Correction — this section previously said "no
cancel/refund route exists"; that is no longer true**, see `POST /subscriptions/{id}/cancel` at the
bottom of this section. Every mutation here (entitlement overrides, manual plan assignment, admin
cancel+refund) is gated by `subscriptions.write` (**`SUPER_ADMIN` only** by default seed data — see
[Chapter 2.1](02-rbac-and-permissions.md#roles--permissions-as-seeded)).

### `GET /subscriptions`
Query: `page`, `page_size` (same defaults as Users), `status` (optional — must be one of `PENDING`,
`TRIAL`, `ACTIVE`, `PAST_DUE`, `CANCELLED`, `EXPIRED` (`payment-service/app/models/enums.py::SubscriptionStatus`)
or `422 VALIDATION_ERROR`. Note `renewal_mode` in the response (`AUTO`/`MANUAL`) is a **separate** field
from `status` — a subscription is `AUTO`/`MANUAL` *and* `ACTIVE`/`TRIAL`/etc. at the same time; don't
conflate the two into one filter/badge).

Response `data`: `InternalSubscriptionResponse[]` (Chapter 4.4). `metadata`: `{page, page_size, total}`.

### Entitlement overrides — prefer `.../users/{id}/entitlement-overrides` (§3.2b) for new work

> **Correction — the underlying model is now user-keyed, not subscription-keyed.** `GET`/`PUT`/`DELETE
> /subscriptions/{subscription_id}/entitlement-overrides` still work exactly as before and remain
> documented below, but backend now treats them as a **deprecated compatibility alias**
> (`payment-service/app/api/v1/internal_subscription_overrides.py`'s own module docstring: "kept... for
> admin-service's transition window... do not build new callers against the subscription-keyed form").
> Each call resolves `subscription_id → user_id` server-side, then delegates to the exact same code path
> [§3.2b's user-keyed routes](#32b-user-keyed-entitlement-overrides--usersidentitlement-overrides--new-not-previously-documented)
> use — the two paths always agree, but only the user-keyed one is guaranteed to still exist next time
> this doc is audited. **Build new screens against `.../users/{id}/entitlement-overrides`.**

### `GET /subscriptions/{subscription_id}/entitlement-overrides`
🔒 + `subscriptions.read`. `subscription_id` is a UUID path param. Returns the current override for
whichever user owns this subscription, or `null` in `data` if none has ever been set (not a `404`) — no
override simply means the plan's own `limits`/`features` apply untouched. Response `data`:
`EntitlementOverrideResponse | null` (Chapter 4.4a).

### `PUT /subscriptions/{subscription_id}/entitlement-overrides`
🔒 + `subscriptions.write`. Sets (creating or replacing wholesale) the override for whichever user owns
this subscription — this is **not** a merge-patch of an existing override; sending
`{ limits_override: { accounts: 10 } }` when a prior override also had `features_override` set will
**wipe** the `features_override` half unless you resend it too. Build the edit form to always submit both
halves together, pre-filled from the current `GET`.

```jsonc
// Request
{
  "limits_override": { "accounts": 10, "monthly_messages": -1 },  // -1 = unlimited, 0 = disabled — same
                                                                     // convention as Plan.limits itself
  "features_override": { "workflow": { "follow_gate": true } },   // validated against GET /features (Ch. 3.10)
  "note": "Negotiated deal, Aug 2026 — 10 accounts, unlimited messages, Follow Gate enabled"
}
```
Only the keys present here are overridden — any key **absent** from `limits_override`/`features_override`
falls back to the plan's own value untouched (override wins per-key, not per-object). `note` is free-text,
never interpreted server-side, purely for the Admin Panel's own display/audit context — always show it
prominently on the Subscriptions/User detail screen so a future admin understands *why* a deal-specific
override exists. `features_override` leaf paths are validated against the same registry `GET /features`
(§3.10) exposes — an unrecognized path is rejected, not silently accepted. Response `data`: the updated
`EntitlementOverrideResponse` (Chapter 4.4a), `message: "Entitlement override set"`.

### `DELETE /subscriptions/{subscription_id}/entitlement-overrides`
🔒 + `subscriptions.write`. Removes the override entirely (deletes the row, doesn't zero it) — the plan's
own defaults apply again with nothing left behind. **Not an error if no override existed** — response
`data: { deleted: false }`, `message: "No entitlement override existed"` in that case, vs.
`data: { deleted: true }`, `message: "Entitlement override removed"` when one actually was removed.
Branch your success toast on `data.deleted`, not just the `200` status.

### `POST /subscriptions/admin-assign`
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
subscriptions) before this succeeds — **cancel the existing one first with the route below if you need to
switch a subscriber's plan manually.** The created subscription is always `status: "ACTIVE"`,
`renewal_mode: "MANUAL"`, one full billing period starting immediately — there is no trial period on this
path regardless of the plan's own `trial_days`. Response `data`: `InternalSubscriptionResponse`
(Chapter 4.4) for the newly-assigned subscription, `message: "Plan assigned"`.

### `POST /subscriptions/{subscription_id}/cancel` — new, not previously documented, corrects an earlier "out of scope" claim

🔒 + `subscriptions.write`. **This is the Admin Cancel + Refund capability an earlier revision of this
doc set, and the companion audit report, both said didn't exist.** It does now.
```jsonc
// Request — both fields optional
{ "refund": false, "reason": "Customer requested cancellation via support ticket #4021" }
```
Cancellation is **always immediate** — there is no `cancel_at_period_end` option here, unlike the
creator-facing `POST /subscription/cancel` (payment-service). `404 NOT_FOUND` (`SubscriptionNotFound`) for
an unknown id. **`409 CONFLICT`** (`SubscriptionAlreadyTerminal`) if the subscription is already
`CANCELLED`/`EXPIRED`.

**`refund: true` is a best-effort request, not a guarantee** — it only actually initiates a Razorpay
refund if the subscription has a captured payment to refund at all; if there's none (e.g. an
admin-assigned subscription that was never actually charged), cancellation still succeeds silently with
no refund attempted, not an error. The refund's own completion is confirmed later, asynchronously, by the
same `refund.processed` webhook every other refund in this backend goes through — this call only
*initiates* it. Don't show "Refunded" in the UI immediately on a `200` here; show "Cancelled, refund
initiated" and let the Payments screen's own status (Chapter 4.5) reflect actual completion.

Only calls Razorpay's own cancel API for an `AUTO`-renewal subscription (one with a real Razorpay
subscription object) — a `MANUAL` subscription (including every admin-assigned one, which is always
`MANUAL`) is cancelled purely in Sendlo's own database, no Razorpay call made. Response `data`: the
updated `InternalSubscriptionResponse`, `message: "Subscription cancelled"`.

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
| `subscription.entitlement_override.set` | `subscription` | `{action_id, service: "payment-service", requested?, after?, success, error?}` |
| `subscription.entitlement_override.delete` | `subscription` | `{action_id, service: "payment-service", success, error?}` |
| `subscription.admin_assign` | `subscription` | `{action_id, service: "payment-service", user_id, plan_id, after?, success, error?}` |
| `subscription.admin_cancelled` | `subscription` | `{action_id, service: "payment-service", requested: {refund, reason}, after?, success, error?}` — new, `POST /subscriptions/{id}/cancel` |
| `plan.created` | `plan` | `{action_id, service: "payment-service", requested: {new_slug, new_name}, duplicated_from, detail: "duplicate", after?, success, error?}` — new; **note the past tense** — this is `POST /plans/{id}/duplicate`'s action name, deliberately distinct from `plan.create` (present tense) above, which is `POST /plans` |
| `plan.updated` | `plan` | `{action_id, service: "payment-service", detail: "archived" \| "restored", after?, success, error?}` — new; `PATCH .../archive` and `.../restore` share this one action name, distinguished only by `payload.detail` |
| `plan.deleted` | `plan` | `{action_id, service: "payment-service", detail: "deleted", after?, success, error?}` — new, for `DELETE /plans/{id}` |
| `user.updated` | `user` | `{action_id, service: "auth-service", requested: {name, phone}, after?, success, error?}` — new, `PATCH /users/{id}` |
| `user.activated` / `user.suspended` | `user` | `{action_id, service: "auth-service", requested: {is_active, reason}, after?, success, error?}` — new; one action name per direction, both from `PATCH /users/{id}/status` |
| `user.deleted` | `user` | `{action_id, service: "auth-service", requested: {reason}, after?, success, error?}` — new, `DELETE /users/{id}` |
| `user.restored` | `user` | `{action_id, service: "auth-service", requested: {}, after?, success, error?}` — new, `POST /users/{id}/restore` |
| `entitlement_override.created` / `entitlement_override.updated` | `user` | `{action_id, service: "payment-service", after?, success, error?}` — new; the **user-keyed** override's own action names, deliberately distinct from `subscription.entitlement_override.set` above (no `subscription.` prefix, `target_type: "user"` not `"subscription"`) — created vs. updated is decided by whether an override already existed for that user before this call |
| `entitlement_override.deleted` | `user` | `{action_id, service: "payment-service", success, error?}` — new, user-keyed counterpart to `subscription.entitlement_override.delete` |
| `feature.created` | `feature` | `{action_id, service: "payment-service", requested, after?, success, error?}` — new, `POST /features` |
| `feature.updated` | `feature` | `{action_id, service: "payment-service", requested_changes, after?, success, error?}` — new, `PATCH /features/{id}` |
| `feature.status_changed` | `feature` | `{action_id, service: "payment-service", requested: {status}, after?, success, error?}` — new, `PATCH /features/{id}/status` |

For every audited-mutation row above: `success: false` entries have `error` (the downstream failure
message) and no `after`; `success: true` entries have `after` (the resulting object) and no `error` — one
shared pattern every `*AdminService` in this codebase now uses identically. `target_id` is `null` for a
*failed* create-type action (nothing was ever created to attach an ID to) but populated for every other
row. Render `payload` as a generic key/value/JSON viewer rather than a rigid per-action layout — there's
no schema contract across actions beyond "it's a JSON object," several actions share one name
distinguished only by `payload.detail`/`payload.requested`, and the table above only
describes current, not guaranteed-future, shapes.

## 3.10 Features — `/features` — new, not previously documented

Proxies `payment-service`'s `/api/v1/internal/features` — the feature catalog `Plan.features`/
entitlement-override `features_override` keys are validated against (`sendlo_shared.feature_registry`,
`FEATURE_PATHS`). This is metadata **about** what feature keys mean, for the Admin Panel's own plan/
override-editing forms — it is not itself a per-user entitlement check.

### `GET /features`
🔒 + `features.read` (broadly granted — every role that holds any other read permission also holds this
one; see Chapter 2.1). No params, not paginated. Response `data`: `InternalFeatureResponse[]`
(Chapter 4.5a).

### `POST /features`
🔒 + `features.write` (**`ADMIN`-only** among non-`SUPER_ADMIN` roles). Body:
```jsonc
{ "key": "workflow.follow_gate", "name": "Follow Gate", "description": "Require a follow before sending the gated message",
  "type": "BOOLEAN", "default_value": false, "is_configurable": false }
```
`key` is free-text here — admin-service does not re-validate it, payment-service does (`409 CONFLICT` on a
duplicate `key`, `422` on an invalid `type`). `type` is one of `BOOLEAN`, `NUMERIC`, `CONFIG` — a
display/input-rendering hint only for how the Admin Panel should render this feature's editor control;
storage/merge behavior on `Plan.features` is identical regardless of `type`. Response `data`: the created
`InternalFeatureResponse`, `message: "Feature created"`.

### `PATCH /features/{feature_id}`
🔒 + `features.write`. Body: every field optional except none required — `{ name?, description?,
default_value?, is_configurable? }`. **`key` is not editable** — creation-only, same convention as
`Plan.slug`. `404 NOT_FOUND` for an unknown `feature_id`. Response `data`: the updated
`InternalFeatureResponse`, `message: "Feature updated"`.

### `PATCH /features/{feature_id}/status`
🔒 + `features.write`. Body: `{ status: "ACTIVE" | "DEPRECATED" }`. **There is deliberately no `DELETE`
for a feature** — a key that has ever appeared in a `Plan.features`/entitlement-override JSON blob can't
be safely removed without risking orphaned references; `DEPRECATED` is the permanent, safe substitute.
`DEPRECATED` rejects the key on *new* writes (a plan/override create or update that tries to set it) but
an existing plan already referencing it keeps resolving exactly as before — deprecating a feature does not
retroactively change any plan's behavior. Response `data`: the updated `InternalFeatureResponse`,
`message: "Feature status updated"`.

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

## 3.11 Notifications — `/notifications/*` — new, not previously documented

A large, self-contained surface (templates + versioning, rules, deliveries, manual campaigns, dashboard/
analytics/provider-health, notification-scoped audit logs, per-user preference/device-token visibility) —
given its own dedicated chapter rather than inlined here, same as this handbook already does for the
largest domains. **Read [Chapter 6](06-notifications.md) in full before building any notification screen**
— in particular §6.2 for the `notifications.send` SUPER_ADMIN-only split (gates only campaign send/cancel,
nothing else), which is the one RBAC subtlety in this entire admin panel that doesn't reduce to "read vs.
write."

## 3.12 GMB fix manual resolution — `/gmb/*` — new (GMB-AUTOFIX M2.5)

For GMB fixes whose Google write **may have been applied but can no longer be checked** (for example the owner's
account was deleted while the outcome was unknown). Such a fix blocks the same field of that Google profile until two
different administrators record what was verified. Operator procedure and evidence rules: gmb-service runbook
`docs/operations/gmb-services-fix-staging-runbook.md` §3.3. Nothing here calls Google or executes a fix.

### `GET /gmb/fix-resolutions` — `gmb.fix_resolutions.read`
Query: `state` = `unresolved` | `awaiting_approval` | `resolved` | `all` (default), `page`, `page_size` (≤ 100).
`data.items[]` (oldest write first): `fix_id`, `fix_kind`, `update_mask`, `status`, `failure_code`, `location_id`,
`unresolved_write`, `origin` (`unknown` | `pending`), `gate_open`, `escalated`, `escalation_at`, `write_started_at`,
`completed_at`, `pending_recheck_until`, `age_seconds`, `resource_key_version`, `open_request`, `resolution`
(`outcome`, `resolved_at`, `requested_by`, `approved_by`, `evidence_ref`, `observed_at`, `reason`), `history[]`.
`pending_gate` (`"open"` | `"cleared"` for a fix resolved `not_applied`, otherwise null: while open, writes of that profile
and field wait for Google to report no pending edits explicitly). `data.key_versions_in_use[]` (`version`, `fixes`):
EVERY resource-key secret version stored on any retained fix — exactly what the worker needs before it claims anything;
never retire one listed here. `metadata`: `page`, `page_size`, `total`.

### `GET /gmb/fixes/{fix_id}/resolution` — `gmb.fix_resolutions.read`
One item of the shape above. `404` for an unknown fix.

### `POST /gmb/fixes/{fix_id}/resolution` — `gmb.fix_resolutions.resolve`
Exactly one of these bodies; unknown fields are refused (`422`), so an administrator can never be named in the body.
The acting administrator is the logged-in one.
```jsonc
{ "action": "request", "outcome": "not_applied",            // or "applied"
  "evidence_method": "google_support_case",                 // owner_confirmed_google_ui | google_support_case | runbook_read_only_check
  "evidence_ref": "GCASE-4821.7",                           // identifier only: [A-Za-z0-9][A-Za-z0-9._:-]{2,63}
  "observed_at": "2026-12-01T10:00:00+00:00",               // with a zone; after the write started, not in the future
  "reason": "google_support_confirmed" }                    // lowercase code
{ "action": "approve", "request_id": "…", "outcome": "not_applied" }   // a DIFFERENT administrator; restate the outcome
{ "action": "reject",  "request_id": "…", "reason": "wrong_outcome" }  // any resolver, the requester included
```
`201` `{fix, created: true}` when recorded; `200` `{fix, created: false}` for an identical repeat. `409` codes (in
`errors[0].code`): `FIX_NOT_UNRESOLVED_WRITE`, `RESOLUTION_REQUEST_PENDING`, `SAME_ADMINISTRATOR`,
`RESOLUTION_OUTCOME_MISMATCH`, `RESOLUTION_REQUEST_CLOSED`, `FIX_ALREADY_RESOLVED`. `422` codes:
`OBSERVED_IN_FUTURE`, `OBSERVED_BEFORE_WRITE`, field validation. A recorded resolution is permanent; there is no
edit or undo. Every step is written to the admin audit log (`gmb.fix_resolution.requested` / `.approved` /
`.rejected`, success or failure).
