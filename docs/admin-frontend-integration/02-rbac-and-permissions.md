# 2. RBAC & Permissions

## 2.1 The model

Six fixed roles, **twenty-one** fixed permission codes (corrected again — this chapter has now said 9,
then 11, then 18, and is currently 21; the Admin Control Plane project added 7 via migration
`e6a2c9f3d817`: `users.update`, `users.suspend`, `users.delete`, `users.restore`, `features.read`,
`features.write`, `plans.delete`; the Notification Platform project then added 3 more via migrations
`a2d6f9c1e835` and `b7e4f2a9c153`: `notifications.read`, `notifications.write`, `notifications.send` — see
[Chapter 6](06-notifications.md)), seeded once by `admin-service`'s Alembic migrations — **not editable via
any API**. An
admin can hold multiple roles; their effective permission set is the union of every role's permissions,
with one special case (`SUPER_ADMIN` — see §2.3). There is no "create a role" or "edit what a role can do"
endpoint anywhere. Build the role-assignment UI as a fixed multi-select against these six names, not a
dynamic permission editor.

### Roles → permissions (as seeded)

| Role | Permissions |
|---|---|
| `SUPER_ADMIN` | All 21 (see §2.3 — implicit, not row-based) — the **only** role with `notifications.send` |
| `ADMIN` | `dashboard.read`, `users.read`, `users.update`, `users.suspend`, `users.delete`, `users.restore`, `plans.read`, `plans.write`, `plans.delete`, `subscriptions.read`, `payments.read`, `usage.read`, `features.read`, `features.write`, `audit_logs.read`, `notifications.read`, `notifications.write` |
| `SUPPORT` | `dashboard.read`, `users.read`, `users.update`, `users.suspend`, `users.restore`, `subscriptions.read`, `usage.read`, `features.read`, `notifications.read` |
| `ANALYST` | `dashboard.read`, `users.read`, `features.read` — **does not** get `notifications.read`, unlike every other non-`SUPER_ADMIN` role |
| `FINANCE` | `dashboard.read`, `plans.read`, `subscriptions.read`, `payments.read`, `usage.read`, `features.read`, `notifications.read` |
| `OPERATIONS` | `dashboard.read`, `users.read`, `users.update`, `users.suspend`, `users.restore`, `subscriptions.read`, `usage.read`, `features.read`, `notifications.read` |

Notice **`ADMIN` does not include `admins.manage`, `roles.manage`, or `subscriptions.write`** — creating/
disabling admin accounts, assigning roles, and setting entitlement overrides/manually assigning a plan are
all deliberately restricted to `SUPER_ADMIN` only, in the seed data as shipped. Don't assume "Admin" role
name implies admin-management or entitlement-override rights. Notice also that **`users.delete` is
`ADMIN`-only** — `SUPPORT`/`OPERATIONS` get `users.update`/`.suspend`/`.restore` (all reversible) but not
`.delete` (soft-delete, but the one genuinely hard-to-reverse user action) — build the "Delete Account"
button's visibility off `users.delete` specifically, not off `users.update`/`.suspend` being present.

### Permission codes → what they gate

| Code | Gates |
|---|---|
| `dashboard.read` | All six `GET /dashboard/*` routes |
| `users.read` | `GET /users`, `GET /users/{id}` |
| `users.update` | `PATCH /users/{id}` — new, see [Chapter 3.2a](03-api-reference.md#32a-user-lifecycle-mutations--usersid-new-not-previously-documented) |
| `users.suspend` | `PATCH /users/{id}/status` — new, gates **both** suspend and reactivate (one permission, one route, two directions) |
| `users.delete` | `DELETE /users/{id}` — new, **`ADMIN` only**, not granted to `SUPPORT`/`OPERATIONS` |
| `users.restore` | `POST /users/{id}/restore` — new |
| `plans.read` | `GET /plans` |
| `plans.write` | `POST /plans`, `PATCH /plans/{id}`, `POST /plans/{id}/duplicate` — the duplicate route is new but gated by the existing `plans.write`, not a new code |
| `plans.delete` | `PATCH /plans/{id}/archive`, `PATCH /plans/{id}/restore`, `DELETE /plans/{id}` — new; one code covers all three (archive/restore/delete), each judged to have platform-wide blast radius beyond a single plan's own fields |
| `subscriptions.read` | `GET /subscriptions`, `GET /subscriptions/{id}/entitlement-overrides`, `GET /users/{id}/entitlement-overrides` |
| `subscriptions.write` | `PUT`/`DELETE /subscriptions/{id}/entitlement-overrides` (deprecated alias), `PUT`/`DELETE /users/{id}/entitlement-overrides`, `POST /subscriptions/admin-assign`, `POST /subscriptions/{id}/cancel` — see [Chapter 3.4](03-api-reference.md#34-subscriptions--subscriptions), granted **only to `SUPER_ADMIN`** by default |
| `payments.read` | `GET /payments` |
| `usage.read` | `GET /usage/platform`, `GET /usage/{user_id}` — see [Chapter 3.9](03-api-reference.md#39-usage--usage) |
| `features.read` | `GET /features` — new, see [Chapter 3.10](03-api-reference.md#310-features--features-new-not-previously-documented) |
| `features.write` | `POST /features`, `PATCH /features/{id}`, `PATCH /features/{id}/status` — new, **`ADMIN` only** among non-`SUPER_ADMIN` roles |
| `audit_logs.read` | `GET /audit-logs` |
| `admins.manage` | `GET /admins`, `POST /admins`, `PATCH /admins/{id}/active`, `POST /admins/{id}/force-password-reset` |
| `roles.manage` | `GET /roles`, `POST /admins/{id}/roles`, `DELETE /admins/{id}/roles/{name}` |
| `notifications.read` | Every `GET` route under `/notifications/*` — templates, versions, rules, deliveries, campaigns, dashboard, audit-logs, user-visibility. New, see [Chapter 6](06-notifications.md) |
| `notifications.write` | Template/version authoring, rule create/update, delivery retry, campaign creation + audience estimate — **not** campaign send/cancel. New, `ADMIN` only |
| `notifications.send` | `POST /notifications/campaigns/{id}/send`, `POST /notifications/campaigns/{id}/cancel` — **only these two routes, `SUPER_ADMIN` only, zero explicit role grants**, same tier as `users.hard_delete`/`subscriptions.write`. New — see [Chapter 6.2](06-notifications.md#62-rbac--three-permission-codes-read-this-before-gating-any-screen) before building the Send/Cancel Campaign buttons |
| `gmb.fix_resolutions.read` | `GET /gmb/fix-resolutions`, `GET /gmb/fixes/{fix_id}/resolution` — new, **`SUPER_ADMIN` only, zero explicit role grants** (GMB-AUTOFIX M2.5), see [Chapter 3.12](03-api-reference.md#312-gmb-fix-manual-resolution--gmb-new-gmb-autofix-m25) |
| `gmb.fix_resolutions.resolve` | `POST /gmb/fixes/{fix_id}/resolution` (request / approve / reject) — new, **`SUPER_ADMIN` only, zero explicit role grants**. Two **different** administrators are needed: the one who requests can never approve |

Fetch the live catalog from `GET /api/v1/admin/roles` (requires `roles.manage`) rather than hardcoding this
table in the frontend — it returns both the role list and the permission list with their descriptions, and
is the correct source for populating a role-assignment multi-select.

## 2.2 Gating routes and UI

`GET /me`'s `permissions` array (Chapter 1.4) is the one source of truth for "what can the current admin
do." Two layers to build:

1. **Route guards**: redirect away from (or 403-render) any page whose required permission isn't in the
   current admin's `permissions` array. Don't rely on the backend 403 alone reaching the user gracefully —
   check before navigating, then still handle a 403 defensively (permissions could theoretically change
   mid-session via another admin revoking a role — there's no push mechanism, so a stale client-side check
   is possible; always let the backend's 403 be the final authority).
2. **UI element gating**: hide/disable actions the current admin can't perform (e.g. don't render the
   "Edit Plan" button without `plans.write`) rather than showing it disabled with no explanation, to avoid
   admins wondering why a button doesn't work.

Every list/detail route in Chapter 3 states its required permission — build one small
`hasPermission(code)` helper reading from the `/me` response, and use it for both layers above.

## 2.3 `SUPER_ADMIN` is computed, not stored — don't hardcode "all N codes" anywhere

`RbacService.get_effective_permissions` special-cases the role name `SUPER_ADMIN`: if an admin holds it,
they get **every permission code that currently exists in the `permissions` table**, computed fresh on
every `/me` call — not by checking `role_permissions` rows for that role. If a 19th permission code is
ever added on the backend, every `SUPER_ADMIN`'s effective set grows automatically on their next `/me`
call, with no code change needed on either side. Consequence for the frontend: **never hardcode
"SUPER_ADMIN has these 18 permissions"** (the count has now changed twice, silently — 9, then 11, then 18
— see the correction note at the top of this chapter) — always trust the live `permissions` array from
`/me`, even for a known `SUPER_ADMIN` account. Same applies if you ever cache `/me`'s result client-side —
invalidate it after any role-assignment action against any admin (including possibly the currently-logged-in
one, if a `SUPER_ADMIN` revokes their own role, which the backend does not prevent).

## 2.4 The create-admin-then-assign-role flow is two calls, not one

`POST /admins` creates an admin account with **zero roles**. A freshly created admin can log in
immediately (`is_active` defaults to `true`) but every permission-gated route will `403` for them until a
`roles.manage` holder calls `POST /admins/{id}/roles` separately. Design the "Create Admin" screen as a
single wizard/form that captures email + name + password **and** at least one role, then fires both calls
in sequence (create, then assign) before considering the flow complete — don't let a UI "Create" button
leave an admin in the zero-permission limbo state without at least a clear next-step prompt ("this admin
has no roles yet — assign one now").

Two separate mutation endpoints exist for a reason (different permission codes — see §2.1's `admins.manage`
vs. `roles.manage` split) — a `SUPER_ADMIN` doing this from the UI holds both, but the two-call sequence
should still be explicit in your API layer (`createAdmin()` then `assignRole()`), not merged into one
client-side function that hides the two real network calls.

## 2.5 The platform can no longer be locked out of its last Super Admin — but a solo Super Admin can still lock out *themselves*

A backend hardening pass added a server-side guard: `PATCH /admins/{id}/active` (deactivating) and
`DELETE /admins/{id}/roles/SUPER_ADMIN` (revoking) both now raise `409 CONFLICT` ("Cannot deactivate the
last active Super Admin" / "Cannot revoke SUPER_ADMIN from the last active Super Admin") if the action
would leave zero active `SUPER_ADMIN`s platform-wide (`AdminManagementService._would_remove_last_super_admin`).
This applies **regardless of whose account is being changed** — including the caller's own, if they happen
to be the sole remaining Super Admin. Handle the `409` on these two actions with a specific message ("this
is the last Super Admin — promote another admin first") rather than a generic conflict error.

This is not a race-proof guarantee — the check re-reads the live count inside the same transaction as the
mutation, so two *concurrent* requests each independently targeting one of the last two Super Admins could
theoretically both succeed (each reads a count of 2, neither alone is blocked). Not a practical concern for
normal UI usage (one admin, one action at a time), but avoid ever firing bulk/parallel deactivation
requests against a set of admins that might include multiple Super Admins.

**Still not prevented**: a `SUPER_ADMIN` who is *not* the last one can still deactivate themselves or
revoke their own `SUPER_ADMIN` role — the guard only fires on the *last* one. If your UI allows selecting
"self" as the target of a role/active-status change, keep a client-side confirmation guard ("you are about
to remove your own access") on top of the server-side one — the two aren't the same protection.
