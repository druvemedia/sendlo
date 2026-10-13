# 15. Mobile Integration (Expo)

## 15.1 Secure Storage

Refresh tokens (and, optionally, access tokens) must go in `expo-secure-store`, never
`AsyncStorage`/plain storage — the refresh token is a long-lived (30-day) bearer credential.

```ts
// services/secureTokenStorage.ts (Expo)
import * as SecureStore from "expo-secure-store";

const REFRESH_KEY = "sendlo.refreshToken";

export const secureTokenStorage = {
  async getRefreshToken() { return SecureStore.getItemAsync(REFRESH_KEY); },
  async setRefreshToken(token: string) { await SecureStore.setItemAsync(REFRESH_KEY, token); },
  async clear() { await SecureStore.deleteItemAsync(REFRESH_KEY); },
};
```

Wire this into `AuthProvider` on boot (read → hydrate `authStore` → attempt silent refresh) and into
`authStore.setTokens`/`clear` (persist on every token update, delete on logout) — see
[Chapter 7 §7.7](07-state-management.md#77-persistent-storage--what-gets-persisted-what-doesnt).

## 15.2 Google Login (Expo) — PKCE

Because auth-service uses the **authorization-code flow** (see
[Chapter 4 §4.4](04-authentication-guide.md#44-google-sign-in)), Expo apps should use
`expo-auth-session`'s **authorization code** grant (not the implicit/id-token-only grant), with the
**same "Web application" Google OAuth client id** the backend is configured with — plus **PKCE**,
which `AuthRequest`/`useAuthRequest` generates automatically for `ResponseType.Code` (`usePKCE`
defaults to `true`; verify against the installed `expo-auth-session` version, since PKCE defaults have
shifted across major versions):

```ts
import * as AuthSession from "expo-auth-session";
import * as WebBrowser from "expo-web-browser";

WebBrowser.maybeCompleteAuthSession();

const discovery = { authorizationEndpoint: "https://accounts.google.com/o/oauth2/v2/auth" };

function useGoogleAuthRequest() {
  return AuthSession.useAuthRequest(
    {
      clientId: env.googleClientId,
      redirectUri: env.googleRedirectUri, // see redirect URI note below — do not use a bare custom scheme
      scopes: ["openid", "email", "profile"],
      responseType: AuthSession.ResponseType.Code,
      usePKCE: true, // generates request.codeVerifier + a code_challenge sent to Google
    },
    discovery
  );
}

// on result.type === "success":
//   useGoogleCallback().mutate({
//     code: result.params.code,
//     redirect_uri: env.googleRedirectUri,
//     code_verifier: request.codeVerifier, // from the AuthRequest object returned by useAuthRequest
//   })
```

Do **not** attempt to send Google's `id_token` directly to the backend — auth-service's
`/google/callback` expects an authorization **code** (+ optional `code_verifier`) and performs the
token exchange itself server-side with a client secret the mobile app never holds.

### Redirect URI — do not use `auth.expo.io` or a bare custom scheme

The redirect URI must be an **HTTPS** URL (Google's "Web application" client type doesn't accept a
bare custom scheme like `sendlo://...` — those are documented as increasingly restricted on Android
specifically, due to app-impersonation risk) — and Expo's own hosted `auth.expo.io` proxy is
deprecated. The current recommended pattern is an **HTTPS App Link (Android) / Universal Link
(iOS)**: a real HTTPS URL your domain owns, verified via Digital Asset Links (Android) /
`apple-app-site-association` (iOS), that the OS hands directly to the app instead of opening a
browser tab — `expo-auth-session`'s `makeRedirectUri()` supports this when `associatedDomains`
(iOS) / the equivalent Android intent filter is configured in `app.json`. This keeps the redirect
URI HTTPS (satisfying Google's Web-client requirement) without relying on a deprecated proxy or a
scheme Android is moving away from accepting. **Verify this against the current Expo/Google docs at
implementation time** — this is Google Cloud Console + Expo config, not a backend contract, so it can
be finalized independently of anything in this repo.

## 15.2A Sign in with Apple (iOS) — backend ready, flag off

> Added 2026-10-14. Backend only; no mobile implementation exists yet.

auth-service exposes `POST /auth/apple/callback`, `/auth/apple/link` and `/auth/apple/unlink`, all `404`
until `APPLE_SIGN_IN_ENABLED` is turned on server-side. Contract:
[Authentication §4A](../frontend-integration/01-authentication.md#4a-sign-in-with-apple-native-ios) and the
[API reference](../frontend-integration/02-api-reference.md#sign-in-with-apple). Mobile essentials:

- Native flow (`expo-apple-authentication` on iOS; needs `ios.usesAppleSignIn` + a development build).
  The identity token's audience is the bundle ID (`com.druvemedia.mobileapp` today), which must be in the
  server's `APPLE_CLIENT_IDS`; an Expo Go build's audience differs and will be rejected.
- Nonce: generate a raw nonce per attempt, pass `sha256_hex(raw)` (lowercase hex, e.g. `expo-crypto`
  `digestStringAsync(SHA256, raw)`) as the Apple request `nonce`, send the **raw** value as `raw_nonce`.
- Identity tokens are single-use. Never resend the same body; on any failure restart the Apple flow.
  Add `/auth/apple/callback` to the API client's no-refresh paths (it returns `401` for bad credentials).
- `409 ACCOUNT_LINK_REQUIRED` → tell the user to sign in with their existing method, then link Apple from
  security settings (`/auth/apple/link`, which needs `current_password` or a recent login → `403
  REAUTHENTICATION_REQUIRED`). `422 APPLE_EMAIL_REQUIRED` → explain that an email must be shared with Sendlo.
- Treat user cancellation as a no-op. `GET /auth/me` gains `apple_linked`.

## 15.3 Instagram OAuth (Expo)

> **Updated**: `/oauth/connect` now takes `{ platform: "ios" | "android" }` — pass the real platform,
> not `"web"`. The backend completes the entire OAuth exchange server-side and redirects Meta's
> browser straight to `sendlo://instagram/callback?instagram=connected|failed&reason=...` — the app
> never receives or handles an OAuth `code` itself; `openAuthSessionAsync` just needs to recognize the
> return URL and hand the already-final status back to JS. See [Chapter 5](05-api-integration-guide.md#get-oauthcallback)
> for the full outcome table.

```ts
import * as WebBrowser from "expo-web-browser";
import { Platform } from "react-native";

async function connectInstagram() {
  const platform = Platform.OS === "ios" ? "ios" : "android";
  const { authorization_url } = await instagram.connect({ platform });
  const result = await WebBrowser.openAuthSessionAsync(authorization_url, "sendlo://instagram/callback");
  if (result.type === "success" && result.url) {
    const { instagram: status, reason } = parseQueryParams(result.url);
    // navigate to InstagramCallbackScreen with { status, reason } — that screen just calls
    // GET /instagram/status (already polled elsewhere) to render real state, same as the web
    // callback page; it does not call the backend with these params.
  }
}
```

`openAuthSessionAsync` is preferred over a plain in-app `WebView` for OAuth flows — it uses the
platform's system browser context (ASWebAuthenticationSession on iOS, Custom Tabs on Android), which
shares cookies with the user's already-logged-in Instagram/Facebook session and is Meta's/Google's
recommended integration pattern; a fully embedded WebView is more likely to be flagged or to require
the user to re-enter credentials.

## 15.4 Deep Links

`app.json`:
```json
{ "expo": { "scheme": "sendlo" } }
```

The backend redirects two OAuth flows back into the app. Both are backend-configured defaults
(`instagram-service/app/core/config.py`, `gmb-service/app/core/config.py`) — confirm the deployed
values with backend if you change the app scheme:

| Flow | Start | Return deep link (iOS and Android default) | Query params |
|---|---|---|---|
| Instagram connect | `POST /oauth/connect` `{platform: "ios"\|"android"}` | `sendlo://instagram/callback` | `instagram=connected\|failed`, `reason` |
| Google Business (GMB) connect | `POST /gmb/oauth/connect` `{platform: "ios"\|"android"}` | `sendlo://gmb/callback` | `gmb=connected\|failed`, `reason` |

Handle the incoming URL in your root navigation setup:
```ts
import * as Linking from "expo-linking";

function useDeepLinkRouter() {
  useEffect(() => {
    const sub = Linking.addEventListener("url", ({ url }) => {
      const { path, queryParams } = Linking.parse(url);
      if (path === "instagram/callback") {
        router.push({ pathname: "/instagram-callback", params: queryParams });
      } else if (path === "gmb/callback") {
        router.push({ pathname: "/gmb-callback", params: queryParams });
      }
    });
    return () => sub.remove();
  }, []);
}
```

**GMB callback handling requirements** (same model as Instagram, §15.3):
- Open the `authorization_url` from `POST /gmb/oauth/connect` with
  `WebBrowser.openAuthSessionAsync(authorization_url, "sendlo://gmb/callback")`, not an embedded WebView.
- The backend finishes the Google code exchange itself (`GET /gmb/oauth/callback` is Google's redirect
  target and is never called by the app). The deep link only carries the final outcome.
- Treat `gmb`/`reason` as display hints only. After any return, including a cancelled browser session,
  call `GET /gmb/accounts` and render what the server says. The full outcome/`reason` table is in
  [`GMB_FRONTEND_INTEGRATION.md` §3](../GMB_FRONTEND_INTEGRATION.md#3-authentication).
- See [integration ch14](../frontend-integration/14-gmb.md) for the rest of the mobile GMB flow.

## 15.5 Token Storage summary (mobile)

| Token | Storage | Notes |
|---|---|---|
| Refresh token | `expo-secure-store` | Required — never plain storage |
| Access token | `expo-secure-store` (recommended) or in-memory only | Short-lived; in-memory-only is acceptable but means a cold app relaunch always does one refresh round-trip before the first authenticated call |
| `registration_id` | In-memory Zustand only (`registrationStore`) | Never persisted — see [Chapter 7 §7.3](07-state-management.md#73-registration-store) |

## 15.6 Offline behavior

> **Corrected 2026-10-03.** An earlier revision said "no client-supplied idempotency keys on any write
> endpoint." That was wrong. Two write endpoints take a client idempotency key, and a few others are
> idempotent by design:

| Endpoint | Mechanism | Behaviour on retry |
|---|---|---|
| `POST /whatsapp/conversations/{id}/messages` | **Required** body field `idempotency_key` (1–255 chars), enforced by a DB unique constraint on `(user, key)` | Same key + same conversation + same text → returns the **existing** send (`201`, current status). Same key with a different conversation or text → `409`. See [integration ch12](../frontend-integration/12-whatsapp-service.md#idempotency). |
| `POST /checkout/order` | Optional `Idempotency-Key` **header**; if omitted the server uses `auto:{plan_id}`; cached for 24 h (`CHECKOUT_IDEMPOTENCY_TTL_SECONDS`) | Same key → same checkout, no second order. See [integration ch8](../frontend-integration/08-payment-service.md). |
| `POST /gmb/reviews/{id}/reply` | Server-side: returns the existing reply if one exists | Safe to repeat; use `/reply/regenerate` to force a new draft |
| Public collector terminal steps (`/r/{token}/feedback`, `/words`, `/review`) | Server-owned session state machine | Replays return `already_*: true` (web customer flow only) |

Every other write endpoint has **no** idempotency key. On mobile specifically:

- **Never auto-replay a non-idempotent mutation** after a timeout, `504`, or offline period. Re-read the
  resource first (see [integration ch14](../frontend-integration/14-gmb.md#synchronous-ai-generation-and-timeouts)
  for the GMB generation case).
- For a WhatsApp reply, generate the `idempotency_key` (e.g. a UUID v4) **once, when the user taps
  Send**, persist it with the pending bubble, and reuse that same key for every retry of that message.
  A new key means a new, possibly duplicate, message.
- There is still **no offline mutation queue** contract. The guidance below stands for everything else:
- Use `@react-native-community/netinfo` to detect connectivity and show a persistent banner rather than
  letting every query fail individually.
- Do **not** queue automation create/update/delete mutations for later replay while offline — a replayed
  create after connectivity returns risks a `409` duplicate-keyword conflict the user won't understand
  out of context. Simply block the action with a "you're offline" message instead.
- `GET` queries can safely serve stale cache while offline (React Query's default behavior) — just badge
  the UI as "showing cached data" if you want to be explicit.

### WhatsApp realtime on mobile

The WhatsApp inbox WebSocket (`/api/v1/whatsapp/realtime/stream`) needs a fresh single-use ticket for
every connection. On iOS and Android, assume the OS drops the socket when the app is backgrounded:
- On `background`, close the socket yourself.
- On `active`, mint a new ticket, reconnect, then re-fetch the open conversation and the conversation
  list from REST. Events missed while disconnected are **not** replayed.
Full contract: [integration ch12 §Realtime](../frontend-integration/12-whatsapp-service.md#realtime).

## 15.7 Background / Resume behavior

On `AppState` transitioning `background → active`:
1. Re-run the proactive `ensureFreshAccessToken()` check (the access token may have expired while
   backgrounded).
2. Invalidate `qk.sessions` and `qk.instagramStatus` (both are `staleTime: 0` already, so a refetch on
   next read is automatic — but proactively triggering it on resume gives a snappier UI for anyone
   returning to the Sessions or Instagram-connect screen).
3. Do **not** re-run the entire capability-gate navigation logic unconditionally on every resume — only
   re-check it if the user is currently on a capability-gated screen, to avoid an unexpected redirect
   away from an unrelated screen the user was already using.

```ts
useEffect(() => {
  const sub = AppState.addEventListener("change", (state) => {
    if (state === "active") {
      ensureFreshAccessToken().catch(() => {/* handled inside — hard logout on failure */});
      queryClient.invalidateQueries({ queryKey: qk.sessions });
      queryClient.invalidateQueries({ queryKey: qk.instagramStatus });
    }
  });
  return () => sub.remove();
}, []);
```

## 15.8 Analytics & Event Tracking (Expo)

> Full API contract: [Chapter 5](05-api-integration-guide.md#analytics-service) and
> [`docs/frontend-integration/09-analytics-service.md`](../frontend-integration/09-analytics-service.md).

Fetching analytics for the dashboard screen is a normal authenticated `GET`, same pattern as every other
React Query hook in this handbook — no mobile-specific behavior there. What's mobile-specific is
**sending** client-side product events via `POST /analytics/events`.

Route every call through one shared helper rather than scattering raw `fetch`/`apiClient.post` calls
across screens — this is what keeps `platform` and the allowlist enforcement in one place:

```ts
// lib/analytics.ts
import { apiClient } from "./apiClient"; // your Chapter 8 API layer

type ClientEventName =
  | "screen_view" | "feature_opened" | "button_clicked"
  | "onboarding_started" | "onboarding_completed" | "settings_changed"
  | "checkout_started" | "analytics_page_opened" | "filter_used";

export function trackEvent(eventName: ClientEventName, properties: Record<string, unknown> = {}) {
  // Fire-and-forget — never await this in a tap handler or block navigation on it.
  apiClient
    .post("/analytics/events", {
      events: [{ event_name: eventName, platform: Platform.OS === "ios" ? "ios" : "android", properties }],
    })
    .catch(() => {}); // see below — failures are intentionally swallowed
}
```

- **`platform` must be exactly `"ios"` or `"android"`** on mobile — never `"web"`, and there is no
  fourth value for a future platform (a `Platform.OS === "windows"` build, say) to fall back to today;
  confirm with backend before shipping any platform your build target isn't one of these two.
- **Fire-and-forget, always.** This endpoint's data is explicitly non-business-critical (see Chapter 9)
  — never `await` a `trackEvent` call before navigating, never block a button's primary action on it, and
  swallow failures silently (a failed analytics call must never surface an error toast to the user).
- **No offline queue.** This backend has no offline-mutation support anywhere (§15.6) and
  `POST /analytics/events` is no exception — there is no client-supplied idempotency key for this
  endpoint at all (unlike payment-service's checkout). If the device is offline when `trackEvent` fires,
  the event is simply lost; do not build a persistent local queue/retry-on-reconnect for this data, it
  isn't worth the complexity for a non-critical usage log.
- **Only the nine allowlisted `event_name` values are accepted** (see Chapter 9) — an unrecognized name
  fails the whole request with `422`. Keep `ClientEventName` as a union type (as above), not a bare
  `string`, so a typo'd event name is a compile-time error, not a silent `422` discovered in QA.
- **Never send a business-critical signal through this helper.** `messages_sent`, automation counts, and
  revenue are derived exclusively from backend domain events; `trackEvent("button_clicked", { button:
  "send_dm" })` does not and will never make a DM count appear on the analytics dashboard.

## 15.9 Push notifications: which token to register

> Added 2026-10-12 (SENDLO-BACKEND-DOC-AUDIT-1). Verified against
> `notification-service/app/providers/apns.py`, `fcm_android.py` and `app/schemas/device_token.py`.

The backend talks to **APNs directly for iOS** and to **FCM HTTP v1 for Android**. It does not use the
Expo push service, and it does not route iOS through FCM. Register the **native** token for each platform:

| Platform | `platform` | `credential` | Where the Expo app gets it |
|---|---|---|---|
| iOS | `"IOS"` | `{ "device_token": "<APNs device token, hex>" }` | `Notifications.getDevicePushTokenAsync()` (`expo-notifications`) → `data` when `type === "ios"` |
| Android | `"ANDROID"` | `{ "registration_token": "<FCM registration token>" }` | `Notifications.getDevicePushTokenAsync()` → `data` when `type === "android"` |

Do **not** send:
- an **Expo push token** (`ExponentPushToken[…]` from `getExpoPushTokenAsync()`), or
- an **FCM token obtained on iOS** (for example React Native Firebase `messaging().getToken()` on iOS).

The server stores `credential` as an opaque JSON object without validating its contents, so a wrong token
type is accepted at registration (`200`). It only fails at send time, when APNs rejects it and the server
marks the device `is_valid=false` with no signal back to the app.

Firebase still has a supporting role on mobile (FCM transport on Android, Crashlytics, Analytics, Remote
Config). Sendlo Auth stays the only primary sign-in; there is no Firebase Auth integration in the backend.

Other rules:
- `APNS_USE_SANDBOX` (server, default `true`) selects `api.sandbox.push.apple.com`. TestFlight and App
  Store builds produce production-environment tokens, so the server must run with `false` for them. A
  sandbox/production mismatch also fails silently at send time. Agree the value with backend per
  environment.
- Re-register on every launch/foreground: it's an upsert keyed on `(user, device_id)`.
- **On logout, call `DELETE /notifications/device-tokens/{id}` before `POST /auth/logout`.** The delete
  needs a valid access token, and auth-service's logout does not touch device tokens. Skipping this keeps
  sending the previous user's notifications to the device.
- Push delivery is **not live in any environment** yet (no APNs/FCM credentials provisioned; see
  [integration ch11](../frontend-integration/11-notification-service.md)). Registration works now.

## 15.10 Session lifetime and what "logged out" means server-side

> Added 2026-10-12. Verified against `auth-service/app/services/auth_service.py` and
> `shared-lib/sendlo_shared/security/dependencies.py`.

Access tokens are **stateless**. Every service checks only the signature, expiry, `iss`, `aud` and
`type` claims; none looks up the session row. The refresh token is the only thing tied to a server-side
session. Consequences for the app:

| Server event | Refresh token | Access tokens already issued |
|---|---|---|
| `POST /auth/logout` (this device) | Revoked | **Stay valid until `exp`** (default 15 min) |
| `POST /auth/sessions/revoke-all` | All revoked, including this device | Stay valid until `exp` on every device |
| `POST /auth/password/reset` | All revoked | Stay valid until `exp` |
| `POST /auth/password/change` | All except the current session revoked | Stay valid until `exp` |
| Account suspended or deleted by an admin | Next `/auth/refresh` → `401` (`Account is no longer active`) | Stay valid until `exp` on services that don't load the user. auth-service's own `/auth/me` returns `401` (`Account no longer exists`) for a deleted user. |
| Refresh-token reuse detected | Session revoked | Stay valid until `exp` |

What to do in the app:
- Treat logout as **client-side first**: delete both tokens from `expo-secure-store` and clear caches, then
  call `/auth/logout`, best effort, while the access token is still valid.
- Don't treat a successful `revoke-all` on device A as an instant kick on device B. B is signed out at its
  next refresh, up to `expires_in` seconds later.
- A `401` from `/auth/refresh` is terminal for any reason. Hard-logout (§4.9).

## 15.11 Rate limits and `429` on mobile networks

> Added 2026-10-12. See [operations runbook §6.3](../operations/runbook.md#63-client-ip-rate-limits-and-x-forwarded-for).

Every endpoint-level rate limit is keyed on the **client IP**, not the user. Auth limits per IP:
register `5/60s`, login and Google callback `10/60s`, OTP send/resend/forgot/identifier change `10/60s`,
avatar upload `10/3600s`. On top of these, per-identifier limits apply: 10 failed logins per identifier
per 15 min, and per OTP channel and identifier a 60 s resend cooldown, 5 codes per day and 5 wrong attempts
per code. There is also a 20-codes-per-day-per-IP OTP cap.

Many phones on a carrier network share one public IP (CGNAT). They share the per-IP buckets, so a user can
hit `429` without having made many requests. Handle every `429` as "try again shortly": show the
envelope's `message`, back off, and never auto-retry in a tight loop. The response has **no
`Retry-After` header**. Login's own lockout message (`Too many failed login attempts. Try again later.`)
lasts up to 15 minutes.

## 15.12 Account deletion: not available to creators

> Added 2026-10-12.

There is **no creator-facing "delete my account" endpoint**. auth-service exposes none, and the only
deletion paths are Super Admin operations (`DELETE /api/v1/admin/users/{id}` soft-delete,
`POST /api/v1/admin/users/{id}/hard-delete` purge), which a creator app must never call. Apple App Store
Review Guideline 5.1.1(v) requires apps that support account creation to let users start account deletion
in the app, and Google Play has a similar data-deletion requirement. **A store release needs a backend
decision first:** either a new self-service endpoint, or an in-app request flow that a human fulfils. Do
not ship a "Delete account" button that only logs out. Tracked as finding F-03 in the
[coverage audit](../audits/backend-documentation-coverage.md#5-findings).

Sign in with Apple raises the stakes: Apple asks apps offering it to revoke the user's Apple tokens via
its REST API on account deletion. That revocation is already wired into the existing admin hard-delete
step (auth-service `DELETE /internal/users/{id}/purge`, run by admin-service's deletion saga — it fails
and is retryable if Apple can't be reached, and deletes nothing in that case). It is **not** a creator
self-service path; the decision above still blocks an iOS submission.

## 15.13 Backend outages as the app sees them

> Added 2026-10-12. Derived from code; not exercised against a live outage.

- auth-service publishes events inside the request. If RabbitMQ is unavailable, `register/set-password`,
  `login`, `google/callback` and password/identifier changes return `500`. A failed
  `register/set-password` has already consumed the registration session, so a retry returns `404`. Send
  the user back to the start of registration with a "something went wrong, please try again" message,
  not a dead end.
- GMB AI calls can return `504` from the proxy while the work still completes. Re-read before retrying
  ([integration ch14](../frontend-integration/14-gmb.md)).
- `GET /{service}/health` returns `200` even when degraded. Do not use it as an app-side "is the backend
  up" probe; rely on the result of real calls.

## 15.14 Which endpoints the mobile app may call

The authoritative list is [Chapter 23 §1](23-endpoint-index.md#1-creator-endpoints-mobile-and-web): 207
creator routes, including the WhatsApp WebSocket, regenerated from code on 2026-10-12. Never call §2
(`/api/v1/r/*`, which is the web-only customer collector, or the OAuth redirect targets), §3
(`/api/v1/admin/*`), §4 (`/api/v1/internal/*`, `/api/v1/platform-analytics/*`) or §5 (webhooks) from the
app. The 2026-10-12 additions to §1 are the GMB Deep Audit, PDF report, Action Center and recurring-audit
routes. The PDF (`GET /gmb/audits/{id}/report.pdf`) is binary `application/pdf`, not the JSON envelope:
download it to a file (e.g. `expo-file-system`) with the `Authorization` header, then hand it to the OS
share or preview sheet.
