# 18. Backend Feature Status: What Exists, What's Partial, What's Missing

> **Updated 2026-12-15:** people sign in with a code sent to their mobile number; passwords are gone. Contract:
> [Authentication](../frontend-integration/01-authentication.md).

> **Rewritten 2026-10-03 against `main` @ `9ce9b53`.** Earlier revisions of this chapter were written
> when the backend had only `auth-service`, `instagram-service`, `automation-service` and
> `webhook-service`. They said there was **no AI, no admin, no inbox, no pagination, no realtime and no
> file upload**. All six statements are now wrong. If you built "Coming soon" placeholders for any of
> those based on the old text, see §18.0 and replace them with real integrations.
>
> Every row below was checked against route definitions (generated from each service's OpenAPI
> schema — see [Chapter 23](23-endpoint-index.md)) and the service/repository code behind them.

## 18.0 Status at a glance

| Capability | Status | Mobile clients | Where it's documented |
|---|---|---|---|
| Auth: sign-in by mobile code (+91 is the supported scope), registration (phone, then email), recovery by email, step-up codes, Google (auth-code + PKCE), refresh rotation, sessions list, email/phone change, avatar | **Implemented** | Yes | [Ch 4](04-authentication-guide.md), [Ch 5](05-api-integration-guide.md) |
| Login **with a password** | **Removed** 2026-12-15 — the old endpoints answer `410 PASSWORD_AUTH_REMOVED` | No | §18.15 |
| A second way to get a sign-in code (WhatsApp, voice, authenticator app), passkeys, a test number | **Not implemented** | — | §18.15 |
| Revoke **one** session | **Not implemented** — only `POST /auth/sessions/revoke-all` | — | [Ch 4 §4.10](04-authentication-guide.md#410-device-sessions-your-devices) |
| **Self-service account deletion** ("delete my account") | **Implemented behind `ACCOUNT_DELETION_ENABLED` (OFF)** — not live; D6: account and access removed, historical data retained; email notices only, no SMS (updated 2026-11-06) | No (flag off) | [Ch 15 §15.12](15-mobile-integration.md#1512-account-deletion-sendlo-v11-behind-a-feature-flag), [integration ch15](../frontend-integration/15-account-deletion.md) |
| Instagram connect, media library, automations, workflows, message templates | **Implemented** | Yes | [Ch 5](05-api-integration-guide.md) |
| Billing (plans, checkout, subscription, invoices) | **Implemented** (gaps in §18.2) | Yes | §18.2, [integration ch8](../frontend-integration/08-payment-service.md) |
| Creator analytics + client event tracking | **Implemented** (gaps in §18.3) | Yes | §18.3, [integration ch9](../frontend-integration/09-analytics-service.md) |
| Plan usage view | **Implemented** | Yes | [integration ch10](../frontend-integration/10-usage-service.md) |
| In-app notifications, preferences, push device-token registration | **Implemented** | Yes | [integration ch11](../frontend-integration/11-notification-service.md) |
| Push **delivery** to real devices (APNs/FCM) | **Partially implemented** — code complete, no credentials wired in any environment. iOS uses direct APNs (register the native APNs token, not an Expo/FCM token) | Registration only | §18.4 · [Ch 15 §15.9](15-mobile-integration.md#159-push-notifications-which-token-to-register) |
| **AI features** (GMB review replies, GMB Local Posts + thumbnails, Review Collector questionnaires and customer review drafts) | **Implemented** | Yes (GMB, console); customer flow is web | §18.6 |
| **WhatsApp inbox**: connect, conversations, messages, mark-read, queued replies, per-send status | **Implemented** — queued-send contract **not yet deployed to production** (see [integration ch12](../frontend-integration/12-whatsapp-service.md#deployment-status)) | Yes | §18.8 |
| **Realtime** WebSocket (WhatsApp inbox only) | **Implemented** | Yes | §18.14 |
| **Pagination** | **Partially implemented** — 10 list endpoints paginate; all others return full arrays | Yes | §18.13 |
| **File upload** (avatar, Review business logo + welcome image, GMB location logo) | **Implemented** for those four endpoints only | Yes | §18.5 |
| Google Business Profile (OAuth, reviews, replies, posts, schedules, series, consent, owner services) | **Implemented** | Yes (deep link `sendlo://gmb/callback`) | [integration ch14](../frontend-integration/14-gmb.md) |
| GMB **Deep Audit** (on-demand audits, history, PDF report, Action Center, recurring audit schedules) | **Implemented** — recurring schedules are off unless `GMB_AUDIT_SCHEDULES_ENABLED` (`409 SCHEDULES_DISABLED`); Performance data off unless `GMB_AUDIT_PERFORMANCE_ENABLED` (added 2026-10-12) | Yes (PDF is a binary download) | [`GMB_AUDIT_ARCHITECTURE.md`](../GMB_AUDIT_ARCHITECTURE.md) §8/§12 · [Ch 23](23-endpoint-index.md) |
| Review Collector **console** (businesses, locations, campaigns, QR, context, services, questionnaires, analytics, inbox) | **Implemented** | Backend-capable; product scope for mobile not yet decided | [integration ch13](../frontend-integration/13-review-collector.md) |
| Review Collector **customer flow** (`/api/v1/r/*`) | **Implemented** | **No — web only** (anonymous customer SPA on `sendlo.one`) | [integration ch13](../frontend-integration/13-review-collector.md) |
| Super Admin (`/api/v1/admin/*`) | **Implemented** | **Not available** to creator clients | §18.10 |
| Internal routes (`/api/v1/internal/*`, `/api/v1/platform-analytics/*`) | **Implemented** | **Not available** — not routed by Nginx | §18.10 |
| Instagram DM inbox / reading Instagram threads | **Not implemented** | — | §18.8 |
| Instagram DM delivery history | **Not implemented** (tracked internally, no endpoint) | — | §18.9 |
| Team / workspace / shared ownership | **Not implemented** | — | §18.7 |
| A server-side "currently selected business" | **Not implemented** — every Review/GMB call is scoped by an explicit `business_id` / `location_id` path or query parameter; keep the selection client-side | — | §18.7 |
| Server-side search | **Not implemented** | — | §18.12 |
| Outbound webhooks for third parties | **Not implemented** | — | §18.11 |
| WhatsApp templates, campaigns/bulk sends, Embedded Signup, contacts | **Not implemented** | — | §18.8 |

## 18.1 The rule for this chapter

The placeholder rules below apply **only to rows marked "Not implemented"** in §18.0. Everything
marked Implemented or Partially implemented has a real contract — build against it.

**Never delete or hide the UI for a not-implemented feature outright just because the backend can't
serve it yet.** Product and design may have already designed screens for some of these. The correct
frontend strategy:

1. **Build the screen/component**, exactly as designed.
2. **Disable the interactive parts** (buttons, forms) rather than removing them.
3. **Label it clearly** — a small "Coming soon" badge or an explanatory tooltip, using the
   `ComingSoonCard`/`DisabledFeatureRow` primitives from
   [Chapter 17 §17.9](17-reusable-components.md#179-placeholder-components-for-not-yet-implemented-features).
4. **Leave a comment** in the code at the exact point a real integration would go, so a future engineer
   (possibly you) finds it instantly:
   ```ts
   // TODO(backend): no endpoint exists yet for Instagram DM delivery history.
   // See docs/frontend-handbook/18-not-implemented.md §18.9.
   function DeliveryHistoryTab() {
     return <ComingSoonCard title="Delivery history" description="Coming soon." />;
   }
   ```
5. **Never fabricate a fake success state.** A disabled button is honest; a button that shows a fake
   success toast and does nothing server-side is not — it will erode trust in every other part of the
   app that *does* work correctly.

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
- **The platform-analytics surface is Super-Admin-only.** It is consumed server-side by
  `admin-service` (`app/clients/analytics_service_client.py`), not by the creator app. It must never be
  called directly from the web dashboard or mobile app — it has no auth of its own and no public Nginx
  route (see
  [Chapter 9 § Platform analytics](../frontend-integration/09-analytics-service.md#platform-analytics-admin-only)).
- **No dynamic/extensible client-event taxonomy** — exactly nine allowlisted event names are accepted by
  `POST /analytics/events`; adding a tenth requires a backend change, not a frontend-only decision.
- **Client-side product events never move a KPI number** — they're a separate, non-business-critical
  usage log; messages/automations/revenue counts come exclusively from backend domain events. See
  [Chapter 9 § Product events are NOT business metrics](../frontend-integration/09-analytics-service.md#product-events-are-not-business-metrics--read-this-before-wiring-anything-up)
  before wiring up event tracking.

## 18.4 Notifications

> **Superseded — the original text of this section was wrong and has been removed.** A full
> `notification-service` exists: a real `notification_deliveries` table, a real in-app notification feed
> with unread count/mark-read, real per-user preferences (marketing opt-in + per-channel opt-out), and
> real device-token registration for push. See
> [frontend-integration Chapter 11](../frontend-integration/11-notification-service.md) for the complete
> API.

- **Still true and worth knowing**: `AuthSecurityEvent` (email/phone change, Google link/unlink,
  mass session revoke, failed login) still also triggers auth-service's own **separate, best-effort
  security email** sent directly via SMTP as a side effect of the mutation itself — that path is unchanged
  and is not part of the notification-service pipeline described in Chapter 11.
- **Partially implemented — push delivery**: device-token registration works end to end, but per
  `docs/NOTIFICATION_PLATFORM_FINAL_READINESS_REPORT.md` §5 no APNs/FCM/VAPID credentials are wired into
  any environment, so no physical device has received a real push. The `APNS_*`/`FCM_*` settings in
  `notification-service/app/core/config.py` default to empty. Register tokens, but do not promise users
  push alerts until backend confirms credentials are live.

## 18.5 Media / file upload

- **Implemented** — four `multipart/form-data` endpoints, each taking a single `file` field:

  | Endpoint | Limits (code defaults) | Doc |
  |---|---|---|
  | `POST /auth/me/avatar` (+ `DELETE`) | `AVATAR_MAX_BYTES` = 5 MB | [Ch 5](05-api-integration-guide.md#post-authmeavatar--profile-management) |
  | `POST /review/businesses/{id}/logo` (+ `DELETE`) | 8 MB; JPEG/PNG/WEBP; resized to ≤1024 px; stored as WEBP | [integration ch13](../frontend-integration/13-review-collector.md#business-images-logo-and-welcome-image) |
  | `POST /review/businesses/{id}/welcome-image` (+ `DELETE`) | 8 MB; JPEG/PNG/WEBP; resized to ≤1920 px; stored as WEBP | same |
  | `POST /gmb/locations/{id}/logo` (+ `DELETE`) | see GMB contract §27.11 | [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |

- **Not implemented**: any general-purpose media upload (message attachments, post media chosen by the
  user, WhatsApp media). Render those controls disabled with "Coming soon."

## 18.6 AI features

> **Corrected.** The old text said "nothing AI-related exists in this backend." That is false.

- **Implemented** (all server-side; the client never calls an AI provider and never sees provider keys):
  - **GMB review replies** — `POST /gmb/reviews/{id}/reply` and `/reply/regenerate` generate a draft
    synchronously; 4–5★ auto-reply runs in a worker after explicit owner consent.
  - **GMB Local Posts** — `POST /gmb/locations/{id}/posts/generate` (synchronous text generation);
    thumbnails are generated asynchronously.
  - **Review Collector** — AI-generated questionnaire drafts for the owner console
    (`POST /review/businesses/{id}/services/{sid}/questionnaire-drafts`) and AI-generated customer
    review drafts in the public flow (`POST /r/{token}/review`).
- **Timeouts matter on mobile.** The synchronous GMB generation endpoints have a 45 s server-side AI
  budget, but the production Nginx `/api/v1/gmb` location uses the global 30 s read timeout. A `504` can
  therefore arrive while the server is still finishing and saving the draft. See
  [integration ch14 §Synchronous AI generation](../frontend-integration/14-gmb.md#synchronous-ai-generation-and-timeouts).
- **Not implemented**: AI for Instagram (suggested DM text, comment sentiment) or WhatsApp
  (suggested replies). Keep any such buttons disabled.

## 18.7 Workspace / team / business selection

- **Not implemented**: there is one creator account type and no concept of a team, workspace, member
  invite, or shared ownership. Every owned resource (Instagram account, automation, WhatsApp account,
  GMB account/location, Review Collector business) belongs to exactly one `user_id`.
- **Multiple businesses per user do exist** — a creator can own several Review Collector businesses
  (`GET /review/businesses`) and several GMB locations — but there is **no server-side "current
  business"** and no switch endpoint. Keep the selected business/location in client state and pass its
  id explicitly on every call.
- Review Collector businesses and GMB locations are **separate records in separate services**; the
  backend does not link them.

## 18.8 Chat / DM inbox

> **Corrected.** The old text said there is no inbox of any kind. The **WhatsApp** inbox exists.

- **Implemented — WhatsApp**: list conversations (paginated, with `unread_count`), read message history
  (paginated), mark read, send a manual text reply (durably queued, idempotent), check one send's
  status, and a realtime WebSocket for new messages/status changes. Full contract:
  [integration ch12](../frontend-integration/12-whatsapp-service.md).
- **Not implemented — WhatsApp**: templates, media messages, campaigns/bulk sends, Embedded Signup
  (connection is a manual paste of Meta credentials), contacts.
- **Not implemented — Instagram**: Sendlo only **sends** automated Instagram DMs; there is no endpoint to
  read an Instagram conversation thread. An Instagram "Messages" tab must stay a disabled shell.

## 18.9 Instagram delivery history / DM log

- **Not implemented**: `instagram.message_deliveries` records what automations sent, but no endpoint
  exposes it (verified: no `deliver*` route exists in any service's OpenAPI schema). An automation
  "Delivery History" tab should be shown empty/disabled with "Coming soon."

## 18.10 Admin / roles / internal APIs

> **Corrected.** The old text said there is no admin login or staff tooling. There is.

- **Implemented, but not for creator clients**: `admin-service` serves the Super Admin console at
  `/api/v1/admin/*` with its own admin login, admin JWTs and permission-based RBAC (see
  `docs/admin-frontend-integration/`). A creator access token is not an admin token.
- **Not available to any client app**: every service's `/api/v1/internal/*` routes and
  `/api/v1/platform-analytics/*` (service-credential or network-only; Nginx has no route for them).
- **Still true for the creator app**: there is no role field on a creator account and no
  creator-side RBAC. Do not build an admin navigation branch or "impersonate user" tooling into the
  creator web or mobile app.

## 18.11 Outbound webhooks (for third-party developers)

- **Not implemented**: the only webhook concept is **inbound** (Meta → `webhook-service`, Razorpay →
  `payment-service`). A customer cannot register a callback URL.
- **Placeholder behavior**: a "Developer / Webhooks" settings section can exist as a disabled
  "Coming soon" shell.

## 18.12 Search

- **Not implemented**: no creator endpoint accepts a free-text `q`/`search` parameter (verified across
  all 188 creator routes at `ce3da4a`). Some lists accept **filters** (for example `GET /review/reviews` by
  campaign/location/rating/date, `GET /gmb/post-series/{id}/occurrences?status=`). Filter or search
  anything else client-side over the fetched data.

## 18.13 Pagination

> **Corrected.** The old text said no endpoint paginates. Ten creator list endpoints do.

- **Implemented** for: WhatsApp conversations and messages; GMB location reviews, posts, post series,
  series occurrences; notifications; Instagram media (`limit`/`offset`); Review Collector reviews and
  feedback inbox.
- **Every other list** (for example `GET /automation`, `GET /accounts`, `GET /auth/sessions`,
  `GET /review/businesses`, `GET /whatsapp/accounts`) still returns its full array with
  `metadata.page`/`page_size`/`total` set to `null`.
- Exact parameters, defaults, maximums, ordering and response metadata per endpoint:
  [integration ch5 §Pagination](../frontend-integration/05-errors-realtime-pagination-uploads.md#10-pagination).

## 18.14 Realtime (WebSocket / SSE / push)

> **Corrected.** The old text said no persistent connection exists. One does.

- **Implemented**: `WS /api/v1/whatsapp/realtime/stream`, authenticated by a single-use 30-second ticket
  from `POST /api/v1/whatsapp/realtime/ticket`. Events: `message.created`, `message.status_updated`,
  `conversation.unread_updated`, plus `heartbeat` frames. It is a **notification** channel only; REST
  stays the source of truth. See [integration ch12 §Realtime](../frontend-integration/12-whatsapp-service.md#realtime).
- **Not implemented**: any realtime channel for Instagram automations, GMB, Review Collector,
  notifications or analytics. Poll those (Instagram connection status after OAuth, GMB sync, etc.).
- Push notifications: see §18.4.

## 18.15 Sign-in by mobile code

- **Implemented 2026-12-15** and the only way to sign in besides Google and Apple: `POST /auth/login/otp/request` and
  `/auth/login/otp/verify`; since 2026-12-21 `/auth/phone/start` and `/auth/phone/verify`, which also create accounts. Contract: [Authentication](../frontend-integration/01-authentication.md).
- **Not implemented**: another delivery channel for the code, passkeys or an authenticator app, and a test number or fixed
  code for app-store reviewers.
