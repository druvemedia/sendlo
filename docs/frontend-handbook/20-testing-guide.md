# 20. Testing Guide

How to test every feature against the **real** backend behavior documented in this handbook — not
generic testing advice. Run these against a local docker-compose stack (all four services + Postgres +
Redis + RabbitMQ) unless noted.

## 20.1 Registration

- Start with email only → verify OTP → confirm `next_step === "add_missing_identifier"` → add phone →
  verify OTP → confirm `next_step === "set_password"` → set password → confirm tokens returned and
  `GET /me` shows both `email_verified` and `phone_verified` true.
- Repeat starting with phone only, to cover the symmetric path.
- Submit both email and phone (or neither) to `/register/start` → expect `422`.
- Register with an email that already has an account → expect `409`.
- Enter a wrong OTP code 5 times → expect the 6th attempt to be `429` and the code invalidated
  (subsequent correct-code submission should now fail as "expired/not found" — confirm it does).
- Request a resend before 60 seconds has elapsed → expect `429`.
- Let a registration sit for 31 minutes → confirm any subsequent call returns `404`.
- Submit a weak password (`"abc"`, `"alllettersnodigit"`, `"12345678"`) → confirm all three policy
  rules are individually testable via distinct inputs, and `errors[]` names each violated rule.

## 20.2 Login

- Correct identifier + password → tokens returned, `GET /me` succeeds with the bearer token.
- Wrong password, 1–9 times → each returns `401 "Invalid credentials"`.
- Wrong password a 10th time within 15 minutes → expect `429`, **even with the correct password on the
  11th attempt** — confirm the lock is time-windowed, not attempt-cleared by a correct guess.
- Log in with a phone number instead of email, same account → confirm identical success behavior.
- Log in to a deliberately-deactivated account (if you have a way to set `is_active=false` in a test
  fixture) → confirm identical `401 "Invalid credentials"` (no enumeration signal).

## 20.3 Google

- Full flow with a real (or sandboxed) Google test account, brand new email → confirm account created
  with `phone: null`, `phone_verified: false`.
- Same Google account, second login → confirm it logs into the **same** account (not a duplicate).
- A Google account whose email matches an existing **verified** Sendlo account (created via password
  registration) → confirm auto-link (`google_linked: true` afterward) and that a security-notice email
  is attempted (check your SMTP dev-catcher, e.g. Mailhog).
- A Google account whose email matches an existing **unverified** account → confirm `409`, and that the
  existing account remains un-linked.
- `google/unlink` with no password set → confirm `422`. Set a password first, retry → confirm success
  and `google_linked: false` afterward on `GET /me`.

## 20.4 Instagram

- `POST /oauth/connect` → confirm a valid Meta authorization URL is returned containing your configured
  `state`.
- Complete the real Meta consent flow (requires a real/test Meta app + Facebook Page with a connected IG
  professional account) → land on your callback page → confirm `GET /oauth/callback` returns
  `InstagramAccountResponse` and **HTTP 200** (not a redirect, not a 3xx).
- Deny consent on Meta's screen → confirm the callback returns `{error, error_description}` at
  **HTTP 200** — verify your error-branching logic actually catches this (this is the single most
  commonly mis-tested case, since a naive HTTP client wrapper assumes 200 = success).
- Replay an already-used `state` value (e.g. reload the callback URL) → confirm
  `"Invalid, expired, or already-used OAuth state"`.
- `GET /instagram/status` before connecting → `connected: false`. After connecting → `connected: true,
  token_valid: true`. After `POST /accounts/{id}/disconnect` → `connected: false` again.
- Confirm polling logic in your app actually **stops** once `connected: true` — a bug here silently
  burns battery/network on mobile indefinitely.

## 20.5 Automation CRUD

- Create with each of the 6 `match_type` values; for `REGEX`, test one valid pattern and one
  intentionally invalid one (e.g. unbalanced parentheses) → confirm the invalid one returns `422` with
  the Python regex-compiler error text in `errors[]`.
- Create with `match_type: "ANY_COMMENT"` and no `keyword` at all → confirm `201` and `keyword: "Any
  comment"` in the response. Create a second one with an explicit custom `keyword` → confirm it's stored
  verbatim. Test that plain text, an emoji-only comment, and a punctuation-only comment against
  `POST /automation/test` all report `matched: true` for an `ANY_COMMENT` automation.
- Create an `ANY_COMMENT` automation and a keyword automation on the same account with the keyword
  automation at a higher `priority` → confirm a matching comment triggers the keyword automation, not
  the catch-all. Flip the priorities → confirm the catch-all wins instead.
- Create two automations on the same account with colliding keywords after normalization (e.g.
  `"Link"` then `"  link  "`) → confirm the second is rejected `409`.
- Delete the first, then retry creating the second with the same keyword → confirm it now succeeds (soft
  delete frees the keyword).
- `PATCH` with only `{enabled: false}` → confirm every other field is unchanged on refetch.
- `PATCH` with `{link: null}` on an automation that has a link set → confirm the link is cleared.
  `PATCH` with an empty body `{}` → confirm nothing changes (all fields `exclude_unset`).
- Simulate a concurrent-edit conflict: fetch the same automation in two tabs, edit and save in tab A,
  then edit and save (with a stale in-memory copy) in tab B → confirm tab B's save returns `409` and
  your UI's refetch-and-reapply flow works as documented in
  [Chapter 5](05-api-integration-guide.md#patch-automationautomation_id).
- Attempt any of the 5 CRUD calls before satisfying the capability gate (e.g. on a brand-new,
  Instagram-not-yet-connected account) → confirm the correct `403` code per
  [Chapter 4 §4.11](04-authentication-guide.md#capability-gates) and that your app routes to the right
  onboarding screen rather than showing a raw error.

## 20.5a Billing (payment-service)

- `GET /plans` → confirm both one-time (`ONE_TIME`) and recurring (`MONTHLY`/`YEARLY`) plans render
  correctly, grouped/labeled by `billing_interval`.
- One-time checkout: `POST /checkout/order` against a `ONE_TIME` plan → confirm `checkout_type: "order"`
  and that the returned `order_id`/`amount`/`currency` actually open Razorpay's test-mode Checkout.js
  widget correctly. Complete a test payment (Razorpay provides test card numbers) → confirm `GET
  /payments` eventually shows a `CAPTURED` row (this requires the webhook + outbox worker to actually
  run — verify against a real local stack, not a mocked response).
  Then repeat with a Razorpay test card configured to **fail** → confirm `GET /payments` shows `FAILED`
  with `error_code`/`error_description` populated, and that your UI's "processing" polling state
  correctly resolves to a failure message rather than spinning forever.
- Recurring checkout: `POST /checkout/order` against a `MONTHLY`/`YEARLY` plan → confirm
  `checkout_type: "subscription"` and a `short_url`. Complete the hosted mandate-authorization flow →
  confirm `GET /subscription` eventually shows `status: "TRIAL"` (if the plan has `trial_days > 0`) or
  `"ACTIVE"` (if not).
- Attempt a second checkout while a non-terminal subscription already exists → confirm `409
  SubscriptionAlreadyExists`.
- Double-click the "Subscribe" button rapidly on the same plan → confirm only one order/subscription is
  actually created server-side (the plan-scoped fallback idempotency key, or your own client-generated
  `Idempotency-Key`, should prevent a duplicate charge) — verify by checking `GET /payments`/`GET
  /subscription` doesn't show two rows for the double-click.
- `POST /subscription/cancel` with default body (`cancel_at_period_end: true`) → confirm `status`
  does **not** immediately change, only `cancel_at_period_end` does; then `POST
  /subscription/resume` → confirm it flips back with zero Razorpay-side calls needed (fast, no
  processing delay).
- `POST /subscription/cancel` with `cancel_at_period_end: false` → confirm `status` becomes
  `CANCELLED` immediately, and that a second cancel attempt now returns `409
  SubscriptionAlreadyTerminal`.
- `GET /invoices` → confirm rows appear after a successful subscription charge (this depends on
  Razorpay's `invoice.paid` webhook — may take longer to land than `payment.captured`/
  `subscription.activated`; don't assume it arrives in the same instant).
- Confirm no automation-service behavior changes based on subscription status — create/read/update/
  delete an automation with **no** active subscription at all, and confirm it behaves identically to
  having one (per [Chapter 1 §1.6](01-project-overview.md#16-service-responsibilities-frontend-relevant-summary),
  this is expected, not a bug).

## 20.6 Sessions & Logout

- Log in from two different "devices" (two browsers, or a browser + your Expo app) with distinct
  `device_id`/`device_name` → confirm `GET /sessions` shows both, with `is_current` correctly flagged
  per-caller.
- `POST /sessions/revoke-all` from device A → confirm device A itself is also logged out (not just
  device B) — this is a common integration bug (teams sometimes assume "revoke-all" means "revoke
  others").
- `POST /password/change` → confirm the **current** session survives (can still call `GET /me` with the
  same access token) while a second device's session is now invalid on its next `/refresh`.
- `POST /password/reset` (the logged-out flow) → confirm **every** session, including what would have
  been "current" had you been logged in, is revoked — there is no tokens response to test with directly
  here, so verify by attempting to `/refresh` a pre-existing token from before the reset and confirming
  it now fails.

## 20.7 Error Handling

- Trigger at least one real example of each status code documented in
  [Chapter 10](10-error-handling.md): 401, 403 (all five capability codes), 404, 409 (both causes on
  automation PATCH), 422 (both schema and business-rule sub-cases), 429 (at least the OTP cooldown and
  the login brute-force lock), 502 (hardest to trigger deliberately — e.g. temporarily point
  `GOOGLE_CLIENT_SECRET`/Meta app config to something invalid in a throwaway test environment, never in
  shared staging).
- Confirm your app's UI response matches the table in [Chapter 10 §10.2](10-error-handling.md#102-status-by-status-catalog-and-required-frontend-behavior)
  for each.

## 20.8 Expired Tokens & Refresh

- Manually shorten `ACCESS_TOKEN_EXPIRE_MINUTES` to `1` in a local `.env` for this test only → confirm
  the app's proactive silent refresh keeps the session alive across a >1-minute idle period with no
  visible interruption.
- Simulate a **reuse** scenario: capture a refresh token, use it once successfully, then manually replay
  the same (now-stale) token via a raw HTTP call (curl/Postman) → confirm the backend returns `401
  "Refresh token reuse detected; session revoked"`, and confirm your app's real session (which has
  since rotated to a newer token) is now **also** logged out on its next call — this proves your app
  correctly treats reuse-detection as session-wide, not per-token.
- Kill network connectivity mid-refresh (e.g. airplane mode toggle on a physical device) → confirm the
  single-flight mutex doesn't get stuck (a second app resume should retry cleanly, not hang forever on
  a dangling in-flight promise).

## 20.9 Offline / Network Failure

- Toggle airplane mode / disconnect network, then attempt: viewing a cached automations list (should
  still render from cache), creating an automation (should fail gracefully with an offline-specific
  message, not a generic 500-style error), logging in fresh with no cache (should show a clear
  "you appear to be offline" state, not an infinite spinner).
- Reconnect network → confirm affected queries automatically recover (React Query's default refetch-on-
  reconnect) without requiring an app restart.

## 20.9a Nginx gateway routing (if using Option A base-URL config)

- Confirm every path (`/api/v1/auth/*`, `/api/v1/oauth/*`, `/api/v1/accounts*`, `/api/v1/instagram/*`,
  `/api/v1/automation*`, `/api/v1/plans`, `/api/v1/checkout`, `/api/v1/subscription`,
  `/api/v1/payments`, `/api/v1/invoices`) resolves identically whether called directly against a
  service's own port or through `http://localhost` (local Nginx) — see
  [Chapter 1 §1.2](01-project-overview.md#12-system-architecture) for the full routing table.
- Specifically test `GET /api/v1/automation` (no trailing slash) through Nginx — the gateway config
  deliberately avoids a trailing-slash location for this and `/api/v1/accounts`/`/api/v1/webhook`,
  since Nginx's own trailing-slash redirect behavior doesn't match these bare-path FastAPI routes. If
  your API client ever appends a trailing slash to a request URL, this is where it would silently break
  only when routed through Nginx (not when calling the service directly) — worth a specific regression
  test.
- Restart a backend container independently of Nginx (e.g. `docker compose restart auth-service`) while
  Nginx keeps running, then immediately make a request through Nginx → confirm it still routes
  correctly rather than hanging/502ing (Nginx re-resolves upstream DNS every ~10s; a stale connection
  pool entry should not cause a lasting outage).

## 20.10 Cross-cutting

- Run the full registration → capability-gate → automation-create happy path end-to-end at least once
  per release on **both** the Next.js and Expo clients, since they share the `api/`/`hooks/` layer but
  have platform-specific OAuth/deep-link/storage wiring that can diverge (see
  [Chapter 15](15-mobile-integration.md) / [Chapter 16](16-web-integration.md)).
- Confirm `X-Request-ID` is visible somewhere in your dev tooling (network tab / logs) for every request
  — if it's missing, your interceptor isn't reading response headers correctly.
