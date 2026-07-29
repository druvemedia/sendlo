# Prompt: Audit Whether Payment/Billing Is Correctly Integrated in the Frontend

> **This prompt was rewritten after a correction.** An earlier version of this prompt (and the
> handbook it was based on) incorrectly claimed Sendlo's backend has no payment service at all. It
> does — a full `payment-service` (Razorpay-based: plans, checkout, subscriptions, payments, invoices)
> exists and is documented in `backend/docs/frontend-handbook/05-api-integration-guide.md`
> (PAYMENT-SERVICE section) and `backend/docs/frontend-integration/08-payment-service.md`. The audit
> below is reframed accordingly: instead of checking that payment code does **not** exist (the old,
> wrong framing), it checks that payment code **exists and is correctly wired to the real backend
> contract** — since a naive/incomplete/wrong-provider integration is now the more likely failure mode.

> Paste this into a session with access to the **frontend repo** (Claude Code, another AI coding
> assistant, or hand it to a developer as a manual audit checklist). It is written to produce a
> definitive assessment plus evidence, not a guess.

---

## Context

`payment-service` is real and implemented. Key facts the frontend must be built against (full detail
in the docs cited above):

- **Provider is Razorpay**, not Stripe/PayPal/anything else. If the frontend has Stripe code, that is a
  wrong-provider integration, not a correct one against a different-but-valid backend.
- **Two checkout paths**, selected by the plan's `billing_interval`: a one-time order
  (`checkout_type: "order"`, opened via Razorpay Checkout.js on web / `react-native-razorpay` on
  mobile) vs. a recurring subscription (`checkout_type: "subscription"`, a full-page redirect to
  Razorpay's own hosted `short_url`). A frontend that only handles one of these is incomplete.
- **`amount`/`currency` are never client-supplied** — `POST /checkout/order`'s body is only
  `{ plan_id }`. A frontend that sends or lets a user edit an amount is integrated against a contract
  that doesn't exist.
- **An `Idempotency-Key` header should be sent** on every checkout attempt (a client-generated string
  per attempt). Its absence isn't fatal (the backend falls back to a plan-scoped key) but is a
  correctness gap worth flagging.
- **The client-side widget's success callback is not proof of payment.** A correct frontend polls
  `GET /subscription`/`GET /payments` afterward for the real, webhook-confirmed status. A frontend that
  marks a purchase "complete" purely from the widget's callback has a real bug, not just a style issue.
- **`RAZORPAY_KEY_ID` is not secret** (safe in frontend env/bundles — equivalent to a Stripe
  publishable key) but **`RAZORPAY_KEY_SECRET`/`RAZORPAY_WEBHOOK_SECRET` must never appear anywhere in
  frontend code or config.**
- **Billing does not gate, and is not gated by, anything else** — automation creation works identically
  with or without an active subscription. A frontend that blocks automation features behind a
  subscription check has built a paywall the backend doesn't enforce.

Your job: **audit the frontend codebase and report the actual state of the payment/billing
integration** — present/absent/partial, correct/incorrect against the real contract, and any security
issues.

## What to search for

Run each of these against the full frontend repo (adjust tool syntax to whatever's available —
`grep`/`ripgrep`/IDE search):

1. **Payment SDK/package dependencies** — check `package.json` (and lockfile) for the **correct**
   dependency: `razorpay-checkout` / Razorpay's Checkout.js script tag (web), `react-native-razorpay`
   (Expo/RN). Separately flag any **wrong-provider** dependency present instead of or alongside it:
   `stripe`, `@stripe/stripe-js`, `@stripe/react-stripe-js`, `paypal`, `@paypal/react-paypal-js`,
   `braintree`, `square`, `paddle`, `lemonsqueezy`.
2. **API calls** — search for fetch/axios/React Query calls targeting `/plans`, `/checkout/order`,
   `/subscription`, `/subscription/cancel`, `/subscription/resume`, `/payments`, `/invoices`. For each,
   confirm the request shape matches the real contract (§ above and the API reference docs) — in
   particular, confirm `POST /checkout/order`'s body is exactly `{ plan_id }` with no amount field, and
   confirm an `Idempotency-Key` header is actually sent.
3. **Checkout completion logic** — find where the Razorpay widget's success handler/callback is wired,
   and confirm it triggers a **poll** of `GET /subscription`/`GET /payments` rather than immediately
   marking the purchase complete or navigating to a "success" screen. This is the single most likely
   correctness bug in a first-pass integration.
4. **Hardcoded/mocked plan or subscription state** — search for `isSubscribed`, `hasActivePlan`,
   `plan: "pro"`, `subscription_status`, or similar values set from local/mock state instead of
   `GET /subscription`'s real response. Also check whether any automation-related screen/hook reads
   this state to gate a feature — it shouldn't (see context above).
5. **UI components/screens** — find `Billing`, `Subscription`, `Upgrade`, `Plan`, `Checkout`,
   `Payment Method`, `Invoice`, `Pricing`. For each, determine whether it's: fully wired against the
   real endpoints (expected/correct), a disabled "Coming soon" placeholder (**now incorrect** — billing
   should be real, not a placeholder — flag as a gap to build), or dead/unused boilerplate.
6. **Environment variables** — check `.env*`/`config/env.ts` for `RAZORPAY_KEY_ID` (expected, fine to be
   present) vs. `RAZORPAY_KEY_SECRET`/`RAZORPAY_WEBHOOK_SECRET` (must be **absent** — flag as a critical
   security finding if either is found in any frontend-reachable config or bundle).
7. **"Update payment method" UI** — check whether any screen implies a subscription's payment method
   can be changed in place. **No such endpoint exists** — this would be a UI built against an
   imagined contract; flag it.
8. **Routes/navigation entries** — confirm routes like `/billing`, `/settings/billing`, `/plans`,
   `/subscription`, `/checkout` exist and render the real, wired screens.

## Report back in this format

```
PAYMENT INTEGRATION AUDIT — RESULT: [NOT INTEGRATED / PARTIAL / CORRECTLY INTEGRATED / INCORRECTLY INTEGRATED]

1. Provider dependency found: [razorpay-checkout / react-native-razorpay / wrong-provider SDK / none]
2. Endpoints called and request-shape correctness: [per endpoint: called? shape matches contract? Idempotency-Key sent?]
3. Checkout-completion logic: [polls GET /subscription or /payments after widget success? or trusts the client callback alone — BUG if so]
4. Mocked/hardcoded plan or subscription state found: [file:line, or "none"] — [does it gate automation features? should not]
5. UI components found: [component, file path, wired/placeholder/dead-code — placeholder is now WRONG, billing should be real]
6. Secrets in frontend env: [RAZORPAY_KEY_SECRET / RAZORPAY_WEBHOOK_SECRET found? — CRITICAL if yes]
7. "Update payment method" UI: [present? — flag, no backend support]
8. Routes found: [route path + what renders]

CONCLUSION: [one paragraph — overall state, the single highest-priority gap/bug to fix first, and
whether it's safe to ship as-is]
```

## Expected correct state

- Razorpay Checkout.js / `react-native-razorpay` actually integrated (not Stripe or another provider).
- All nine payment endpoints called with request/response shapes matching
  `backend/docs/frontend-handbook/05-api-integration-guide.md`'s PAYMENT-SERVICE section.
- `Idempotency-Key` sent on every checkout attempt.
- Post-checkout state derived from polling the real backend, never from the widget's client-side
  callback alone.
- No amount/currency ever sent or user-editable in the checkout request.
- No secret Razorpay credential anywhere in frontend code, config, or bundles.
- No automation-service feature gated by subscription state, and no billing screen gated by the
  capability checks that gate automation (email/phone verified, Instagram connected) — billing is
  independent of both.

Anything short of this is a real gap to close, not a "not implemented, nothing to do" finding — unlike
the pre-correction version of this prompt, the default expectation now is that this integration
**should** exist and work end-to-end.
