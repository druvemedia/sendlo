# 21. Production Checklist

Run through this before every release, not just the first one.

## Authentication
- [ ] `API_URL` (single Nginx gateway origin — or the four direct per-service URLs if you chose
      Option B) points at production hostnames, not `localhost`/LAN IPs (see
      [Chapter 3](03-environment-setup.md), corrected for the Nginx gateway now in front of all five
      services)
- [ ] `GOOGLE_CLIENT_ID`/`GOOGLE_REDIRECT_URI` are the **production** Google OAuth client, registered as
      "Web application," matching the backend's production `GOOGLE_CLIENT_ID` exactly
- [ ] Refresh token stored in secure storage on every platform (Keychain/Keystore via
      `expo-secure-store` on mobile; your chosen strategy from
      [Chapter 16 §16.1](16-web-integration.md#161-token-storage-on-web) on web) — never `localStorage`
      on mobile, never plain `AsyncStorage` for the refresh token
- [ ] Single-flight refresh mutex verified under concurrency (see
      [Chapter 20 §20.8](20-testing-guide.md#208-expired-tokens--refresh))
- [ ] Reuse-detection 401 triggers a full, silent hard-logout with no error loop
- [ ] Capability-gate routing (all 5 codes) verified end-to-end, including the Google-signup-with-no-phone
      path

## Routing
- [ ] Guest-only routes redirect away when already authenticated
- [ ] Protected routes redirect to login when unauthenticated (after one silent-refresh attempt, not
      before)
- [ ] Capability-gated routes correctly block/redirect per [Chapter 14](14-navigation-guide.md)
- [ ] Instagram/Google OAuth callback routes render with **no** auth guard (they must work even in a
      bare browser context with no app session)
- [ ] Deep links resolve correctly on a cold app start (not just while the app is already running) —
      Expo in particular

## API
- [ ] Every call in [Chapter 5](05-api-integration-guide.md) implemented against its exact documented
      shape — no invented fields, no assumed pagination
- [ ] `CORS_ORIGINS` on all three backend services includes every production **and** preview frontend
      origin (see [Chapter 3 §3.5](03-environment-setup.md#35-cors-note-web-only))
- [ ] `X-Request-ID` captured into your error/telemetry reporting on every response

## Errors
- [ ] All three envelope shapes (typed, schema-validation, generic 500) handled per
      [Chapter 10](10-error-handling.md)
- [ ] All five capability 403 codes routed correctly
- [ ] The automation-PATCH `409` ambiguity (duplicate keyword vs. concurrent edit) handled with the
      universal refetch-and-reapply flow
- [ ] `GET /oauth/callback`'s always-200 behavior explicitly branched on — verified with a real
      consent-denial test (see [Chapter 20 §20.4](20-testing-guide.md#204-instagram))

## Loading
- [ ] Every list/detail screen has a skeleton, not a blank screen or a full-page spinner, on first load
- [ ] Every mutation trigger disables itself and shows a spinner while `isPending`
- [ ] Background refetches (window refocus, polling) never blank existing content

## Empty States
- [ ] Zero-automations and zero-Instagram-accounts states designed and implemented, not a bare empty
      list

## Caching
- [ ] Per-query `staleTime`/`retry` policy matches [Chapter 13 §13.2](13-react-query-guide.md#132-per-query-cachestaleretry-policy)
      exactly — `qk.sessions` and `qk.instagramStatus` are **not** using the global default
- [ ] The full invalidation map ([Chapter 13 §13.4](13-react-query-guide.md#134-invalidation-map)) is
      implemented for every mutation, not just the obvious ones
- [ ] Instagram-status polling stops once `connected: true` — verified it doesn't run indefinitely in
      the background (battery/network concern on mobile)

## Performance
- [ ] No unconditional continuous polling anywhere except the one documented, self-terminating case
- [ ] Prefetching limited to the two documented cases (Instagram accounts before automation-create;
      automation detail on hover/focus) — no speculative blanket prefetching
- [ ] Large unpaginated lists (see [Chapter 18 §18.13](18-not-implemented.md#1813-pagination-all-lists))
      virtualized if they've grown large enough to jank

## Accessibility
- [ ] OTP input, password checklist, and the capability-gate onboarding flow are fully keyboard/
      screen-reader navigable (see [Chapter 19 §19.9](19-development-rules.md#199-accessibility))
- [ ] Every icon-only action button has an accessible label
- [ ] Error/success toasts are announced to assistive technology, not visual-only

## Security
- [ ] No backend secret (JWT secret, SMTP/MSG91/Meta app secret, `TOKEN_ENCRYPTION_KEY`) ever appears in
      any frontend bundle or `.env` — only the frontend-relevant values from
      [Chapter 3 §18](03-environment-setup.md) are present client-side
- [ ] Strict CSP configured on web if using client-held-token storage (Option A in
      [Chapter 16 §16.1](16-web-integration.md#161-token-storage-on-web))
- [ ] No `dangerouslySetInnerHTML`/equivalent rendering of untrusted content anywhere reachable pre-auth
      (registration/login screens are the highest-value XSS target given bearer-token storage)
- [ ] Confirmed no client-side code attempts to decode the JWT for anything beyond the proactive-refresh
      `exp` check in `services/refresh.ts` (see [Chapter 8 §8.3](08-api-layer.md#83-servicesrefreshts--the-single-flight-refresh-mutex))

## Billing
- [ ] Both checkout paths (one-time order, recurring subscription) tested against real Razorpay test
      credentials, not just mocked
- [ ] `NEXT_PUBLIC_RAZORPAY_KEY_ID`/`EXPO_PUBLIC_RAZORPAY_KEY_ID` is the **production** Razorpay key id
      (this is a non-secret public identifier, but must still match the environment — a test-mode key
      against production Razorpay will silently fail checkout)
- [ ] Post-checkout polling has a sane timeout + fallback message, verified against real webhook
      latency (not just a mocked instant response)
- [ ] Confirmed no billing screen gates or is gated by any other part of the app (see
      [Chapter 1 §1.6](01-project-overview.md#16-service-responsibilities-frontend-relevant-summary))

## Not-implemented features
- [ ] Every screen/component for a [Chapter 18](18-not-implemented.md) feature (
      media upload, AI, workspace/team, chat, delivery history, admin, outbound webhooks,
      search — **billing, analytics, and notifications are no longer in this list, all three are real, see
      above, [§18.3](18-not-implemented.md#183-analytics), and
      [§18.4](18-not-implemented.md#184-notifications)**)
      is either fully hidden behind a feature flag your team controls, or visibly labeled "Coming soon"
      — **never** silently broken or fabricating fake success
- [ ] Analytics dashboard is explicitly labeled/designed as **not realtime** (e.g. "Updated hourly") —
      never implies a live-updating number; see
      [Data freshness](../frontend-integration/09-analytics-service.md#data-freshness)
- [ ] No screen calls `/api/v1/platform-analytics/*` directly from the client — that surface is
      internal/Admin-Panel-only and has no auth of its own, see
      [Platform analytics](../frontend-integration/09-analytics-service.md#platform-analytics-admin-only)
