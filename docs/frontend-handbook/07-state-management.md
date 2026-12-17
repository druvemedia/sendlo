# 7. State Management

> **Updated 2026-12-15:** people sign in with a code sent to their mobile number; passwords are gone. Contract:
> [Authentication](../frontend-integration/01-authentication.md).

## 7.1 The rule: server state lives in React Query, client state lives in Zustand

Every value that originates from a backend response belongs in **React Query's cache**, keyed and
invalidated per [Chapter 13](13-react-query-guide.md). Every value that is purely client-side —
tokens, in-progress registration, derived UI flags — belongs in a **Zustand store**. Never duplicate a
React Query value into a Zustand store "for convenience" — it will drift out of sync the moment the
query refetches.

## 7.2 Auth Store

```ts
// store/authStore.ts
import { create } from "zustand";

interface AuthState {
  accessToken: string | null;
  refreshToken: string | null;
  status: "idle" | "authenticated" | "unauthenticated";
  setTokens: (tokens: { access_token: string; refresh_token: string }) => void;
  clear: () => void;
}

export const useAuthStore = create<AuthState>((set) => ({
  accessToken: null,
  refreshToken: null,
  status: "idle",
  setTokens: ({ access_token, refresh_token }) =>
    set({ accessToken: access_token, refreshToken: refresh_token, status: "authenticated" }),
  clear: () => set({ accessToken: null, refreshToken: null, status: "unauthenticated" }),
}));
```

Kept deliberately dumb: no side effects inside the store itself. Persisting tokens to secure storage
and clearing the React Query cache on logout are the caller's job (`AuthProvider`, `useLogout`) — see
[Chapter 15](15-mobile-integration.md#secure-storage) / [Chapter 16](16-web-integration.md#token-storage)
for the platform-specific persistence adapter.

**Why not put `user` (the `GET /me` result) in this store too?** Because it's server state with its own
staleness lifecycle — it belongs in React Query as `qk.me`, read via `useMe()`. Keeping `authStore`
scoped to *only* the two tokens + a status enum means it never needs to know about cache invalidation.

## 7.3 Registration Store

```ts
// store/registrationStore.ts
import { create } from "zustand";

type RegistrationStep = "start" | "verify_otp" | "add_missing_identifier" | "complete" | "done";

interface RegistrationState {
  registrationId: string | null;
  step: RegistrationStep;
  pendingChannel: "email" | "phone" | null;
  start: (args: { registrationId: string; pendingChannel: "email" | "phone" }) => void;
  setStep: (step: RegistrationStep) => void;
  setPendingChannel: (channel: "email" | "phone") => void;
  reset: () => void;
}

export const useRegistrationStore = create<RegistrationState>((set) => ({
  registrationId: null,
  step: "start",
  pendingChannel: null,
  start: ({ registrationId, pendingChannel }) => set({ registrationId, pendingChannel, step: "verify_otp" }),
  setStep: (step) => set({ step }),
  setPendingChannel: (channel) => set({ pendingChannel: channel }),
  reset: () => set({ registrationId: null, step: "start", pendingChannel: null }),
}));
```

**Never persist this store to disk.** A `registration_id` is meant to be short-lived (30-minute server
TTL) and single-use — persisting it across app restarts risks resuming a stale/expired registration
attempt with confusing errors. Reset it immediately on successful `register/complete`, and also on
navigating away from the registration flow entirely (e.g. the user backs out to the login screen).

## 7.4 Onboarding / capability state — derived, never fetched or stored directly

There is no backend endpoint that returns "onboarding status." Compute it as a pure selector over two
React Query results:

```ts
// hooks/useOnboardingStep.ts
type OnboardingStep =
  | "verify_email" | "verify_phone"
  | "connect_instagram" | "reconnect_instagram" | "complete";

function useOnboardingStep(): OnboardingStep | "loading" {
  const { data: user, isLoading: userLoading } = useMe();
  const { data: igStatus, isLoading: igLoading } = useInstagramStatus();

  if (userLoading || igLoading || !user) return "loading";
  if (!user.email_verified) return "verify_email";
  if (!user.phone_verified) return "verify_phone";
  // A verified phone is also a way to sign in, so there is no separate credential step. Treat a 403
  // PASSWORD_NOT_SET (old name) like PHONE_NOT_VERIFIED.
  if (!igStatus?.connected) return "connect_instagram";
  if (!igStatus.token_valid) return "reconnect_instagram";
  return "complete";
}
```

This selector is the single source of truth for the capability-check routing guard in
[Chapter 6 §6.7](06-screen-flows.md#capability-check-gate-not-a-visible-screen--a-routing-guard) and
[Chapter 14](14-navigation-guide.md). Do not additionally store a `status` field in a Zustand store —
it would be a second source of truth that can silently disagree with the queries it was derived from.

## 7.5 Instagram Store and Automation Store — usually unnecessary

Neither domain needs a dedicated Zustand store in most apps: `qk.instagramStatus`,
`qk.instagramAccounts`, `qk.automations`, and `qk.automation(id)` in React Query's cache are sufficient,
since nothing about them needs to be read from outside a React render/query context. Only introduce a
Zustand slice for either if you have a concrete need to read that state from outside React (e.g. a
push-notification handler deciding whether to deep-link into a specific automation) — don't create one
speculatively.

## 7.6 Query Cache lifecycle

```mermaid
flowchart LR
    Fetch["useQuery fires"] --> Fresh["data is 'fresh' for staleTime"]
    Fresh -->|staleTime elapses| Stale["data is 'stale' but still shown"]
    Stale -->|component remounts / window refocuses / interval fires| Refetch["background refetch"]
    Refetch --> Fresh
    AnyMutation["A mutation succeeds"] -->|invalidateQueries or setQueryData| Stale
```

Per-query `staleTime`/`retry` policy is fully tabulated in
[Chapter 13 §13.2](13-react-query-guide.md#132-per-query-cachestaleretry-policy) — don't set a single
global default and call it done; `qk.sessions` and `qk.instagramStatus` deliberately need `staleTime: 0`
while `qk.me` deliberately does not.

## 7.7 Persistent storage — what gets persisted, what doesn't

| State | Persisted? | Where |
|---|---|---|
| `authStore.refreshToken` | **Yes** | Secure storage — see [Chapter 15](15-mobile-integration.md#secure-storage) (Expo SecureStore) / [Chapter 16](16-web-integration.md#token-storage) (httpOnly-adjacent strategy for web) |
| `authStore.accessToken` | Optional, low-value | Access tokens are short-lived (15 min) — persisting them saves one refresh round-trip on cold start, but is not required; never persist it anywhere less secure than the refresh token |
| React Query cache (`qk.me`, `qk.automations`, etc.) | Optional | If you want instant-paint-from-cache on cold start, persist via `@tanstack/query-sync-storage-persister` (web) or an AsyncStorage-backed persister (Expo) — always still refetch in the background per each query's `staleTime` |
| `registrationStore` | **No** | Ephemeral by design — see §7.3 |
| `onboarding step` | **No** — it's derived, not stored (§7.4) | N/A |

## 7.8 Invalidate Queries — the master map

See the exhaustive per-mutation invalidation table in
[Chapter 13 §13.4](13-react-query-guide.md#134-invalidation-map) — every mutation in the app is listed
there with exactly which query keys it must invalidate or directly `setQueryData` on success.

## 7.9 Optimistic Updates — where they're worth it, where they aren't

Worth it: toggling `Automation.enabled` (see [Chapter 5](05-api-integration-guide.md#patch-automationautomation_id)),
because it's a single boolean field, high-frequency, and low-risk to roll back.

Not worth it: `POST /automation` (create — identity doesn't exist until the server responds), `DELETE
/automation/{id}` (destructive enough that a brief loading state is preferable to an optimistic removal
that must be undone on failure), any auth mutation (login/register/OTP — these have real side effects
server-side that shouldn't be assumed to succeed before they do).
