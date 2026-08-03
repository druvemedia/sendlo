# Payment Service 2.0 — Audit Against the Requested Improvements

> **Context.** An earlier request ("Payment Service 2.0 Audit & Improvement") asked for an audit of the
> existing `payment-service`, followed by a design for dual payment models (recurring AUTO / manual
> one-time-with-manual-renewal), fixing three named problems (no post-checkout redirect handling, no
> subscription success page, unclear one-time-payment/entitlement unification), and 15 numbered required
> improvements — to be delivered as a phased plan, not a single rewrite.
>
> **Finding:** by the time this audit was performed, the backend already contained a fully-built
> implementation covering essentially the entire request — versioned in-code as "Payment Service 2.0",
> "2.0.1" (Plan Configurability), and "2.0.2" (watermark-on-entitlement-event), with the milestone's own
> phases referenced directly in source comments (Phase 1 checkout/session, Phase 2 manual renewal, Phase 3
> billing portal, Phase 4 grace period + refunds/disputes, Phase 5 upgrade/downgrade). This document is
> therefore **not a design proposal** — it is a verification audit: every one of the 15 requirements below
> is checked against the real code (file/method cited), not assumed from a plan. Read together with
> [`BACKEND_AUDIT_REPORT.md` §9](BACKEND_AUDIT_REPORT.md#9-payment-service-20--dedicated-audit) (summary)
> and [`frontend-integration/08-payment-service.md`](frontend-integration/08-payment-service.md) (the
> frontend-facing contract this implementation exposes, independently re-verified line-by-line this pass).

**Method:** every file under `payment-service/app/` (models, schemas, API routes, services, repositories,
workers, config) was read in full. Where a code comment itself flags something as unverified against a
live Razorpay delivery, that flag is preserved below rather than silently treated as confirmed.

---

## The three originally-named problems

| # | Problem as originally framed | Status | Where |
|---|---|---|---|
| 1 | No redirect back to the app after Razorpay hosted checkout | **Solved differently, and more robustly, than "fix the redirect."** Both checkout types (`order_id` and `subscription_id` modes) now open in Razorpay's **in-app Checkout.js widget** — there is no hosted-page redirect to return from in the primary flow. `short_url` (the hosted link) still exists but is documented as a fallback only (e.g. a payment-reminder email), never the default UX. | `checkout_service.py::_checkout_subscription`, `08-payment-service.md` §"Both checkout types…" |
| 2 | No subscription success/confirmation page | **Solved.** `GET /checkout/session/{id}` is a purpose-built read composition the success/failure page is built directly on — one `state` enum (`CREATED / VERIFYING / PENDING / PAID / FAILED / EXPIRED / CANCELLED`), nested `payment`/`subscription` summaries, server-computed `retry_allowed`. | `checkout_session_service.py`, `api/v1/checkout.py` |
| 3 | One-time payment flow not properly unified with entitlement system | **Solved.** A MANUAL subscription is a `Subscription` row with `renewal_mode=MANUAL` and `provider_subscription_id=NULL` — it reuses the exact same `subscriptions` table, the exact same one-non-terminal-subscription-per-user guard, and the exact same `EntitlementChangedEvent` derivation as an AUTO subscription. There is no separate "one-time purchase" entitlement code path. | `subscription_service.py::create_manual_subscription`, `_entitlement_event` |

---

## The 15 required improvements

### 1. Dual payment modes for the same plan (recurring AUTO / manual one-time-with-manual-renewal)
**Done.** `RenewalMode` enum (`AUTO`/`MANUAL`), chosen per-checkout via `CheckoutRequest.renewal_mode`,
independent of the plan's own `billing_interval`. Gated per-plan by `Plan.allow_auto_subscription` /
`allow_manual_payment` (`RenewalModeNotAllowed` 409 if the combination isn't permitted).
— `models/enums.py`, `schemas/checkout.py`, `services/checkout_service.py::create_checkout`

### 2. Hosted checkout with success/failure/cancel URLs
**Superseded by a better pattern, not literally built as asked.** Rather than a hosted-page redirect with
three separate URLs to configure and secure, the design collapses this into: in-app widget → client-side
`POST /checkout/verify` (cosmetic) → poll `GET /checkout/session/{id}` for the terminal state. This avoids
an entire class of redirect-reliability bugs (query-param tampering, users closing the tab mid-redirect,
needing three separate route configurations) while satisfying the same underlying need (a place to land
after payment that reflects the real outcome).
— `api/v1/checkout.py`

### 3. Subscription success flow
**Done** — see problem #2 above. Distinguishes `PAID` (entitled) from `VERIFYING` (widget closed, webhook
not yet processed) from `FAILED`/`EXPIRED`/`CANCELLED`, so the frontend never has to guess.

### 4. Manual payment success flow
**Done** — same `GET /checkout/session/{id}` endpoint serves both; `retry_allowed` is `true` only for a
`FAILED` one-time/manual-renewal payment, never for a subscription-backed session (a subscription's own
failed renewal is Razorpay's dunning schedule for AUTO, or `POST /subscription/manual-renew` for MANUAL —
neither is this endpoint's job).
— `checkout_session_service.py::_from_payment` / `_from_subscription`

### 5. Billing portal APIs
| Sub-requirement | Status | Endpoint |
|---|---|---|
| Current plan | Done | `GET /plans/current`, `GET /billing/status` |
| Usage | **Not implemented — real gap, not payment-service-specific.** No service anywhere in the backend counts actual usage (automations created, messages sent) against `Plan.limits`. `limits`/`features` express what a plan *allows*; the frontend must compose "used" counts from automation-service's/instagram-service's own list endpoints itself. | — |
| Next billing date | Done | `GET /billing/status.next_billing`, `GET /subscription.current_period_end` |
| Renewal type | Done | `GET /billing/status.renewal_mode` |
| Invoices | Done (read-only, mirrors Razorpay's own Invoice objects verbatim) | `GET /invoices` |
| Payment history | Done | `GET /payments`, `GET /payments/{id}` |
| Upgrade/downgrade | Done (Phase 5) | `POST /subscription/change-plan` |
| Cancel-auto-renew | Done (`cancel_at_period_end=true`, the default — access continues until the period genuinely ends) | `POST /subscription/cancel` |
| Resume | Done (pure local flag flip, zero Razorpay calls) | `POST /subscription/resume` |
| Manual-renew | Done | `POST /subscription/manual-renew` |

### 6. Redirect reliability — never activate a plan from a redirect alone
**Done, and enforced structurally, not just by convention.** `CheckoutVerifyService.verify()` — the only
code path a frontend redirect/callback can reach — writes **only** `client_verified_at`. It has no code
path that sets `Payment.status` or `Subscription.status`. The sole writer of those fields from a
Razorpay-originated event is `payment_outbox_worker` (via the webhook → outbox → `mark_*`/`handle_*`
service methods). This isn't a policy the frontend has to trust — it's not physically possible for the
verify endpoint to activate anything, by construction.
— `services/checkout_verify_service.py`, `workers/payment_outbox_worker.py`

### 7. Webhook reliability
| Event | Handled | Notes |
|---|---|---|
| Retries (Razorpay redelivery) | Yes | `payload_fingerprint` unique constraint + Redis fast-path dedup |
| Duplicates | Yes | Same mechanism; `create_if_not_duplicate` returns `None` on either dedup layer |
| Failed payments | Yes | `payment.failed` → `PaymentService.record_failed` |
| Cancel | Yes | `subscription.cancelled` → `mark_cancelled` |
| Expiry | Yes | `subscription.completed`/`subscription.halted` → `mark_expired` |
| Refunds | Yes, **but the event-type string `refund.processed` is unverified against a live Razorpay delivery** (flagged in the code itself) | `refund.processed` → `record_refunded` — recording only, does not auto-revoke entitlement (deliberate: a partial/goodwill refund shouldn't silently cancel a subscription) |
| Chargebacks/disputes | Yes, **`payment.dispute.created` also unverified against a live delivery** | `payment.dispute.created` → `record_disputed` — recording only, no `DISPUTED` payment status exists |
| Pause/resume (provider-initiated) | **Not handled.** Razorpay's `subscription.paused`/`subscription.resumed` webhooks have no registered handler. Sendlo's own API never exposes a pause action, so this may be unreachable — but not independently confirmed that Razorpay's own dashboard/support tooling can't pause a subscription out-of-band. | — |
An event type with no registered handler is marked `PUBLISHED` (not `FAILED`) at `info` log level — a
deliberate "don't block the queue on an unrecognized event" choice, but it also means a wrong event-type
string fails silently. **Recommend confirming the two flagged strings against Razorpay's dashboard or a
real test-mode delivery before launch.**
— `workers/payment_outbox_worker.py::_HANDLERS`

### 8. Entitlement consistency across both modes, no duplicated entitlement logic
**Done.** One method, `SubscriptionService._entitlement_event`, computes `EntitlementChangedEvent` for
every transition in both modes — including the grace-period-extends-access rule (`grace_until`), which
applies identically whether PAST_DUE was entered via a Razorpay webhook (AUTO) or a local sweep (MANUAL).
No second, mode-specific entitlement calculation exists anywhere in the service.

### 9. Billing UI support APIs
**Done** — see #5. `GET /billing/status` is explicitly built as the single call a billing page's initial
render needs; `GET /plans` (the catalog) is the single call a pricing/upgrade page needs, including a
feature-display catalog (`{key, label, icon}`) so the frontend never hardcodes feature copy.

### 10. Upgrade/downgrade
**Done (Phase 5).** `POST /subscription/change-plan` with `effective: "immediate" | "next_cycle"`.
- `next_cycle` (default): works for both directions and both renewal modes — schedules `pending_plan_id`,
  applied automatically at the next renewal (MANUAL: on the next captured renewal payment; AUTO: by
  `subscription_worker`'s `list_auto_plan_change_due` sweep once the period actually ends).
- `immediate`: **upgrade-only** (rejected with `409` for a downgrade or same-plan request) — charges the
  new plan's full price right now, no proration credit for unused time. MANUAL: a fresh order against the
  same subscription row. AUTO: the old Razorpay subscription is cancelled and a new one created (composed
  from two already-tested primitives rather than an unverified Razorpay proration API).
— `services/checkout_service.py::create_plan_change`, `services/subscription_service.py::request_plan_change` / `apply_auto_plan_change`

### 11. Cancellation keeps access until expiry, doesn't delete immediately
**Done.** `POST /subscription/cancel`'s default (`cancel_at_period_end=true`) only sets a local flag —
access, per `_entitlement_event`, continues until `current_period_end` (or `grace_until`, if later)
actually passes. Nothing is deleted; the row transitions to `CANCELLED` only once
`subscription_worker`'s period-end sweep confirms the period has truly ended and tells Razorpay to stop
auto-renewing.

### 12. Future-provider-readiness — separate Payment Provider from Subscription Logic
**Partially done.** `RazorpayProvider` is the **only** class anywhere in the service that makes a Razorpay
HTTP call — `SubscriptionService`/`CheckoutService` never call Razorpay directly, which is most of what
this asks for. **What's missing**: there is no formal `Protocol`/ABC named e.g. `PaymentProvider` —
`RazorpayProvider` is depended on as a concrete class, injected via constructor, not behind an interface.
Adding a second real provider (Stripe/PayPal) today would still require extracting that interface first.
Low effort, low urgency with one provider in production; recommended before a second provider is actually
scheduled, not after.

### 13. Full API review
**Done as part of this audit** — every route in `api/v1/{plan,checkout,subscription,payment,invoice,
webhook,billing}.py` read and cross-checked against its schema and service. No undocumented routes found;
no documented route found to be missing from the real router. `api/router.py` confirms the full mount
list (`/plans`, `/checkout`, `/subscription`, `/payments`, `/invoices`, `/webhook`, `/billing`) matches
what `frontend-integration/08-payment-service.md` documents.

### 14. Full documentation
**Done** — `frontend-integration/08-payment-service.md` was independently re-verified line-by-line
against the real source this pass (every endpoint, every response shape, every TypeScript interface, the
ER diagram, and the four Mermaid sequence/state diagrams) and found accurate; no corrections were needed.
See `BACKEND_AUDIT_REPORT.md` §9 for the audit summary and this document for the requirement-by-requirement
mapping.

### 15. Phased implementation plan, not one massive rewrite
**Already executed this way** — the code's own comments cite five phases (checkout/session → manual
renewal → billing portal → grace period/refunds/disputes → upgrade/downgrade) plus two point releases
(2.0.1 "Plan Configurability", 2.0.2 "watermark on entitlement event"), each additive to the previous,
matching exactly the "small, testable milestones" approach originally requested.

---

## Summary: what's left, ranked

1. **Confirm two webhook event-type strings live** (`refund.processed`, `payment.dispute.created`) —
   cheap, and the failure mode if either is wrong is a silent, unnoticed gap in refund/dispute history
   (see §7 above and `BACKEND_AUDIT_REPORT.md` §9).
2. **Confirm the checkout-verify signature construction against a real test-mode Checkout.js callback** —
   low risk (this endpoint can't activate anything even if wrong) but currently unverified.
3. **Extract a `PaymentProvider` interface from `RazorpayProvider`** before a second provider is actually
   on the roadmap (§12) — not urgent today.
4. **Decide on a usage-tracking data source** if "12 of 50 automations used"-style billing UI is wanted —
   this requires a new counting capability in automation-service/instagram-service, not a payment-service
   change (§5).
5. **Confirm Razorpay's pause/resume webhooks are genuinely unreachable** given Sendlo's own API never
   exposes a pause action, or add handlers if they're not (§7).

No rewrite, redesign, or new migration is recommended — the existing implementation already satisfies the
architectural constraints from the original request (event-driven, no synchronous cross-service calls,
reused entitlement/webhook logic, backward-compatible, additive migrations, preserved API contracts except
the one already-necessary `GET /plans` shape change called out in `BACKEND_AUDIT_REPORT.md` §8).
