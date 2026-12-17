# 1. Overview & Authentication

> **Updated 2026-12-15.** This is the API contract of the OTP-only backend. The admin panel frontend is **not migrated
> and explicitly excluded** from that change: it still shows a password login. See [README](README.md).
> Implementation record: backend repository, `docs/auth/OTP_ONLY_AUTH_MIGRATION.md`.

## 1.1 What the Admin Panel is

An internal, browser-based dashboard for Sendlo platform operators (not creators) to: view platform-wide
analytics, look up creator accounts, author/edit pricing plans, view subscriptions and payments across all
users, manage other admin accounts and their roles, and review the admin action log. It is backed by one
service, `admin-service`, which itself proxies most reads/writes to the services that actually own that
data (`auth-service` for users, `payment-service` for plans/subscriptions/payments, `analytics-service` for
platform metrics). `admin-service` owns only its own identity/session/RBAC/audit data — see
[`ADMIN_BACKEND_AUDIT_REPORT.md`](../ADMIN_BACKEND_AUDIT_REPORT.md) for the full architecture picture.

There is no companion mobile app for this — it's a web-only internal tool, built as a React + Vite SPA.

## 1.2 Base URLs

| Environment | Base URL | Notes |
|---|---|---|
| Local dev, direct | `http://localhost:8021/api/v1/admin` | `admin-service`'s own port, per `docker-compose.dev.yml`. Bypasses Nginx entirely. |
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

This is the single most important structural fact for the auth layer: **an admin access/refresh token and
a creator access/refresh token are not interchangeable, even though they're built with the exact same
underlying JWT code.** `admin-service` signs/verifies with its own `JWT_SECRET_KEY`/`JWT_AUDIENCE`
(`sendlo-admin`/`sendlo-admin-api` by convention, distinct from every creator-facing service's shared
`change-me-in-production`/`sendlo-api`). A creator's access token will fail to decode against
`admin-service` (wrong secret); an admin token will fail everywhere else (wrong secret **and** wrong
audience) — confirmed directly by `admin-service/tests/test_admin_auth_api.py`'s
`test_creator_jwt_is_rejected_by_admin_auth`. Practical implication: **do not share a token-storage key, an
Axios/fetch instance, or a "current user" store between a creator-app codebase and this one**, even if they
end up living in the same monorepo. Build this as its own isolated `api`/`auth` layer.

## 1.4 The token model — short-lived access token, rotating refresh token

`admin-service` now uses the same session design as `auth-service`'s creator-facing auth: a short-lived
JWT access token plus a longer-lived, DB-tracked, rotating refresh token, backed by an `admin_sessions`
table. **Build the standard single-flight-refresh-mutex pattern here** — the same shape you'd use for any
modern token-rotation API, and structurally identical to what the creator app's own handbook
(`frontend-handbook/04-authentication-guide.md`) describes for `auth-service`. This is not a
bring-your-own-pattern situation; treat it like any refresh-token API you've built against before.

| Setting | Default | Meaning |
|---|---|---|
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `15` | Access token lifetime. Deliberately short *because* refresh exists. |
| `REFRESH_TOKEN_EXPIRE_DAYS` | `7` | Refresh token / session lifetime, extended on every successful refresh (rolling window, not a fixed 7-day wall clock from login). |

**Core loop**:
1. Attach `Authorization: Bearer <access_token>` on every request.
2. On a `401`, attempt exactly one `POST /auth/refresh` with the stored refresh token. If it succeeds,
   store the new access+refresh token pair and replay the original request. If it fails, clear all stored
   tokens and redirect to `/login`.
3. Never let two refresh calls race — use a shared in-flight promise/mutex so concurrent 401s from parallel
   requests trigger exactly one refresh, and every other queued request waits on that same result. This
   matters more here than it might first appear — see §1.5.

## 1.5 Refresh token rotation has reuse detection — a double-refresh logs the admin out

Every `POST /auth/refresh` call **invalidates** the presented refresh token and returns a new one
(`AdminSessionRepository.rotate`). If that same (now-stale) refresh token is ever presented again — a
buggy double-refresh, two tabs racing without a shared mutex, a naive retry-on-network-error that doesn't
check whether the first attempt actually landed — the backend treats it as a compromise signal and
**revokes the entire session**, not just that one call
(`AdminAuthService.refresh`'s reuse-detection branch; confirmed by
`test_refresh_rejects_a_reused_token` in `admin-service/tests/test_admin_auth_api.py`). The admin is then
fully logged out (every subsequent refresh attempt with any token from that session also fails) and must
log in again.

**This means your refresh mutex is not optional polish — a missing or broken one produces real, confusing
logouts in production**, especially in multi-tab usage (an admin with the Admin Panel open in two browser
tabs, both racing to refresh after the same access-token expiry). Concretely:
- Store the in-flight refresh promise somewhere shared across your whole app (a module-level variable, a
  singleton in your API client, or cross-tab via `BroadcastChannel`/`localStorage` locking if you want to
  also cover the two-tabs case) — not per-component state.
- Every consumer that hits a `401` should `await` the same shared promise rather than each independently
  calling `POST /auth/refresh`.
- Test this under actual concurrency (two tabs, or two simultaneous API calls both expired at once) before
  calling auth "done" — this is exactly the kind of bug that passes a single-request manual test and then
  fails the first time a real admin has the panel open in two tabs.

## 1.6 Logout — real, but access tokens have a bounded residual validity window

`POST /auth/logout` (requires a valid access token) revokes the session server-side, which blocks any
*future* refresh call for that session. It does **not** invalidate the specific access token already in
the browser's memory at the moment of logout — that token keeps validating normally (any endpoint will
still accept it) until its own short `ACCESS_TOKEN_EXPIRE_MINUTES` expiry naturally passes. This is a
deliberate, bounded tradeoff on the backend's part (stateless access-token verification never checks the
database), not a bug — with a 15-minute access-token lifetime the exposure window is small, but don't
describe logout in the UI as instantaneous, total revocation.

**Client-side, still do the obvious things on logout**: call `POST /auth/logout` (best-effort — proceed
with local cleanup even if it fails, e.g. network drop), then clear both stored tokens and redirect to
`/login`, regardless of the API call's outcome.

## 1.7 Auth endpoints — the complete list

### `POST /api/v1/admin/auth/bootstrap`

One-time, deployment-level action to create the very first `SUPER_ADMIN`. Rate-limited 5/min per source
IP. Permanently disabled the moment any `SUPER_ADMIN` role assignment exists anywhere — calling it again
returns `409 CONFLICT`. Requires the deployment's `ADMIN_BOOTSTRAP_EMAIL`/`ADMIN_BOOTSTRAP_SECRET` env vars
to be set; if they aren't, `422 VALIDATION_ERROR` ("Bootstrap is not configured on this deployment").

```jsonc
// Request
{ "secret": "the-deployment's-ADMIN_BOOTSTRAP_SECRET", "name": "Jane Doe" }

// 200 response — data is an AdminUserResponse (Chapter 4)
{ "success": true, "message": "Super Admin created", "data": { "id": "...", "email": "...", "name": "Jane Doe", "is_active": true, "phone_enrolled": false, "roles": ["SUPER_ADMIN"] }, "errors": [], "metadata": null }
```

Build this as a one-off setup screen (or a CLI/curl step for ops), not a normal part of the app's nav —
it's not a "create organization" flow, it's a break-glass first-run step. `email` comes from server
config, not the form (the request has no `email` field — the bootstrap admin's address is whatever
`ADMIN_BOOTSTRAP_EMAIL` was set to). It does **not** return tokens: the new Super Admin enrols a mobile
number next (below).

### Sign in: `POST /api/v1/admin/auth/otp/request`, `POST /api/v1/admin/auth/otp/verify`

`{ "phone": "+919876543210" }` → always `200` (no signal whether an admin has that number), then
`{ "phone": "...", "code": "123456" }` → tokens:

```jsonc
{
  "success": true, "message": "Success",
  "data": {
    "access_token": "eyJ...", "refresh_token": "eyJ...", "token_type": "bearer", "expires_in": 900,
    "admin": { "id": "...", "email": "admin@sendlo.com", "name": "Jane Doe", "is_active": true, "phone_enrolled": true, "roles": ["ADMIN"] }
  },
  "errors": [], "metadata": null
}
```

`expires_in` is seconds; schedule the refresh from it. Failures, also for enrolment below (they differ from the user API):

- Checking a code: always `401`, with `OTP_INVALID`, `OTP_EXPIRED` or `OTP_ATTEMPTS_EXCEEDED` in `errors[0].code`. Don't
  refresh the token on these.
- Requesting a code: `429 RATE_LIMITED` "Please wait before requesting another code" for the 60 s wait and for the 24-hour
  limit alike.
- Per IP: 5 code requests and 10 checks a minute, `429 RATE_LIMITED`.

### First sign-in: enrolling a mobile number

An admin with `phone_enrolled: false` (new, after the switch from passwords, or after a reset, §1.8) cannot sign in by
phone yet. Link to this flow from the sign-in page ("First time here?"):

| Call | Body | `data` |
|---|---|---|
| `POST /auth/enroll/request` | `{ email }` | `null`, always `200` |
| `POST /auth/enroll/verify` | `{ email, code }` | `{ enrollment_token }` |
| `POST /auth/enroll/phone/request` | `{ enrollment_token, phone }` | `null` |
| `POST /auth/enroll/phone/verify` | `{ enrollment_token, code }` | tokens, as above |

The token lasts 15 minutes (`401 ENROLLMENT_SESSION_INVALID` → start again). Once a number is enrolled this flow is
closed for that admin; only a Super Admin can reopen it. `POST /auth/login`, `/auth/password/forgot` and
`/auth/password/reset` answer `410 PASSWORD_AUTH_REMOVED`.

### `POST /api/v1/admin/auth/refresh`

Rate-limited 20/min per source IP (`scope=admin-refresh`). No access token required — the refresh token
itself is the credential.

```jsonc
// Request
{ "refresh_token": "eyJ..." }

// 200 response — data is a RefreshResponse (no `admin` object — re-fetch /me if you need fresh identity/permissions)
{ "success": true, "message": "Success", "data": { "access_token": "eyJ...", "refresh_token": "eyJ...", "token_type": "bearer", "expires_in": 900 }, "errors": [], "metadata": null }
```

`401 UNAUTHORIZED` for: a malformed/expired refresh token, a token whose session was revoked (logout, a
Super Admin sign-in reset, or reuse detection), or an expired session. Any `401` here should be treated as
terminal — clear tokens, redirect to login; do not retry. See §1.5 for the reuse-detection behavior this
route triggers on a stale/replayed token.

### `POST /api/v1/admin/auth/logout`

Requires a valid access token. No request body.

```jsonc
// 200 response — no data payload
{ "success": true, "message": "Logged out", "data": null, "errors": [], "metadata": null }
```

Idempotent — logging out an already-logged-out session is not an error. See §1.6 for the residual-token
caveat. `401` if the access token itself is missing/invalid/expired (in which case there's nothing to
revoke server-side anyway — just clear local state and redirect).

### `GET /api/v1/admin/auth/me`

Requires a valid admin access token (`Authorization: Bearer <token>`). Returns the caller's own identity
and their **effective** permission set (already resolved through RBAC — see Chapter 2), not just their
role names. Call this once after login/refresh-hydration and on every app reload — it's the only source of
truth for "what can this admin actually do," since role → permission mapping isn't something the frontend
should hardcode (see Chapter 2's `SUPER_ADMIN` note).

```jsonc
// 200 response — data is a MeResponse
{
  "success": true, "message": "Success",
  "data": {
    "admin": { "id": "...", "email": "admin@sendlo.com", "name": "Jane Doe", "is_active": true, "phone_enrolled": true, "roles": ["ADMIN"] },
    "permissions": ["audit_logs.read", "dashboard.read", "payments.read", "plans.read", "plans.write", "subscriptions.read", "users.read"]
  },
  "errors": [], "metadata": null
}
```

`401 UNAUTHORIZED` for a missing, malformed, or expired token — this should trigger the standard
refresh-then-retry flow from §1.4, not an immediate logout.

## 1.8 Resetting an admin's sign-in

`POST /api/v1/admin/admins/{target_admin_id}/reset-sign-in` (`admins.manage`) is for a lost or changed phone: it removes
the admin's number and revokes all their sessions. They enrol a new number with their email (§1.7). Access tokens already
issued work until they expire (15 minutes). Ask for confirmation: "this logs {name} out everywhere, and they must set up a
mobile number again".

## 1.9 Sending the token

Standard bearer auth, nothing bespoke:

```
Authorization: Bearer <access_token>
```

No cookies, no CSRF token, no custom headers required from the frontend for any `/api/v1/admin/*` route
(the `X-Admin-Service-Identity`/`X-Admin-User-ID`/`X-Admin-Action-ID` headers described in the audit report
are `admin-service`'s own internal, service-to-service headers when it calls `auth-service`/
`payment-service` — your frontend never sets those; `admin-service` adds them itself from the JWT it just
validated).
