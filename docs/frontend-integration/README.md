# Sendlo Frontend Integration Documentation

Generated directly from the backend source in this repository (`auth-service`, `instagram-service`,
`automation-service`, `webhook-service`, `payment-service`, `shared-lib`) — not from a generic product
brief. Every claim in these documents is traceable to a specific file/line in the backend; anything the
brief asked for that isn't implemented is explicitly labeled **"Not implemented in backend."**

> **Updated 2026-12-15: sign-in is by SMS code, there are no passwords** ([Authentication](01-authentication.md)).
> **Migrated:** Sendlo backend, website and mobile application. **Not migrated and explicitly excluded:** Admin panel
> frontend and separate PHP landing-page CMS.

> **Scope update (2026-10-03, `main` @ `9ce9b53`)**: three more creator-facing services now have chapters:
> [12 WhatsApp](12-whatsapp-service.md), [13 Review Collector](13-review-collector.md) and
> [14 GMB (mobile notes)](14-gmb.md). The production base URL is **`https://api.sendlo.app`** (verified
> live; earlier revisions said `api.sendlo.com`, which does not serve the API). A generated index of
> every route and who may call it is in the handbook's
> [Chapter 23](../frontend-handbook/23-endpoint-index.md).

> **Correction notice**: an earlier pass over this codebase missed `payment-service` (real, Razorpay-based
> billing) and the Nginx reverse-proxy gateway that now fronts every service — both have since been
> added/fixed throughout these documents, most visibly in [Overview §2.3](00-overview.md#23-api-gateway-nginx),
> [§3.6a](00-overview.md#36a-payment-service), and the new [Chapter 8](08-payment-service.md).

This directory is structured for direct publishing to GitBook, Docusaurus, or Mintlify — each numbered
file is one page/section.

## Contents

1. [Overview](00-overview.md) — what Sendlo is, architecture, request flow, microservice-by-microservice
   breakdown, and what the brief asked for that doesn't exist in this backend.
2. [Authentication](01-authentication.md) — every login method, registration state machine, token
   model, refresh rotation/reuse detection, the capability gate, step-up, state diagrams.
3. [API Reference](02-api-reference.md) — every real endpoint across all four services: method, URL,
   auth requirement, request/response shapes, every documented error, rate limits, frontend notes.
4. [Data Models & TypeScript Interfaces](03-data-models-and-types.md) — every response shape and the
   underlying table fields that explain frontend-visible behavior (nullability, uniqueness conflicts,
   optimistic locking), plus the RabbitMQ event shapes.
5. [Frontend Architecture Guide](04-frontend-architecture.md) — recommended folder structure, Zustand
   store boundaries, React Query key/cache/retry strategy, optimistic updates, route-protection
   middleware, silent refresh.
6. [Errors, Real-Time, Pagination & Upload](05-errors-realtime-pagination-uploads.md) — the full error
   catalog and UI mapping (incl. `metadata.request_id` on errors), the four image-upload endpoints, the
   WhatsApp WebSocket plus polling guidance, and the exact parameters/limits/ordering of the ten
   paginated list endpoints.
7. [Event Flow & Sequence Diagrams](06-events-and-sequence-diagrams.md) — every domain event, which
   ones currently have zero consumers, and Mermaid sequence diagrams for every real flow (login,
   registration, OTP, Google sign-in, refresh rotation, Instagram OAuth, the full comment→DM pipeline,
   the capability gate check).
8. [Environment Variables, Best Practices & Checklist](07-env-vars-best-practices-checklist.md) — what
   the frontend actually needs configured, production best practices scoped to this backend's real
   behavior, and a ship-readiness checklist.
9. [Payment Service (Billing)](08-payment-service.md) — plans, checkout (Razorpay orders and
   subscriptions), subscription cancel/resume, payment/invoice history. Real and implemented; not gated
   to anything else in the product.
10. [Analytics Service](09-analytics-service.md) — creator analytics (`/api/v1/analytics/*`), internal
    admin-only platform analytics (`/api/v1/platform-analytics/*`), and client-side product event
    tracking (`POST /api/v1/analytics/events`). Real and implemented; hourly-aggregated, not realtime.
11. [Usage & Plan Limits](10-usage-service.md) — `GET /api/v1/usage`, the 403 error shape a plan-limit
    rejection actually returns (it does **not** follow the usual `errors[0].code` pattern), and exactly
    which endpoints across auth/instagram/automation-service can reject a request for being over-plan.
    Real and implemented.
12. [Notification Service](11-notification-service.md) — creator-facing notification preferences,
    device-token registration for push, and the in-app notification feed (`/api/v1/notifications/*`).
    Real and implemented; **supersedes [Chapter 18 §18.4 of the frontend handbook](../frontend-handbook/18-not-implemented.md#184-notifications)**,
    which is now stale. Real push delivery to a physical device is not yet production-verified — see the
    chapter for exact status. The separate Super Admin notification control plane (templates/campaigns/
    dashboard) is documented in the [admin-frontend-integration handbook, Chapter 6](../admin-frontend-integration/06-notifications.md).
13. [WhatsApp Service](12-whatsapp-service.md) — manual account connection, inbox, queued replies with
    a required idempotency key, per-send status (`QUEUED/SENDING/SENT/FAILED/UNKNOWN`), and the
    ticket-authenticated realtime WebSocket. **Read its deployment-status note**: the queued-send contract
    was not yet live in production on 2026-10-03.
14. [Review Collector](13-review-collector.md) — the owner console (businesses, locations, campaigns,
    authenticated QR images, context, services, questionnaires, analytics, reviews/feedback inbox, logo
    and welcome-image uploads) and the scope rule that the `/r/*` customer flow is web-only.
15. [GMB — mobile integration](14-gmb.md) — endpoint map into the full
    [`GMB_FRONTEND_INTEGRATION.md`](../GMB_FRONTEND_INTEGRATION.md) contract, the `sendlo://gmb/callback`
    deep link, and how to handle `504`s from synchronous AI generation.
16. [Account deletion](15-account-deletion.md) — in-app request, the public OTP status/cancel flow, the
    hosted page, progress states and notifications (Sendlo V1.1.4; feature flag OFF).
17. [Business analytics](16-business-analytics.md) — Google profile performance, reviews, posts, QR campaigns and automation
    with period comparisons, for the Analytics screens (Task 16; Google figures behind `GMB_ANALYTICS_ENABLED`, OFF).

## Reading order

- **New to the project?** Read 1 → 2 → 3 in order.
- **Building the API client layer?** Jump to 3, 4, 9 (payment), 10 (analytics), and 11 (usage limits),
  then 13–15 for WhatsApp, Review Collector and GMB.
- **Building state management/hooks?** Jump to 5.
- **Debugging an error in QA?** Jump to 6.
- **Wiring up diagrams for a design review?** Jump to 7.
- **Pre-launch review?** Jump to 8.
- **Building billing/checkout screens?** Jump to 9 — and see the companion handbook's
  [Chapter 6 §6.17](../frontend-handbook/06-screen-flows.md#617-billing--plans-checkout-subscription-payment--invoice-history)
  for screen-by-screen UX detail.
- **Building the analytics dashboard, or wiring up client-side event tracking?** Jump to 10 — read
  [Data freshness](09-analytics-service.md#data-freshness) before building a single chart.
- **Building an "X of Y used" indicator, an upgrade prompt, or handling a 403 on automation/template/
  workflow/account creation?** Jump to 11 — read
  [the exact error shape](10-usage-service.md#when-a-limit-is-hit--the-exact-error-shape-read-this-before-building-an-upgrade-prompt)
  before writing any `error.code === "USAGE_LIMIT_EXCEEDED"` check, since that field doesn't actually exist.
- **Building a notification preferences screen, push-device registration, or an in-app notification
  bell/feed?** Jump to 12 — and ignore [Chapter 18 §18.4 of the companion handbook](../frontend-handbook/18-not-implemented.md#184-notifications),
  which predates this service and is now incorrect.
