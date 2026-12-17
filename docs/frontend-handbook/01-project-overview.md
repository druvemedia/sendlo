# 1. Project Overview

## 1.1 What Sendlo is

Sendlo automates Instagram engagement: a creator sets up a rule like *"if a comment on my post
contains the word `link`, send that commenter a DM with this message and URL."* Sendlo watches for
matching comments via Meta's webhook platform, evaluates the creator's rules, and sends the DM — fully
automatically, with no human in the loop after the rule is configured.

From a frontend engineer's perspective, the whole product surface is three things:

1. **Get the user authenticated** (a code sent to their mobile number, or Google).
2. **Get the user's Instagram account connected** (OAuth against Meta).
3. **Let the user manage automation rules** (create/edit/delete keyword → DM rules).

Everything else — receiving the webhook, matching the comment, sending the DM — happens entirely
backend-side, asynchronously, with nothing for the frontend to call or poll in real time (see
[§9 of the previous integration guide / Chapter 5](05-api-integration-guide.md) for what *is*
pollable).

> **Scope update (2026-10-03, verified against `main` @ `9ce9b53`).** Sendlo is no longer
> Instagram-only. Besides the Instagram automation product described above, the backend now serves
> three more creator-facing modules, each with its own integration chapter:
> - **Google Business Profile ("GMB")**: review sync, AI review replies, AI Local Posts, scheduling
>   and recurring series. See [integration ch14](../frontend-integration/14-gmb.md).
> - **Review Collector**: businesses, locations, campaigns, QR codes, questionnaires, an AI-assisted
>   customer review flow, and a reviews/feedback inbox. See
>   [integration ch13](../frontend-integration/13-review-collector.md).
> - **WhatsApp inbox**: manual account connection, conversations, queued manual replies, and a
>   realtime WebSocket. See [integration ch12](../frontend-integration/12-whatsapp-service.md).
>
> There are now **12 services** (11 with client-facing or ops routes, plus `webhook-service`) and a
> separate Super Admin backend (`admin-service`). The generated
> [endpoint index](23-endpoint-index.md) lists every route and who may call it. Sections below that
> still describe a 7-service, Instagram-only system are kept for their Instagram/automation detail,
> which remains accurate.

## 1.2 System architecture

> **Correction (this section was wrong in an earlier revision of this handbook):** Sendlo's backend is
> **seven** independently deployable services plus one shared library — a `payment-service` (Razorpay
> billing), an `analytics-service` (creator + platform analytics, client event tracking — see
> [the integration reference](../frontend-integration/09-analytics-service.md)), and a `usage-service`
> (plan usage/limits — see [the integration reference](../frontend-integration/10-usage-service.md))
> exist alongside `auth-service`, `instagram-service`, `automation-service`, and `webhook-service`. And
> as of the Nginx reverse-proxy milestone, there **is** a single public gateway in front of the
> creator-facing services in production — it did not exist when this handbook was first written. All
> corrections are reflected below and throughout this handbook.

```mermaid
flowchart TB
    subgraph Clients
        Web["Next.js Web Dashboard"]
        Mobile["Expo React Native App"]
        Future["Future: Flutter / Native iOS / Native Android"]
    end

    Web -->|HTTPS + Bearer JWT| Nginx
    Mobile -->|HTTPS + Bearer JWT| Nginx
    Future -.-> Nginx

    Nginx["Nginx reverse proxy\n(production: the ONE public entry point,\nports 80/443 — path-based routing,\nno auth/business logic here)"]

    Nginx --> Auth
    Nginx --> IG
    Nginx --> Automation
    Nginx --> Payment
    Nginx --> Analytics
    Nginx --> Usage
    Nginx -.->|Meta calls this directly, not via frontend| Webhook

    subgraph Backend["Sendlo Backend (7 microservices, internal-only ports behind Nginx)"]
        Auth["auth-service\n/api/v1/auth/*"]
        IG["instagram-service\n/api/v1/oauth/*, /accounts*, /instagram/*"]
        Automation["automation-service\n/api/v1/automation*"]
        Payment["payment-service\n/api/v1/plans, /checkout, /subscription,\n/payments, /invoices"]
        Analytics["analytics-service\n/api/v1/analytics/* (public)\n/api/v1/platform-analytics/* (internal only)"]
        Usage["usage-service\n/api/v1/usage/* (public)\n/api/v1/internal/* (internal only)"]
        Webhook["webhook-service\n/api/v1/webhook* (Meta-only, never called by frontend)"]
    end

    Auth --> DB[(PostgreSQL\nauth schema)]
    IG --> DB2[(PostgreSQL\ninstagram schema)]
    Automation --> DB3[(PostgreSQL\nautomation schema)]
    Payment --> DB5[(PostgreSQL\npayment schema)]
    Analytics --> DB6[(PostgreSQL\nanalytics schema)]
    Usage --> DB7[(PostgreSQL\nusage schema)]
    Webhook --> DB4[(PostgreSQL\nwebhook schema)]

    IG <-->|OAuth + Graph API| Meta["Meta / Instagram Graph API"]
    Webhook -->|inbound webhook| Meta
    Payment <-->|Orders/Subscriptions API + webhook| Razorpay["Razorpay"]

    Automation <-.->|RabbitMQ, backend-internal only| IG
    Webhook -.->|RabbitMQ, backend-internal only| Automation
    Auth -.->|domain events, RabbitMQ| Analytics
    IG -.->|domain events, RabbitMQ| Analytics
    Automation -.->|domain events, RabbitMQ| Analytics
    Payment -.->|domain events, RabbitMQ| Analytics
    Automation -.->|automation.matched, RabbitMQ| Usage
    IG -.->|dm.sent / public_reply.sent, RabbitMQ| Usage
    Automation <-.->|check_and_consume, shared Redis| Usage
    IG <-.->|check_and_consume, shared Redis| Usage
```

`Automation`/`IG` also call `sendlo_shared.usage.check_and_consume` directly against the **shared Redis
instance** for real-time plan-limit enforcement (dashed lines above) — this is not an HTTP call to
`usage-service` at all; `usage-service` only durably records the *result* of those checks (via RabbitMQ)
for `GET /usage` to read back later. See
[the integration reference's Usage & Plan Limits chapter](../frontend-integration/10-usage-service.md)
for the full architecture.

### Base URLs

**In production**, the frontend talks to **one host** — Nginx — which routes by path prefix to the
right service behind it, with **zero path rewriting** (every path documented in
[Chapter 5](05-api-integration-guide.md) is identical whether you call it directly or through Nginx):

| Public path (via Nginx, one host) | Routed to |
|---|---|
| `/api/v1/auth/*` | `auth-service` |
| `/api/v1/oauth/*`, `/api/v1/accounts*`, `/api/v1/instagram/*` | `instagram-service` |
| `/api/v1/automation*` | `automation-service` |
| `/api/v1/plans`, `/api/v1/checkout`, `/api/v1/subscription`, `/api/v1/payments`, `/api/v1/invoices` | `payment-service` |
| `/api/v1/analytics/*` (creator analytics + client event tracking) | `analytics-service` |
| `/api/v1/usage/*` | `usage-service` |
| `/api/v1/notifications*` | `notification-service` |
| `/api/v1/gmb*` | `gmb-service` |
| `/api/v1/whatsapp*` (incl. WebSocket `/api/v1/whatsapp/realtime/stream`) | `whatsapp-service` |
| `/api/v1/review*` (creator console) and `/api/v1/r/*` (anonymous customer collector — web only) | `review-service` |
| `/api/v1/admin*` | `admin-service` (Super Admin only — never call from the creator app) |
| `/api/v1/webhook*` (including `/api/v1/webhook/razorpay`) | `webhook-service` / `payment-service` (Meta/Razorpay only — never call from a client app) |

**No public route exists for `/api/v1/platform-analytics/*` or any service's `/api/v1/internal/*`**
— they are internal-network-only (no Nginx location block), consumed exclusively by `admin-service`.
Never call them from this app.

This means a production frontend build needs **exactly one** base URL:
```
NEXT_PUBLIC_API_URL=https://api.sendlo.app
```
(Verified live 2026-10-03. Earlier revisions said `api.sendlo.com`, which does not serve the API.)
See [Chapter 3](03-environment-setup.md) for the full picture, including why **local development**
still commonly uses direct per-service ports instead.

**In local development**, both options are available (the dev Compose override restores direct ports
alongside Nginx, so pick whichever your team prefers):

| Service | Direct dev port | Behind local Nginx (`http://localhost` / port 80) |
|---|---|---|
| `auth-service` | `http://localhost:8015/api/v1` | `http://localhost/api/v1/auth/*` |
| `instagram-service` | `http://localhost:8016/api/v1` | `http://localhost/api/v1/{oauth,accounts,instagram}/*` |
| `automation-service` | `http://localhost:8017/api/v1` | `http://localhost/api/v1/automation*` |
| `payment-service` | `http://localhost:8019/api/v1` | `http://localhost/api/v1/{plans,checkout,subscription,payments,invoices}` |
| `analytics-service` | `http://localhost:8020/api/v1` | `http://localhost/api/v1/analytics/*` |
| `usage-service` | **No direct dev port mapped** — reach it through local Nginx even in dev | `http://localhost/api/v1/usage/*` |
| `webhook-service` | `http://localhost:8018/api/v1` | `http://localhost/api/v1/webhook*` — **No**, never called by frontend either way |

Frontend calls each service above except `webhook-service` for real feature work (and never calls
`platform-analytics`/usage-service's internal routes either) — `webhook-service` is never called by a
client app under either topology.

## 1.3 Authentication model

- **Bearer JWT only.** No cookies, no server-side sessions. Every authenticated request sends
  `Authorization: Bearer <access_token>`.
- **Two tokens**: a short-lived **access token** (15 minutes by default) and a long-lived, single-use,
  **rotating refresh token** (30 days by default). Full detail in [Chapter 4](04-authentication-guide.md).
- **One account type.** There is no admin/staff/creator role distinction anywhere in the system — every
  authenticated user is the same kind of principal. There is no "role" field to branch UI on.
- **A capability gate**, not a subscription/plan gate, controls access to automation features: the
  account must have a verified email, a verified phone, a way to sign in, and (by
  default) a connected Instagram account. This is enforced server-side on every automation-service
  request and must be mirrored in your onboarding UI — see [Chapter 4 §Capability Gates](04-authentication-guide.md#capability-gates).

## 1.4 Request lifecycle

```mermaid
sequenceDiagram
    participant App as Frontend App
    participant API as Sendlo service (any of the 3)
    App->>App: ensureFreshAccessToken() — proactive silent refresh if expiring
    App->>API: HTTPS request, Authorization: Bearer <access_token>, X-Request-ID (optional)
    API->>API: decode + verify JWT (shared secret across all services)
    API->>API: run business logic / capability checks
    API-->>App: {success, message, data, errors, metadata} + X-Request-ID echoed
    App->>App: unwrap `data`, or map `errors` to UI
```

Every response — success or failure, from every service — has the **exact same envelope shape**:

```json
{
  "success": true,
  "message": "Success",
  "data": { "...": "..." },
  "errors": [],
  "metadata": null
}
```

Your API layer should have exactly one place that unwraps this envelope (see
[Chapter 8](08-api-layer.md)) — never let raw envelope-shaped JSON leak into component code.

## 1.5 API communication rules every client must follow

- Request/response bodies are `application/json`, **except** the image-upload endpoints, which take
  `multipart/form-data` with a single `file` field: `POST /auth/me/avatar`,
  `POST /review/businesses/{id}/logo`, `POST /review/businesses/{id}/welcome-image`, and
  `POST /gmb/locations/{id}/logo`. One endpoint returns a **raw image body** instead of the envelope:
  `GET /review/campaigns/{id}/qr` (see [integration ch13](../frontend-integration/13-review-collector.md)).
- Every response carries an `X-Request-ID` header, and error envelopes now also repeat it as
  `metadata.request_id` (see [Chapter 10](10-error-handling.md)). Capture it into your error/telemetry
  reporting; it is the single most useful piece of information when asking backend engineers to trace
  a request.
- **Some list endpoints are paginated** (WhatsApp, GMB, notifications, Instagram media, the review
  inbox); the rest return their full result set. The exact parameters, limits and ordering are in
  [integration ch5 §Pagination](../frontend-integration/05-errors-realtime-pagination-uploads.md#10-pagination).
- There is **one WebSocket channel**: the WhatsApp inbox realtime stream (ticket-authenticated; see
  [integration ch12](../frontend-integration/12-whatsapp-service.md#realtime)). Everything else is REST
  and polling (for example Instagram connection status after OAuth, or GMB/WhatsApp status reads).

## 1.6 Service responsibilities (frontend-relevant summary)

| Service | What it owns, from your app's point of view |
|---|---|
| `auth-service` | Registration (OTP-first, dual-identifier), login (mobile code/Google), account recovery, tokens, sessions, email/phone change, profile (`GET /me`) |
| `instagram-service` | Instagram OAuth connect flow (now **Instagram Login**, not Facebook Login for Business — see below), connection status, list/disconnect/refresh-profile connected accounts, and a synced media library (posts/reels) |
| `automation-service` | Full CRUD on automation rules (keyword → DM), gated behind the capability check; plus a standalone, non-gated message-template library (not yet cross-referenced by automations); **plus a full multi-step workflow-builder engine** (SEND_DM / PUBLIC_REPLY / HIDE_COMMENT / WAIT_FOR_MESSAGE steps, executed by instagram-service) — see [`../WORKFLOW_ENGINE_INTEGRATION.md`](../WORKFLOW_ENGINE_INTEGRATION.md), a separate document one level up from this handbook |
| `payment-service` | **Real, implemented billing** — plan listing, Razorpay checkout (one-time orders and recurring subscriptions), subscription cancel/resume, payment history, invoice history. See [Chapter 5](05-api-integration-guide.md) for the full endpoint reference. |
| `analytics-service` | **Real, implemented** creator analytics dashboard (overview/messaging/engagement/automation/followers/content/conversions, hourly-aggregated) plus client-side product-event tracking. Also owns an internal-only platform-analytics surface — not part of this app's integration. See [the integration reference](../frontend-integration/09-analytics-service.md). |
| `usage-service` | **Real, implemented** read-only view of the four billing-period plan-usage metrics (`GET /usage`); actual limit *enforcement* for these and five more resource-count metrics happens inside instagram-service/automation-service's own write endpoints, not here. See [the integration reference](../frontend-integration/10-usage-service.md). |
| `notification-service` | In-app notification feed, unread count, preferences, push device-token registration. See [integration ch11](../frontend-integration/11-notification-service.md). |
| `gmb-service` | Google Business Profile: OAuth connect, locations, reviews, AI replies, AI Local Posts, scheduling, series, automation consent, owner services. See [integration ch14](../frontend-integration/14-gmb.md). |
| `review-service` | Review Collector console (`/review/*`, creator JWT) and the anonymous customer collector (`/r/*`, web only). See [integration ch13](../frontend-integration/13-review-collector.md). |
| `whatsapp-service` | WhatsApp Business manual connection, inbox, queued replies, per-send status, realtime WebSocket. See [integration ch12](../frontend-integration/12-whatsapp-service.md). |
| `admin-service` | Super Admin backend. **Not** for the creator app — admin JWT + RBAC. |
| `webhook-service` | Nothing you call. Exists purely to receive Meta's webhooks and feed the backend's internal pipeline. |

> **Payment/billing is not gated to the rest of the product yet.** `payment-service` publishes an
> `EntitlementChangedEvent` on every subscription state change (current-state snapshot: is the user's
> subscription active, is it in trial, until when), but **nothing consumes it today** —
> `automation-service`'s capability gate (§1.3, [Chapter 4 §4.11](04-authentication-guide.md#capability-gates))
> checks only email/phone verification, credential presence, and Instagram connection. **Creating an
> automation does not currently require an active paid subscription.** Do not build a paywall in front
> of automation features implying the backend enforces one — it doesn't, yet. Build the billing UI
> (Chapter 6, 13) as its own section, not as a gate on anything else.

> **Instagram OAuth migrated from Facebook Login for Business to Instagram Login.** The user now
> authorizes directly with their Instagram account — there is no Facebook Page selection step, and
> `InstagramAccount.facebook_page_id` no longer exists in the API response. See
> [`INSTAGRAM_AND_AUTOMATION_SERVICE_UPDATES.md`](../INSTAGRAM_AND_AUTOMATION_SERVICE_UPDATES.md) (one
> level up from this handbook) for the full migration writeup, and
> [Chapter 5](05-api-integration-guide.md) / [Chapter 9](09-typescript-models.md) for the updated
> contracts.

## 1.7 What does NOT exist yet (read this before designing screens)

No creator profile beyond name/email/avatar/phone, no general-purpose media upload (only the specific
image endpoints listed in §1.5), no **Instagram** DM-inbox reading (the WhatsApp inbox does exist —
[integration ch12](../frontend-integration/12-whatsapp-service.md)), no outbound webhooks for third
parties, no team/workspace concept. **Billing/subscription, analytics
dashboard data, and notifications — unlike in an earlier revision of this handbook — are all real and
implemented; see §1.6 above, [Chapter 5](05-api-integration-guide.md),
[Chapter 9 of the integration reference](../frontend-integration/09-analytics-service.md) for analytics,
and [Chapter 11 of the integration reference](../frontend-integration/11-notification-service.md) for
notifications (preferences, push-device registration, in-app feed — real push delivery to a device is
the one still-unverified piece, see that chapter).** See [Chapter 18](18-not-implemented.md) for the
current, corrected list of what's still missing and how to handle each in your UI (never delete a
component for a missing feature — disable and label it, per that chapter's rules).
