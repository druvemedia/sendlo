# Environment Variables, Production Best Practices, and Integration Checklist

## 18. Environment Variables (frontend-relevant)

None of the backend's own `.env` values (JWT secrets, DB credentials, SMTP/MSG91/Meta app secrets,
`TOKEN_ENCRYPTION_KEY`) should ever reach frontend code or bundles — they are server-only. What your
**frontend** needs configured, derived from the backend's actual, real configuration:

```bash
# One base URL per service — no gateway exists yet, see Overview §2.3
NEXT_PUBLIC_AUTH_API_URL=http://localhost:8015/api/v1
NEXT_PUBLIC_INSTAGRAM_API_URL=http://localhost:8016/api/v1
NEXT_PUBLIC_AUTOMATION_API_URL=http://localhost:8017/api/v1
# webhook-service (:8018) is never called by the frontend — do not add a URL for it here.
NEXT_PUBLIC_ANALYTICS_API_URL=http://localhost:8020/api/v1
# analytics-service — creator routes only (GET/POST /api/v1/analytics/*). Never add a URL/env var for
# /api/v1/platform-analytics/* — it has no public route and must never be called from this app, see
# Chapter 9's "Platform analytics" section.

# Google Sign-In (authorization-code flow — see Authentication §4)
# This must be the SAME client id the backend's GOOGLE_CLIENT_ID env var is configured with,
# and must be a "Web application" OAuth client in Google Cloud Console (not "Installed"/Android/iOS),
# since the backend performs a server-side code exchange with a client_secret.
NEXT_PUBLIC_GOOGLE_CLIENT_ID=<same value as backend GOOGLE_CLIENT_ID>
NEXT_PUBLIC_GOOGLE_REDIRECT_URI=https://app.sendlo.app/auth/google/callback

# Instagram/Meta OAuth (Authentication §01, API Reference "oauth/connect")
# The frontend does not need Meta's app id/secret — instagram-service builds the authorization_url
# server-side. The frontend only needs to know which page to render the OAuth callback on, matching
# instagram-service's META_REDIRECT_URI configuration.
NEXT_PUBLIC_INSTAGRAM_OAUTH_CALLBACK_PATH=/instagram/callback
```

There is **no separate storage/CDN URL** to configure (MinIO exists, but image URLs come back absolute
from the API and are served through the API host — see
[§8](05-errors-realtime-pagination-uploads.md#8-file-upload)), **no separate WebSocket URL** to configure
(the WhatsApp stream lives on the API host — derive `wss://…/api/v1/whatsapp/realtime/stream` from the
base URL; see [§9](05-errors-realtime-pagination-uploads.md#9-real-time-features)),
and **no feature-flag service** to configure (this backend's only "feature flags" are backend-internal
`.env` toggles like `REQUIRE_INSTAGRAM_CONNECTION`, `ENABLE_METRICS`, `ENABLE_TRACING` — none are
exposed to or need to be known by the frontend; the capability-gate 403 codes are how the frontend
learns about `REQUIRE_INSTAGRAM_CONNECTION`'s effective value at runtime, not a flag it reads itself).

### 18.1 Reference: what each backend's own `.env` actually configures (for context, not for the frontend to set)

| Service | Notable env vars | Frontend-relevant? |
|---|---|---|
| all services | `JWT_SECRET_KEY`, `JWT_ISSUER=sendlo`, `JWT_AUDIENCE=sendlo-api`, `ACCESS_TOKEN_EXPIRE_MINUTES=15`, `REFRESH_TOKEN_EXPIRE_DAYS=30` | Only the two expiry numbers matter to the frontend, and only indirectly — via the `expires_in` field already returned in every token response; never hardcode 15/30 client-side |
| all services | `CORS_ORIGINS` (default `["*"]`) | Must include your frontend's origin(s) in non-dev environments, or every request will fail CORS preflight — a backend deployment concern, but worth flagging to whoever configures each service's `.env` when a new frontend origin (e.g. a staging Vercel preview URL) is added |
| auth-service | `OTP_LENGTH=6`, `OTP_EXPIRE_SECONDS=300`, `OTP_RESEND_COOLDOWN_SECONDS=60`, `OTP_MAX_ATTEMPTS=5` | Yes — size your OTP input (6 digits), your resend-cooldown countdown (60s), and your "too many attempts" messaging off these; if a deployment changes them, `OTP_LENGTH` in particular would require a frontend input-length change |
| auth-service | `GOOGLE_CLIENT_ID`, `GOOGLE_REDIRECT_URI` | Yes — must match your frontend's Google client id / redirect URI exactly, see above |
| instagram-service | `META_REDIRECT_URI`, `MESSAGING_WINDOW_HOURS=24` | `META_REDIRECT_URI` must match your OAuth callback page's actual URL; `MESSAGING_WINDOW_HOURS` is backend-internal-only today (affects whether a DM ever gets sent, not exposed via any endpoint) |
| automation-service | `REQUIRE_INSTAGRAM_CONNECTION=true` | Indirectly — determines whether `INSTAGRAM_NOT_CONNECTED`/`INSTAGRAM_RECONNECT_REQUIRED` 403s can ever occur in a given environment; a demo/dev deployment may set this `false`, so your onboarding gate should not assume Instagram connection is always required — check the actual 403 responses, don't hardcode the assumption |

---

## 19. Production Best Practices

Scoped to what this specific backend actually requires/rewards — not a generic frontend-performance
checklist.

- **Token rotation discipline**: the single most backend-specific correctness requirement in this whole
  API. Always replace **both** stored tokens after every `/refresh`, single-flight concurrent refresh
  attempts (§04 §9), and treat *any* `401` from `/refresh` as terminal (hard logout) — this backend
  actively revokes a session and denies all further refreshes the instant it detects reuse, so a buggy
  frontend that fires two refreshes in a race will self-inflict a logout.
- **Never poll faster than needed**: `GET /instagram/status` is the only endpoint meant to be polled at
  all, and only while actively waiting on an OAuth redirect round-trip — stop polling once `connected`
  is true or the user navigates away. This backend has no push channel to eventually replace polling
  with; don't build a "temporary" 2-second global poller you forget to remove.
- **Respect the documented rate limits and cooldowns** (all cataloged per-endpoint in
  [API Reference](02-api-reference.md)) — client-side, disable the relevant button/action for the
  known cooldown window (OTP resend: 60s; login after a failed attempt: no client-side lock needed
  until the 10-failure/15-min server lock, but don't auto-retry a failed login) rather than letting the
  user hammer the server into a 429 and then reacting.
- **Idempotency on the client side, matching the backend's own idempotency model**: `register/set-password`,
  automation `create`, and Instagram `disconnect` are all safe to naturally dedupe (the backend's own
  unique constraints/idempotency keys protect against a genuine double-submit), but a double-tapped
  "connect Instagram" button still opens two Meta OAuth flows in two tabs — disable the button
  immediately on click, don't rely on the backend to paper over a UI-level double-submit for anything
  that triggers a **redirect**.
- **Encryption/security is entirely server-side** — `instagram_accounts.access_token` is Fernet-encrypted
  at rest and never serialized into any API response (confirmed: it's absent from
  `InstagramAccountResponse`). The frontend never sees a raw Meta access token and never needs to store
  one — don't build any client-side handling for it.
- **Security headers are already set server-side** (`X-Content-Type-Options`, `X-Frame-Options: DENY`,
  `Strict-Transport-Security`, `Referrer-Policy`, `Permissions-Policy` — see
  `sendlo_shared/middleware/SecurityHeadersMiddleware`) on every response from every service — no
  frontend action needed, but don't fight them (e.g. don't attempt to iframe the app; `X-Frame-Options:
  DENY` blocks it backend-side unconditionally).
- **Correlation ids for support**: capture `X-Request-ID` from every response (success or failure) into
  your own error/telemetry reporting. Because this id threads through backend logs *and* RabbitMQ
  event `correlation_id`s across all four services, it's the single most useful piece of information
  you can hand a backend engineer debugging a user's report — far more useful than a timestamp alone.
- **Offline/background sync**: not meaningfully applicable to this API — there is no create-while-offline
  queueing pattern this backend supports (e.g. automation create is not designed to be replayed with a
  client-generated idempotency key; a duplicate `keyword` on retry-after-timeout will simply 409). Do
  not build an offline mutation queue against this API without first adding client-supplied idempotency
  keys server-side.
- **Error boundaries**: wrap each of the three domains (auth, instagram, automation) in your own error
  boundary so an unexpected `500`/malformed response in one (e.g. automation list rendering) doesn't
  take down an unrelated part of the app (e.g. the auth/session UI) that has nothing to do with it —
  they are, after all, three independent backend services that can independently degrade.
- **Accessibility**: no backend implication here beyond ensuring the capability-gate onboarding flow
  (§01 §9) — which is effectively a required multi-step wizard for every new user — is fully keyboard-
  and screen-reader-navigable, since every user hits it.

---

## 20. Integration Checklist

A frontend engineer can use this to verify coverage against the **real** API surface. Items under
"Not applicable" exist in the original brief's generic checklist but have no backing endpoint in this
backend — do not block a release on them, and do not silently build fake versions of them.

### Core auth
- [ ] Registration: start → verify-otp → (add-identifier → verify-otp) → set-password, all four
      `next_step` transitions handled
- [ ] Login (email or phone, single `identifier` field, no manual channel selection)
- [ ] Google Sign-In (authorization-code flow; handles auto-link vs. 409-unverified-conflict)
- [ ] Google unlink (with the two precondition 422s handled)
- [ ] Forgot / reset password (no-enumeration messaging preserved; redirect to login after reset, no
      tokens returned)
- [ ] Change password (current-session survives; other devices revoked)
- [ ] Change email (start/verify pair, 10-minute pending-change TTL handled)
- [ ] Change phone (start/verify pair, same TTL handling)
- [ ] Refresh (single-flight mutex; both tokens always replaced; reuse-detected 401 hard-logs-out)
- [ ] Logout (idempotent, single-device)
- [ ] Sessions list + `is_current` flag + revoke-all (which also logs out the caller)
- [ ] Login history (distinct shape from sessions — no `id`, no `is_current`)
- [ ] `GET /me` wired to the auth store on every successful auth mutation

### Instagram connection
- [ ] Connect flow: `POST /oauth/connect` → full browser redirect → your own callback page → correct
      branch handling of the **always-200** `GET /oauth/callback` response (error / missing / invalid
      state / no IG account found / success — five distinct outcomes, one status code)
- [ ] Polling `GET /instagram/status` after redirect-back, with a stop condition and a timeout fallback
- [ ] Accounts list (`GET /accounts`) correctly filters/labels connected vs. disconnected rows
- [ ] Disconnect flow + its effect on the capability gate

### Automations
- [ ] Create (all 8 optional fields; `instagram_account_id` sourced only from the user's own connected
      accounts — no server-side ownership check to fall back on)
- [ ] List (unpaginated, server-fixed order — do not build client sort controls that imply a server
      round-trip)
- [ ] Detail
- [ ] Update (partial-field semantics: omitted vs. explicit `null` for `link`/`max_triggers_per_user`;
      `409` handled for both duplicate-keyword and concurrent-edit causes, indistinguishable from the
      response — always safe-refetch on 409)
- [ ] Delete (soft-delete; understand the keyword becomes reusable afterward)
- [ ] `REGEX` match type: client-side pattern-compile validation mirrored ahead of submission (the
      500ms-1.5s worst-case matching cost is backend-internal, invisible to the frontend, but an
      obviously invalid pattern should be caught before a round trip)
- [ ] `dry_run` toggle understood by the team as "never actually sends a DM" — make sure this is
      clearly labeled in UI copy, since it silently changes the entire pipeline's terminal behavior

### Analytics (analytics-service — real, implemented, see Chapter 9)
- [ ] Overview KPI row + all six tab endpoints (`messaging`/`engagement`/`automation`/`followers`/
      `content`/`conversions`) wired to their own dedicated calls, not derived client-side from `overview`
- [ ] Period selector correctly triggers a refetch of every visible tab, including `custom` requiring
      both `date_from`/`date_to`
- [ ] `growth_pct: null` rendered as "New"/"—", never `0%`
- [ ] `GET /metric-definitions` response filtered by `audience !== "admin"` before driving any label
- [ ] Dashboard explicitly labeled as hourly-aggregated (not realtime); `period=today` handled as a
      known-empty special case, not a bug
- [ ] `POST /analytics/events` routed through one shared helper, sending only the nine allowlisted
      `event_name` values, always fire-and-forget (never awaited before a navigation/primary action)
- [ ] Confirmed no screen/service ever calls `/api/v1/platform-analytics/*` — internal/Admin-Panel-only,
      unauthenticated at the service level, not reachable through the public gateway
- [ ] Confirmed no client-side event is relied on to move a KPI number (business metrics come
      exclusively from backend domain events)

### Usage & plan limits (usage-service — real, implemented, see Chapter 10)
- [ ] `GET /usage` surfaced somewhere the creator can proactively check consumption — the only signal
      for `monthly_dm`/`monthly_comments`/`automation_runs`, which never produce a live `403`
- [ ] Plan-limit `403`s (from `POST /automation`, `POST /message-templates`,
      `POST /automation/{id}/workflow`) detected via `errors[0].message === "limit_exceeded"`, not
      `errors[0].code` — this error type never populates `code`
- [ ] `GET /oauth/callback`'s `reason=account_limit_reached` handled distinctly from every other OAuth
      failure reason
- [ ] Resource-metric "X of Y used" indicators (`accounts`/`automations`/`workflow_steps`/
      `message_templates`/`active_workflows`) derived from list-endpoint lengths + `GET
      /plans/current`'s `limits` — confirmed no summary endpoint was assumed to exist for these five
- [ ] Confirmed no screen ever calls `usage-service`'s `/api/v1/internal/*` — internal/Admin-Panel-only

### Capability gate / onboarding
- [ ] Derived `OnboardingStep` selector (§04 §2.2) built from `GET /me` + `GET /instagram/status`,
      **not** from a dedicated endpoint (none exists)
- [ ] All five 403 capability codes routed to the correct onboarding step
      (`EMAIL_NOT_VERIFIED` / `PHONE_NOT_VERIFIED` / `PASSWORD_NOT_SET` / `INSTAGRAM_NOT_CONNECTED` /
      `INSTAGRAM_RECONNECT_REQUIRED`)
- [ ] Google-only-account edge case (no phone yet) has a real "add + verify phone" path reachable
      post-registration, not just during the OTP registration flow

### Cross-cutting
- [ ] Error handling: all three envelope shapes (`AppException`, Pydantic validation, uncaught 500)
      mapped to UI, branching on `errors[0].code` where present
- [ ] Rate-limit / cooldown UI (OTP resend countdown, brute-force lockout messaging, distinct from a
      transient network error)
- [ ] `X-Request-ID` captured into telemetry/support tooling
- [ ] Silent refresh wired into the API client layer, proactive (before expiry) not purely reactive

### Not applicable — no backend endpoint exists (do not build)
- [ ] ~~File/media upload (image, video, thumbnail, chunked/resumable)~~ — not implemented, see §8
- [ ] ~~Billing / subscription / payment~~ — not implemented, see §00 §3.6
- [ ] ~~Chat / DM inbox reading~~ — not implemented, only outbound automated DMs exist
- [ ] ~~Notifications feed~~ — `AuthSecurityEvent` exists but has no consumer, see §16
- [x] ~~Analytics dashboard endpoints~~ — **correction: real and implemented**, see
      [Chapter 9](09-analytics-service.md) — moved out of this "not applicable" list
- [ ] ~~Webhooks-to-third-parties (outbound)~~ — the only "webhook" concept here is Meta calling
      Sendlo, not Sendlo calling a customer's URL
- [ ] ~~Admin login / role-based routes~~ — exactly one account type exists
- [ ] ~~Server-driven pagination, cursor or offset, on any list~~ — see §10; every list is a full array
- [ ] ~~WebSocket/SSE realtime channel~~ — see §9; polling only, and only for Instagram status
- [ ] ~~Search endpoint~~ — filter client-side over the already-fetched array
