# 18. Backend Features Not Yet Implemented

## 18.1 The rule for this chapter

Every feature below is something a typical SaaS product (and the generic brief this handbook was
commissioned against) expects, but **does not exist anywhere in the Sendlo backend today** — confirmed
by reading every router, service, model, and dependency file in `auth-service`, `instagram-service`,
`automation-service`, and `webhook-service`.

**Never delete or hide the UI for one of these outright just because the backend can't serve it yet.**
Product and design may have already designed screens for some of these. The correct frontend strategy:

1. **Build the screen/component**, exactly as designed.
2. **Disable the interactive parts** (buttons, forms) rather than removing them.
3. **Label it clearly** — a small "Coming soon" badge or an explanatory tooltip, using the
   `ComingSoonCard`/`DisabledFeatureRow` primitives from
   [Chapter 17 §17.9](17-reusable-components.md#179-placeholder-components-for-not-yet-implemented-features).
4. **Leave a comment** in the code at the exact point a real integration would go, so a future engineer
   (possibly you) finds it instantly:
   ```ts
   // TODO(backend): no endpoint exists yet for billing/plan data.
   // See docs/frontend-handbook/18-not-implemented.md §Billing / Subscriptions.
   // When added, expect something like GET /billing/subscription -> { plan, status, renews_at }.
   function BillingScreen() {
     return <ComingSoonCard title="Billing" description="Subscription management is coming soon." />;
   }
   ```
5. **Never fabricate a fake success state.** A disabled "Upgrade Plan" button is honest; a button that
   shows a fake success toast and does nothing server-side is not — it will erode trust in every other
   part of the app that *does* work correctly.

## 18.2 Payments / Subscriptions / Billing — ⚠️ CORRECTION: this is now real and implemented

> **An earlier revision of this handbook incorrectly said this section did not exist.** It does — a
> full `payment-service` (Razorpay-based, "Payment Service 2.0") exists with plan listing, in-app
> checkout for both one-time orders and recurring subscriptions (AUTO auto-debit or MANUAL pay-and-
> renew-yourself), checkout verification + session polling, a billing-status portal, manual renewal,
> payment retry, grace periods, refund/dispute recording, upgrade/downgrade, subscription cancel/resume,
> payment history, and invoice history. **Do not build a disabled "Coming soon" placeholder for
> billing** — build the real thing per
> [Chapter 5's PAYMENT-SERVICE section](05-api-integration-guide.md#payment-service) and
> [Chapter 6 §6.17](06-screen-flows.md#617-billing--plans-checkout-subscription-payment--invoice-history).

What genuinely remains unbuilt/unavailable within billing, so you don't over-build against it:
- **No "update payment method" endpoint for an AUTO subscription** (a `PAST_DUE` AUTO subscription has
  no self-service remedy beyond waiting for Razorpay's retries, or cancel + re-subscribe). A **MANUAL**
  subscription's equivalent is `POST /subscription/manual-renew`, which does exist.
- **No self-service retry for an AUTO subscription's failed renewal charge** — `POST
  /payments/{id}/retry` only covers a one-time order or a MANUAL-renewal payment.
- **No proration on an immediate plan change** — always the new plan's full price, no credit for unused
  time on the old plan.
- **No automatic entitlement revocation on refund** — a refund/dispute is recorded (`Payment.status`
  flips to `REFUNDED`) but does not by itself change subscription access; that decision was deliberately
  left unmade rather than assumed.
- **No plan-authoring API** — plans are read-only from the frontend's perspective; rows are seeded by a
  backend operational script, not created through any endpoint. Do not build an admin "create a plan"
  screen.
- **No entitlement enforcement anywhere else in the product yet.** `payment-service` publishes an
  `EntitlementChangedEvent` on every subscription state change, but nothing consumes it —
  `automation-service`'s capability gate does not check subscription status. Do not build a paywall
  gating automation features on plan/subscription state; the backend doesn't enforce one.
- **No delivery-history/DM-log tie-in to billing** (e.g. "how many DMs has this plan sent me this
  month") — see §18.9, that data isn't exposed by any service regardless of plan.

## 18.3 Analytics — ⚠️ CORRECTION: this is now real and implemented

> **An earlier revision of this handbook incorrectly said this section did not exist.** It does — a
> full `analytics-service` exists: creator-facing dashboard analytics (overview, messaging, engagement,
> automation, followers, content, conversions), client-side product event tracking, and a separate
> internal-only platform analytics surface for the future Admin Panel. **Do not build a disabled
> "Coming soon" placeholder for the analytics dashboard** — build the real thing per
> [Chapter 5's ANALYTICS-SERVICE section](05-api-integration-guide.md#analytics-service),
> [Chapter 6 §6.20](06-screen-flows.md#620-analytics-dashboard-analytics-service--new), and the full contract in
> [`docs/frontend-integration/09-analytics-service.md`](../frontend-integration/09-analytics-service.md).

**The single most important thing to know before building anything against it: it is hourly-aggregated,
not realtime.** `period=today` reads back empty/zero until tomorrow's first aggregation pass. See
[the Data freshness section](../frontend-integration/09-analytics-service.md#data-freshness) before
promising a live-updating number to product/design.

What genuinely remains unbuilt/unavailable within analytics, so you don't over-build against it:
- **No realtime/push channel** — every number is at least one hourly aggregation pass old; there is no
  WebSocket/SSE analytics feed and none is planned as part of this implementation.
- **No per-post or per-automation ranking** — `GET /content` returns aggregate totals only
  (`daily_workspace_metrics` dimensions by channel/account, not by individual post or automation). Do
  not build a "top-performing post" or "top automation" leaderboard against this backend.
- **No click/button-level conversion tracking** — `GET /conversions` reports a shallow two-stage funnel
  (automation triggered → message sent) only; the underlying event stream doesn't carry interaction/
  button-tap detail.
- **DAU/WAU/MAU and all revenue metrics (MRR/ARR/ARPU, subscriber/churn counts) are platform-only** —
  never returned by any creator-facing route. Do not build a "your team's activity" or "your revenue
  contribution" widget on the creator dashboard expecting these numbers; they don't exist there.
- **No Admin Panel exists yet** to actually consume the platform-analytics surface — that surface is
  real and implemented in the backend, but has no frontend of any kind today, and must never be called
  directly from the web dashboard or mobile app (no auth of its own — see
  [Chapter 9 § Platform analytics](../frontend-integration/09-analytics-service.md#platform-analytics-admin-only)).
- **No dynamic/extensible client-event taxonomy** — exactly nine allowlisted event names are accepted by
  `POST /analytics/events`; adding a tenth requires a backend change, not a frontend-only decision.
- **Client-side product events never move a KPI number** — they're a separate, non-business-critical
  usage log; messages/automations/revenue counts come exclusively from backend domain events. See
  [Chapter 9 § Product events are NOT business metrics](../frontend-integration/09-analytics-service.md#product-events-are-not-business-metrics--read-this-before-wiring-anything-up)
  before wiring up event tracking.

## 18.4 Notifications

> **Superseded — this section was wrong as of the last update and is kept only so old links still
> resolve.** A full `notification-service` now exists: a real `notification_deliveries` table, a real
> in-app notification feed with unread count/mark-read, real per-user preferences (marketing opt-in +
> per-channel opt-out), and real device-token registration for push. See
> [frontend-integration Chapter 11](../frontend-integration/11-notification-service.md) for the complete,
> current, implemented API — do not build against the stale description that used to be here.

- **Still true and worth knowing**: `AuthSecurityEvent` (password/email/phone change, Google link/unlink,
  mass session revoke, failed login) still also triggers auth-service's own **separate, best-effort
  security email** sent directly via SMTP as a side effect of the mutation itself — that path is unchanged
  and is not part of the new notification-service pipeline described in Chapter 11.
- **One real remaining gap, read before building push UI**: no real APNs/FCM/VAPID credentials are wired
  into any environment as of this writing, so push registration works end-to-end but has not been
  live-verified to a physical device. See `docs/NOTIFICATION_PLATFORM_FINAL_READINESS_REPORT.md §5` for
  the exact current status. Everything else in Chapter 11 (preferences, in-app feed, device registration
  itself) is fully implemented and live-verified.

## 18.5 Media Upload

- **Current status**: **profile-picture upload now exists** — `POST /auth/me/avatar` (see
  [Chapter 5](05-api-integration-guide.md#post-authmeavatar--profile-management)), backed by a real
  MinIO object store (the first and, as of this writing, only object storage anywhere in this backend).
  This is narrowly scoped to the user's own avatar — there is still no general-purpose media/content
  upload endpoint for anything else (post attachments, message media, etc).
- **Future plan** (for general media upload beyond avatars): most likely a new `media-service` with
  presigned-URL uploads, an outbox-pattern events table (mirroring `webhook.events`'s existing shape),
  and a transcoding/thumbnailing worker — the avatar pipeline intentionally didn't build toward this
  generality, since a single-field-on-`User` upload didn't warrant it.
- **Placeholder behavior**: no longer applies to avatar upload — wire it to the real endpoint. Any
  *other* upload control in your design (post media, message attachments, etc.) should still render
  disabled with "Coming soon."

## 18.6 AI Features

- **Current status**: nothing AI-related exists in this backend at all — no LLM integration, no
  suggested-reply generation, no sentiment analysis on comments.
- **Placeholder behavior**: if product has designed an "AI suggest a message template" button, disable
  it with "Coming soon" — never fabricate a canned response and present it as AI-generated.

## 18.7 Workspace / Team

- **Current status**: there is exactly **one** account type and no concept of a team, workspace,
  member invite, or shared ownership of an Instagram account/automation. `automation.automations.user_id`
  and `instagram.instagram_accounts.user_id` are always a single individual creator's id.
- **Future plan**: would require a new `workspace`/`membership` model and a fairly invasive change to
  every existing ownership check (`get_automation`, `get_by_id` account lookups) across
  automation-service and instagram-service.
- **Placeholder behavior**: no "invite a teammate" UI should imply this works today — disable/hide it
  behind "Coming soon," since even the ownership model underneath doesn't support multi-user access.

## 18.8 Chat / DM Inbox

- **Current status**: Sendlo only ever **sends** automated DMs (via
  `instagram-service`'s `dm_delivery_worker`) — there is no endpoint to **read** a conversation thread,
  no inbox model, no reply-tracking. `instagram.message_deliveries` records what was sent, but has
  **zero API exposure** to the frontend today (see your integration reference's data-models chapter).
- **Future plan**: would need a Graph API conversations/messages read integration plus a new endpoint
  surface, entirely separate from the send-only pipeline that exists today.
- **Placeholder behavior**: a "Messages" tab can exist as a disabled/coming-soon shell, but must not
  imply real-time chat or read receipts are functional.

## 18.9 Delivery History / DM Log

- **Current status**: closely related to §18.8 but distinct — this is "show me a list of DMs my
  automations have sent, and their status," which the backend **tracks internally**
  (`instagram.message_deliveries`: recipient, message, status, timestamps, Meta message id) but **does
  not expose via any endpoint**.
- **Future plan**: the lowest-effort addition of everything in this chapter, since the data model
  already exists — just needs a new `GET /deliveries` (or similar) endpoint on instagram-service.
- **Placeholder behavior**: an automation detail screen can have a "Delivery History" tab shown as
  empty/disabled with "Coming soon," since the data genuinely isn't reachable yet despite existing
  server-side.

## 18.10 Admin / Role System

- **Current status**: no `role` field on the user model, no admin login, no staff/support tooling
  endpoint anywhere.
- **Placeholder behavior**: do not build any admin-specific navigation branch or "impersonate user"
  tooling against this backend — there is no server-side concept of a privileged account to authorize
  it.

## 18.11 Outbound Webhooks (for third-party developers)

- **Current status**: the only "webhook" concept in this system is **inbound** — Meta calling Sendlo's
  `webhook-service`. There is no mechanism for a Sendlo customer to register their own callback URL and
  receive events from Sendlo.
- **Placeholder behavior**: a "Developer / Webhooks" settings section can exist as a disabled
  "Coming soon" shell if product wants to reserve the navigation slot.

## 18.12 Search

- **Current status**: no full-text search or autocomplete endpoint anywhere. Every list (`GET
  /automation`, `GET /accounts`, `GET /sessions`) returns its complete result set — filter/search it
  client-side over the already-fetched array (see [Chapter 5](05-api-integration-guide.md) and
  [Chapter 13](13-react-query-guide.md)) rather than building a server-search UI expecting a backend
  contract that doesn't exist.

## 18.13 Pagination (all lists)

- **Current status**: no endpoint accepts `page`/`limit`/`cursor`, and no response ever populates
  `metadata.page`/`page_size`/`total` (the envelope reserves the fields; every endpoint sets
  `metadata: null`). See [Chapter 5](05-api-integration-guide.md) — every list is a full, unpaginated
  array today.
- **Placeholder behavior**: not applicable — there is nothing to disable here, just don't build
  `useInfiniteQuery`/cursor UI against these endpoints. If a list ever grows large enough to need real
  pagination, that is a backend contract change first, not a frontend-only fix.

## 18.14 Realtime (WebSocket / SSE / Push)

- **Current status**: no persistent-connection channel of any kind exists. The only "realtime-feeling"
  behavior available is **polling** `GET /instagram/status` (see [Chapter 5](05-api-integration-guide.md)
  and [Chapter 13 §13.2](13-react-query-guide.md)).
- **Placeholder behavior**: not applicable to hide/disable — just don't build a live-updating
  automation-match feed or DM-sent toast stream; there's no channel to source it from (see §18.9 for the
  related "delivery history isn't exposed at all" gap).
