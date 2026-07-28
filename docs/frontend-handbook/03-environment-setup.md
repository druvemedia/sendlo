# 3. Environment Setup

## 3.1 What the frontend needs to know

There is **no API gateway** — your app must be configured with **three separate base URLs**, one per
service it calls. `webhook-service` is never called by a client app and needs no frontend configuration
at all.

| Service | Dev (docker-compose default) | Staging / Production |
|---|---|---|
| `auth-service` | `http://localhost:8015/api/v1` | `https://auth.sendlo.com/api/v1` *(replace with your real deployed hostnames — none are hardcoded anywhere in this handbook)* |
| `instagram-service` | `http://localhost:8016/api/v1` | `https://instagram.sendlo.com/api/v1` |
| `automation-service` | `http://localhost:8017/api/v1` | `https://automation.sendlo.com/api/v1` |

> If your infrastructure later adds a gateway/reverse proxy that fronts all three under one hostname,
> update these three variables to point at the gateway's routed paths — no other frontend code should
> need to change, since every call already goes through the `api/` layer in [Chapter 8](08-api-layer.md).

## 3.2 Example `.env` — Next.js

```bash
# .env.local (development)
NEXT_PUBLIC_AUTH_API_URL=http://localhost:8015/api/v1
NEXT_PUBLIC_INSTAGRAM_API_URL=http://localhost:8016/api/v1
NEXT_PUBLIC_AUTOMATION_API_URL=http://localhost:8017/api/v1

# Google Sign-In — MUST be a "Web application" OAuth client (server-side code exchange happens
# in auth-service, not client-side), and MUST match the GOOGLE_CLIENT_ID the backend is configured with.
NEXT_PUBLIC_GOOGLE_CLIENT_ID=<google-oauth-web-client-id>
NEXT_PUBLIC_GOOGLE_REDIRECT_URI=http://localhost:3000/auth/google/callback

# Instagram/Meta OAuth — the frontend never needs a Meta app id/secret; instagram-service builds
# the authorization URL server-side. Only the callback page path is a frontend concern, and it must
# match instagram-service's own META_REDIRECT_URI configuration exactly.
NEXT_PUBLIC_INSTAGRAM_OAUTH_CALLBACK_PATH=/instagram/callback
```

```bash
# .env.production
NEXT_PUBLIC_AUTH_API_URL=https://auth.sendlo.com/api/v1
NEXT_PUBLIC_INSTAGRAM_API_URL=https://instagram.sendlo.com/api/v1
NEXT_PUBLIC_AUTOMATION_API_URL=https://automation.sendlo.com/api/v1
NEXT_PUBLIC_GOOGLE_CLIENT_ID=<production-google-oauth-web-client-id>
NEXT_PUBLIC_GOOGLE_REDIRECT_URI=https://app.sendlo.com/auth/google/callback
NEXT_PUBLIC_INSTAGRAM_OAUTH_CALLBACK_PATH=/instagram/callback
```

## 3.3 Example `.env` — Expo

Expo env vars must be prefixed `EXPO_PUBLIC_` to be inlined into the client bundle (Expo SDK 49+):

```bash
# .env (development, pointed at a LAN IP so a physical device can reach your machine — "localhost"
# on a physical device resolves to the device itself, not your dev machine)
EXPO_PUBLIC_AUTH_API_URL=http://192.168.1.50:8015/api/v1
EXPO_PUBLIC_INSTAGRAM_API_URL=http://192.168.1.50:8016/api/v1
EXPO_PUBLIC_AUTOMATION_API_URL=http://192.168.1.50:8017/api/v1

# Google Sign-In on Expo uses expo-auth-session's proxy or a native config — the CLIENT_ID is still
# the same backend-registered "Web application" client id (server-side code exchange, same as web).
EXPO_PUBLIC_GOOGLE_CLIENT_ID=<google-oauth-web-client-id>
EXPO_PUBLIC_GOOGLE_REDIRECT_URI=https://auth.expo.io/@your-org/sendlo-mobile

# Instagram OAuth callback — a deep link scheme registered in app.json, not an HTTP path
EXPO_PUBLIC_INSTAGRAM_OAUTH_REDIRECT_SCHEME=sendlo://instagram/callback
```

```bash
# .env.production
EXPO_PUBLIC_AUTH_API_URL=https://auth.sendlo.com/api/v1
EXPO_PUBLIC_INSTAGRAM_API_URL=https://instagram.sendlo.com/api/v1
EXPO_PUBLIC_AUTOMATION_API_URL=https://automation.sendlo.com/api/v1
EXPO_PUBLIC_GOOGLE_CLIENT_ID=<production-google-oauth-web-client-id>
EXPO_PUBLIC_GOOGLE_REDIRECT_URI=https://auth.expo.io/@your-org/sendlo-mobile
EXPO_PUBLIC_INSTAGRAM_OAUTH_REDIRECT_SCHEME=sendlo://instagram/callback
```

## 3.4 Config module — fail fast on missing env vars

Both platforms should read env vars through one validated module, never `process.env.X` scattered
through the codebase:

```ts
// config/env.ts
function required(name: string, value: string | undefined): string {
  if (!value) throw new Error(`Missing required environment variable: ${name}`);
  return value;
}

export const env = {
  authApiUrl: required("AUTH_API_URL", process.env.NEXT_PUBLIC_AUTH_API_URL ?? process.env.EXPO_PUBLIC_AUTH_API_URL),
  instagramApiUrl: required("INSTAGRAM_API_URL", process.env.NEXT_PUBLIC_INSTAGRAM_API_URL ?? process.env.EXPO_PUBLIC_INSTAGRAM_API_URL),
  automationApiUrl: required("AUTOMATION_API_URL", process.env.NEXT_PUBLIC_AUTOMATION_API_URL ?? process.env.EXPO_PUBLIC_AUTOMATION_API_URL),
  googleClientId: required("GOOGLE_CLIENT_ID", process.env.NEXT_PUBLIC_GOOGLE_CLIENT_ID ?? process.env.EXPO_PUBLIC_GOOGLE_CLIENT_ID),
  googleRedirectUri: required("GOOGLE_REDIRECT_URI", process.env.NEXT_PUBLIC_GOOGLE_REDIRECT_URI ?? process.env.EXPO_PUBLIC_GOOGLE_REDIRECT_URI),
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
- No analytics/tracking SDK key tied to a Sendlo backend service — any analytics you add is a
  frontend-only concern, unconnected to any backend endpoint.
