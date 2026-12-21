# 22. Integration Checklist

The master checklist — every real integration point in the product, plus explicit "not applicable"
markers for anything the generic brief expects but this backend doesn't support (see
[Chapter 18](18-not-implemented.md) for the full explanation of each).

## Authentication
- [ ] One entry screen: mobile number → code (`/auth/phone/*`), existing and new number
- [ ] Onboarding while `onboarding_required` (name, email, email code; step-up; `IDENTIFIER_IN_USE` → recovery; sign out)
- [ ] Older clients only, the next five: registration start (name + mobile number)
- [ ] Registration resend code (+ 60s cooldown UI)
- [ ] Registration verify code (both `next_step` values; 409 `ACCOUNT_EXISTS`)
- [ ] Registration add email (and replace a mistyped one)
- [ ] Registration complete (account creation + auto-login)
- [ ] Login: mobile number, then code (same message for known and unknown numbers)
- [ ] Code errors: wrong, expired, five checks used, cooldown, 24-hour limit
- [ ] Account recovery by email, ending signed in with a new number
- [ ] Step-up code for email/phone change (403 `REAUTHENTICATION_REQUIRED`)
- [ ] Google Sign-In (new account)
- [ ] Google Sign-In (auto-link to existing verified account)
- [ ] Google Sign-In (409 — existing unverified account conflict)
- [ ] Google unlink (+ both 422 preconditions)
- [ ] Change email (start + verify, 10-min pending TTL)
- [ ] Change phone (start + verify, 10-min pending TTL — this is the Google-signup completion path)
- [ ] Refresh (token rotation, always-overwrite-both-tokens)
- [ ] Refresh reuse-detection (hard logout, tested per [Chapter 20 §20.8](20-testing-guide.md#208-expired-tokens--refresh))
- [ ] Silent/proactive refresh (single-flight mutex)
- [ ] Logout (single device)
- [ ] Sessions list (`is_current` flag)
- [ ] Revoke-all sessions (self-logout side effect)
- [ ] Login history (distinct shape from sessions)
- [ ] `GET /me` wired into a shared profile cache

## Instagram
- [ ] Connect flow (full redirect / system browser, not a background fetch) — confirms **Instagram
      Login**, no Facebook Page picker step anywhere in the UI or copy; sends `platform: "web" |
      "ios" | "android"` on `POST /oauth/connect`
- [ ] Instagram callback page (web) / deep-link handler (mobile) reads `?instagram=connected|failed&reason=...`
      off its own URL and calls `GET /instagram/status` — never calls `GET /oauth/callback` itself
      (that's Meta's redirect target, hit by the backend, not the frontend) and never handles an OAuth
      `code`
- [ ] Status polling (conditional, self-terminating)
- [ ] Accounts list (connected + disconnected rows) — shows the 7 profile fields (name, picture,
      followers, media count, bio, website, last-refreshed), `facebook_page_id` removed from types
- [ ] Disconnect (+ confirm dialog)
- [ ] Refresh-profile action wired (`POST /accounts/{id}/refresh-profile`)
- [ ] Media Library screen — sync + real paginated list + detail, Reel badge via `media_product_type`

## Automation CRUD
- [ ] Create (all 8 fields, all 5 match types)
- [ ] Create — REGEX client-side pre-validation
- [ ] Create — 409 duplicate-keyword handling
- [ ] List (unpaginated, fixed server order understood)
- [ ] Detail
- [ ] Update — partial-field / explicit-null-vs-omitted semantics
- [ ] Update — 409 optimistic-concurrency refetch-and-reapply flow
- [ ] Message Template library CRUD (create/list/detail/update/delete) — standalone, not capability-
      gated, not yet selectable from the automation-create form
- [ ] Update — optimistic `enabled` toggle with rollback
- [ ] Delete (+ confirm dialog, soft-delete understood)
- [ ] Capability-gate 403 handling on all five endpoints

## Billing (payment-service — real, implemented, see Chapter 5/6/9/13)
- [ ] Plans list (`GET /plans`) — grouped/filtered by `billing_interval`
- [ ] Checkout — one-time order path (Razorpay Checkout.js / `react-native-razorpay`)
- [ ] Checkout — recurring subscription path (`short_url` redirect + deep-link return)
- [ ] `Idempotency-Key` sent on every checkout attempt; button disabled immediately on tap
- [ ] Post-checkout polling of `GET /subscription`/`GET /payments` (never trust the widget's client-side
      success callback alone)
- [ ] Subscription screen — `404` handled as "no subscription yet," not an error
- [ ] Cancel (period-end default + immediate secondary action, each correctly labeled)
- [ ] Resume (only shown when `cancel_at_period_end: true` and non-terminal)
- [ ] `PAST_DUE` state messaging (no "update payment method" action — doesn't exist)
- [ ] Payment history list
- [ ] Invoice history list (links to Razorpay's own `invoice_url`, no Sendlo-generated PDF)
- [ ] Confirmed billing screens are **not** capability-gated and do **not** gate any other feature
      (automation creation in particular)

## Analytics (analytics-service — real, implemented, see Chapter 5/6/9 and the [integration reference](../frontend-integration/09-analytics-service.md))
- [ ] Overview KPI row (`GET /analytics/overview`) with growth badges rendering `growth_pct: null` as
      "New"/"—", never `0%`
- [ ] Messaging trend chart + per-account breakdown (`GET /analytics/messaging`), account filter wired to
      `channel_account_id`
- [ ] Engagement, Automation, Followers, Content, Conversions tabs each wired to their own endpoint —
      not fabricated client-side from `overview`
- [ ] `GET /analytics/metric-definitions` response filtered client-side by `audience !== "admin"` before
      driving any creator-facing label/tooltip
- [ ] Dashboard explicitly labeled "Updated hourly" (or similar) — no live-updating claim, no
      `period=today` shown as a bare `0` without an explanatory empty state
- [ ] Empty/zero-data states built around a normal `200` response with zeroed fields, not around a `404`
      (analytics endpoints never 404 for "no data yet")
- [ ] Client-event tracking (`POST /analytics/events`) wired through a single shared helper (not scattered
      raw `fetch` calls), sending only the nine allowlisted `event_name` values
- [ ] Confirmed no screen/service ever calls `/api/v1/platform-analytics/*` directly — that surface is
      internal/Admin-Panel-only, unauthenticated at the service level, and not reachable through the
      public Nginx gateway
- [ ] Confirmed no client-side event is ever relied on to move a KPI number — business metrics come
      exclusively from backend domain events

## Usage & Plan Limits (usage-service — real, implemented, see Chapter 5/10 and the [integration reference](../frontend-integration/10-usage-service.md))
- [ ] `GET /usage` wired into the Dashboard (and anywhere else a creator should see plan consumption),
      rendering `limit`/`remaining: -1` as "Unlimited"
- [ ] Warning surfaced before `remaining` hits zero on `monthly_dm`/`monthly_comments`/`automation_runs`
      specifically — these three never produce a live, catchable error anywhere in the app
- [ ] Plan-limit `403`s detected via `errors[0].message === "limit_exceeded"`, **not** `errors[0].code`
      (this error type never populates `code`) — on `POST /automation`, `POST /message-templates`,
      `POST /automation/{id}/workflow`
- [ ] `GET /oauth/callback`'s `reason=account_limit_reached` redirect handled with an upgrade prompt,
      distinct from every other OAuth failure reason
- [ ] Plan-limit `403`s never confused with capability-gate `403`s in the same error handler — both are
      status `403` but need entirely different UI (upgrade prompt vs. onboarding redirect)
- [ ] "X of Y used" indicators for the 5 resource metrics (`accounts`, `automations`, `workflow_steps`,
      `message_templates`, `active_workflows`) built from list-endpoint array lengths + `GET
      /plans/current`'s `limits` — confirmed **not** built against a nonexistent summary endpoint (none
      exists for these five)
- [ ] Confirmed no screen calls `usage-service`'s `/api/v1/internal/*` — internal/Admin-Panel-only

## Capability Gate / Onboarding
- [ ] Derived onboarding-step selector (§7.4) implemented from `GET /me` + `GET /instagram/status`
- [ ] All five 403 codes routed to the correct screen
- [ ] Google-only-account phone-verification path reachable post-signup
- [ ] Onboarding checklist widget on Dashboard (recommended, not required)

## State Management
- [ ] `authStore` (Zustand) — tokens + status only, no server-state duplication
- [ ] `registrationStore` (Zustand) — ephemeral, never persisted
- [ ] Onboarding step — derived selector, not its own store
- [ ] React Query cache — every query from [Chapter 13](13-react-query-guide.md) present with its
      documented `staleTime`/`retry`
- [ ] Full invalidation map implemented ([Chapter 13 §13.4](13-react-query-guide.md#134-invalidation-map))

## Mobile (Expo)
- [ ] `expo-secure-store` for refresh token
- [ ] Web Google: authorization-code flow (not id-token-only) to `POST /auth/google/callback`, HTTPS
      `redirect_uri` on the Web client, `code_verifier` only when PKCE was used
- [ ] Native Google: Google Sign-In SDK `serverAuthCode` (Web client as `webClientId`) posted with
      `redirect_uri: ""` (backend forwards it since 2026-10-14); keep switched off until device-tested
      ([Chapter 15 §15.2](15-mobile-integration.md#152-google-sign-in-expo--web-works-native-pending-device-test))
- [ ] No `expo-auth-session` custom-scheme (`sendlo://`) Google redirect on native
- [ ] Sign in with Apple (iOS): nonce = SHA-256 hex sent to Apple, raw value to the API; single-use
      tokens; `409 ACCOUNT_LINK_REQUIRED` / `422 APPLE_EMAIL_REQUIRED` handled; button hidden on `404`
      ([Chapter 15 §15.2A](15-mobile-integration.md#152a-sign-in-with-apple-ios--backend-ready-flag-off))
- [ ] `expo-web-browser` `openAuthSessionAsync` for both Google and Instagram OAuth
- [ ] Deep-link scheme registered and handled for Instagram callback
- [ ] `AppState` resume handling (proactive refresh + `qk.sessions`/`qk.instagramStatus` invalidation)
- [ ] Offline detection banner (NetInfo), no offline mutation queueing

## Web (Next.js)
- [ ] Token-storage strategy chosen and documented (client-held vs. server-vault — see
      [Chapter 16 §16.1](16-web-integration.md#161-token-storage-on-web))
- [ ] Middleware presence-check redirect (not a security boundary, just a UX optimization)
- [ ] Route protection via `AuthProvider` + `CapabilityGate`, not middleware alone
- [ ] OAuth callback pages are public routes with no auth guard
- [ ] CORS origins registered on all three backend services for every deploy target including previews

## Error Handling
- [ ] All three envelope shapes mapped (typed / schema / generic)
- [ ] Single `getDisplayMessage()` utility used everywhere — no inline raw error strings
- [ ] All 401/403/404/409/422/429/500/502 behaviors match [Chapter 10](10-error-handling.md)'s table

## Loading / Empty / Retry
- [ ] Skeletons for automation list/detail, sessions, login history, Instagram accounts, media grid,
      message templates
- [ ] Button-loading on every mutation trigger
- [ ] Empty states for zero automations, zero Instagram accounts, zero synced media, zero templates
- [ ] Retry state on every failed query
- [ ] Offline banner distinct from generic error state

## Security
- [ ] No backend secret in any frontend bundle
- [ ] Refresh token never in plain/unencrypted storage on any platform
- [ ] JWT never decoded for authorization decisions beyond the proactive-refresh `exp` check
- [ ] CSP configured appropriately for the chosen web token-storage strategy

## Notifications — now implemented, see the dedicated chapter
- [ ] Preferences screen wired to `GET`/`PATCH /notifications/preferences` — merge semantics on `optional_channels`, not replace
- [ ] Device-token registration on app launch/focus (upsert, not create-once) for push
- [ ] In-app notification feed + unread-count badge + mark-read/mark-all-read
- [ ] Copy does not promise "you'll get a push notification" until real device delivery is confirmed (see [frontend-integration Chapter 11](../frontend-integration/11-notification-service.md))

## Explicitly Not Applicable — do not build against a nonexistent backend contract
- [ ] ~~Media/file upload~~ — see [§18.5](18-not-implemented.md#185-media-upload)
- [ ] ~~AI features~~ — see [§18.6](18-not-implemented.md#186-ai-features)
- [ ] ~~Workspace / Team / multi-user~~ — see [§18.7](18-not-implemented.md#187-workspace--team)
- [ ] ~~Chat / DM inbox reading~~ — see [§18.8](18-not-implemented.md#188-chat--dm-inbox)
- [ ] ~~Delivery history / DM log~~ — see [§18.9](18-not-implemented.md#189-delivery-history--dm-log)
- [ ] ~~Admin / role-based routes~~ — see [§18.10](18-not-implemented.md#1810-admin--role-system)
- [ ] ~~Outbound webhooks for third parties~~ — see [§18.11](18-not-implemented.md#1811-outbound-webhooks-for-third-party-developers)
- [ ] ~~Search endpoint~~ — see [§18.12](18-not-implemented.md#1812-search)
- [ ] ~~Server-side pagination / infinite scroll~~ — see [§18.13](18-not-implemented.md#1813-pagination-all-lists)
- [ ] ~~WebSocket / SSE / push realtime channel~~ — see [§18.14](18-not-implemented.md#1814-realtime-websocket--sse--push)
- [x] Editable display name (`PATCH /me`) + avatar upload/remove (`POST`/`DELETE /me/avatar`) — see [Chapter 5](05-api-integration-guide.md#patch-authme--profile-management)
- [ ] ~~Account merge~~ — no such flow exists; see [Chapter 4 §4.12 of the prior integration reference / this handbook's §on account merge](04-authentication-guide.md)
