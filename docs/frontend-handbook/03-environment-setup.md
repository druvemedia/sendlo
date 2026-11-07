# 3. Environment Setup

## 3.1 What the frontend needs to know

> **Corrected from an earlier revision of this handbook**, which said "there is no API gateway." An
> Nginx reverse proxy now fronts every service in production (see
> [Chapter 1 §1.2](01-project-overview.md#12-system-architecture)) — this materially simplifies
> production config down to **one** base URL, while local development can still use either the gateway
> or direct per-service ports.

**Production**: one base URL, since Nginx routes by path prefix to the right service with zero path
rewriting (TLS is terminated in front of the Nginx container by the hosting panel — see
`infra/nginx/conf.d/sendlo.conf`):
```
NEXT_PUBLIC_API_URL=https://api.sendlo.app
```

> **Corrected 2026-10-03.** Earlier revisions said `https://api.sendlo.com`. That host does **not**
> serve the API (live check 2026-10-03: no HTTP response). `https://api.sendlo.app` was verified live
> the same day: `GET /auth/health` returned `200` with `"environment":"production"`, and an
> unauthenticated `GET /api/v1/auth/me` returned the standard `401` envelope. The web app origin
> `https://app.sendlo.app` also answered `200`; `app.sendlo.com` did not. If your build still points
> at a `*.sendlo.com` host, it is wrong.
Build every request as `{NEXT_PUBLIC_API_URL}/api/v1/auth/...`, `{NEXT_PUBLIC_API_URL}/api/v1/plans`,
etc. — the path is identical to calling each service directly, only the host changes. See
[Chapter 8](08-api-layer.md) for how the `api/*.ts` files should reference this single base.

**Local development**: two equally valid options (`docker-compose.dev.yml`, enabled by `COMPOSE_FILE` in the root `.env` (see `.env.example`) for plain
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
NEXT_PUBLIC_API_URL=https://api.sendlo.app
NEXT_PUBLIC_GOOGLE_CLIENT_ID=<production-google-oauth-web-client-id>
# Must exactly match a redirect URI registered on the Google OAuth client — confirm the
# registered value in Google Cloud Console; the path below is the handbook's convention.
NEXT_PUBLIC_GOOGLE_REDIRECT_URI=https://app.sendlo.app/auth/google/callback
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

**Which host reaches your local backend** (added 2026-10-12). Nginx is published on host port
`${NGINX_HTTP_PORT:-8010}` (`docker-compose.yml`). The root `.env.example` that the backend README tells you
to copy sets `NGINX_HTTP_PORT=80`, so the gateway is on port 80 with the documented setup, and on `8010` if
no root `.env` sets the variable. Ask whoever runs the backend which one applies. `<port>` below is that
value; omit `:<port>` when it's 80.

| Where the app runs | Base URL to use for the local gateway |
|---|---|
| iOS Simulator | `http://localhost:<port>` (the simulator shares the Mac's network) |
| Android Emulator (AVD) | `http://10.0.2.2:<port>` (`10.0.2.2` is the emulator's alias for the host machine; `localhost` is the emulator itself) |
| Physical device on the same Wi-Fi | `http://<your-machine-LAN-IP>:<port>`, and allow the port through the host firewall |

These are local-dev URLs over plain HTTP. Android blocks cleartext HTTP by default and iOS App Transport
Security blocks it too, so a development build needs the platform exception (Expo config plugin / dev
client settings); confirm against your Expo SDK's docs. Never ship that exception in a release build, and
never point a release build at anything but `https://api.sendlo.app`. OAuth flows that redirect through
the backend (Instagram, GMB) also need the backend's own redirect URIs configured for the host you use;
Google and Meta will not redirect to `10.0.2.2` or a LAN IP unless that exact URI is registered.

```bash
# .env.production  (host verified live 2026-10-03 — see §3.1)
EXPO_PUBLIC_API_URL=https://api.sendlo.app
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

- No separate storage/CDN base URL — MinIO exists (avatars, Review business images, GMB thumbnails) but
  its objects are served through the same API host (`/avatars/…`, `/business-images/…`,
  `/gmb-post-images/thumbnails/…`). Always use the image URLs exactly as the API returns them.
- No separate WebSocket host — the one realtime channel (WhatsApp inbox) is
  `wss://<API host>/api/v1/whatsapp/realtime/stream`, derived from the API base URL
  ([integration ch12](../frontend-integration/12-whatsapp-service.md#realtime)).
- No feature-flag service URL/key — the backend's only "feature flags" are its own internal `.env`
  toggles (e.g. `REQUIRE_INSTAGRAM_CONNECTION`); your frontend learns their *effect* at runtime through
  the capability-gate error codes (see [Chapter 4](04-authentication-guide.md#411-capability-gates)), not
  by reading a flag itself.
- No **third-party** analytics/tracking SDK key (Mixpanel/Amplitude/GA-style) tied to a Sendlo backend
  service — if you add one of those, it's a frontend-only concern, unconnected to any backend endpoint.
  This is distinct from Sendlo's own first-party `analytics-service`, which **does** exist and needs no
  separate SDK key — it's called with the same `Authorization: Bearer <access_token>` and base URL every
  other service uses (see [Chapter 5](05-api-integration-guide.md#analytics-service) and
  [the analytics-service reference](../frontend-integration/09-analytics-service.md)); there is no
  `ANALYTICS_SDK_KEY`-style env var to configure.
