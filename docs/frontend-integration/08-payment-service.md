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
- `ONE_TIME` plans → `{ checkout_type: "order", razorpay_key_id, plan, order_id, amount, currency }` —
  hand this to Razorpay's Checkout.js (web) or `react-native-razorpay` (mobile).
- `MONTHLY`/`YEARLY` plans → `{ checkout_type: "subscription", razorpay_key_id, plan, subscription_id,
  provider_subscription_id, short_url, status: "PENDING" }` — redirect the user to `short_url`
  (Razorpay's own hosted mandate-authorization page); there is no in-app widget for this path.

Errors: `404` (`PlanNotFound`), `409` (`SubscriptionAlreadyExists` — one non-terminal subscription per
user; `CheckoutInProgress` — a genuinely concurrent duplicate), `502` (Razorpay call failed).

**The client-side checkout widget's own success callback is not proof of payment.** The authoritative
confirmation is Razorpay's webhook → `payment-service`'s outbox worker → a domain event. Poll
`GET /subscription`/`GET /payments` after the widget closes until the expected terminal status
actually appears.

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

### `GET /payments` / `GET /payments/{payment_id}`
Read-only payment history (one-time orders and every subscription billing-cycle charge). `404
PaymentNotFound` on detail lookup if not found/not owned.

### `GET /invoices`
Read-only invoice history — a mirror of Razorpay's own Invoice objects (`invoice_url`,
`provider_invoice_number` are Razorpay's values, stored verbatim; Sendlo generates no PDF or invoice
numbering of its own).

### `POST /webhook/razorpay`
Razorpay-only, server-to-server, `X-Razorpay-Signature` verified. Never called by a frontend — included
here only for completeness.

## Data models

```ts
type BillingInterval = "MONTHLY" | "YEARLY" | "ONE_TIME";
type SubscriptionStatus = "PENDING" | "TRIAL" | "ACTIVE" | "PAST_DUE" | "CANCELLED" | "EXPIRED";
type PaymentStatus = "CREATED" | "AUTHORIZED" | "CAPTURED" | "FAILED" | "REFUNDED";
type InvoiceStatus = "ISSUED" | "PAID" | "VOID";

interface Plan {
  id: string; slug: string; name: string; description: string | null;
  amount: number; currency: string; billing_interval: BillingInterval;
  trial_days: number; created_at: string;
}

interface Subscription {
  id: string; plan_id: string; status: SubscriptionStatus;
  trial_end: string | null; current_period_start: string | null; current_period_end: string | null;
  cancel_at_period_end: boolean; cancelled_at: string | null; short_url: string | null;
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
2. **Two distinct checkout UX paths** (in-app widget vs. full-page hosted redirect) depending on
   `checkout_type` — don't build one generic "checkout modal" assuming both cases look the same.
3. **Idempotency-Key matters** — always send one, generated fresh per checkout attempt, and disable the
   trigger button immediately on tap regardless.
4. **No "update payment method" endpoint** on an existing subscription — a `PAST_DUE` subscription has
   no self-service remedy beyond waiting for Razorpay's retries or cancel + re-subscribe.
5. **`RAZORPAY_KEY_ID` is not a secret** — it's the equivalent of a Stripe publishable key, safe in
   frontend config/bundles, and also returned on every checkout response. `RAZORPAY_KEY_SECRET` and
   `RAZORPAY_WEBHOOK_SECRET` are backend-only and must never appear in any frontend code or `.env`.
