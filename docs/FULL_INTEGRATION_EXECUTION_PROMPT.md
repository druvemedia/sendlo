# Sendlo — Full Service Integration Execution Prompt

> Paste this whole thing into a coding session (Claude Code or similar) that has access to the
> **frontend repo**, with `backend/docs/frontend-handbook/` and `backend/docs/frontend-integration/`
> readable from that session (either in the same repo checkout, or copied in). This prompt asks for
> the **complete** integration of every real backend service — not a phased kickoff brief, not a
> subset. Use `FRONTEND_TEAM_KICKOFF_PROMPT.md` instead if you want phased, reviewable delivery; use
> this one when you want everything built in one continuous pass.

---

## Task

Integrate the Sendlo frontend (Next.js web, and/or Expo mobile — confirm which before starting if not
obvious from the repo) with **all four** real backend services, completely, end to end:

1. **`auth-service`** — registration (OTP-first, dual-identifier), login (password + Google), token
   refresh/rotation, sessions, login history, logout, password/email/phone change, profile.
2. **`instagram-service`** — OAuth connect flow, connection status, account list/disconnect.
3. **`automation-service`** — full CRUD on automation rules, the capability gate.
4. **`payment-service`** ("Payment Service 2.0") — plan catalog, checkout (one-time/MANUAL-renewal
   Razorpay orders + AUTO recurring Razorpay subscriptions, both opened in-app via the same Checkout.js
   widget), checkout-verify + session-poll post-checkout flow, billing status/portal, subscription
   cancel/resume/manual-renew/change-plan, payment history + retry, invoice history.

Plus the infrastructure every one of them depends on: the **Nginx gateway** base-URL model, the shared
response envelope, the API client/interceptor/refresh-mutex layer, and the standard error handling that
applies identically across all four services.

**Ground truth — do not deviate from it:**
- `backend/docs/frontend-handbook/` — 22 chapters, the primary and most detailed reference.
- `backend/docs/frontend-integration/` — a secondary cross-reference covering the same facts.
- Both were generated directly from the backend source and corrected after several prior gaps (a missed
  `payment-service`, a missed Nginx gateway, and — most recently — `payment-service` itself growing
  substantially into "Payment Service 2.0"; see [`PAYMENT_SERVICE_V2_AUDIT.md`](PAYMENT_SERVICE_V2_AUDIT.md))
  — treat them as accurate and current, but if you find the real backend disagreeing with either doc
  set, **the backend is authoritative**; flag the discrepancy in your final report rather than silently
  resolving it either way.

**Non-negotiable rules:**
- Never invent an endpoint, field, status code, default value, or behavior not documented in
  `05-api-integration-guide.md` (handbook) / `02-api-reference.md` + `08-payment-service.md`
  (integration set). If you think something "probably exists" because it's typical for this kind of
  product, it does not — check `18-not-implemented.md` before assuming, and if it's not there either,
  stop and ask rather than guessing.
- Match every field name/type/nullability exactly as given in `09-typescript-models.md` /
  `03-data-models-and-types.md` — no renaming, no "cleaning up" the wire format.
- Every response is the shared envelope (`{success, message, data, errors, metadata}`) — unwrap it in
  exactly one place.
- Billing is real and **not** a gate on anything else, and is **not gated** by the automation
  capability checks — build it as a first-class, fully independent section.
- Never build a payment integration against Stripe/PayPal/any provider other than **Razorpay** —
  confirm this explicitly if you find any pre-existing payment code using a different provider.

## Do this, completely, in one pass

### 1. Foundation
- Confirm/establish the folder structure from Chapter 2 (`api/`, `services/`, `hooks/`, `store/`,
  `types/`, `providers/`, `constants/`, `config/`).
- Build `config/env.ts` per Chapter 3 — decide and document Option A (single Nginx gateway base URL)
  vs. Option B (four direct per-service base URLs) for this specific deployment, and wire the actual
  `.env`/`.env.example` files accordingly.
- Build the complete API layer from Chapter 8: `types/envelope.ts`, `services/error.ts` (`ApiError`),
  `services/refresh.ts` (the single-flight refresh mutex — this is not optional, a race here silently
  logs users out), `services/interceptor.ts` (`apiRequest`), and all four `api/*.ts` files
  (`auth.ts`, `instagram.ts`, `automation.ts`, `payment.ts`).
- Build every TypeScript interface from Chapter 9 (`types/auth.ts`, `types/instagram.ts`,
  `types/automation.ts`, `types/payment.ts`) — all of them, not a subset.
- Set up the React Query client with the defaults from Chapter 13 §13.6, and define the complete `qk`
  query-key object from §13.1 (every key for every domain, including payment).

### 2. Auth-service — full integration
Every endpoint in Chapter 5's auth-service section, every hook in Chapter 13, every screen in Chapter 6
§6.4–6.6 and §6.13–6.16: registration (all 5 steps + resend + add-identifier), login, Google sign-in
(authorization-code flow, correct OAuth client type), forgot/reset password, change password (current
session survives), change email (start/verify, 10-min TTL), change phone (start/verify — this is also
the Google-signup phone-completion path), sessions list + `is_current` handling, revoke-all (which also
logs out the caller), login history (distinct shape from sessions), refresh rotation with reuse
detection, logout, `GET /me`. Wire the `authStore` (Chapter 7 §7.2) and the silent-refresh timer
(Chapter 4 §4.8, Chapter 8 §8.3) into an `AuthProvider`.

### 3. Instagram-service — full integration
`POST /oauth/connect` (real browser redirect / system browser, never a background fetch),
`GET /oauth/callback` (all 5 always-200 branches handled explicitly — success, denied,
missing-params, invalid-state, no-IG-account-found), `GET /accounts`,
`POST /accounts/{id}/disconnect`, `GET /instagram/status` (with the conditional, self-terminating
polling from Chapter 13 §13.2). Build the derived `useOnboardingStep()` selector (Chapter 7 §7.4) from
`GET /me` + `GET /instagram/status`, and the `<CapabilityGate>` route guard (Chapter 14 §14.2) that
uses it.

### 4. Automation-service — full integration
`POST /automation` (all 8 fields, all 5 match types, client-side REGEX pre-validation),
`GET /automation` (list), `GET /automation/{id}` (detail), `PATCH /automation/{id}` (partial-field
semantics — explicit `null` vs. omitted for `link`/`max_triggers_per_user`; optimistic `enabled`
toggle with rollback per Chapter 7 §7.9; the dual-cause `409` handled with universal
refetch-and-reapply), `DELETE /automation/{id}` (soft delete, confirm dialog). Every one of these five
routes must handle the five capability-gate `403` codes by routing to the correct onboarding screen,
not by showing a raw error.

### 5. Payment-service — full integration (real, not a placeholder; "Payment Service 2.0")
`GET /plans` (the `{features, plans}` catalog — **not** a bare array; `plans` includes synthesized,
non-purchasable Free/Enterprise entries with `id: null`, never checkout those), `GET /plans/{id}`,
`GET /plans/current`, `GET /billing/status`, `POST /checkout/order` (both `checkout_type` branches — one-
time/MANUAL-renewal order and AUTO recurring subscription — **both opened in the same in-app Checkout.js
widget**, just in a different mode; `short_url` is a fallback link only, never the primary redirect; body
is `{ plan_id, renewal_mode? }` with a client-generated `Idempotency-Key` on every attempt, button
disabled immediately on tap), `POST /checkout/verify` (call immediately when the widget's `handler`
fires — signature check only, activates nothing), `GET /checkout/session/{id}` (poll this for the
post-checkout success/failure screen, `id` being the `payment_id` or `subscription_id` from the checkout
response), `GET /subscription` (`404` treated as "no subscription yet," not an error), `POST
/subscription/cancel` (period-end default, immediate as a secondary confirmed action), `POST
/subscription/resume`, `POST /subscription/manual-renew` (MANUAL only), `POST /subscription/change-plan`
(upgrade/downgrade, `immediate`|`next_cycle`), `GET /payments` + detail, `POST /payments/{id}/retry`,
`GET /invoices`. Build the checkout-verify + session-poll flow (Chapter 5's PAYMENT-SERVICE section,
Chapter 6 §6.17) — the widget's client-side success callback is never sufficient on its own, and neither
is polling the older `GET /subscription`/`GET /payments` endpoints for this specific purpose. Confirm and,
if necessary, correct: `RAZORPAY_KEY_ID` present in frontend env (fine, not secret);
`RAZORPAY_KEY_SECRET`/`RAZORPAY_WEBHOOK_SECRET` absent from anywhere frontend-reachable. Full detail and
audit: [`PAYMENT_SERVICE_V2_AUDIT.md`](PAYMENT_SERVICE_V2_AUDIT.md).

### 6. Cross-cutting, for all four services at once
- Error handling (Chapter 10): all three envelope shapes, the full status-by-status catalog, the
  single `getDisplayMessage()` utility, the capability-code router, the generic-`NOT_FOUND`/`CONFLICT`
  caveat for payment-service's typed exceptions (they share a generic code — distinguish by endpoint +
  message, not by a per-case code that doesn't exist).
- Loading states (Chapter 11): skeletons for every list/detail screen across all four domains, button
  loading on every mutation, empty states, retry/offline states.
- Forms (Chapter 12): email/phone/OTP/password validation mirrors, the automation form's full field
  set, no payment form fields beyond `plan_id` (never let a user edit amount/currency).
- Navigation (Chapter 14): all four route classes (public, guest-only, protected, capability-gated) —
  remembering **billing routes are protected but NOT capability-gated**.
- Platform wiring: Chapter 15 (Expo — secure storage, deep links for Instagram OAuth,
  `react-native-razorpay` for the in-app checkout widget on **both** checkout types, app-resume
  handling) or Chapter 16 (Next.js — token-storage strategy, middleware, SSR/CSR boundaries), whichever
  platform(s) this repo targets. There is no Razorpay hosted-page redirect/deep-link to wire in the
  primary flow anymore (Payment Service 2.0) — `short_url` is a fallback link only.
- Reusable components (Chapter 17): build the shared library once, use it for all four domains'
  screens — do not hand-roll one-off buttons/inputs/skeletons per domain.
- Chapter 18 placeholders: for anything still genuinely unimplemented (notifications, media
  upload, AI, workspace/team, chat, delivery history, admin, outbound webhooks, search — **billing and
  analytics are no longer on this list, both are real and implemented, see Chapter 18 §18.2/§18.3**) that has
  existing design/mockups, build the screen shell disabled with a "Coming soon" label — never silently
  drop it, never fake success. **Billing is not on this list — it must be fully real.**

## Definition of done

Every relevant row in `22-integration-checklist.md` is checked, for **all four services**, not just
auth. Every scenario in `20-testing-guide.md` — including the payment-specific scenarios in §20.5a and
the Nginx-routing scenarios in §20.9a — has actually been exercised against a running backend
(docker-compose stack), not just implemented and assumed correct. Before declaring this done, walk the
full `21-production-checklist.md` once, end to end, across all four services and billing.

Specifically confirm these easy-to-miss correctness points, since they've each caused real bugs before:
- `GET /oauth/callback` is always HTTP 200 — verify the failure branches with a real consent-denial
  test, not just the success path.
- The refresh-token single-flight mutex survives real concurrency (two tabs / a foreground request
  racing a background one).
- `PATCH /automation/{id}`'s `409` is handled with refetch-and-reapply regardless of which of its two
  causes triggered it.
- `POST /checkout/order`'s widget callback never marks a purchase complete by itself — only
  `POST /checkout/verify` + the post-checkout poll of `GET /checkout/session/{id}` does.
- No automation-service feature is gated by subscription/plan status anywhere in the app.

## Report back

When finished (or when blocked), report: which checklist rows are complete per service, which are
blocked and why, any place the real backend disagreed with the docs (treat the backend as ground truth
and flag the doc as needing an update, don't silently paper over the mismatch), and a plain-language
summary of what a QA pass should focus on first.
