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

## Architecture

Four flows explain almost everything about how this service behaves. Read this section once; the
endpoint-by-endpoint reference below will make more sense with this mental model in place.

### Payment flow (checkout → activation)

The frontend's widget callback is never the source of truth — only Razorpay's server-to-server webhook,
processed through the outbox worker, actually activates anything. `POST /checkout/verify` exists only to
make the success page feel instant; it writes a `client_verified_at` marker and nothing else.

```mermaid
sequenceDiagram
    participant FE as Frontend
    participant PS as payment-service
    participant CJS as Checkout.js (Razorpay widget)
    participant RP as Razorpay
    participant OW as payment_outbox_worker

    FE->>PS: POST /checkout/order {plan_id}
    PS->>RP: create Order (one-time) or Subscription (AUTO) — or nothing yet (MANUAL renewal reuses an order)
    RP-->>PS: order_id / subscription_id
    PS-->>FE: CheckoutResponse {razorpay_key_id, order_id | subscription_id, payment_id, ...}
    FE->>CJS: open widget (order_id or subscription_id mode)
    CJS->>RP: collect payment method, authorize
    RP-->>CJS: handler callback {razorpay_payment_id, razorpay_signature, ...}
    CJS-->>FE: handler fires
    FE->>PS: POST /checkout/verify {razorpay_payment_id, razorpay_signature, ...}
    PS-->>FE: {verified: true} — sets client_verified_at only, no status change
    par asynchronously, not driven by the frontend
        RP->>PS: POST /webhook/razorpay (payment.captured / subscription.activated)
        PS->>PS: verify signature, insert PENDING webhook_events row, ack 200 immediately
        OW->>PS: poll for PENDING rows
        OW->>PS: apply state transition (Payment.status, Subscription.status), publish domain events
    end
    loop FE polls
        FE->>PS: GET /checkout/session/{id}
        PS-->>FE: {state: "VERIFYING" | ... | "PAID" | "FAILED"}
    end
```

### Webhook flow (ingestion → outbox → domain events)

`POST /webhook/razorpay` never does business logic — it only verifies the signature, deduplicates, and
acks fast (Razorpay expects a quick 200; slow webhook handlers get retried aggressively and can trigger
Razorpay-side alerting). All actual state transitions happen later, in `payment_outbox_worker`, so a
slow/failing RabbitMQ publish can never make Razorpay think the webhook failed.

```mermaid
sequenceDiagram
    participant RP as Razorpay
    participant Webhook as POST /webhook/razorpay
    participant Redis
    participant DB as Postgres (payment.webhook_events)
    participant OW as payment_outbox_worker
    participant MQ as RabbitMQ

    RP->>Webhook: POST {event, payload}, X-Razorpay-Signature
    Webhook->>Webhook: verify HMAC signature
    alt invalid signature
        Webhook-->>RP: 400
    else valid
        Webhook->>Redis: SETNX payload_fingerprint (fast-path dedup)
        alt already seen (Redis hit)
            Webhook-->>RP: 200 (no-op, already processed)
        else
            Webhook->>DB: INSERT webhook_events (PENDING), unique on payload_fingerprint
            alt duplicate (DB unique violation — Redis miss but already stored)
                Webhook-->>RP: 200 (no-op)
            else
                Webhook-->>RP: 200
                Note over OW: separate process, polls independently
                OW->>DB: SELECT ... WHERE processing_status = PENDING
                OW->>DB: apply handler for event_type (mark payment/subscription state)
                OW->>MQ: publish domain event(s) (PaymentSucceededEvent, EntitlementChangedEvent, ...)
                OW->>DB: UPDATE webhook_events SET processing_status = PUBLISHED
            end
        end
    end
```

An event type with no registered handler is marked `PUBLISHED` with zero domain events — logged, not an
error. Confirm any new Razorpay event type's exact `event_type` string against a real test-mode delivery
before assuming it's wired up (see [`payment-service/RUNBOOK.md`](../../payment-service/RUNBOOK.md)'s
troubleshooting section).

### Worker flow (the two background processes)

Neither worker is reachable via HTTP — they're separate long-running containers polling Postgres.
`GET /billing/health` (below) is how you check on them without reading container logs.

```mermaid
flowchart LR
    subgraph "payment-outbox-worker (poll every 2s by default)"
        A[list_due: PENDING webhook_events,\nnext_retry_at <= now] --> B[apply handler for event_type]
        B --> C[publish domain events to RabbitMQ]
        C --> D[mark_published]
        B -- handler raises --> E[schedule_retry with backoff,\nor mark_failed after max attempts]
    end
    subgraph "subscription-worker (poll every 300s by default)"
        F[6 sweeps, each with its own repository query] --> G{per-row}
        G -->|reconciliation / period-end cancel / AUTO plan-change| H[Razorpay call, wrapped —\na failure logs + skips this row only]
        G -->|MANUAL abandoned / grace-enter / grace-expire| I[local DB transition only —\nan exception logs + skips this row only]
    end
```

Every sweep and the outbox loop follow the same rule, hardened after a real incident this project hit
live (see [`payment-service/RUNBOOK.md`](../../payment-service/RUNBOOK.md)): **one bad row must never
abort the rest of the batch, let alone crash the container.** Both workers run `try/except` around each
individual item, not around the loop as a whole.

### Renewal modes — subscription lifecycle

`renewal_mode` is chosen once, at checkout, and never changes for the life of a subscription. It decides
*who* drives each transition below — Razorpay's webhooks for AUTO, `subscription_worker`'s sweeps for
MANUAL — but both modes report through the exact same `SubscriptionStatus` enum and the exact same
`GET /billing/status`/`GET /subscription` shape, so the frontend never needs to branch UI on
`renewal_mode` except to decide whether to show a "Renew now" button (MANUAL only).

```mermaid
stateDiagram-v2
    [*] --> PENDING: checkout
    PENDING --> TRIAL: webhook/order captured, plan has trial_days (AUTO only)
    PENDING --> ACTIVE: webhook/order captured, no trial
    TRIAL --> ACTIVE: trial ends, first real charge succeeds
    ACTIVE --> PAST_DUE: AUTO — Razorpay charge fails\nMANUAL — current_period_end passes (worker sweep)
    PAST_DUE --> ACTIVE: reactivating charge succeeds (renewal payment captured)
    PAST_DUE --> EXPIRED: AUTO — Razorpay gives up (.completed/.halted)\nMANUAL — grace_until passes (worker sweep)
    ACTIVE --> CANCELLED: immediate cancel, or cancel_at_period_end reaching its actual end
    PENDING --> EXPIRED: MANUAL only — order never paid (abandoned-order sweep)
    CANCELLED --> [*]
    EXPIRED --> [*]
```

`grace_until` is the one field that unifies AUTO and MANUAL's otherwise differently-driven `PAST_DUE`
window: whichever mode set it, `EntitlementChangedEvent.subscription_active` stays `true` until it
passes. Upgrade/downgrade (`POST /subscription/change-plan`) and the immediate-upgrade path don't appear
in this diagram — they either schedule a `pending_plan_id` swap applied at the next transition into this
state machine (next-cycle), or short-circuit straight to a fresh `PENDING` (AUTO immediate) / stay on the
same row with a reset period (MANUAL immediate) without changing the state machine itself.

## Endpoints

**Accounts being deleted (H1, 2026-11-25).** These routes answer **403** `errors[0].code = "ACCOUNT_RESTRICTED"` for an
account with an open deletion request, or one being deleted by an admin:
- `POST /checkout/order` and `POST /checkout/verify`;
- `POST /payments/{payment_id}/retry`;
- `POST /subscription/resume`, `POST /subscription/manual-renew` and `POST /subscription/change-plan`.

They answer **503** `TEMPORARILY_UNAVAILABLE` while that can't be confirmed; retry later. Nothing reaches Razorpay
and nothing is written. Reads and `POST /subscription/cancel` keep working.

A checkout already open in Razorpay can still be paid, but the webhook then cancels the subscription instead of
activating it; the captured payment stays on record. See [Chapter 15 §15.7](15-account-deletion.md#157-restricted-accounts-on-other-services-routes-h1-2026-11-24).

### `GET /plans`
**Payment Service 2.0.1**: the single catalog endpoint powering pricing, comparison, upgrade, and
billing pages — not just a plan list. No params. Response:
```json
{
  "features": [
    { "key": "public_reply", "label": "Public Reply", "icon": "message-circle" },
    { "key": "interactive_buttons", "label": "Interactive Buttons", "icon": "mouse-pointer-click" }
  ],
  "plans": [
    { "id": null, "slug": "free", "name": "Free", "amount": null, "currency": null, "billing_interval": null,
      "limits": {...}, "features": {...}, "allow_auto_subscription": false, "allow_manual_payment": false,
      "customizable": false, "display": { "display_name": "Free", "cta": "BUY_NOW", ... } },
    { "id": "...", "slug": "starter-monthly", "name": "Starter", "amount": 49900, "currency": "INR",
      "billing_interval": "MONTHLY", "limits": {...}, "features": {...}, "allow_auto_subscription": true,
      "allow_manual_payment": true, "customizable": false, "display": { "display_name": "Starter",
      "cta": "START_TRIAL", "button_text": "Start Free Trial", ... } },
    { "id": null, "slug": "enterprise", "name": "Enterprise", "amount": null, "currency": null,
      "billing_interval": null, "limits": {}, "features": {...}, "allow_auto_subscription": false,
      "allow_manual_payment": false, "customizable": true, "display": { "display_name": "Enterprise",
      "cta": "CONTACT_SALES", "button_text": "Contact Sales", ... } }
  ]
}
```
`plans` always includes two **synthesized, non-purchasable** entries alongside every real seeded row:
- **Free** (`id: null`) — there is no real `Plan` row for Free (see the confirmed decision below); its
  `limits`/`features` come from server-side free-tier defaults, same values `GET /plans/current` returns
  for a subscription-less caller.
- **Enterprise** (`id: null`, `customizable: true`) — also never a real row (`Plan.amount`/`currency`/
  `billing_interval` are non-nullable, so a placeholder price would be a real, checkoutable charge).
  `display.cta: "CONTACT_SALES"` is the signal to render a "Contact Sales" action, not a checkout button
  — **never branch UI on `slug === "enterprise"` yourself, always render off `display.cta`** (see below).

For every entry, `id: null` means **not directly checkoutable** — don't attempt `POST /checkout/order`
with a `plan_id` you don't have. Read-only overall — there is no plan-authoring endpoint; real rows are
seeded by a backend operational script (`payment-service/app/scripts/seed_plans.py`).

**`display.cta`** is `"BUY_NOW" | "START_TRIAL" | "CONTACT_SALES" | "COMING_SOON"` — always render the
plan's call-to-action button off this field (paired with `display.button_text` for the label), never off
plan identity. This is what keeps the frontend free of any `if slug === "enterprise"`-style branching.

**`display.show_in_pricing: false`** (only on real rows) hides a plan from this catalog entirely while
it stays `active` — used for grandfathered/beta/invite-only/internal-test plans that must keep working
for existing subscribers and direct-link checkout without appearing on the general pricing page.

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
user; `CheckoutInProgress` — a genuinely concurrent duplicate; `RenewalModeNotAllowed` — Payment Service
2.0.1, the requested `renewal_mode` isn't permitted for this plan, per `GET /plans`'s
`allow_auto_subscription`/`allow_manual_payment` — check these before offering a mode's button rather
than letting the user hit the 409), `502` (Razorpay call failed).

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

```ts
type BillingInterval = "MONTHLY" | "YEARLY" | "ONE_TIME";
type SubscriptionStatus = "PENDING" | "TRIAL" | "ACTIVE" | "PAST_DUE" | "CANCELLED" | "EXPIRED";
type PaymentStatus = "CREATED" | "AUTHORIZED" | "CAPTURED" | "FAILED" | "REFUNDED";
type InvoiceStatus = "ISSUED" | "PAID" | "VOID";

// Payment Service 2.0.1 — limits: numeric caps, -1 = unlimited, {} (Enterprise
// only) = "fully negotiated, nothing fixed". features: grouped by domain.
interface PlanLimits {
  accounts?: number; automations?: number; workflow_steps?: number;
  message_templates?: number; active_workflows?: number;
  // Reserved — no "used" data source exists anywhere in the backend yet
  // (no service exposes a count of messages/comments/DMs sent). Configuration
  // only; don't build a live usage meter for these three specifically.
  monthly_messages?: number; monthly_comments?: number; monthly_dm?: number;
}
interface WatermarkConfig {
  enabled: boolean; type: "text" | "image"; text: string | null; image: string | null;
  position: "footer" | "header" | "prefix" | "suffix"; opacity: number; size: "small" | "medium" | "large";
}
// Runtime behavior — not previously documented anywhere: instagram-service's DeliveryManager appends
// (position "footer"/"suffix") or prepends (position "header"/"prefix") `text` to the ACTUAL message
// content of every DM it sends — the legacy comment→DM path, every workflow-engine SEND_DM step, and
// every FOLLOW_GATE prompt/retry/unavailable message. Free tier defaults to
// `{enabled: true, type: "text", text: "Powered by Sendlo", position: "footer"}` — a Free-tier creator's
// fans will see this appended text on every DM even though it's never part of the `message_template`
// the creator typed. **`type: "image"`/`image`/`opacity`/`size` are reserved fields with NO behavior
// built yet** — don't build an image-watermark upload UI expecting it to do anything server-side today.
// **Not applied to `PUBLIC_REPLY` steps** — only DMs. See the message-template preview note in
// WORKFLOW_ENGINE_INTEGRATION.md's SEND_DM section.
interface PlanFeatures {
  instagram?: { enabled: boolean; interactive_buttons: boolean; public_reply: boolean; hide_comment: boolean };
  // follow_gate (Follow Gate / Payment Service 2.0.2): whether this plan entitles a creator to publish
  // a FOLLOW_GATE workflow step at all — admin-set per plan via PATCH /admin/plans/{id}, same as every
  // other key here. No longer an env-var flag. See WORKFLOW_ENGINE_INTEGRATION.md's FOLLOW_GATE section
  // for the full creator-facing contract (this is the entitlement half; Automation.follow_gate_enabled
  // is the separate "did the creator actually add the step" half).
  workflow?: { builder: boolean; wait_step: boolean; media_specific_automation: boolean; follow_gate: boolean };
  branding?: { watermark: WatermarkConfig };
  support?: { priority: boolean };
}
interface PlanDisplay {
  display_name?: string; badge?: string | null; is_popular?: boolean; is_recommended?: boolean;
  show_in_pricing?: boolean; sort_order?: number; category?: "individual" | "business" | "enterprise";
  highlight_color?: string | null; background_color?: string | null; border_color?: string | null;
  button_text?: string; cta?: "BUY_NOW" | "START_TRIAL" | "CONTACT_SALES" | "COMING_SOON";
  pricing?: { primary?: string; secondary?: string; savings_badge?: string };
}

interface Plan {
  id: string; slug: string; name: string; description: string | null;
  amount: number; currency: string; billing_interval: BillingInterval;
  trial_days: number; limits: PlanLimits; features: PlanFeatures;
  allow_auto_subscription: boolean; allow_manual_payment: boolean; customizable: boolean;
  display: PlanDisplay; created_at: string;
}

// GET /plans — plans includes real rows (all Plan fields present) plus two
// synthesized non-purchasable entries (Free, Enterprise) with id/amount/
// currency/billing_interval all null. See "GET /plans" above.
interface CatalogPlanEntry extends Omit<Plan, "id" | "amount" | "currency" | "billing_interval" | "trial_days" | "created_at"> {
  id: string | null; amount: number | null; currency: string | null;
  billing_interval: BillingInterval | null; trial_days: number | null;
}
interface FeatureCatalogEntry { key: string; label: string; icon: string | null; }
interface PlanCatalog { features: FeatureCatalogEntry[]; plans: CatalogPlanEntry[]; }

interface BillingStatus {
  payment_pending: boolean;
  subscription_status: SubscriptionStatus | "NONE";
  renewal_mode: "AUTO" | "MANUAL" | null;
  next_billing: string | null;
  plan: Plan | null;
}

interface CurrentPlan {
  plan: string; // plan name, or "Free"
  limits: PlanLimits;
  features: PlanFeatures;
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

## Database schema

Backend-facing, included for completeness — a frontend engineer doesn't need this to integrate, but it
explains *why* the API responses above are shaped the way they are. All tables live in the `payment`
Postgres schema, on the same physical database as every other service (see the top-level
[architecture.md](../architecture.md)).

```mermaid
erDiagram
    plans ||--o{ subscriptions : "plan_id"
    plans ||--o{ subscriptions : "pending_plan_id (nullable)"
    plans ||--o{ payments : "plan_id"
    subscriptions ||--o{ payments : "subscription_id (nullable)"
    subscriptions ||--o{ invoices : "subscription_id (nullable)"
    payments ||--o{ invoices : "payment_id (nullable)"

    plans {
        uuid id PK
        string slug UK
        string name
        int amount "smallest currency unit, paise"
        string currency
        enum billing_interval "MONTHLY | YEARLY | ONE_TIME"
        int trial_days
        string provider_plan_id "lazily created, cached"
        jsonb limits
        jsonb features
        bool active
    }
    subscriptions {
        uuid id PK
        uuid user_id
        uuid plan_id FK
        uuid pending_plan_id FK "nullable, Phase 5"
        string provider_subscription_id "NULL forever for MANUAL"
        enum status "PENDING TRIAL ACTIVE PAST_DUE CANCELLED EXPIRED"
        enum renewal_mode "AUTO | MANUAL"
        timestamptz current_period_start
        timestamptz current_period_end
        timestamptz grace_until "nullable"
        timestamptz client_verified_at "nullable"
        bool cancel_at_period_end
        timestamptz cancelled_at
    }
    payments {
        uuid id PK
        uuid user_id
        uuid plan_id FK
        uuid subscription_id FK "nullable — NULL for pure one-time"
        string provider_order_id
        string provider_payment_id UK
        enum status "CREATED AUTHORIZED CAPTURED FAILED REFUNDED"
        int amount
        timestamptz client_verified_at "nullable"
        timestamptz captured_at
    }
    invoices {
        uuid id PK
        uuid subscription_id FK "nullable"
        uuid payment_id FK "nullable"
        string provider_invoice_id UK
        enum status "ISSUED PAID VOID"
        string invoice_url "Razorpay's own, verbatim"
    }
    webhook_events {
        uuid id PK
        string provider_event_id UK "nullable, nullability unconfirmed upstream"
        string payload_fingerprint UK "unconditional dedup key"
        string event_type
        enum processing_status "PENDING PUBLISHED FAILED"
        int publish_attempts
        timestamptz next_retry_at
    }
    audit_log {
        uuid id PK
        string entity_type "subscription | payment, no FK"
        uuid entity_id "polymorphic, no FK"
        string action
        jsonb payload
    }
```

**Notable constraints, not obvious from the columns alone:**

- **One non-terminal subscription per user** — a partial unique index on `subscriptions(user_id)` `WHERE
  status IN (PENDING, TRIAL, ACTIVE, PAST_DUE)`. This is what makes `SubscriptionAlreadyExists` a real
  database guarantee, not just an application-level check racing a concurrent request.
- **`provider_subscription_id` is unique only where not null** — a MANUAL row's permanently-`NULL` value
  never collides with itself or with another MANUAL row.
- **`webhook_events.payload_fingerprint` is the unconditional idempotency key.** `provider_event_id`
  (Razorpay's own event ID) is also unique-where-not-null and used as a fast secondary check, but
  fingerprint-based dedup is what's actually relied on, since Razorpay's own ID's reliability across
  redelivery isn't confirmed.
- **`audit_log` has no foreign keys on purpose** — `entity_id` is polymorphic (`subscriptions.id` or
  `payments.id` depending on `entity_type`), and the table's only job is to be a flat, append-only,
  independently-queryable log — durable even if the referenced row's own transaction rolled back
  differently than expected. Query via `entity_type`/`entity_id`/`created_at` (indexed together).
- **`Plan.limits`/`Plan.features` are the single source of truth for plan capabilities.**
  Payment-service does not track *usage* against those limits — see `GET /plans/current` above.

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
