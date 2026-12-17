# Sendlo Admin Panel — Backend Audit

> **Superseded on sign-in, 2026-12-15.** Admins now sign in with a code sent to their mobile number; the password, reset
> and forced-reset endpoints described below answer 410. Current contract:
> [Admin authentication](admin-frontend-integration/01-overview-and-auth.md). The rest is kept as written.

> Produced by reading the complete `admin-service` source, plus every `/api/v1/internal/*` route it calls
> in `auth-service` and `payment-service`, `analytics-service`'s `/platform-analytics/*`,
> `shared-lib`'s `service_credential`/`responses`/`exceptions` modules, every admin-service Alembic
> migration, `infra/nginx/conf.d/sendlo.conf`, and `docker-compose.yml`. This is a **code-grounded audit**
> for the purpose of briefing a frontend team — every finding cites the file/behavior it's based on. It is
> the admin-panel counterpart to [`BACKEND_AUDIT_REPORT.md`](BACKEND_AUDIT_REPORT.md) (the creator-facing
> app's audit).
>
> **Revision notice**: this audit was re-run after a backend hardening pass the team calls "Admin Panel
> Phase 1.1 hardening." That pass directly addressed the two headline findings from the first version of
> this report — a missing refresh-token flow and an invisible plan-audit trail — plus added self-service
> password reset, a Super-Admin-forced password reset, timing-attack-resistant login, and last-Super-Admin
> deletion guards. §1 and §2 below now describe the **current, fixed** behavior; §8's original priority
> recommendations #1–#3 are now done and have been struck from the list.
>
> **Second revision notice**: "Usage & Limits Tracking" landed after the pass above and was never folded
> into this report — the executive summary's counts below (9 permission codes, 9 route groups, "one
> mutation surface") were accurate at the time and are **not current**. The real, current numbers at that
> point: 11 permission codes (`subscriptions.write` and `usage.read` added), 10 route groups (a new
> `/usage` group), a fourth thin HTTP client (`UsageServiceClient`), and a second mutation surface —
> subscription entitlement overrides and manual plan assignment, gated by `subscriptions.write` (granted
> only to `SUPER_ADMIN` by default).
>
> **Third revision notice**: the "Admin Control Plane project" landed after the second revision above and
> is a bigger jump than either prior pass — it directly reverses two items §7 previously listed as
> confirmed out of scope. Current, as of this notice: **18** permission codes (7 more:
> `users.update`/`.suspend`/`.delete`/`.restore`, `features.read`/`.write`, `plans.delete`), **11** route
> groups (`/features` is new), **real user lifecycle mutations** (profile edit, suspend/reactivate,
> soft-delete/restore — proxying a *new* set of `auth-service` internal routes, not just the pre-existing
> read-only ones), **real plan lifecycle mutations** (duplicate/archive/restore/hard-delete, not just
> create/update), a **new feature catalog** (the registry `Plan.features`/entitlement-override keys are
> now validated against), and — reversing §7's own first bullet — **real subscription cancel+refund**.
> Full detail: [`admin-frontend-integration/`](admin-frontend-integration/README.md) chapters 2–4, all
> updated; §7 below has its own inline corrections rather than a third full rewrite.

---

## Executive summary

`admin-service` is a small backend, though "narrow MVP" no longer describes its mutation surface the way
it once did: its own Postgres schema (`admin`) still holds only `admin_users`/`admin_roles`/
`permissions`/`role_permissions`/`admin_user_roles`/`admin_sessions`/`admin_audit_log` — no shadow copy of
any creator, plan, subscription, or payment data. Everything else is read (and, for plans, users,
subscriptions/entitlements, and features, written) through four thin HTTP clients (`AuthServiceClient`,
`PaymentServiceClient`, `AnalyticsServiceClient`, `UsageServiceClient`) that call the owning service's own
`/api/v1/internal/*` routes over the Docker network, authenticated by a shared `ADMIN_SERVICE_CREDENTIAL`
bearer token. Current shape: **18 permission codes, 6 fixed roles, 11 route groups, four business-data
mutation surfaces** (plan pricing/lifecycle; subscription entitlement overrides/manual assignment/cancel;
user profile/suspend/delete lifecycle; feature-catalog authoring) — see the third revision notice above.
Nothing here is speculative — every endpoint below is live,
tested (`admin-service/tests/`, `auth-service/tests/test_internal_users_api.py`,
`auth-service/tests/test_internal_otp_api.py`, `payment-service/tests/test_internal_*_api.py`), and
reachable today.

Auth is now a proper short-lived-access + rotating-refresh-token model, mirroring `auth-service`'s own
creator-facing session design (§1), and every plan mutation now lands in admin-service's own audit log
regardless of whether the downstream call succeeded (§2). What's most likely to still surprise a frontend
team building against this today:

1. **Logout revokes the session (blocks future refreshes), but does not invalidate an already-issued
   access token** — a bounded residual window of up to `ACCESS_TOKEN_EXPIRE_MINUTES` (15 min by default)
   after logout where a leaked access token would still work. See §1.
2. **admin-service's own audit entry for a plan mutation and payment-service's own `payment.audit_log`
   entry are two separate, uncorrelated-by-ID-in-the-UI records** (linked only by a shared `action_id`
   inside each `payload`, not surfaced together anywhere) — see §2 for what this means for the Audit Logs
   screen's design.
3. **RBAC has no permission-catalog changes** in this pass — still 9 codes, 6 roles — but two new
   guardrails exist (last-Super-Admin protection, forced password reset) that change what "delete/deactivate
   an admin" or "reset someone's password" can safely assume. See §3.

---

## 1. Admin authentication — now a full session-backed refresh model (previously flagged as missing, now fixed)

`admin-service/app/api/v1/auth.py` now has **seven** routes: `POST /bootstrap`, `POST /login`,
`POST /refresh`, `POST /logout`, `POST /password/forgot`, `POST /password/reset`, `GET /me`. Backed by a
new `admin.admin_sessions` table (`admin-service/app/models/admin_session.py`), deliberately modeled on
`auth-service`'s own `auth.sessions` — this is now a real short-lived-access + rotating-refresh-token
design, not a bare stateless JWT.

- **Access token lifetime dropped to `ACCESS_TOKEN_EXPIRE_MINUTES=15`** (`admin-service/.env.example`,
  down from the earlier `30`) precisely because there's now something to refresh it with —
  `REFRESH_TOKEN_EXPIRE_DAYS=7` governs the much longer-lived refresh token. Build the standard
  single-flight-refresh-mutex pattern here (the same shape used for creator JWTs in
  `frontend-handbook/04-authentication-guide.md`, not a new invention): on a `401`, attempt exactly one
  `POST /auth/refresh` with the stored refresh token, replay the original request on success, and only
  redirect to `/login` if the refresh call itself fails.
- **Refresh token rotation with reuse detection**, exactly mirroring `auth-service`'s creator-facing
  design: every `POST /refresh` call invalidates the presented refresh token and issues a new one
  (`AdminSessionRepository.rotate`). Presenting an already-rotated-out token a second time is treated as a
  compromise signal — the **entire session is revoked** defensively
  (`AdminAuthService.refresh`'s reuse-detection branch, logged as
  `admin.refresh_token_reuse_detected`), not just that one refresh call rejected. A frontend with a buggy
  double-refresh (e.g. two tabs racing, or a retry-on-failure loop that doesn't dedupe) will force its own
  logout — confirm your refresh mutex is airtight under real concurrency, not just read as code, same
  caution the creator-app handbook gives for its own refresh mutex.
- **Logout revokes the session but not the still-valid access token.** `POST /auth/logout` revokes the
  `admin_sessions` row (blocking any *future* refresh), but the access token already issued for that
  session keeps validating normally until its own short expiry — `AdminAuthService`'s own module docstring
  calls this "an accepted, bounded tradeoff." With a 15-minute access-token lifetime this window is small,
  but it means "logout" is not instantaneous revocation — don't describe it as such in any security-facing
  UI copy.
- **Self-service password reset now exists**: `POST /auth/password/forgot` (email → OTP sent, silently
  no-ops for an unknown/inactive email — no account-enumeration signal either way, always `200`) and
  `POST /auth/password/reset` (email + OTP code + new password). The OTP itself is issued/verified via
  `auth-service`'s generic internal OTP endpoints (`/api/v1/internal/otp/request`/`verify`, a dedicated
  `admin_email` channel kept separate from creator password-reset OTPs so the two never collide in Redis)
  — `auth-service` never learns the address belongs to an admin; it only sees an email string. A
  successful reset **revokes every active session for that admin** (`revoke_all_for_admin`), so build the
  post-reset UX as "you've been logged out everywhere, log in again with your new password," not a
  same-session continuation.
- **A Super Admin can force another admin's password reset**:
  `POST /admins/{id}/force-password-reset` (`admins.manage`-gated) sets `password_reset_required=true` and
  immediately revokes all of that admin's sessions. The target's **next login attempt with their old
  password still succeeds at the credential check**, but is then rejected with a distinct
  `422 VALIDATION_ERROR` ("Password reset required before login...") — checked only *after* password
  verification, deliberately, so an attacker who doesn't know the password can't use this state to learn
  anything. Surface this as a distinct login-form message pointing at the forgot-password flow, not a
  generic login failure. `AdminUserResponse.password_reset_required` (now on every admin-identity response)
  is the field to check anywhere you render an admin's status.
- **Login is now timing-attack-resistant**: an unknown email still pays the full Argon2 verification cost
  against a fixed dummy hash (`_DUMMY_PASSWORD_HASH` in `admin_auth_service.py`), closing a side-channel
  that let a timed request distinguish "unknown email" from "wrong password for a real email" even though
  the response body was already identical. No frontend action needed — noted here only so a QA pass
  measuring login latency doesn't mistake the (now-deliberate) uniform slowness for a bug.
- **Password strength is enforced server-side** (`sendlo_shared.validators.password.validate_password_strength`,
  used by bootstrap/create-admin/self-reset, though notably **not** re-run in `force_reset`, which only
  flips a flag) on top of Pydantic's `min_length=8`: at least one letter and one digit, in addition to the
  8-character minimum. A `422` for a weak password carries `errors: [{field: "password", message: "..."}]`
  entries (one per failed rule, can be more than one at once) — surface all of them on the password field,
  not just the first.
- **Login rate limiting is per-source-IP, not per-account** (`sendlo_shared.redis.rate_limit`:
  `identifier = f"{scope}:{client_ip}"`, 10 attempts/60s under scope `admin-login`; `admin-refresh` gets
  20/min, `admin-password-reset` gets 5/min). Any shared office NAT/VPN egress IP shares one bucket across
  every admin behind it — a burst of failed logins from one admin (e.g. testing a password manager) can
  429 a colleague on the same network. Surface the 429 clearly in the UI ("too many attempts, wait a
  minute") rather than a generic error.
- **Bootstrap (`POST /auth/bootstrap`) is reachable on the public internet** — it's inside the one gated
  `/api/v1/admin` nginx location (`infra/nginx/conf.d/sendlo.conf`), not internal-only. It's inert forever
  once any `SUPER_ADMIN` row exists (checked fresh on every call,
  `admin_auth_service.py::bootstrap_super_admin`) and rate-limited to 5/min, but until first use it is a
  live, unauthenticated-except-for-a-shared-secret endpoint on the same host as the rest of the app. This
  is an operational/deployment concern (rotate `ADMIN_BOOTSTRAP_SECRET` to a real random value, clear both
  bootstrap env vars immediately after first use), not a frontend one — but the frontend's own bootstrap
  screen (if built at all — see §4) should never suggest this is a repeatable "create org" flow.

## 2. Plan-pricing audit trail — now visible in admin-service's own Audit Logs (previously flagged as invisible, now fixed)

The first version of this audit found that plan-price changes were recorded only in `payment-service`'s
own `payment.audit_log`, invisible to `GET /api/v1/admin/audit-logs`. That gap is closed: plan mutations
now go through a new `PlanAdminService` (`admin-service/app/services/plan_admin_service.py`), which wraps
every `PaymentServiceClient.create_plan`/`update_plan` call and writes its own `admin.admin_audit_log`
entry — **on both success and failure** — before/after the downstream call, not instead of it.

What to know for the Audit Logs and Plans screens:

- **Two separate audit records now exist per plan mutation**, correlated only by a shared `action_id`
  embedded inside each one's `payload` field, never joined or surfaced together anywhere in either
  service's API. admin-service's record (`action: "plan.create"`/`"plan.update"`) captures *who initiated
  it, what was requested, and whether the call to payment-service succeeded* — payment-service's own
  `payment.audit_log` remains the authoritative domain-level before/after plan-state record, and is still
  not exposed through any `/api/v1/internal/*` route or visible from the Admin Panel. Don't build a UI that
  implies these are one unified trail; if you want to show "what actually changed" (the before/after
  field values), that data lives only in admin-service's own payload for a *successful* mutation (it
  includes `after`, i.e. the resulting plan object) — there is no separate `before` snapshot on this side
  (payment-service's own log has that, but it's unreachable).
- **A failed plan mutation now leaves an audit trail too** — `plan.create`/`plan.update` entries with
  `payload.success: false` and `payload.error` (the downstream error message). This is new: previously a
  failed attempt left no trace anywhere admin-service could see. Render these distinctly in the Audit Logs
  table (e.g. a status badge) rather than assuming every logged plan action was a completed change.
- Every other audit-log finding from the first pass still holds: this is still **admin-service's own audit
  trail only** — it does not, and per `audit_logs.py`'s own docstring, will not ever surface any other
  owning service's audit log wholesale. It's just that plan mutations are no longer the one blind spot.
  The complete current set of `action` values is listed in Chapter 3.8 of the integration docs — it now
  includes `admin.password_reset`, `admin.force_password_reset`, `plan.create`, `plan.update` alongside the
  original six admin-identity actions.

## 3. RBAC is a fixed, non-extensible catalog — no "create custom role" path

`GET /api/v1/admin/roles` is read-only (`admin-service/app/api/v1/roles.py`) and the 6 roles
(`SUPER_ADMIN`, `ADMIN`, `SUPPORT`, `ANALYST`, `FINANCE`, `OPERATIONS`) are seeded once, in the init
Alembic migration (`admin-service/alembic/versions/f3a8c2d1e6b9_init.py`), which also seeded the first 9
permission codes — **two more, `subscriptions.write` and `usage.read`, were added later by their own
migrations** (`c3d8f2a591b7`, `d4e9f7a2b5c1`), bringing the current total to 11 — see the second revision
notice at the top of this report. Permission codes ARE independently, additively extensible via a new
migration (unlike roles, which have never gained a new one) — there is no
`POST /roles` anywhere. `POST /admins/{id}/roles` only accepts a `role` string that must exactly match one
of the seeded names (`RbacRepository.get_role_by_name`, case-sensitive, raises `ValidationException` for
anything else). **Do not build a "create new role" or "edit role permissions" screen** — there is no
backend surface for it; the role-assignment UI is a fixed multi-select against the 6 known roles, not a
dynamic RBAC editor.

One consequence worth designing around explicitly: `POST /admins` creates an admin **with zero roles**
(`AdminManagementService.create_admin` never touches `role_permissions`/`admin_user_roles`). A newly
created admin can log in immediately (`is_active=True` by default) but has **no permissions at all** —
`RbacService.get_effective_permissions` returns an empty set, so every `require_permission(...)`-gated
route 403s for them — until a `roles.manage` holder makes a separate `POST /admins/{id}/roles` call. The
"Create Admin" flow in the UI should be a single wizard step that chains create → assign-role, not two
disconnected screens, or new admins will log in to a Admin Panel that 403s on every page.

**New in the Phase 1.1 hardening pass — the platform can no longer be locked out of its own last Super
Admin.** `AdminManagementService._would_remove_last_super_admin` is now checked by both `set_active(False)`
and `revoke_role("SUPER_ADMIN")`: either call raises `409 CONFLICT` ("Cannot deactivate the last active
Super Admin" / "Cannot revoke SUPER_ADMIN from the last active Super Admin") if it would leave zero active
`SUPER_ADMIN`s. This previously had no guard at all (§2.5 of the integration handbook's original advice —
"consider a client-side confirmation guard" — is now backed by a real server-side one too, though the
client-side confirmation is still worth keeping for UX). One caveat straight from the code's own comment:
the check re-reads the live count inside the same transaction as the mutation, so it is **not race-proof
against two concurrent requests each independently targeting one of the last two Super Admins** — both
could read a count of 2 and neither alone gets blocked, i.e. a rare double-revoke race is still
theoretically possible. Accepted as sufficient for this MVP-scale, low-concurrency admin surface — not
something the frontend needs to work around beyond not parallelizing bulk admin-deactivation actions.

## 4. `SUPER_ADMIN` is special-cased outside the permission table

`RbacService.get_effective_permissions` (`admin-service/app/services/rbac_service.py`) checks
`role.name == "SUPER_ADMIN"` and, if true, returns **every known permission code**, independent of
`role_permissions` rows. This is a deliberate safety property (a bad seed-data edit can never lock every
admin out) but it also means `GET /me`'s `permissions` array for a `SUPER_ADMIN` will always equal the
full current permission catalog, not a static list — if a new permission code is ever added to the seed
data, every `SUPER_ADMIN`'s effective permission set silently grows on next login/`/me` call. Not a bug,
but worth knowing so the frontend never hardcodes a permission list for `SUPER_ADMIN` — always read it
from `/me`.

## 5. Every downstream failure surfaces as the same envelope, but with different status codes worth branching on

`app/clients/service_client.py` (the client `admin-service` uses to call `auth-service`/`payment-service`)
maps downstream HTTP responses onto `sendlo_shared.exceptions`:

| Downstream response | admin-service raises | Client sees |
|---|---|---|
| `404` | `NotFoundException` | `404`, `{success:false,...}` |
| `401`/`403` | `UnauthorizedException` ("admin-service was rejected by the downstream service") | `401` |
| `422` | `ValidationException` (downstream's field errors passed through in `errors[]`) | `422` |
| any other `>=400` | `ExternalServiceException` | `502` |
| connection/timeout failure | `ExternalServiceException` | `502` |

A `401`/`403` here is **not** the admin's own permission problem (that's caught earlier by
`require_permission`, before the client is ever called) — it means admin-service's own
`ADMIN_SERVICE_CREDENTIAL` is misconfigured or stale relative to the target service, i.e. a deployment bug,
not a per-request condition the UI should try to recover from. Treat a `401` from any `/admin/users`,
`/admin/plans`, `/admin/subscriptions`, `/admin/payments` call as a "something is broken, contact
engineering" state, distinct from the `403` an admin gets from `require_permission` for lacking a
permission. `AnalyticsServiceClient` (used only by `/admin/dashboard/*`) is simpler — it has no credential
layer at all (analytics-service's `/platform-analytics/*` is unauthenticated-by-design, gated only by
Docker network position, per that route's own module docstring) and only ever raises `502` on failure.

## 6. Pagination, filtering, and sorting are inconsistent across resources — do not assume a shared list contract

| Resource | Paginated? | Filter | Sort |
|---|---|---|---|
| `GET /users` | Yes (`page`/`page_size`) | `search` (free text, forwarded as-is to auth-service) | none exposed |
| `GET /plans` | **No** — returns the full array every time | none | none exposed |
| `GET /subscriptions` | Yes | `status` (must be a valid `SubscriptionStatus` enum value or `422`) | none exposed |
| `GET /payments` | Yes | `status` (must be a valid `PaymentStatus` enum value or `422`) | none exposed |
| `GET /admins` | Yes | none | none exposed |
| `GET /audit-logs` | Yes | none | none exposed (always newest-first — confirm against `AuditLogRepository.list_page` if ordering matters) |

`GET /plans` being unpaginated is fine at current catalog size but means the Plans screen should render a
plain list/table, not build pagination controls around a response that will never carry a `metadata.total`
worth acting on (`admin-service/app/api/v1/plans.py`'s `list_plans` route returns bare `data`, no
`metadata` object at all — unlike every other list route). Don't reuse one generic `<PaginatedTable>`
component across all six list screens without accounting for this — Plans is structurally different.

## 7. What's explicitly out of scope for this MVP (confirmed by docstrings, not inferred)

> **Third revision notice**: the "Admin Control Plane project" (migration `e6a2c9f3d817` and the commits
> around it) shipped **two of the four items below** that were accurate when this section was written.
> **Subscription cancel/refund and user mutation are now real** — see the corrections inline. Read this
> section's remaining items as still-current; don't assume the whole list is stale.

- ~~No subscription cancel/refund from the Admin Panel~~ — **corrected: now real.**
  `POST /api/v1/admin/subscriptions/{id}/cancel` (🔒 `subscriptions.write`) cancels immediately (no
  `cancel_at_period_end` option) and can optionally attempt a Razorpay refund of the subscription's last
  captured payment, best-effort — see
  [`admin-frontend-integration/03-api-reference.md` §3.4](admin-frontend-integration/03-api-reference.md#post-subscriptionssubscription_idcancel--new-not-previously-documented-corrects-an-earlier-out-of-scope-claim).
- **No standalone refund-issuing for an arbitrary payment, independent of subscription cancellation** —
  still accurate. `payments.py` remains read-only (`GET /payments` only); the only refund path in this
  backend is the one bundled into the cancel route above, scoped to "the subscription's own last captured
  payment," not any payment by ID.
- ~~No creator mutation (suspend/ban/edit a user account)~~ — **corrected: now real, except ban.**
  `PATCH /admin/users/{id}` (profile), `PATCH .../status` (suspend/reactivate), `DELETE`/`POST
  .../restore` (soft-delete lifecycle) all exist — see
  [`admin-frontend-integration/03-api-reference.md` §3.2a](admin-frontend-integration/03-api-reference.md#32a-user-lifecycle-mutations--usersid-new-not-previously-documented).
  There is still no permanent, irreversible "ban" state distinct from suspend/delete.
- **No cross-service audit view** — still accurate, confirmed in §2 above.
- **Admin panel never queries any service's database directly** — still accurate; every read/write goes
  through an explicit `/api/v1/internal/*` HTTP call (`service_client.py`'s own docstring states this is
  "the ONLY way admin-service reads or writes another service's data").

**Do not build UI affordances (buttons, menu items, forms) for anything still struck through as
unavailable above** — there is no backend to wire them to. For everything else in this section, the
backend now exists; build the real thing per the linked chapters.

## 8. Priority recommendations, ranked

~~1. Decide on an admin password-reset/change path before real admins are onboarded~~ — **done**, Phase
1.1 hardening (§1): self-service forgot/reset via OTP, plus Super-Admin-forced reset.

~~2. Reconcile the plan-pricing audit gap~~ — **done**, Phase 1.1 hardening (§2): `PlanAdminService` now
writes admin-service's own audit entry for every plan mutation, success or failure.

~~3. Add a refresh-token flow or explicitly extend `ACCESS_TOKEN_EXPIRE_MINUTES`~~ — **done**, Phase 1.1
hardening (§1): full rotating-refresh-token model with reuse detection, access token intentionally
shortened to 15 minutes now that refresh exists.

Remaining, still open:

1. **Rate-limit admin login per-account (email) in addition to per-IP** (§1) if shared-office egress IPs
   are a realistic deployment scenario — low effort, avoids a real support-ticket class. (Refresh and
   password-reset rate limits added in this pass are also still per-IP only, same caveat applies to both.)
2. **Confirm `GET /audit-logs` ordering and add a documented `metadata.total` contract for `GET /plans`**
   (§6) before the frontend hardcodes assumptions either way.
3. **Consider whether the post-logout residual access-token window (§1) needs to shrink further** for any
   admin action considered especially sensitive (e.g. immediately after a suspected credential compromise)
   — 15 minutes is a reasonable default, but if incident response ever needs "kill this admin's access
   *right now*," today's logout doesn't fully deliver that.
4. **Decide whether `plan.create`/`plan.update`'s two-separate-audit-record design (§2) needs a joining
   view** — e.g. a `GET /audit-logs/{id}/downstream-detail` that resolves the shared `action_id` into
   payment-service's own before/after record — if "what exactly changed on this plan" needs to be
   answerable from the Admin Panel itself rather than by cross-referencing two databases.
