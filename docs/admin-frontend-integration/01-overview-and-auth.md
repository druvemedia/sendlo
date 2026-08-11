# 1. Overview & Authentication

## 1.1 What the Admin Panel is

An internal, browser-based dashboard for Sendlo platform operators (not creators) to: view platform-wide
analytics, look up creator accounts, author/edit pricing plans, view subscriptions and payments across all
users, manage other admin accounts and their roles, and review the admin action log. It is backed by one
service, `admin-service`, which itself proxies most reads/writes to the services that actually own that
data (`auth-service` for users, `payment-service` for plans/subscriptions/payments, `analytics-service` for
platform metrics). `admin-service` owns only its own identity/RBAC/audit data — see
[`ADMIN_BACKEND_AUDIT_REPORT.md`](../ADMIN_BACKEND_AUDIT_REPORT.md) for the full architecture picture.

There is no companion mobile app for this — it's a web-only internal tool. A conventional React SPA or
Next.js app (SSR isn't load-bearing for an authenticated internal tool, but keeps stack parity with the
creator web app) both work; nothing in this doc set assumes one over the other except where noted.

## 1.2 Base URLs

| Environment | Base URL | Notes |
|---|---|---|
| Local dev, direct | `http://localhost:8021/api/v1/admin` | `admin-service`'s own port, per `docker-compose.override.yml`. Bypasses Nginx entirely. |
| Local dev / production, via gateway | `http://<host>/api/v1/admin` (port 80/443 depending on TLS) | The only path a real deployment should use — see below. |
| Swagger UI | `http://localhost:8021/docs` (direct) or `http://<host>/admin-service/docs` (via gateway) | Live OpenAPI schema — useful for cross-checking this doc set, not a replacement for it (this doc set explains the *why*, not just the shape). |

`/api/v1/admin` is the **only** genuinely public (gated) location Nginx exposes for this whole feature —
see `infra/nginx/conf.d/sendlo.conf`'s `# --- Admin Panel Phase 1 ---` block. Every `/api/v1/internal/*`
route on `auth-service`/`payment-service` that `admin-service` itself calls has **no public route at
all** — those are reachable only from inside the Docker network. Your frontend never calls them directly;
it only ever talks to `admin-service`.

Health check: `GET /admin-service/health` (via gateway) or `GET http://localhost:8021/health` (direct) —
not versioned/prefixed, per `sendlo_shared.app_factory`'s convention across every service.

## 1.3 The admin JWT is a separate trust domain from creator JWTs

This is the single most important structural fact for the auth layer: **an admin access token and a
creator access token are not interchangeable, even though they're built with the exact same underlying JWT
code.** `admin-service` signs/verifies with its own `JWT_SECRET_KEY`/`JWT_AUDIENCE`
(`sendlo-admin`/`sendlo-admin-api` by convention, distinct from every creator-facing service's shared
`change-me-in-production`/`sendlo-api`). A creator's access token will fail to decode against
`admin-service` (wrong secret); an admin token will fail everywhere else (wrong secret **and** wrong
audience). Practical implication: **do not share a token-storage key, an Axios/fetch instance, or a
"current user" store between a creator-app codebase and this one**, even if they end up living in the same
monorepo. Build this as its own isolated `api`/`auth` layer.

## 1.4 Auth endpoints — all three of them

There are exactly three routes under `/api/v1/admin/auth/*`. This is the complete list — there is no
`/refresh`, `/logout`, `/forgot-password`, or `/change-password` (see §1.5).

### `POST /api/v1/admin/auth/bootstrap`

One-time, deployment-level action to create the very first `SUPER_ADMIN`. Rate-limited 5/min per source
IP. Permanently disabled the moment any `SUPER_ADMIN` role assignment exists anywhere — calling it again
returns `409 CONFLICT`. Requires the deployment's `ADMIN_BOOTSTRAP_EMAIL`/`ADMIN_BOOTSTRAP_SECRET` env vars
to be set; if they aren't, `422 VALIDATION_ERROR` ("Bootstrap is not configured on this deployment").

```jsonc
// Request
{ "secret": "the-deployment's-ADMIN_BOOTSTRAP_SECRET", "name": "Jane Doe", "password": "at-least-8-chars" }

// 200 response — data is an AdminUserResponse (Chapter 4)
{ "success": true, "message": "Super Admin created", "data": { "id": "...", "email": "...", "name": "Jane Doe", "is_active": true, "roles": ["SUPER_ADMIN"] }, "errors": [], "metadata": null }
```

Build this as a one-off setup screen (or a CLI/curl step for ops), not a normal part of the app's nav —
it's not a "create organization" flow, it's a break-glass first-run step. `email` comes from server config,
not the form (the request has no `email` field — the bootstrap admin's address is whatever
`ADMIN_BOOTSTRAP_EMAIL` was set to).

### `POST /api/v1/admin/auth/login`

Rate-limited 10/min per source IP (`scope=admin-login`) — **per IP, not per account**; see the audit
report §1 for why a shared office egress IP can cross-contaminate this bucket between admins. On success,
returns a bare access token with no refresh token.

```jsonc
// Request
{ "email": "admin@sendlo.com", "password": "..." }

// 200 response — data is a TokenResponse
{
  "success": true, "message": "Success",
  "data": {
    "access_token": "eyJ...",
    "token_type": "bearer",
    "admin": { "id": "...", "email": "admin@sendlo.com", "name": "Jane Doe", "is_active": true, "roles": ["ADMIN"] }
  },
  "errors": [], "metadata": null
}
```

`401 UNAUTHORIZED` ("Invalid email or password") for wrong credentials **or** a deactivated account
(`is_active=False`) — the response is identical for both, by design (`AdminAuthService.login`), so don't
try to distinguish "wrong password" from "account disabled" in the UI; show one generic message.
`429 RATE_LIMITED` past the attempt limit.

### `GET /api/v1/admin/auth/me`

Requires a valid admin access token (`Authorization: Bearer <token>`). Returns the caller's own identity
and their **effective** permission set (already resolved through RBAC — see Chapter 2), not just their
role names. Call this once after login and on every app reload to hydrate the session — it's the only
source of truth for "what can this admin actually do," since role → permission mapping isn't something the
frontend should hardcode (see Chapter 2's `SUPER_ADMIN` note).

```jsonc
// 200 response — data is a MeResponse
{
  "success": true, "message": "Success",
  "data": {
    "admin": { "id": "...", "email": "admin@sendlo.com", "name": "Jane Doe", "is_active": true, "roles": ["ADMIN"] },
    "permissions": ["audit_logs.read", "dashboard.read", "payments.read", "plans.read", "plans.write", "subscriptions.read", "users.read"]
  },
  "errors": [], "metadata": null
}
```

`401 UNAUTHORIZED` for a missing, malformed, or expired token.

## 1.5 There is no refresh flow — design the session layer around that, not around it

Read this before writing any token-storage code. Unlike the creator app (which has rotation + reuse
detection + a single-flight refresh mutex — see `frontend-handbook/04-authentication-guide.md`),
`admin-service` issues one access token per login, valid for `ACCESS_TOKEN_EXPIRE_MINUTES` (**30 minutes
by default**), and that's it. There is no token to exchange it for.

Build accordingly:

- **Store the token** (memory + `sessionStorage`/`localStorage`, your call, but see the production
  checklist in Chapter 5) and attach it as `Authorization: Bearer <token>` on every request.
- **On any `401` from any endpoint**: clear the stored token and redirect to `/login`. Do not build a
  refresh interceptor — there's nothing to call. Show a "your session expired, please log in again"
  message, not a silent retry.
- **Proactively warn before expiry** if the UX matters to you (e.g. a toast at the 25-minute mark) since a
  30-minute hard cutoff mid-task (e.g. filling out a plan-creation form) is a real annoyance without any
  warning. This is a frontend-only mitigation — the backend gives you no primitive for it beyond decoding
  the JWT's own `exp` claim client-side to know when it'll expire.
- **"Logout" is client-side only** — clear the token and redirect. There is no server call to make; no
  session row exists to revoke.
- **There is no self-service password change or reset.** If an admin needs a new password, today that
  requires direct database access by whoever operates the deployment — there is no screen to build for
  this. Don't design a "Forgot password?" link on the login screen; it has nowhere to go.

## 1.6 Sending the token

Standard bearer auth, nothing bespoke:

```
Authorization: Bearer <access_token>
```

No cookies, no CSRF token, no custom headers required from the frontend for any `/api/v1/admin/*` route
(the `X-Admin-Service-Identity`/`X-Admin-User-ID`/`X-Admin-Action-ID` headers described in the audit report
are `admin-service`'s own internal, service-to-service headers when it calls `auth-service`/
`payment-service` — your frontend never sets those; `admin-service` adds them itself from the JWT it just
validated).
