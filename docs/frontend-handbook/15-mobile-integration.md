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

## 15.2 Google Sign-In (Expo) — web works, native pending device test

> Rewritten 2026-10-14 against `main` @ `ab8c4da` (backend) and the mobile repo's current working tree.

Every client sends Google's one-time **authorization code** to `POST /auth/google/callback`; auth-service
redeems it with the Web client secret and returns a normal Sendlo `TokenResponse`. Never send Google's
`id_token` or access token to Sendlo, and never put a client secret in the app.

**Web (react-native-web / browser): implemented.** `expo-auth-session` code flow with PKCE against the
**Web application** client id and an HTTPS redirect URI registered on that client; post `code`,
`redirect_uri` (the exact one used) and `code_verifier`.

**iOS / Android native: backend ready, not verified — do not ship yet.** The supported native path is the Google Sign-In SDK
(`@react-native-google-signin/google-signin`, already a dependency in the mobile repo's working tree):

```ts
GoogleSignin.configure({
  webClientId: GOOGLE_WEB_CLIENT_ID,   // the Web client — its id is the id_token audience the backend checks
  iosClientId: GOOGLE_IOS_CLIENT_ID,   // iOS only
  offlineAccess: true,                 // makes signIn() return a serverAuthCode
  scopes: ["openid", "email", "profile"],
});
const res = await GoogleSignin.signIn();
// POST /auth/google/callback { code: res.data.serverAuthCode, redirect_uri: "", device_id, device_name }
// then GoogleSignin.signOut() — no Google session needs to outlive the exchange
```

A native `serverAuthCode` must be redeemed with an **empty** `redirect_uri`. Since 2026-10-14 auth-service
forwards an explicit `""` to Google unchanged (only an omitted/`null` field falls back to
`GOOGLE_REDIRECT_URI`); before that it substituted the web redirect URI. What is still missing is proof:
keep the native button behind `EXPO_PUBLIC_NATIVE_GOOGLE_SIGN_IN=false` until a development build signs in
on a real iOS and Android device against a backend running this fix, with the production Google Cloud
project's Web, iOS and Android clients.

Client setup needed for native (none of it is backend configuration):
- Google Cloud project that owns the Web client: add an **iOS** OAuth client (bundle id
  `com.sendlo.mobile`) and **Android** OAuth clients for package `com.sendlo.mobile`, one per
  signing-certificate SHA-1 (local debug keystore, EAS build credentials, Play App Signing key).
- iOS: the reversed iOS client id as a URL scheme (the SDK's Expo config plugin), set at prebuild.
- A development build — the SDK is a native module; Expo Go can't load it.
- The app identifier is `com.sendlo.mobile` on both platforms (`ios.bundleIdentifier` and
  `android.package` in `app.json`; updated 2026-10-14, replacing `com.druvemedia.mobileapp`).
  `google-services.json` in the mobile repo is for push and uses the same package; Google Sign-In doesn't
  need it.

**Do not use `expo-auth-session` with a custom-scheme redirect (`sendlo://…`) on native.** The Web client
rejects custom schemes, and an installed-app client would mint codes the backend can't redeem.

## 15.2A Sign in with Apple (iOS) — backend ready, flag off

> Added 2026-10-14. Backend on `main` (`ab8c4da`), **disabled** (`APPLE_SIGN_IN_ENABLED=false`, every
> `/auth/apple/*` route is `404`). No mobile implementation exists yet. Contract:
> [Authentication §4A](../frontend-integration/01-authentication.md#4a-sign-in-with-apple-native-ios),
> [API reference](../frontend-integration/02-api-reference.md#sign-in-with-apple).

**Packages and config (verify with `npx expo install` at implementation time — none is installed today):**
`expo-apple-authentication` (SDK 57 releases exist on npm) and `expo-crypto` (currently only a transitive
dependency — make it direct). In `app.json`: `"ios": { "usesAppleSignIn": true }` and the
`expo-apple-authentication` plugin, then a new development/EAS build so the
`com.apple.developer.applesignin` entitlement is in the provisioning profile. iOS only: don't show the
button on Android or web.

**Apple Developer setup:** App ID `com.sendlo.mobile` with the Sign in with Apple capability, and a Sign in
with Apple key. The backend's `APPLE_CLIENT_IDS` must be exactly `com.sendlo.mobile` — it is the identity
token's audience, so a build with any other bundle ID gets `401 INVALID_APPLE_CREDENTIAL`. The key was
rotated on 2026-10-14 after the previous key (`R4KK9RXS66`) was exposed; `APPLE_KEY_ID` and
`APPLE_PRIVATE_KEY` must come from the new key (see
[security §1](../architecture/09-security-tenancy.md#1-urgent-non-architectural-finding-first)).

**Flow:**

```ts
import * as AppleAuthentication from "expo-apple-authentication";
import * as Crypto from "expo-crypto";

if (!(await AppleAuthentication.isAvailableAsync())) return;      // hide the button

const rawNonce = Crypto.randomUUID() + Crypto.randomUUID();        // fresh per attempt, 16–256 chars
const hashedNonce = await Crypto.digestStringAsync(
  Crypto.CryptoDigestAlgorithm.SHA256, rawNonce);                  // must be lowercase hex
const cred = await AppleAuthentication.signInAsync({
  requestedScopes: [
    AppleAuthentication.AppleAuthenticationScope.FULL_NAME,
    AppleAuthentication.AppleAuthenticationScope.EMAIL,
  ],
  nonce: hashedNonce,                                              // Apple puts this in the token's `nonce`
});

// POST /auth/apple/callback
// { identity_token: cred.identityToken, authorization_code: cred.authorizationCode,
//   raw_nonce: rawNonce,                                          // the RAW value, not the hash
//   full_name: cred.fullName ? { given_name: cred.fullName.givenName, family_name: cred.fullName.familyName } : null,
//   device_id, device_name }
// 200 → establishSession(tokens), exactly like password/Google login.
```

- Apple returns the name, and sometimes the email, **only on the first authorization**. Send what you
  get; the backend never overwrites a profile on later sign-ins.
- An identity token is **single-use**: never resend a body; on any failure, restart the Apple flow with a new
  nonce. Add `/auth/apple/callback` to the API client's no-refresh paths (`isBypassRefreshPath`), like
  `/auth/login`.
- Error handling: `ERR_REQUEST_CANCELED` → no-op. `401 INVALID_APPLE_CREDENTIAL` → generic "couldn't sign
  in with Apple". `409 ACCOUNT_LINK_REQUIRED` → "sign in with your existing method, then link Apple in
  Security". `422 APPLE_EMAIL_REQUIRED` → explain that an email must be shared (Settings › Apple ID › Sign
  in with Apple › Sendlo › stop using, then retry). `502 APPLE_PROVIDER_UNAVAILABLE` → retry later.
  `404` → feature off on this backend; hide the button.
- Linking (Security screen): same Apple flow, then `POST /auth/apple/link` with `current_password` if the
  account has one. `403 REAUTHENTICATION_REQUIRED` → ask for the password, or sign in again for
  password-less accounts. Unlink: `POST /auth/apple/unlink`; show it only when `GET /me` has
  `apple_linked: true`.
- Logout is unchanged (`POST /auth/logout`, clear secure storage). There is no Apple session to sign out of.
- Private-relay emails (`…@privaterelay.appleid.com`) are normal account emails. Delivery to them needs
  Sendlo's sending domain registered with Apple (backend/ops prerequisite).

**Testing:** unit-test with `expo-apple-authentication` mocked in `jest/setup.ts`. Device testing needs a
development build signed with the Sign in with Apple entitlement and a backend with the flag on (there is no
staging backend; every EAS profile points at production, where it is off).

## 15.2B Provider readiness matrix (2026-10-14)

| | Google — web | Google — native iOS/Android | Apple — iOS |
|---|---|---|---|
| Backend implementation | Done | Done (empty `redirect_uri` forwarded since 2026-10-14; not deployed yet) | Done (flag off) |
| Documentation | Done | Done (blocker documented) | Done |
| Provider configuration | Web client configured in prod (values not inspected) | iOS + Android OAuth clients: unverified | App ID `com.sendlo.mobile`; key rotated 2026-10-14 (old `R4KK9RXS66` replaced); capability and backend env not verified |
| Native mobile integration | n/a | In progress in mobile working tree, switched off | Not started (UI placeholders only) |
| Automated tests (backend) | Pass | Pass, incl. omitted/null/empty/explicit `redirect_uri` at client, service and API level | Pass (client, service, API) |
| End-to-end verification | Not re-run in this audit | Not done | Not done (impossible until Apple config exists) |
| Production | Deployed version predates the verified-email fix (prod at `9ebcad9`) | Not usable | Code not deployed; migration `7527306e842a` not applied; flag must stay off |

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
