# 1. Overview & Authentication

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
to be set; if they aren't, `422 VALIDATION_ERROR` ("Bootstrap is not configured on this deployment"). The
password is validated against the same strength policy as every other password-setting route (§1.10).

```jsonc
// Request
{ "secret": "the-deployment's-ADMIN_BOOTSTRAP_SECRET", "name": "Jane Doe", "password": "at-least-8-chars-1-letter-1-digit" }

// 200 response — data is an AdminUserResponse (Chapter 4)
{ "success": true, "message": "Super Admin created", "data": { "id": "...", "email": "...", "name": "Jane Doe", "is_active": true, "password_reset_required": false, "roles": ["SUPER_ADMIN"] }, "errors": [], "metadata": null }
```

Build this as a one-off setup screen (or a CLI/curl step for ops), not a normal part of the app's nav —
it's not a "create organization" flow, it's a break-glass first-run step. `email` comes from server
config, not the form (the request has no `email` field — the bootstrap admin's address is whatever
`ADMIN_BOOTSTRAP_EMAIL` was set to). Note it does **not** return a token pair — the bootstrap caller must
still log in separately afterward.

### `POST /api/v1/admin/auth/login`

Rate-limited 10/min per source IP (`scope=admin-login`) — **per IP, not per account**; see the audit
report §1 for why a shared office egress IP can cross-contaminate this bucket between admins. On success,
returns a full access+refresh token pair.

```jsonc
// Request
{ "email": "admin@sendlo.com", "password": "..." }

// 200 response — data is a TokenResponse
{
  "success": true, "message": "Success",
  "data": {
    "access_token": "eyJ...",
    "refresh_token": "eyJ...",
    "token_type": "bearer",
    "expires_in": 900,
    "admin": { "id": "...", "email": "admin@sendlo.com", "name": "Jane Doe", "is_active": true, "password_reset_required": false, "roles": ["ADMIN"] }
  },
  "errors": [], "metadata": null
}
```

`expires_in` is seconds (`900` = 15 min at defaults) — use it (or decode the JWT's own `exp`) to schedule a
proactive refresh or an expiry warning, rather than hardcoding `900` client-side.

Failure modes, all `401 UNAUTHORIZED` with the identical generic message "Invalid email or password"
(deliberately indistinguishable, including via response timing — see §1.9) — **except one**:

- Wrong password, unknown email, or a deactivated (`is_active=false`) account → `401`.
- **A correct password on an account with `password_reset_required=true`** → a **distinct**
  `422 VALIDATION_ERROR` ("Password reset required before login. Use the password reset flow to
  continue."), checked only *after* the password is verified — see §1.11. Route the login form to show a
  specific "you need to reset your password" message with a link into the forgot-password flow for this
  case, distinct from the generic wrong-credentials message for the `401` case.
- `429 RATE_LIMITED` past the attempt limit.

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
Super-Admin-forced reset, or reuse detection), or an expired session. Any `401` here should be treated as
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

### `POST /api/v1/admin/auth/password/forgot`

Rate-limited 5/min per source IP (`scope=admin-password-reset`). Starts the self-service reset flow by
emailing a verification code. **Always returns `200`, regardless of whether the email belongs to a real,
active admin** — this is a deliberate no-enumeration design (confirmed by
`test_password_forgot_does_not_reveal_whether_the_email_exists`), so don't build any UI branch that treats
this response as confirmation an account exists.

```jsonc
// Request
{ "email": "admin@sendlo.com" }

// 200 response — always the same message
{ "success": true, "message": "If an account exists, a verification code was sent", "data": null, "errors": [], "metadata": null }
```

### `POST /api/v1/admin/auth/password/reset`

Rate-limited 5/min per source IP (same scope as `/password/forgot`). Completes the flow with the emailed
code and a new password.

```jsonc
// Request
{ "email": "admin@sendlo.com", "code": "123456", "new_password": "a-new-strong-pass1" }

// 200 response
{ "success": true, "message": "Password reset. All sessions have been logged out", "data": null, "errors": [], "metadata": null }
```

`422 VALIDATION_ERROR` for a wrong/expired code (message: "Invalid or expired verification code" — same
message for an unknown/inactive email too, again no-enumeration) or a password that fails the strength
policy (§1.10, one `errors[]` entry per failed rule). **A successful reset revokes every active session for
that admin** — including, if they're mid-flow in another tab, their current one. Build the post-reset UX as
a full redirect to `/login` with a "your password was reset, please log in again" message, never a
same-session continuation.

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
    "admin": { "id": "...", "email": "admin@sendlo.com", "name": "Jane Doe", "is_active": true, "password_reset_required": false, "roles": ["ADMIN"] },
    "permissions": ["audit_logs.read", "dashboard.read", "payments.read", "plans.read", "plans.write", "subscriptions.read", "users.read"]
  },
  "errors": [], "metadata": null
}
```

`401 UNAUTHORIZED` for a missing, malformed, or expired token — this should trigger the standard
refresh-then-retry flow from §1.4, not an immediate logout.

## 1.8 Super-Admin-forced password reset

`POST /api/v1/admin/admins/{target_admin_id}/force-password-reset` (`admins.manage`-gated — see Chapter
3.6) lets a Super Admin force another admin into the reset flow: it flips `password_reset_required=true`
on the target and immediately revokes all of their active sessions (so any device they're currently logged
in on gets logged out on its next API call). The target's old password still passes the credential check on
their next login attempt, but is then rejected per §1.7's login failure modes — they must go through
`/password/forgot` → `/password/reset` before they can use the Admin Panel again. Build an explicit
confirmation step for this action in the Admin Management UI ("this immediately logs {name} out
everywhere and requires them to reset their password before their next login") — it's a real, disruptive
action, not a cosmetic flag flip.

## 1.9 Login has uniform timing regardless of whether the email exists — don't read anything into latency

`AdminAuthService.login` deliberately runs the same (deliberately slow) Argon2 password-verification cost
whether the submitted email belongs to a real account or not (verified against a fixed dummy hash if the
account doesn't exist). This closes a timing side-channel and is transparent to the frontend — nothing to
build here — noted only so a latency-based assumption ("fast response = wrong email, slow response = wrong
password") is never built into any client-side heuristic, error message, or test.

## 1.10 Password strength policy — enforced server-side on every password-setting route

Bootstrap, `POST /admins` (create admin), and self-service `/password/reset` all validate the same policy
(`sendlo_shared.validators.password.validate_password_strength`) on top of a bare `min_length=8`:

- At least 8 characters
- At least one letter
- At least one digit

A password failing this returns `422 VALIDATION_ERROR` with **one `errors[]` entry per failed rule** (e.g.
a 5-character password with no digit produces two entries) — render all of them against the password
field, not just the first. Mirror this policy in client-side form validation for instant feedback, but
treat the server response as authoritative (don't skip the real request on an optimistic client-side pass).
Note `force-password-reset` (§1.8) does **not** re-validate the target's *old* password against this policy
— it only flips a flag; the policy is enforced again when they actually set a *new* password through the
reset flow.

## 1.11 Sending the token

Standard bearer auth, nothing bespoke:

```
Authorization: Bearer <access_token>
```

No cookies, no CSRF token, no custom headers required from the frontend for any `/api/v1/admin/*` route
(the `X-Admin-Service-Identity`/`X-Admin-User-ID`/`X-Admin-Action-ID` headers described in the audit report
are `admin-service`'s own internal, service-to-service headers when it calls `auth-service`/
`payment-service` — your frontend never sets those; `admin-service` adds them itself from the JWT it just
validated).
