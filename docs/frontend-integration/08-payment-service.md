# 8. Payment Service (Billing)

> **Added in this correction pass.** An earlier version of this guide incorrectly claimed billing was
> "not implemented in backend" (see [§3.6 in the Overview](00-overview.md#36-services-requested-in-the-original-brief-that-do-not-exist-in-this-backend),
> now fixed). A full `payment-service` exists, backed by Razorpay. This chapter documents it to the
> same depth as [API Reference](02-api-reference.md) covers the other four services. For frontend
> architecture guidance (hooks, screens, TypeScript interfaces) at greater depth, see the companion
> handbook's [Chapter 5](../frontend-handbook/05-api-integration-guide.md#payment-service),
> [Chapter 6 §6.17](../frontend-handbook/06-screen-flows.md#617-billing--plans-checkout-subscription-payment--invoice-history),
> and [Chapter 9](../frontend-handbook/09-typescript-models.md).

## Base path

`/api/v1` on `payment-service` (dev: `http://localhost:8019/api/v1`; production: routed through Nginx
at the same host as every other service — see [Overview §2.3](00-overview.md#23-api-gateway-nginx)).
Every route below except the Razorpay webhook requires `Authorization: Bearer <access_token>`.

## Endpoints

### `GET /plans`
List active, purchasable plans. No params. Response: array of `Plan` (see below). Read-only — there is
no plan-authoring endpoint; rows are seeded by a backend operational script
(`payment-service/app/scripts/seed_plans.py`).

### `GET /plans/{plan_id}`
Fetch one plan. `404` if not found or not active.

### `POST /checkout/order`
Start a checkout. Body: `{ plan_id: string }` — **no amount field; the backend always derives
amount/currency from the plan row**. Optional `Idempotency-Key` header (strongly recommended — a
client-generated UUID per checkout attempt; without one, the backend falls back to a plan-scoped key
that still prevents a double-click from double-charging, but a genuinely distinct second attempt for a
different plan is unaffected). Rate limited (10 req/60s per IP).

Response shape depends on the plan's `billing_interval`:
- `ONE_TIME` plans → `{ checkout_type: "order", razorpay_key_id, plan, order_id, payment_id, amount, currency }` —
  hand `order_id`/`razorpay_key_id` to Razorpay's Checkout.js (web) or `react-native-razorpay` (mobile).
- `MONTHLY`/`YEARLY` plans → `{ checkout_type: "subscription", razorpay_key_id, plan, subscription_id,
  provider_subscription_id, short_url, status: "PENDING" }` — **as of Payment Service 2.0, this also stays
  in-app**: hand `provider_subscription_id`/`razorpay_key_id` to the same Checkout.js widget, using its
  native `subscription_id` mode (Checkout.js accepts either `order_id` or `subscription_id`). `short_url`
  is still returned but is now a **fallback only** — a hosted link useful for a payment-reminder email or
  a context where no JS widget can run — not the primary path. Do not redirect the user there by default.

Errors: `404` (`PlanNotFound`), `409` (`SubscriptionAlreadyExists` — one non-terminal subscription per
user; `CheckoutInProgress` — a genuinely concurrent duplicate), `502` (Razorpay call failed).

**The client-side checkout widget's own success callback is not proof of payment.** The authoritative
confirmation is Razorpay's webhook → `payment-service`'s outbox worker → a domain event — never the
widget's `handler` callback alone. The recommended post-checkout flow (Payment Service 2.0):

1. When the widget's `handler` fires, immediately call `POST /checkout/verify` with the callback's
   `razorpay_payment_id` + `razorpay_signature` + (`razorpay_order_id` for the one-time path, or
   `razorpay_subscription_id` for the subscription path). This only verifies Razorpay's own callback
   signature — it never activates anything — but lets the success page show "confirming..." instantly.
2. Poll `GET /checkout/session/{id}` (`id` is the `payment_id` from the one-time response, or
   `subscription_id` from the subscription response) until `state` leaves `CREATED`/`PENDING`/`VERIFYING`.
   This is the endpoint to build the success/failure screen on directly — see below.
3. `GET /subscription`/`GET /payments` remain available for the ongoing billing portal (not just
   immediately post-checkout).

### `POST /checkout/verify`
Body: `{ razorpay_payment_id, razorpay_signature, razorpay_order_id? | razorpay_subscription_id? }` —
exactly one of `razorpay_order_id`/`razorpay_subscription_id`, matching whichever checkout mode the
widget was opened in. Returns `{ verified: true }` on a valid signature; `403` on an invalid one; `404`
if the referenced order/subscription doesn't belong to the caller. **Writes nothing except an internal
`client_verified_at` marker** — it never sets a payment or subscription to a terminal status. Safe to
call repeatedly (idempotent).

### `GET /checkout/session/{id}`
The endpoint the success/failure page is built on. `id` is a `payment_id` or `subscription_id` from the
checkout response above. Response:
```json
{
  "state": "PAID",
  "payment": { "id": "...", "amount": 29900, "currency": "INR" },
  "subscription": null,
  "failure_reason": null,
  "retry_allowed": false
}
```
`state` is one of `CREATED | VERIFYING | PENDING | PAID | FAILED | EXPIRED | CANCELLED` — build UI off
this single enum, not booleans. `payment` is populated for the one-time/order path, `subscription` for
the recurring path (the other is always `null`). `retry_allowed` is server-computed, not something to
infer from `state` yourself — don't show a "Retry" button just because `state == "FAILED"`; a
subscription-backed session is never retryable through this endpoint even in a failure-adjacent state
(`CANCELLED`/`EXPIRED`), only a one-time/manual-renewal payment is. `404` if `id` doesn't belong to the
caller.

### `GET /billing/status`
Single-call answer to "what should I show this user after login." Never 404s — a Free user (no
subscription) gets a 200 with `subscription_status: "NONE"`, `plan: null`. Response:
```json
{
  "payment_pending": false,
  "subscription_status": "ACTIVE",
  "renewal_mode": "MANUAL",
  "next_billing": "2026-09-01T00:00:00Z",
  "plan": { "id": "...", "slug": "gold", "name": "Gold", "amount": 29900, "currency": "INR",
             "billing_interval": "MONTHLY", "trial_days": 7, "limits": {...}, "features": {...} }
}
```
`plan` is the same `Plan` shape `GET /plans` returns (now including `limits`/`features`) — the billing
page never needs a second request just to show plan name/price/interval. No `can_use_platform` field —
billing does not gate anything in the product today; don't build a paywall around this response.

### `GET /plans/current`
The caller's current plan's `limits`/`features` in one call, or free-tier defaults if they have no
subscription:
```json
{ "plan": "Gold", "limits": { "connected_accounts": 3, "automations": 50 }, "features": { "interactive_buttons": true } }
```
Combine with automation-service's/instagram-service's own list endpoints (`GET /automation`,
`GET /accounts`) to show "12 of 50 automations used" — payment-service does not track usage counts.

### `GET /subscription`
The caller's current non-terminal subscription. `404` (`SubscriptionNotFound`) if none exists or all are
`CANCELLED`/`EXPIRED` — treat this as "show the pricing page," not an error.

### `POST /subscription/cancel`
Body: `{ cancel_at_period_end?: boolean }`, **default `true`**. `true` flips a local flag only (access
continues until the period genuinely ends, at which point `subscription_worker`'s reconciliation sweep
tells Razorpay to stop auto-renewing). `false` cancels immediately with Razorpay. `409` (
`SubscriptionAlreadyTerminal`) if already ended.

### `POST /subscription/resume`
Undoes a scheduled (`cancel_at_period_end: true`) cancellation — pure local flag flip, zero Razorpay
calls. `409 SubscriptionAlreadyTerminal` if the period already ended for real; generic `409` if there
was no pending cancellation to resume in the first place.

### `POST /subscription/manual-renew`
Only for a `renewal_mode: "MANUAL"` subscription — creates a fresh order to renew it (`409
ManualRenewalNotApplicable` for an AUTO subscription, `404` if the caller has no current
subscription at all). Response is the same `checkout_type: "order"` shape `POST /checkout/order`
returns — hand it to Checkout.js the same way. Renewing before the current period ends extends
`current_period_end` from the existing end date, not from "now" — no paid-for time is lost.

### `POST /subscription/change-plan`
Upgrade or downgrade between paid plans. Body: `{ plan_id: string, effective?: "immediate" | "next_cycle" }`
— `effective` defaults to `"next_cycle"`. `effective: "immediate"` is **upgrade-only**: rejected with
`409 PlanChangeNotAllowed` if the target plan's amount isn't strictly greater than the current one (a
downgrade can never be immediate — always scheduled for the next billing cycle). Also `409` if
`plan_id` matches the current plan, or the plan is `ONE_TIME`. `404` if the caller has no current
subscription.

Response shape depends on `effective`:
- `"next_cycle"` → `{ effective: "next_cycle", subscription: <Subscription>, checkout: null }` — nothing
  to pay now; the change is scheduled and applies automatically at the next renewal (`pending_plan_id`
  on the subscription reflects this — see the data model below).
- `"immediate"` → `{ effective: "immediate", subscription: null, checkout: <checkout response> }` — the
  same shape `POST /checkout/order` / `POST /payments/{id}/retry` return, charged at the **new plan's
  full price right now** (no proration credit for unused time on the old plan). For a MANUAL
  subscription this is a fresh order (`checkout_type: "order"`); for an AUTO subscription this is a
  fresh subscription-in-`PENDING` (`checkout_type: "subscription"`) — the old Razorpay subscription is
  cancelled immediately and a new mandate must be authorized through Checkout.js exactly like a brand
  new subscription checkout, since Razorpay has no live proration/plan-swap API in use here.

### `GET /payments` / `GET /payments/{payment_id}`
Read-only payment history (one-time orders and every subscription billing-cycle charge). `404
PaymentNotFound` on detail lookup if not found/not owned.

### `POST /payments/{payment_id}/retry`
Only a `FAILED` one-time or MANUAL-renewal payment can be retried (`409 PaymentNotRetryable`
otherwise, also if the payment's subscription is no longer the caller's current one). **Not**
available for an AUTO subscription's failed renewal charge — that's Razorpay's own retry/dunning
schedule, not something payment-service can trigger on demand. Response:
```json
{ "payment_id": "<original failed payment's id>", "checkout": { "checkout_type": "order", "razorpay_key_id": "...", "order_id": "...", "payment_id": "<new payment's id>", ... } }
```
`checkout` is the exact same shape `POST /checkout/order` returns — hand it to Checkout.js the same
way. `payment_id` at the top level is the original failed payment (for reference/audit); the new
payment to actually track is `checkout.payment_id`.

### `GET /invoices`
Read-only invoice history — a mirror of Razorpay's own Invoice objects (`invoice_url`,
`provider_invoice_number` are Razorpay's values, stored verbatim; Sendlo generates no PDF or invoice
numbering of its own).

### `POST /webhook/razorpay`
Razorpay-only, server-to-server, `X-Razorpay-Signature` verified. Never called by a frontend — included
here only for completeness.

### `GET /billing/health`
**Operational, not creator-facing** — no auth required (same convention as the service's own base
`/health`; expected to be network-gated in any real deployment, not app-gated). Not something a frontend
screen should call; documented here only for completeness/on-call use. Response:
```json
{
  "outbox_worker_status": "healthy",
  "subscription_worker_status": "healthy",
  "oldest_pending_webhook_event_seconds": null,
  "failed_webhook_events": 0,
  "razorpay_reachable": true
}
```
`outbox_worker_status`/`subscription_worker_status` are each `"idle" | "healthy" | "stale"` — a
dead-man's-switch inferred from how long the oldest thing each worker hasn't gotten to yet has been
waiting, not a direct process check. `"stale"` means "probably stuck or down," not "briefly behind."

## Data models

## Data models

```ts
type BillingInterval = "MONTHLY" | "YEARLY" | "ONE_TIME";
type SubscriptionStatus = "PENDING" | "TRIAL" | "ACTIVE" | "PAST_DUE" | "CANCELLED" | "EXPIRED";
type PaymentStatus = "CREATED" | "AUTHORIZED" | "CAPTURED" | "FAILED" | "REFUNDED";
type InvoiceStatus = "ISSUED" | "PAID" | "VOID";

interface Plan {
  id: string; slug: string; name: string; description: string | null;
  amount: number; currency: string; billing_interval: BillingInterval;
  trial_days: number; limits: Record<string, number>; features: Record<string, boolean | string>;
  created_at: string;
}

interface BillingStatus {
  payment_pending: boolean;
  subscription_status: SubscriptionStatus | "NONE";
  renewal_mode: "AUTO" | "MANUAL" | null;
  next_billing: string | null;
  plan: Plan | null;
}

interface CurrentPlan {
  plan: string; // plan name, or "Free"
  limits: Record<string, number>;
  features: Record<string, boolean | string>;
}

interface Subscription {
  id: string; plan_id: string; status: SubscriptionStatus;
  trial_end: string | null; current_period_start: string | null; current_period_end: string | null;
  cancel_at_period_end: boolean; cancelled_at: string | null; short_url: string | null;
  renewal_mode: "AUTO" | "MANUAL";
  grace_until: string | null; // set while PAST_DUE and still within the grace window; null otherwise
  pending_plan_id: string | null; // set by POST /subscription/change-plan with effective: "next_cycle"
  created_at: string; updated_at: string;
}

interface Payment {
  id: string; plan_id: string; subscription_id: string | null;
  provider_order_id: string | null; provider_payment_id: string | null;
  amount: number; currency: string; status: PaymentStatus; method: string | null;
  error_code: string | null; error_description: string | null;
  captured_at: string | null; created_at: string;
}

interface Invoice {
  id: string; subscription_id: string | null; payment_id: string | null;
  provider_invoice_id: string; provider_invoice_number: string | null;
  amount: number; currency: string; status: InvoiceStatus;
  invoice_url: string | null; issued_at: string | null; paid_at: string | null; created_at: string;
}
```

## Key facts a frontend engineer must not miss

1. **Not gated to anything else.** No automation-service behavior depends on subscription/plan status
   today — build billing screens honestly, without implying a paywall relationship the backend doesn't
   enforce (see [Overview §3.6a](00-overview.md#36a-payment-service)).
2. **Both checkout types now use the same in-app Checkout.js widget** (`order_id` mode vs.
   `subscription_id` mode) — `short_url` is a fallback link only, not a redirect to build the primary
   flow around (see Payment Service 2.0 above; this replaces the old two-distinct-UX-paths guidance).
3. **Idempotency-Key matters** — always send one, generated fresh per checkout attempt, and disable the
   trigger button immediately on tap regardless.
4. **No "update payment method" endpoint** on an existing subscription — a `PAST_DUE` subscription has
   no self-service remedy beyond waiting for Razorpay's retries or cancel + re-subscribe.
5. **`RAZORPAY_KEY_ID` is not a secret** — it's the equivalent of a Stripe publishable key, safe in
   frontend config/bundles, and also returned on every checkout response. `RAZORPAY_KEY_SECRET` and
   `RAZORPAY_WEBHOOK_SECRET` are backend-only and must never appear in any frontend code or `.env`.
