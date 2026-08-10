# 3. Environment Setup

## 3.1 What the frontend needs to know

> **Corrected from an earlier revision of this handbook**, which said "there is no API gateway." An
> Nginx reverse proxy now fronts every service in production (see
> [Chapter 1 §1.2](01-project-overview.md#12-system-architecture)) — this materially simplifies
> production config down to **one** base URL, while local development can still use either the gateway
> or direct per-service ports.

**Production**: one base URL, since Nginx (ports 80/443) routes by path prefix to the right service
with zero path rewriting:
```
NEXT_PUBLIC_API_URL=https://api.sendlo.com
```
Build every request as `{NEXT_PUBLIC_API_URL}/api/v1/auth/...`, `{NEXT_PUBLIC_API_URL}/api/v1/plans`,
etc. — the path is identical to calling each service directly, only the host changes. See
[Chapter 8](08-api-layer.md) for how the `api/*.ts` files should reference this single base.

**Local development**: two equally valid options (`docker-compose.override.yml`, auto-loaded by plain
`docker compose up`, keeps both available side by side):

- **Option A — through the local Nginx gateway** (closest to how production actually behaves):
  ```
  NEXT_PUBLIC_API_URL=http://localhost
  ```
- **Option B — direct per-service ports** (skips the proxy entirely, one variable per service — this
  was this handbook's original, now-superseded, default):

  | Service | Direct dev port |
  |---|---|
  | `auth-service` | `http://localhost:8015/api/v1` |
  | `instagram-service` | `http://localhost:8016/api/v1` |
  | `automation-service` | `http://localhost:8017/api/v1` |
  | `payment-service` | `http://localhost:8019/api/v1` |
  | `webhook-service` | `http://localhost:8018/api/v1` — never called by frontend under either option |

  ```
  NEXT_PUBLIC_AUTH_API_URL=http://localhost:8015/api/v1
  NEXT_PUBLIC_INSTAGRAM_API_URL=http://localhost:8016/api/v1
  NEXT_PUBLIC_AUTOMATION_API_URL=http://localhost:8017/api/v1
  NEXT_PUBLIC_PAYMENT_API_URL=http://localhost:8019/api/v1
  ```

If your `api/` layer (Chapter 8) is built around a single `env.apiBaseUrl` (recommended, matches how
production actually works) rather than one variable per service, Option A requires zero code branching
between environments — only the value of one variable changes between dev and prod. Option B requires
your `env.ts` to expose four separate base URLs and is only worth it if your team specifically wants to
run services independently without Nginx during development.

## 3.2 Example `.env` — Next.js

```bash
# .env.local (development) — Option A, through the local Nginx gateway (recommended, matches prod)
NEXT_PUBLIC_API_URL=http://localhost

# Google Sign-In — MUST be a "Web application" OAuth client (server-side code exchange happens
# in auth-service, not client-side), and MUST match the GOOGLE_CLIENT_ID the backend is configured with.
NEXT_PUBLIC_GOOGLE_CLIENT_ID=<google-oauth-web-client-id>
NEXT_PUBLIC_GOOGLE_REDIRECT_URI=http://localhost:3000/auth/google/callback

# Instagram/Meta OAuth — the frontend never needs a Meta app id/secret; instagram-service builds
# the authorization URL server-side. Only the callback page path is a frontend concern, and it must
# match instagram-service's own META_REDIRECT_URI configuration exactly.
NEXT_PUBLIC_INSTAGRAM_OAUTH_CALLBACK_PATH=/instagram/callback

# Razorpay Checkout.js — this is NOT a secret (equivalent to a Stripe "publishable key"); it's also
# returned by the backend itself on every checkout response as `razorpay_key_id`, so this env var is
# a convenience for initializing the SDK early, not the only place it's obtainable. NEVER put
# RAZORPAY_KEY_SECRET or RAZORPAY_WEBHOOK_SECRET in any frontend config — those are backend-only.
NEXT_PUBLIC_RAZORPAY_KEY_ID=<razorpay-key-id>
```

```bash
# .env.production
NEXT_PUBLIC_API_URL=https://api.sendlo.com
NEXT_PUBLIC_GOOGLE_CLIENT_ID=<production-google-oauth-web-client-id>
NEXT_PUBLIC_GOOGLE_REDIRECT_URI=https://app.sendlo.com/auth/google/callback
NEXT_PUBLIC_INSTAGRAM_OAUTH_CALLBACK_PATH=/instagram/callback
NEXT_PUBLIC_RAZORPAY_KEY_ID=<production-razorpay-key-id>
```

> If your team prefers Option B (direct per-service ports, no gateway in dev), replace
> `NEXT_PUBLIC_API_URL` with the four `NEXT_PUBLIC_{AUTH,INSTAGRAM,AUTOMATION,PAYMENT}_API_URL`
> variables from §3.1 instead — both are valid, pick one and keep `config/env.ts` (§3.4) consistent
> with it.

## 3.3 Example `.env` — Expo

Expo env vars must be prefixed `EXPO_PUBLIC_` to be inlined into the client bundle (Expo SDK 49+):

```bash
# .env (development, pointed at a LAN IP so a physical device can reach your machine — "localhost"
# on a physical device resolves to the device itself, not your dev machine). Port 80 is the local
# Nginx gateway; omit the port entirely if Nginx is on its default.
EXPO_PUBLIC_API_URL=http://192.168.1.50

# Google Sign-In on Expo — the CLIENT_ID is still the same backend-registered "Web application"
# client id (server-side code exchange, same as web); the app additionally uses PKCE
# (see Chapter 15 §15.2). auth.expo.io is deprecated — REDIRECT_URI should be an HTTPS App
# Link/Universal Link your domain owns, not the proxy and not a bare custom scheme. Verify the
# exact value against current Expo/Google docs before setting this for real.
EXPO_PUBLIC_GOOGLE_CLIENT_ID=<google-oauth-web-client-id>
EXPO_PUBLIC_GOOGLE_REDIRECT_URI=<https-app-link-or-universal-link, see Chapter 15 §15.2>

# Instagram OAuth callback — a deep link scheme registered in app.json, not an HTTP path
EXPO_PUBLIC_INSTAGRAM_OAUTH_REDIRECT_SCHEME=sendlo://instagram/callback

# Razorpay — use react-native-razorpay (a native checkout SDK) on mobile rather than the web
# Checkout.js widget; see Chapter 15 for the mobile-specific checkout flow. Same non-secret key id.
EXPO_PUBLIC_RAZORPAY_KEY_ID=<razorpay-key-id>
```

```bash
# .env.production
EXPO_PUBLIC_API_URL=https://api.sendlo.com
EXPO_PUBLIC_GOOGLE_CLIENT_ID=<production-google-oauth-web-client-id>
EXPO_PUBLIC_GOOGLE_REDIRECT_URI=<https-app-link-or-universal-link, see Chapter 15 §15.2>
EXPO_PUBLIC_INSTAGRAM_OAUTH_REDIRECT_SCHEME=sendlo://instagram/callback
EXPO_PUBLIC_RAZORPAY_KEY_ID=<production-razorpay-key-id>
```

## 3.4 Config module — fail fast on missing env vars

Both platforms should read env vars through one validated module, never `process.env.X` scattered
through the codebase:

```ts
// config/env.ts — Option A (single gateway base URL, recommended)
function required(name: string, value: string | undefined): string {
  if (!value) throw new Error(`Missing required environment variable: ${name}`);
  return value;
}

export const env = {
  apiBaseUrl: required("API_URL", process.env.NEXT_PUBLIC_API_URL ?? process.env.EXPO_PUBLIC_API_URL),
  googleClientId: required("GOOGLE_CLIENT_ID", process.env.NEXT_PUBLIC_GOOGLE_CLIENT_ID ?? process.env.EXPO_PUBLIC_GOOGLE_CLIENT_ID),
  googleRedirectUri: required("GOOGLE_REDIRECT_URI", process.env.NEXT_PUBLIC_GOOGLE_REDIRECT_URI ?? process.env.EXPO_PUBLIC_GOOGLE_REDIRECT_URI),
  razorpayKeyId: required("RAZORPAY_KEY_ID", process.env.NEXT_PUBLIC_RAZORPAY_KEY_ID ?? process.env.EXPO_PUBLIC_RAZORPAY_KEY_ID),
};

// Every service's routes share the one base URL and the existing /api/v1 path prefix — see
// Chapter 1 §1.2 for the Nginx routing table. api/auth.ts, api/instagram.ts, api/automation.ts,
// and api/payment.ts (Chapter 8) all build off `env.apiBaseUrl + "/api/v1/..."`, not five separate
// base-URL constants.
```

```ts
// config/env.ts — Option B (direct per-service ports, no local gateway)
export const env = {
  authApiUrl: required("AUTH_API_URL", process.env.NEXT_PUBLIC_AUTH_API_URL ?? process.env.EXPO_PUBLIC_AUTH_API_URL),
  instagramApiUrl: required("INSTAGRAM_API_URL", process.env.NEXT_PUBLIC_INSTAGRAM_API_URL ?? process.env.EXPO_PUBLIC_INSTAGRAM_API_URL),
  automationApiUrl: required("AUTOMATION_API_URL", process.env.NEXT_PUBLIC_AUTOMATION_API_URL ?? process.env.EXPO_PUBLIC_AUTOMATION_API_URL),
  paymentApiUrl: required("PAYMENT_API_URL", process.env.NEXT_PUBLIC_PAYMENT_API_URL ?? process.env.EXPO_PUBLIC_PAYMENT_API_URL),
  googleClientId: required("GOOGLE_CLIENT_ID", process.env.NEXT_PUBLIC_GOOGLE_CLIENT_ID ?? process.env.EXPO_PUBLIC_GOOGLE_CLIENT_ID),
  googleRedirectUri: required("GOOGLE_REDIRECT_URI", process.env.NEXT_PUBLIC_GOOGLE_REDIRECT_URI ?? process.env.EXPO_PUBLIC_GOOGLE_REDIRECT_URI),
  razorpayKeyId: required("RAZORPAY_KEY_ID", process.env.NEXT_PUBLIC_RAZORPAY_KEY_ID ?? process.env.EXPO_PUBLIC_RAZORPAY_KEY_ID),
};
```

Failing fast at import time (rather than surfacing a confusing runtime `fetch` to `undefined/api/v1/...`)
turns a misconfigured build into an immediate, loud startup error instead of a support ticket.

## 3.5 CORS note (web only)

`auth-service`, `instagram-service`, and `automation-service` each read a `CORS_ORIGINS` list from their
own backend `.env` (default `["*"]` in development). **Whoever deploys each backend service must add
every frontend origin** (including preview-deployment URLs, e.g. a Vercel preview subdomain) to that
list, or requests from the browser will fail CORS preflight with no useful error surfaced to your app
beyond a generic network failure. This is a backend deployment concern, but it's the single most common
"why is my staging frontend build unable to reach the API" issue — flag it early with whoever manages
each service's environment.

## 3.6 What is NOT configured via environment variables (because it doesn't exist)

- No storage/CDN base URL — there is no object storage (MinIO/S3) integration in this backend.
- No WebSocket/SSE URL — no realtime channel exists.
- No feature-flag service URL/key — the backend's only "feature flags" are its own internal `.env`
  toggles (e.g. `REQUIRE_INSTAGRAM_CONNECTION`); your frontend learns their *effect* at runtime through
  the capability-gate error codes (see [Chapter 4](04-authentication-guide.md#capability-gates)), not
  by reading a flag itself.
- No **third-party** analytics/tracking SDK key (Mixpanel/Amplitude/GA-style) tied to a Sendlo backend
  service — if you add one of those, it's a frontend-only concern, unconnected to any backend endpoint.
  This is distinct from Sendlo's own first-party `analytics-service`, which **does** exist and needs no
  separate SDK key — it's called with the same `Authorization: Bearer <access_token>` and base URL every
  other service uses (see [Chapter 5](05-api-integration-guide.md#analytics-service) and
  [the analytics-service reference](../frontend-integration/09-analytics-service.md)); there is no
  `ANALYTICS_SDK_KEY`-style env var to configure.
