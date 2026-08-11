# Sendlo Admin Panel — Backend Audit

> Produced by reading the complete `admin-service` source, plus every `/api/v1/internal/*` route it calls
> in `auth-service` and `payment-service`, `analytics-service`'s `/platform-analytics/*`,
> `shared-lib`'s `service_credential`/`responses`/`exceptions` modules, the admin-service Alembic seed
> migration, `infra/nginx/conf.d/sendlo.conf`, and `docker-compose.yml`. This is a **code-grounded audit**
> for the purpose of briefing a frontend team — every finding cites the file/behavior it's based on. It is
> the admin-panel counterpart to [`BACKEND_AUDIT_REPORT.md`](BACKEND_AUDIT_REPORT.md) (the creator-facing
> app's audit).

---

## Executive summary

`admin-service` is a small, cleanly-scoped backend: its own Postgres schema (`admin`) holds only
`admin_users`/`admin_roles`/`permissions`/`role_permissions`/`admin_user_roles`/`admin_audit_log` — no
shadow copy of any creator, plan, subscription, or payment data. Everything else is read (and, for plans,
written) through three thin HTTP clients (`AuthServiceClient`, `PaymentServiceClient`,
`AnalyticsServiceClient`) that call the owning service's own `/api/v1/internal/*` routes over the Docker
network, authenticated by a shared `ADMIN_SERVICE_CREDENTIAL` bearer token. This is a deliberately narrow
MVP: **9 permission codes, 6 fixed roles, 9 route groups, exactly one mutation surface that touches another
service's business data (plan pricing)**. Nothing here is speculative — every endpoint below is live,
tested (`admin-service/tests/`, `auth-service/tests/test_internal_users_api.py`,
`payment-service/tests/test_internal_*_api.py`), and reachable today.

The two findings most likely to surprise a frontend team building against this for the first time:

1. **Admin auth has no refresh flow at all** — a bare 30-minute access token, no refresh token, no
   sessions, no logout endpoint, no password-reset/self-service password-change endpoint. See §1.
2. **Plan-pricing changes are audited in `payment-service`'s own audit log, not admin-service's** — the
   Admin Panel's own "Audit Logs" screen (`GET /audit-logs`) will **never** show who changed a plan's
   price, despite `admin_audit_log.py`'s own docstring implying otherwise. See §2.

---

## 1. Admin authentication is deliberately minimal — no refresh, no logout, no password reset

Confirmed by reading `admin-service/app/api/v1/auth.py` in full: it has exactly three routes —
`POST /bootstrap`, `POST /login`, `GET /me`. There is no `POST /refresh`, no `POST /logout`, no
`sessions` table (unlike `auth-service`'s creator-facing `auth.sessions`/`auth.login_attempts`), and no
route anywhere in `admin-service` that lets an admin change their own password or trigger a reset.

- **Token lifetime is `ACCESS_TOKEN_EXPIRE_MINUTES` (default `30`,** `admin-service/.env.example`), and
  when it expires the only recovery is a full re-login — there is nothing to silently refresh. A frontend
  built assuming the same single-flight-refresh-mutex pattern used for creator JWTs
  (`frontend-handbook/04-authentication-guide.md`) will find **no endpoint to call**. Build the 401
  handler as "clear token, redirect to login" only — do not build a refresh interceptor against this
  service.
- **No way to change or reset a password once an admin account exists.** `AdminManagementService` only
  has `create_admin` (which sets the initial password), `set_active`, `assign_role`, `revoke_role` — no
  `change_password`/`reset_password`. An admin who forgets their password, or a `SUPER_ADMIN` who wants to
  rotate a compromised admin's credential, has no API path today; it would require direct database access.
  Worth flagging to product/backend before launch — not something the frontend can work around.
- **Login rate limiting is per-source-IP, not per-account** (`sendlo_shared.redis.rate_limit`:
  `identifier = f"{scope}:{client_ip}"`, 10 attempts/60s under scope `admin-login`). Any shared office
  NAT/VPN egress IP shares one bucket across every admin behind it — a burst of failed logins from one
  admin (e.g. testing a password manager) can 429 a colleague on the same network. Surface the 429 clearly
  in the UI ("too many attempts, wait a minute") rather than a generic error.
- **Bootstrap (`POST /auth/bootstrap`) is reachable on the public internet** — it's inside the one gated
  `/api/v1/admin` nginx location (`infra/nginx/conf.d/sendlo.conf`), not internal-only. It's inert forever
  once any `SUPER_ADMIN` row exists (checked fresh on every call,
  `admin_auth_service.py::bootstrap_super_admin`) and rate-limited to 5/min, but until first use it is a
  live, unauthenticated-except-for-a-shared-secret endpoint on the same host as the rest of the app. This
  is an operational/deployment concern (rotate `ADMIN_BOOTSTRAP_SECRET` to a real random value, clear both
  bootstrap env vars immediately after first use), not a frontend one — but the frontend's own bootstrap
  screen (if built at all — see §4) should never suggest this is a repeatable "create org" flow.

## 2. Plan-pricing audit trail is not visible through admin-service's own Audit Logs endpoint

`admin-service/app/models/admin_audit_log.py`'s docstring states the table holds a record of "every call
made against another service's admin-scoped endpoints (**plan pricing changes first**, more as later
phases add mutations)". Reading `admin-service/app/api/v1/plans.py` end to end shows this isn't what
happens: the route handlers for `create_plan`/`update_plan` call `PaymentServiceClient` directly and never
touch `AuditLogRepository` — no row is written to `admin.admin_audit_log` for a plan mutation.

The actual audit trail for plan changes lives in **`payment-service`'s own `payment.audit_log`**, written
by `AdminPlanService.create_plan`/`update_plan` (`payment-service/app/services/admin_plan_service.py`,
`entity_type="plan"`, `action="plan.created"`/`"plan.updated"`, `payload` includes
`admin_user_id`/before/after). But `admin-service/app/api/v1/audit_logs.py`'s own docstring is explicit
that `GET /api/v1/admin/audit-logs` **"does not surface any owning service's own audit log (e.g.
`payment.audit_log`)"** — that's an intentional MVP scope cut, not an oversight in that file.

**Net effect**: an admin who wants to see "who changed the Pro plan's price and when" has no screen in the
Admin Panel that answers this, even though the data exists (in `payment-service`'s database, not exposed
by any `/api/v1/internal/*` route). Only the 6 admin-identity actions actually appear in
`GET /audit-logs`: `admin.bootstrap_super_admin`, `admin.login`, `admin.create`, `admin.set_active`,
`admin.assign_role`, `admin.revoke_role`. **Build the Audit Logs screen's copy/empty-state around this
reality** ("Admin account activity" rather than "All admin actions"), and do not promise plan-change
history there. If this gap matters for launch, it's a backend fix (either write a mirrored audit row from
`admin-service/app/api/v1/plans.py`, or expose `payment.audit_log` filtered by `entity_type="plan"` through
a new `/api/v1/internal/*` route) — not something the frontend can paper over.

## 3. RBAC is a fixed, non-extensible catalog — no "create custom role" path

`GET /api/v1/admin/roles` is read-only (`admin-service/app/api/v1/roles.py`) and the 6 roles
(`SUPER_ADMIN`, `ADMIN`, `SUPPORT`, `ANALYST`, `FINANCE`, `OPERATIONS`) plus 9 permission codes are seeded
once, in the init Alembic migration (`admin-service/alembic/versions/f3a8c2d1e6b9_init.py`) — there is no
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

Every one of these is called out directly in the source, not guessed:

- **No subscription cancel/refund from the Admin Panel** — `subscriptions.py`'s docstring: "No mutation
  routes in the Admin MVP (cancelling/refunding a subscription is explicitly deferred — Admin Panel Phase 0
  audit, Section Q)."
- **No refund-issuing from the Admin Panel** — `payments.py`'s docstring: refund handling in
  payment-service is "recording-only today (webhook-driven), not admin-initiated."
- **No creator mutation** (suspend/ban/edit a user account) — `users.py` is read-only; there is no
  `PATCH /admin/users/{id}` anywhere.
- **No cross-service audit view** — confirmed in §2 above.
- **Admin panel never queries any service's database directly** — every read/write goes through an
  explicit `/api/v1/internal/*` HTTP call (`service_client.py`'s own docstring states this is "the ONLY
  way admin-service reads or writes another service's data").

**Do not build UI affordances (buttons, menu items, forms) for any of the above** — there is no backend to
wire them to. If product wants any of these for a later phase, that's a backend scope discussion first.

## 8. Priority recommendations, ranked

1. **Decide on an admin password-reset/change path before real admins are onboarded** (§1) — right now a
   locked-out admin has no self-service recovery and no `SUPER_ADMIN`-initiated reset either.
2. **Reconcile the plan-pricing audit gap** (§2) — either write a mirrored `admin_audit_log` row from
   `admin-service/app/api/v1/plans.py` on every plan mutation, or add a filtered read route for
   `payment.audit_log` — before telling anyone the Audit Logs screen is a complete record of admin activity.
3. **Add a refresh-token flow or explicitly extend `ACCESS_TOKEN_EXPIRE_MINUTES`** (§1) if a 30-minute
   forced re-login is not the intended admin UX — cheap decision to make now, expensive to retrofit once
   the frontend has shipped around one assumption or the other.
4. **Rate-limit admin login per-account (email) in addition to per-IP** (§1) if shared-office egress IPs
   are a realistic deployment scenario — low effort, avoids a real support-ticket class.
5. **Confirm `GET /audit-logs` ordering and add a documented `metadata.total` contract for `GET /plans`**
   (§6) before the frontend hardcodes assumptions either way.
