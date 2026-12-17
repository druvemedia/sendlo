# 2. Frontend Architecture

This chapter is platform-agnostic — the same layering applies to Next.js and Expo (and to a future
Flutter/native client, with the equivalent idioms for each platform: a repository/service layer instead
of `api/`, a state-management library of that platform's choice instead of Zustand, etc.). Platform
specifics are in [Chapter 15](15-mobile-integration.md) and [Chapter 16](16-web-integration.md).

Five domains exist: **auth**, **instagram**, **automation**, **payment** (billing — real and
implemented, see [Chapter 1 §1.6](01-project-overview.md#16-service-responsibilities-frontend-relevant-summary)),
and **analytics** (creator analytics dashboard + client-side event tracking — real and implemented,
hourly-aggregated, see [§18.3](18-not-implemented.md#183-analytics)
and [the analytics-service reference](../frontend-integration/09-analytics-service.md)).
Do not create stores/hooks for domains that don't exist yet (creator profile beyond `auth.users`,
media, chat — see [Chapter 18](18-not-implemented.md)). **Notifications now has a real backend** — see
[the notification-service reference](../frontend-integration/11-notification-service.md) — a
preferences/device-token/in-app-feed store or hook boundary is appropriate to build.

## 2.1 Layered architecture

```mermaid
flowchart TD
    UI["Components / Screens"] --> Hooks["hooks/ (React Query hooks)"]
    Hooks --> API["api/ (thin, 1:1 with backend routes)"]
    API --> Interceptor["services/interceptor.ts + refresh.ts"]
    Interceptor --> Network["Network (fetch/axios)"]
    Hooks --> Stores["store/ (Zustand)"]
    UI --> Stores
    UI --> Providers["providers/ (React Query client, Auth context)"]
    Providers --> Stores
```

**Why this shape**: each layer has exactly one reason to change.
- `api/` changes only when a backend endpoint's shape changes.
- `hooks/` changes only when your caching/invalidation strategy changes.
- `store/` changes only when your client-side state model changes.
- `components/` never talks to `api/` directly — it only calls hooks. This means a backend contract
  change never requires touching a single component file, only `api/` and the relevant hook.

## 2.2 Recommended folder structure

```
src/
  api/                        # 1:1 mirror of backend routes — no business logic, no React
    envelope.ts                 # unwraps {success, message, data, errors} -> data | throws ApiError
    auth.ts                      # auth-service endpoints
    instagram.ts                 # instagram-service endpoints
    automation.ts                 # automation-service endpoints
    payment.ts                    # payment-service endpoints (plans, checkout, subscription, payments, invoices)
  services/                   # cross-cutting orchestration with its own state (not React state)
    interceptor.ts               # attaches Authorization header, handles 401 flow
    refresh.ts                   # single-flight token refresh mutex
    error.ts                     # maps raw API errors -> typed ApiError + UI-friendly messages
  hooks/
    auth/
      useRegisterStart.ts
      useRegisterResendOtp.ts
      useRegisterVerifyOtp.ts
      useRegisterAddIdentifier.ts
      useRegisterComplete.ts
      useRequestLoginCode.ts / useVerifyLoginCode.ts
      useGoogleCallback.ts
      useGoogleUnlink.ts
      useMe.ts
      useSessions.ts
      useRevokeAllSessions.ts
      useLoginHistory.ts
      useRecovery.ts                # request, verify, phone request, phone verify
      useStepUp.ts
      useChangeEmailStart.ts / useChangeEmailVerify.ts
      useChangePhoneStart.ts / useChangePhoneVerify.ts
      useLogout.ts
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
    payment/
      usePlans.ts
      useSubscription.ts
      useCreateCheckout.ts
      useCancelSubscription.ts
      useResumeSubscription.ts
      usePayments.ts
      useInvoices.ts
  store/                       # Zustand — see Chapter 7
    authStore.ts
    registrationStore.ts
    onboardingStore.ts
  types/                       # see Chapter 9
    auth.ts
    instagram.ts
    automation.ts
    envelope.ts
  providers/
    QueryProvider.tsx
    AuthProvider.tsx
  navigation/                  # Expo: React Navigation tree. Next.js: route groups + middleware.
  components/
    ui/                         # buttons, inputs, modals — see Chapter 17
    forms/
    screens/                    # or app/(group)/page.tsx for Next.js App Router
  constants/
    matchTypes.ts                # ["EXACT","CONTAINS","STARTS_WITH","ENDS_WITH","REGEX"]
    capabilityCodes.ts            # EMAIL_NOT_VERIFIED / PHONE_NOT_VERIFIED / PASSWORD_NOT_SET / INSTAGRAM_NOT_CONNECTED / INSTAGRAM_RECONNECT_REQUIRED
  config/
    env.ts                       # reads/validates env vars, fails fast if missing — see Chapter 3
  utils/
```

### Why `api/` and `services/` are separate

`api/` is intentionally dumb — a function per backend endpoint, no retry logic, no auth-header
attachment, no state. This makes it trivially regenerable from each service's own `/openapi.json` later
if you choose to codegen it. `services/` holds the parts that have actual runtime behavior spanning
multiple calls: the refresh mutex in particular must be a **module-level singleton**, not something
that lives inside a React hook, because it has to coordinate across every concurrent request in the
app, including ones fired from outside React (background fetch on mobile, a service worker on web).

### Why hooks never call `api/` directly from components

Every backend call a component needs must go through a named hook (`useLogin`, `useAutomations`, etc.),
never a raw `api.auth.login(...)` call inside a component body. This is what makes cache
invalidation (Chapter 7) and loading/error state (Chapter 11) consistent across the whole app — a hook
is the one place that knows both "which query key does this affect" and "what does this mutation mean
for the UI," and it's independently testable/mockable in a way a component-embedded fetch is not.

## 2.3 React Query vs. Zustand — where each one lives

| Concern | Tool | Why |
|---|---|---|
| Anything that came from the backend (user profile, sessions, Instagram accounts/status, automations, plans/subscription/payments/invoices) | **React Query** | It's server state — has its own cache invalidation/staleness lifecycle that Zustand isn't built for |
| Access/refresh tokens, "am I authenticated" flag | **Zustand** (`authStore`) | Needs to be read outside of React Query's lifecycle (the interceptor, the refresh mutex) and persisted to secure storage |
| In-progress registration (`registration_id`, current step) | **Zustand** (`registrationStore`) | Multi-step client-only flow state, ephemeral, never persisted long-term |
| Derived onboarding/capability step | **A selector over React Query + Zustand data**, not its own fetched or stored state | There is no backend endpoint that returns "onboarding status" directly — it's computed from `GET /me` + `GET /instagram/status`. Storing it independently risks it drifting out of sync with its sources. |
| Form field values, local UI toggles | **Local component state** (`useState`) or a form library | Not server state, not cross-screen state — don't put it in Zustand |

Full detail in [Chapter 7](07-state-management.md).

## 2.4 Providers

```
<QueryProvider>            // wraps a QueryClient with the defaults from Chapter 13
  <AuthProvider>           // reads persisted tokens on boot, wires the silent-refresh timer
    <NavigationRoot />     // React Navigation (Expo) or the App Router tree (Next.js)
  </AuthProvider>
</QueryProvider>
```

`AuthProvider` is the one piece of app-wide "framework glue" — it does three things and nothing else:
1. On mount, read persisted tokens from secure storage and hydrate `authStore`.
2. Start/stop the silent-refresh timer based on `authStore.status`.
3. Expose an imperative `logout()` that clears both `authStore` and the React Query cache.

## 2.5 Shared vs. platform-specific code

Everything in `api/`, `services/`, `hooks/`, `store/`, `types/` should be **100% shared** between the
Next.js and Expo codebases (either via a shared package/workspace, or by keeping them deliberately
platform-agnostic — no `window`/`document`/`AsyncStorage` imports inside these layers). Only these are
platform-specific:
- Secure token storage (see [Chapter 15](15-mobile-integration.md) / [Chapter 16](16-web-integration.md))
- Navigation/routing
- The actual `<Component>` tree

This is what makes a future Flutter/native client cheap to scope: the `api/`/`types/` layer's *contract*
(not the TypeScript code itself) is the reusable artifact — re-implement it in Dart/Swift/Kotlin against
the exact same endpoints documented in [Chapter 5](05-api-integration-guide.md).
