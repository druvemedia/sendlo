# Frontend Architecture Guide

This section is **recommendation**, not a description of existing frontend code (no frontend exists in
this repository) — but every recommendation is scoped tightly to what the real API surface documented
in [§02](02-api-reference.md) actually supports. Five domains exist: **auth**, **instagram**,
**automation**, **payment/billing** (see [Chapter 8](08-payment-service.md)), and **analytics** (see
[Chapter 9](09-analytics-service.md)). Do not create stores/hooks for domains that don't exist yet
(creator profile beyond `auth.users`, media, chat, notifications — see
[§00 §3.6](00-overview.md#36-services-requested-in-the-original-brief-that-do-not-exist-in-this-backend)).

## 1. Recommended folder structure

```
src/
  api/                      # one file per backend service — thin fetch wrappers only, no business logic
    authClient.ts            # base URL + fetch wrapper for auth-service
    instagramClient.ts
    automationClient.ts
    envelope.ts               # unwraps {success, message, data, errors} -> data | throws ApiError
  hooks/
    auth/
      useLogin.ts
      useRegisterStart.ts
      useRegisterVerifyOtp.ts
      useRegisterAddIdentifier.ts
      useRegisterSetPassword.ts
      useGoogleCallback.ts
      useMe.ts
      useSessions.ts
      useLoginHistory.ts
      useForgotPassword.ts / useResetPassword.ts / useChangePassword.ts
      useChangeEmail.ts / useChangePhone.ts
    instagram/
      useInstagramStatus.ts
      useInstagramAccounts.ts
      useConnectInstagram.ts
      useDisconnectInstagram.ts
    automation/
      useAutomations.ts
      useAutomation.ts
      useCreateAutomation.ts
      useUpdateAutomation.ts
      useDeleteAutomation.ts
  services/                  # NOT the same as api/ — cross-cutting orchestration, e.g. token refresh mutex
    tokenRefresh.ts
    queryClient.ts
  store/
    authStore.ts              # Zustand: tokens, current user, auth status
    onboardingStore.ts         # Zustand: derived capability-gate state (see §9 of Authentication doc)
    registrationStore.ts       # Zustand: in-progress registration_id + step (client-mirrored FSM)
  types/
    auth.ts
    instagram.ts
    automation.ts
    envelope.ts
  providers/
    QueryProvider.tsx
    AuthProvider.tsx           # wires authStore to a silent-refresh timer + 401 interceptor
  components/
  constants/
    matchTypes.ts              # ["EXACT","CONTAINS","STARTS_WITH","ENDS_WITH","REGEX"] + display labels
    capabilityCodes.ts          # EMAIL_NOT_VERIFIED / PHONE_NOT_VERIFIED / PASSWORD_NOT_SET / INSTAGRAM_NOT_CONNECTED / INSTAGRAM_RECONNECT_REQUIRED
  config/
    env.ts                     # reads NEXT_PUBLIC_AUTH_API_URL etc., fails fast if missing
  utils/
```

`api/` vs `services/`: `api/` is a 1:1 mirror of backend routes with zero logic (so it's trivial to
regenerate from an OpenAPI spec later — every service already serves `/openapi.json`). `services/`
holds logic that spans multiple calls or has state of its own (the refresh mutex in particular — see
[§14](#14-silent-refresh)).

## 2. State management — one store per bounded context

### 2.1 Auth store (Zustand)

```ts
interface AuthState {
  accessToken: string | null;
  refreshToken: string | null;
  user: User | null;               // from GET /me
  status: "idle" | "authenticating" | "authenticated" | "unauthenticated";

  setTokens: (tokens: { access_token: string; refresh_token: string }) => void;
  setUser: (user: User) => void;
  logout: () => void;               // clears everything, does NOT itself call POST /logout
}
```

Keep the store itself dumb (pure state + setters). Side effects (calling `POST /logout`, redirecting)
belong in the hook that calls `logout()`, not in the store — this keeps the store trivially testable
and reusable from a non-React context (e.g. an `api/` interceptor that needs to force-logout on an
unrecoverable refresh failure).

Do **not** derive `email_verified`/`phone_verified`/`google_linked` anywhere except from the `user`
object returned by `GET /me` — there is no separate "capability" GET endpoint; those three fields
already are the account-level capability state.

### 2.2 Onboarding / capability store (derived, not fetched directly)

There is no single backend endpoint that returns "is this user fully onboarded" — it's a composite of
`GET /me` (email/phone verified, google linked) and `GET /instagram/status` (connected, token valid).
Model it as a **derived selector**, not independent fetched state, so it can never drift out of sync
with its two sources:

```ts
type OnboardingStep =
  | "verify_email" | "verify_phone" | "set_credential"
  | "connect_instagram" | "reconnect_instagram" | "complete";

function deriveOnboardingStep(user: User | null, igStatus: InstagramStatus | null): OnboardingStep {
  if (!user) return "verify_email"; // shouldn't render pre-auth; defensive default
  if (!user.email_verified) return "verify_email";
  if (!user.phone_verified) return "verify_phone";
  if (!user.google_linked /* and no local password signal is exposed — treat absence of both as unset only if you separately track "has password" client-side after set-password/register */) {
    // See note below — has_credential is not directly exposed on UserResponse.
  }
  if (!igStatus?.connected) return "connect_instagram";
  if (!igStatus.token_valid) return "reconnect_instagram";
  return "complete";
}
```

> **Gap to be aware of**: `UserResponse` exposes `google_linked` but has **no explicit
> `has_password`/`has_credential` boolean** — the backend's own `has_credential` capability check is
> `password_hash is not None OR google_id is not None`, but only the Google half of that is visible on
> `GET /me`. In practice this rarely matters (the classic OTP-registration path always sets a password
> in the same call that creates the account), but if you build a flow where a user could theoretically
> reach "no password, no Google" state, rely on the **403 `PASSWORD_NOT_SET`** response from a gated
> `automation-service` call as the authoritative signal, not client-side derivation.

### 2.3 Registration store (Zustand, ephemeral)

Mirrors the server-side Redis-backed registration FSM described in
[Authentication § 2.3](01-authentication.md#23-frontend-state-machine-recommendation). Keep this
**separate** from the auth store — a `registration_id` is meaningless once the account exists, and
should never end up serialized alongside real session tokens.

```ts
interface RegistrationState {
  registrationId: string | null;
  step: "start" | "verify_otp" | "add_missing_identifier" | "set_password" | "done";
  pendingChannel: "email" | "phone" | null;  // which channel is currently awaiting an OTP
  reset: () => void;
}
```

### 2.4 Instagram store

Thin — in most apps this can be entirely React Query cache (see below) with no separate Zustand slice,
since nothing about Instagram connection state needs to be read outside of React render/query
contexts. Only introduce a Zustand slice for it if you need to read connection state from outside React
(e.g. a non-React push-notification handler).

### 2.5 Automation store

Same reasoning — automation list/detail state maps naturally onto React Query's cache; no dedicated
Zustand store needed. Do not build a Redux/Zustand mirror of the automations list purely for local
optimistic-update bookkeeping — React Query's own cache mutation APIs (`setQueryData`) cover this (see
[§ optimistic updates](#5-optimistic-updates)).

## 3. React Query strategy

### 3.1 Query key conventions

```ts
const qk = {
  me: ["auth", "me"] as const,
  sessions: ["auth", "sessions"] as const,
  loginHistory: ["auth", "login-history"] as const,
  instagramStatus: ["instagram", "status"] as const,
  instagramAccounts: ["instagram", "accounts"] as const,
  automations: ["automation", "list"] as const,
  automation: (id: string) => ["automation", "detail", id] as const,
};
```

### 3.2 Per-query cache/stale/retry policy

| Query | `staleTime` | `retry` | Why |
|---|---|---|---|
| `me` | 5 min | 1 | Rarely changes mid-session; a 401 should route to refresh, not retry |
| `sessions` | 0 (always refetch on mount) | 1 | Security-sensitive list; user expects it fresh, e.g. right after revoking a device elsewhere |
| `loginHistory` | 60s | 1 | Low-stakes, cacheable briefly |
| `instagramStatus` | 0, **plus active polling** (see below) | 1 | Drives the capability gate UI — must reflect an async OAuth callback / token expiry promptly |
| `instagramAccounts` | 30s | 1 | |
| `automations` (list) | 30s | 1 | |
| `automation` (detail) | 30s | 1 | Invalidate on any mutation to the same id |

**Never set `retry` above 1–2 for anything under an interactive user flow** (login, OTP verify,
automation create) — this backend's `429`s are meaningful (brute-force/cooldown locks), and
React Query's default exponential retry will otherwise silently hammer a rate limit and turn a `401`
the user needs to *see* into a delayed, confusing failure. Disable retries entirely
(`retry: false`) for any mutation that itself carries side effects on the backend (OTP request/verify,
login, password reset) — a stale network error should surface to the user to decide whether to
resubmit, not auto-repeat.

### 3.3 Polling: `instagramStatus`

Because there is **no WebSocket/SSE/push channel for Instagram** (the only WebSocket is the WhatsApp
inbox stream; see
[§9](05-errors-realtime-pagination-uploads.md#9-real-time-features)), the only way to learn that an
Instagram OAuth flow completed in a different tab/window (common on web, since `oauth/connect` requires
a full-page redirect to Meta) is to **poll** `GET /instagram/status` after redirecting the user out and
back:

```ts
function useInstagramStatus() {
  return useQuery({
    queryKey: qk.instagramStatus,
    queryFn: fetchInstagramStatus,
    // Poll only while on the connect/onboarding screen, not globally in the background.
    refetchInterval: (query) => (query.state.data?.connected ? false : 4000),
  });
}
```
Stop polling once `connected: true`, or after a bounded number of attempts (e.g. 30 × 4s = 2 minutes)
with a manual "check again" fallback — Meta's redirect can be slow or the user may have abandoned it.

### 3.4 Invalidation map

| Mutation | Invalidate |
|---|---|
| `login` / `register/set-password` / `google/callback` | set tokens in `authStore`, then invalidate `qk.me`, `qk.sessions` |
| `refresh` | update tokens only — **do not** invalidate `qk.me` (nothing about the user changed) |
| `logout` / `sessions/revoke-all` | clear `authStore`, clear the entire React Query cache (`queryClient.clear()`) |
| `password/change`, `password/reset` | invalidate `qk.sessions` (other devices revoked) |
| `email/change/verify`, `phone/change/verify` | invalidate `qk.me` |
| `google/unlink` | invalidate `qk.me` |
| `oauth/connect` → browser redirect → back | invalidate `qk.instagramStatus`, `qk.instagramAccounts` |
| `accounts/{id}/disconnect` | invalidate `qk.instagramStatus`, `qk.instagramAccounts` |
| `automation` create/update/delete | invalidate `qk.automations`; for update, also `setQueryData(qk.automation(id), ...)` |

## 4. Prefetching

Only two prefetch opportunities exist given this API surface, and both are low-value speculative
prefetches, not critical-path ones:

- Prefetch `qk.instagramAccounts` when the user opens the "create automation" form (they'll need the
  account picker immediately).
- Prefetch `qk.automation(id)` on hover/focus of a row in the automations list before navigating to its
  detail page.

There is nothing else worth prefetching — no nested/paginated resource graph exists to warm.

## 5. Optimistic updates

Automation `PATCH` (especially the extremely common "toggle `enabled`" action) is the one place
optimistic updates clearly pay off:

```ts
function useToggleAutomationEnabled(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (enabled: boolean) => updateAutomation(id, { enabled }),
    onMutate: async (enabled) => {
      await qc.cancelQueries({ queryKey: qk.automation(id) });
      const previous = qc.getQueryData<Automation>(qk.automation(id));
      qc.setQueryData(qk.automation(id), (old: Automation) => old && { ...old, enabled });
      return { previous };
    },
    onError: (_err, _enabled, context) => {
      if (context?.previous) qc.setQueryData(qk.automation(id), context.previous);
    },
    onSettled: () => qc.invalidateQueries({ queryKey: qk.automation(id) }),
  });
}
```

Remember the **`409` optimistic-concurrency conflict** described in
[API Reference](02-api-reference.md#patch-automationautomation_id): if the server rejects the write
because `version` moved, roll back the optimistic change (as above) **and** refetch, since your local
cache's other fields may also be stale, not just `enabled`.

Do not build optimistic updates for `POST /automation` (create) or `DELETE` — a create's identity
(`id`) doesn't exist until the server responds, and a delete is destructive enough that a brief loading
state is preferable to an optimistic removal that has to be un-done on failure.

## 6. Pagination / infinite scroll

**Not implemented in backend, therefore not applicable in the frontend.** Every list endpoint
(`GET /sessions`, `GET /login-history`, `GET /accounts`, `GET /automation`) returns its full result set
in one response — there is no cursor, `page`, `limit`, or `has_more` field anywhere. Do not build
`useInfiniteQuery` for any of these; a plain `useQuery` returning the whole array is correct today. See
[§10](05-errors-realtime-pagination-uploads.md#10-pagination) for what would need to change
server-side if this ever needs to scale.

## 7. Recommended React Query hooks (signatures)

```ts
// --- auth ---
function useLogin(): UseMutationResult<TokenResponse, ApiError, LoginInput>;
function useRegisterStart(): UseMutationResult<RegistrationStep, ApiError, RegisterStartInput>;
function useRegisterResendOtp(): UseMutationResult<void, ApiError, { registrationId: string; channel: "email"|"phone" }>;
function useRegisterVerifyOtp(): UseMutationResult<RegistrationStep, ApiError, { registrationId: string; channel: "email"|"phone"; code: string }>;
function useRegisterAddIdentifier(): UseMutationResult<void, ApiError, { registrationId: string; email?: string; phone?: string }>;
function useRegisterSetPassword(): UseMutationResult<TokenResponse, ApiError, { registrationId: string; password: string; deviceId?: string; deviceName?: string }>;
function useGoogleCallback(): UseMutationResult<TokenResponse, ApiError, { code: string; redirectUri?: string }>;
function useGoogleUnlink(): UseMutationResult<void, ApiError, void>;
function useForgotPassword(): UseMutationResult<void, ApiError, { identifier: string }>;
function useResetPassword(): UseMutationResult<void, ApiError, { identifier: string; code: string; newPassword: string }>;
function useChangePassword(): UseMutationResult<void, ApiError, { currentPassword: string; newPassword: string }>;
function useChangeEmailStart(): UseMutationResult<void, ApiError, { newEmail: string }>;
function useChangeEmailVerify(): UseMutationResult<void, ApiError, { code: string }>;
function useChangePhoneStart(): UseMutationResult<void, ApiError, { newPhone: string }>;
function useChangePhoneVerify(): UseMutationResult<void, ApiError, { code: string }>;
function useMe(): UseQueryResult<User, ApiError>;                       // staleTime 5min
function useSessions(): UseQueryResult<Session[], ApiError>;            // staleTime 0
function useRevokeAllSessions(): UseMutationResult<void, ApiError, void>;
function useLoginHistory(): UseQueryResult<LoginHistoryEntry[], ApiError>; // staleTime 60s
function useRefresh(): UseMutationResult<TokenResponse, ApiError, { refreshToken: string }>; // used by services/tokenRefresh.ts, not called ad-hoc from components
function useLogout(): UseMutationResult<void, ApiError, void>;

// --- instagram ---
function useInstagramStatus(): UseQueryResult<InstagramStatus, ApiError>;      // polling, see §3.3
function useInstagramAccounts(): UseQueryResult<InstagramAccount[], ApiError>; // staleTime 30s
function useConnectInstagram(): UseMutationResult<{ authorization_url: string }, ApiError, void>;
function useDisconnectInstagram(): UseMutationResult<void, ApiError, { accountId: string }>;

// --- automation ---
function useAutomations(): UseQueryResult<Automation[], ApiError>;             // staleTime 30s
function useAutomation(id: string): UseQueryResult<Automation, ApiError>;
function useCreateAutomation(): UseMutationResult<Automation, ApiError, AutomationCreateInput>;
function useUpdateAutomation(id: string): UseMutationResult<Automation, ApiError, AutomationUpdateInput>;
function useDeleteAutomation(): UseMutationResult<void, ApiError, { id: string }>;
```

## 8. Authentication middleware (route protection)

Four route classes map directly onto backend enforcement (not just frontend convention):

| Class | Backend enforcement | Frontend middleware behavior |
|---|---|---|
| **Public** (landing, login, register, forgot-password, OAuth callback pages) | none | Redirect to app home if already authenticated (avoid showing login to a logged-in user) |
| **Protected** (dashboard, settings, sessions) | Bearer JWT required by the underlying endpoint | Redirect to `/login` if `authStore.status !== "authenticated"`; attempt silent refresh first (§14) before deciding to redirect |
| **Capability-gated** (create/edit automation) | `403` with a `capabilityCodes` error if unmet | Protected, **plus** run the derived `OnboardingStep` check (§2.2) client-side before rendering the form, and handle the 403 fallback if it still occurs |
| **Meta-only** (`/oauth/callback`, `/webhook/*`) | Not a Sendlo-authenticated caller at all | These are **not frontend routes to protect** — `/oauth/callback` is a page your frontend *does* own (to receive Meta's redirect and call the backend), but it must not require a Sendlo session to render, since the user's own session cookie/token might not even be present in that browser context (e.g. an in-app browser) |

There is **no `role`/`admin` route class** — see [§00 §3.1](00-overview.md#31-auth-service): there is
exactly one account type in this backend.

## 9. Silent refresh

```ts
// services/tokenRefresh.ts
let refreshPromise: Promise<TokenResponse> | null = null;

async function ensureFreshAccessToken(): Promise<string> {
  const { accessToken, refreshToken } = authStore.getState();
  if (!refreshToken) throw new Unauthenticated();

  if (!isExpiringSoon(accessToken)) return accessToken!;

  // Single-flight: concurrent callers await the same in-flight refresh instead of
  // each presenting the same (single-use, rotating) refresh token — see
  // Authentication §6.1 for why a race here logs the user out.
  refreshPromise ??= refreshTokenRequest(refreshToken)
    .then((tokens) => {
      authStore.getState().setTokens(tokens);
      return tokens;
    })
    .catch((err) => {
      authStore.getState().logout();
      throw err;
    })
    .finally(() => { refreshPromise = null; });

  const tokens = await refreshPromise;
  return tokens.access_token;
}
```

Call `ensureFreshAccessToken()` from your `api/` layer's request interceptor **before** every
authenticated call, rather than reactively retrying after a `401` — the access token's `expires_in` is
known up front, so proactive refresh avoids ever surfacing a 401 to a query at all in normal operation.
Still handle a `401` reactively too (network hiccups, clock skew) by attempting exactly **one**
reactive refresh-and-retry, then hard-logout on a second failure — never loop.

## 10. Auto-logout

Force a full logout (clear stores, clear React Query cache, redirect to `/login`) on:
- Any `401` from `/refresh` itself (expired, revoked, or **reuse-detected** — see
  [Authentication §6](01-authentication.md#6-refresh-token-rotation--reuse-detection)).
- A successful call to `/sessions/revoke-all` (self-triggered) or `/logout`.
- Missing refresh token at app start where a protected route was requested.

Do **not** auto-logout on a `401` from an ordinary business endpoint before attempting the reactive
refresh described in §9 — an expired-access-token 401 is the expected, frequent case, not a security
event.
