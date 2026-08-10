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

Handle the incoming URL in your root navigation setup:
```ts
import * as Linking from "expo-linking";

function useDeepLinkRouter() {
  useEffect(() => {
    const sub = Linking.addEventListener("url", ({ url }) => {
      const { path, queryParams } = Linking.parse(url);
      if (path === "instagram/callback") {
        router.push({ pathname: "/instagram-callback", params: queryParams });
      }
    });
    return () => sub.remove();
  }, []);
}
```

## 15.5 Token Storage summary (mobile)

| Token | Storage | Notes |
|---|---|---|
| Refresh token | `expo-secure-store` | Required — never plain storage |
| Access token | `expo-secure-store` (recommended) or in-memory only | Short-lived; in-memory-only is acceptable but means a cold app relaunch always does one refresh round-trip before the first authenticated call |
| `registration_id` | In-memory Zustand only (`registrationStore`) | Never persisted — see [Chapter 7 §7.3](07-state-management.md#73-registration-store) |

## 15.6 Offline behavior

There is no offline-mutation-queue support in this backend (no client-supplied idempotency keys on any
write endpoint — see [Chapter 19](19-development-rules.md) and
[Chapter 18](18-not-implemented.md)). On mobile specifically:
- Use `@react-native-community/netinfo` to detect connectivity and show a persistent banner rather than
  letting every query fail individually.
- Do **not** queue automation create/update/delete mutations for later replay while offline — a replayed
  create after connectivity returns risks a `409` duplicate-keyword conflict the user won't understand
  out of context. Simply block the action with a "you're offline" message instead.
- `GET` queries can safely serve stale cache while offline (React Query's default behavior) — just badge
  the UI as "showing cached data" if you want to be explicit.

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
