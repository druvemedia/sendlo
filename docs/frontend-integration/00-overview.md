# Sendlo — Frontend Integration Guide

> **Scope of this documentation.** This guide is generated directly from the Sendlo backend source
> (`backend/auth-service`, `backend/instagram-service`, `backend/automation-service`,
> `backend/webhook-service`, `backend/payment-service`, `backend/shared-lib`) as it exists today. Every
> endpoint, field, event, and behavior described here has a corresponding line of code cited next to
> it. Where the original product brief asked for something that does **not** exist in the backend
> (media/file upload, chat, analytics, notifications, WebSockets, pagination, admin roles, etc.), this
> guide says so explicitly with **"Not implemented in backend."** rather than inventing a contract the
> API does not honor. Do not build frontend code against anything marked that way.
>
> **Corrections applied after this guide's initial pass**: two claims below were wrong and have been
> fixed in place — (1) **payments/billing are real and implemented** (`payment-service`, Razorpay-based
> — see [§3.6a](#36a-payment-service) and [Chapter 8: Payment Service](08-payment-service.md)), and
> (2) **an Nginx reverse-proxy gateway now exists** in front of every service in production (§2.3 was
> originally titled "No API gateway (yet)" — that is no longer accurate).

---

## 1. What Sendlo Is

Sendlo is an **Instagram comment-to-DM automation platform**. A creator connects their Instagram
Professional account, defines rules like *"if someone comments the word `link` on my post, DM them
this message and URL,"* and Sendlo does the rest automatically:

1. Meta (Instagram) sends Sendlo a webhook when someone comments on the creator's post.
2. Sendlo matches the comment text against the creator's configured automation rules.
3. If a rule matches (and the creator/account/rule aren't rate-limited or on cooldown), Sendlo sends
   the commenter a DM via the Instagram Graph API.

There is no web app frontend built in this repository — this guide exists so a separate frontend
project (web, mobile, or native) can be built against the real API surface.

## 2. Architecture

Sendlo is split into **seven independently deployable FastAPI microservices** plus one shared Python
library (`sendlo_shared`). An **Nginx reverse proxy** now fronts the six creator/public-facing services
in production (see [§2.3](#23-api-gateway-nginx)) — each service also keeps its own directly-reachable
port for local development (except `usage-service`, which has none — see the table below). Services
communicate synchronously over HTTP only for inbound frontend traffic, and asynchronously with each
other over **RabbitMQ** for the comment → automation → DM pipeline, the Razorpay billing pipeline, and
now also analytics-service's event ingestion and usage-service's usage-ledger recording.

| Service | Responsibility | Owns Postgres schema | Default dev port (docker-compose override) |
|---|---|---|---|
| `auth-service` | Registration, login (password/OTP/Google), JWT issuance & refresh, sessions, password/email/phone change | `auth` | `8015` → container `8000` |
| `instagram-service` | Meta OAuth connect flow, Instagram account storage, all Graph API calls, sending DMs | `instagram` | `8016` → container `8000` |
| `automation-service` | Automation rule CRUD, keyword-matching engine, cooldown/trigger-limit enforcement | `automation` | `8017` → container `8000` |
| `webhook-service` | Meta webhook verification & signature check, durable intake of comment events | `webhook` | `8018` → container `8000` |
| `payment-service` | Razorpay billing: plans, checkout, subscriptions, payments, invoices | `payment` | `8019` → container `8000` |
| `analytics-service` | Creator analytics dashboard, client-event tracking, internal-only platform analytics — see [Chapter 9](09-analytics-service.md) | `analytics` | `8020` → container `8000` |
| `usage-service` | Read-only plan-usage summary (`GET /usage`) — actual limit *enforcement* lives in instagram-service/automation-service, not here — see [Chapter 10](10-usage-service.md) | `usage` | **none** — reach it via local Nginx even in dev |

All seven services share one physical PostgreSQL database (`sendlo`) but each is confined to its own
schema; there are **no cross-service database foreign keys** — a `user_id` column on
`instagram.instagram_accounts`, `automation.automations`, or `payment.subscriptions`/`payment.payments`
is a plain UUID trusted only because it came out of a verified JWT, not a foreign key into
`auth.users`. (`payment.payments`/`payment.subscriptions`/`payment.invoices` *do* have real foreign keys
to `payment.plans` — that's an intra-schema, same-service relationship, not a cross-service one, so it's
unaffected by this rule.)

### 2.1 Request flow (frontend-facing)

```
Frontend
  │  HTTPS, JSON, Bearer JWT
  ▼
┌───────────────────────────────────────────────────────────────────────────┐
│  Nginx (production: the ONE public entry point, ports 80/443)              │
│  routes by exact path prefix, zero rewriting — see §2.3                    │
└───────────────────────────────────────────────────────────────────────────┘
  │              │                 │                  │
  ▼              ▼                 ▼                  ▼
auth-service  instagram-service  automation-service  payment-service
/api/v1/auth/* /api/v1/{oauth,   /api/v1/automation*  /api/v1/{plans,checkout,
               accounts,                              subscription,payments,
               instagram}/*                           invoices}
  │              │                 │                  │
  ▼              ▼                 ▼                  ▼
auth schema   instagram schema  automation schema   payment schema
(PostgreSQL)  (PostgreSQL)      (PostgreSQL)         (PostgreSQL)
                  │                                      │
                  ▼                                      ▼
            Meta Graph API                            Razorpay
```
> This diagram predates `analytics-service` and `usage-service` and is left as-is rather than redrawn,
> since the original four-service request flow it depicts is unchanged — both new services sit
> alongside `payment-service` in the same position (Nginx → service → own Postgres schema). See
> [Chapter 9's architecture diagram](09-analytics-service.md#architecture) and
> [Chapter 10](10-usage-service.md) for their own request/event flow.

The frontend talks to **six** of the seven services (through Nginx in production, or directly on each
service's own dev port — see §2.3): `auth-service`, `instagram-service`, `automation-service`,
`payment-service`, `analytics-service`, and `usage-service`. It never talks to `webhook-service` — that
service only receives server-to-server callbacks from Meta (and, distinctly, `payment-service` itself
receives Razorpay's server-to-server webhook at `/api/v1/webhook/razorpay` — also never called by the
frontend). It also never talks to `analytics-service`'s `/api/v1/platform-analytics/*` or
`usage-service`'s `/api/v1/internal/*` — both internal-only, consumed exclusively by the not-yet-shipped
Admin Panel backend (`admin-service`).

### 2.2 Backend-internal event flow (not directly frontend-facing, but drives what the frontend polls for)

```
Meta/Instagram ──webhook POST──▶ webhook-service ──publish──▶ RabbitMQ (comment_events)
                                                                     │
                                                                     ▼
                                                          automation-service
                                                     (comment_consumer worker:
                                                      match keyword → cooldown/
                                                      trigger checks → render
                                                      template → publish
                                                      AutomationMatchedEvent)
                                                                     │
                                                                     ▼
                                                          RabbitMQ (automation_matched_events)
                                                                     │
                                                                     ▼
                                                          instagram-service
                                                 (automation_matched_consumer worker
                                                  records a MessageDelivery row;
                                                  dm_delivery_worker polls it and
                                                  calls the Graph API to send the DM)
```

There is **no database or storage layer the frontend touches directly**. *(Corrected 2026-10-12: MinIO
object storage **does** exist — buckets `avatars`, `business-images`, `gmb-logos`, `gmb-post-images` —
but clients only upload through the owning service's multipart endpoint and only read the public image
URLs those services return (served via Nginx `/avatars/`, `/business-images/`, `/gmb-post-images/…`). See
[§2.5](#24-storage-minios3) and [architecture/00-current-state §6](../architecture/00-current-state.md#6-external-integrations).)* Redis is used only
as backend-internal cache/rate-limit/idempotency state; RabbitMQ is used only for backend-internal
event delivery. The frontend never connects to Postgres, Redis, or RabbitMQ directly.

### 2.3 API gateway (Nginx)

> **Corrected**: this section originally said "no API gateway exists yet." An Nginx reverse proxy
> (`infra/nginx/`) now fronts every service. It is a **pure routing/TLS/compression layer** — no
> authentication, JWT verification, capability checks, or business logic happens in Nginx; every path
> is proxied to its owning service **verbatim, with zero rewriting**.

**Production**: one public host (Nginx, ports 80/443) routes by path prefix:

| Public path | Routed to |
|---|---|
| `/api/v1/auth/*` | `auth-service` |
| `/api/v1/oauth/*`, `/api/v1/accounts*`, `/api/v1/instagram/*` | `instagram-service` |
| `/api/v1/automation*` | `automation-service` |
| `/api/v1/plans`, `/api/v1/checkout`, `/api/v1/subscription`, `/api/v1/payments`, `/api/v1/invoices` | `payment-service` |
| `/api/v1/webhook*` (including `/api/v1/webhook/razorpay`) | `webhook-service` / `payment-service` — Meta/Razorpay only, never the frontend |

A single frontend config value suffices in production:
```
NEXT_PUBLIC_API_URL=https://api.sendlo.app
```

**Local development**: `docker-compose.dev.yml` (loaded by plain `docker compose up` once the root `.env` sets `COMPOSE_FILE=docker-compose.yml:docker-compose.dev.yml`) restores
each service's direct host port *in addition to* Nginx on `localhost:80` — both are valid, pick one:

```
# Option A — through local Nginx (closest to production)
NEXT_PUBLIC_API_URL=http://localhost

# Option B — direct per-service ports
NEXT_PUBLIC_AUTH_API_URL=http://localhost:8015/api/v1
NEXT_PUBLIC_INSTAGRAM_API_URL=http://localhost:8016/api/v1
NEXT_PUBLIC_AUTOMATION_API_URL=http://localhost:8017/api/v1
NEXT_PUBLIC_PAYMENT_API_URL=http://localhost:8019/api/v1
```

Each service still has its own CORS configured via `CORS_ORIGINS` (defaults to `["*"]` — see
[§18](07-env-vars-best-practices-checklist.md)); Nginx does not add or override CORS handling.
`webhook-service` is never called by frontend code under either topology.

### 2.4 Storage (MinIO/S3)

**Partially implemented (corrected 2026-10-03).** MinIO now backs four narrowly scoped image features:
the profile avatar (auth-service), Review Collector business logo + welcome image (review-service), and
the GMB location logo plus generated post thumbnails (gmb-service). There is still no general-purpose
media/video upload service. Endpoints and limits:
[§8 File Upload](05-errors-realtime-pagination-uploads.md#8-file-upload).

### 2.5 Background workers

Seven long-running worker **processes** (same Docker images as their API services, different
entrypoint command) do all of the asynchronous work; none of them expose HTTP:

| Worker | Lives in | Consumes | Purpose |
|---|---|---|---|
| `outbox_worker` | webhook-service | polls `webhook.events` table | Publishes durably-stored webhook events to RabbitMQ (`CommentReceivedEvent`) with retry/backoff |
| `comment_consumer` | automation-service | RabbitMQ `comment_events` | Runs the keyword-matching engine per comment, publishes `AutomationMatchedEvent` |
| `automation_matched_consumer` | instagram-service | RabbitMQ `automation_matched_events` | Records a `MessageDelivery` intake row (idempotent) |
| `dm_delivery_worker` | instagram-service | polls `instagram.message_deliveries` table | Sends the actual DM via Graph API, with eligibility/rate-limit checks and retry/backoff |
| `capability_cache_consumer` | automation-service | RabbitMQ `capability.changed`, `instagram_status.changed` | Materializes auth-service/instagram-service state into Redis for the capability gate |
| `payment_outbox_worker` | payment-service | polls `payment.webhook_events` table | Turns a stored Razorpay webhook into published domain events (`PaymentSucceededEvent`, `SubscriptionActivatedEvent`, etc.) — same outbox pattern as `outbox_worker` |
| `subscription_worker` | payment-service | polls `payment.subscriptions` table (no queue) | Safety-net reconciliation: re-checks Razorpay's authoritative status for subscriptions stuck past a grace period, and enforces period-end cancellation (Razorpay was never told to stop auto-renewing when `cancel_at_period_end` was merely a local flag flip) |

Two more scripts exist purely as **manual, one-off operational recovery tools** (not part of normal
request handling, no HTTP surface): `auth-service/app/workers/rebuild_capability_cache.py` and
`instagram-service/app/workers/rebuild_instagram_status.py`. They re-publish current-state events so
a flushed Redis cache can be rebuilt by replay. Frontend engineers only need to know they exist in
case a capability check ever looks stale in a lower environment. `payment-service` similarly has a
`seed_plans.py` operational script (not a worker — one-shot, re-runnable) that is the *only* way plan
rows get into the database — there is no plan-authoring API.

---

## 3. Microservice Overview

### 3.1 `auth-service`

- **Purpose**: Owns the `auth.users`, `auth.sessions`, and `auth.login_attempts` tables. Is the only
  service that issues, decodes-with-authority, and refreshes JWTs (every other service only
  *verifies* a token against the same shared `JWT_SECRET_KEY`/`JWT_ISSUER`/`JWT_AUDIENCE`).
- **Responsibilities**: OTP-first dual-identifier registration (email OR phone to start, then forced
  to add and verify whichever is missing before a password can be set), email+password / phone+password
  login, Google Sign-In (authorization-code flow), forgot/reset/change password, change email, change
  phone, session listing/revocation, login history, refresh-token rotation with reuse detection,
  logout.
- **Routes**: all under `/api/v1/auth/*` — see [API Reference](02-api-reference.md#auth-service).
- **Dependencies**: PostgreSQL (`auth` schema), Redis (OTP storage, registration sessions, rate
  limits, pending email/phone change), RabbitMQ (publishes events only — this service consumes
  nothing), SMTP (email OTP + security notices), MSG91 (phone OTP SMS delivery — code
  generation/verification is done by Sendlo itself, MSG91 is transport only), Google OAuth
  (`oauth2.googleapis.com` + Google's JWKS endpoint).
- **Events published**: `UserRegisteredEvent`, `UserLoggedInEvent`, `AuthSecurityEvent`,
  `CapabilityChangedEvent`. auth-service **consumes no events** — see
  [Event Flow](06-events-and-sequence-diagrams.md).
- **Database tables**: `auth.users`, `auth.sessions`, `auth.login_attempts`.
- **No role/permission system.** There is exactly one kind of account (a Sendlo creator). There is no
  `role` column, no admin login, no staff/creator distinction anywhere in `auth.users` or the JWT
  claims. Creator accounts still have no roles. **Correction (2026-10-03):** a separate
  `admin-service` now provides Super Admin login, admin JWTs and RBAC at `/api/v1/admin/*`. It is not
  part of the creator app's integration — see `docs/admin-frontend-integration/`.

### 3.2 `instagram-service`

- **Purpose**: The *only* service allowed to talk to Meta's Graph API. Owns `instagram.instagram_accounts`,
  `instagram.oauth_states`, and `instagram.message_deliveries`.
- **Responsibilities**: Instagram OAuth connect/callback flow (Facebook Login for Business →
  Instagram professional account discovery), access-token storage (Fernet-encrypted at rest),
  webhook subscription management on connect/disconnect, connection status polling, and — via its two
  background workers — turning a matched automation into an actual sent DM (with Meta messaging-window
  eligibility checks and three-tier rate limiting: per-app, per-page, per-creator).
- **Routes**: `/api/v1/oauth/connect`, `/api/v1/oauth/callback`, `/api/v1/accounts`,
  `/api/v1/accounts/{id}/disconnect`, `/api/v1/instagram/status`.
- **Dependencies**: PostgreSQL (`instagram` schema), Redis (account-mapping cache, connection-status
  cache, Meta rate-limit counters), RabbitMQ (publishes and consumes), Meta Graph API
  (`graph.facebook.com/v21.0`).
- **Events published**: `InstagramAccountConnectedEvent`, `InstagramStatusChangedEvent`, `DMSentEvent`.
- **Events consumed**: `AutomationMatchedEvent` (via `automation_matched_consumer`).
- **Database tables**: `instagram.instagram_accounts`, `instagram.oauth_states`,
  `instagram.message_deliveries`.
- **Note on `docs/architecture.md`**: the original architecture sketch describes automation-service
  calling a synchronous `POST /send-dm` on instagram-service. **That endpoint was never built.** The
  actual, current implementation is fully asynchronous: automation-service publishes
  `AutomationMatchedEvent` to RabbitMQ, and instagram-service's two workers pick it up. There is no
  `/send-dm` HTTP route in the router (`app/api/router.py` even has a comment noting where it *would*
  be mounted, but it isn't). Do not build frontend or service-to-service code against `/send-dm`.

### 3.3 `automation-service`

- **Purpose**: Owns `automation.automations`. Lets a creator define keyword → DM rules and runs the
  actual comment-matching engine.
- **Responsibilities**: full CRUD on automation rules, keyword matching (`EXACT` / `CONTAINS` /
  `STARTS_WITH` / `ENDS_WITH` / `REGEX`, all case/diacritic-insensitive except REGEX), per-automation
  cooldown and lifetime trigger-limit enforcement (Redis), `{{placeholder}}` message templating,
  optimistic concurrency control on updates (a `version` column), soft delete.
- **Routes**: `/api/v1/automation` (POST/GET), `/api/v1/automation/{id}` (GET/PATCH/DELETE) — every
  route is gated behind the **capability dependency** (see [§4 below](#34-the-capability-gate)).
- **Dependencies**: PostgreSQL (`automation` schema), Redis (cooldown keys, trigger counters,
  capability/instagram-status cache), RabbitMQ (publishes and consumes).
- **Events published**: `AutomationMatchedEvent` (unless the automation is `dry_run`, in which case it
  is only logged, never published).
- **Events consumed**: `CommentReceivedEvent` (via `comment_consumer`), `CapabilityChangedEvent` +
  `InstagramStatusChangedEvent` (via `capability_cache_consumer`, which only writes Redis — it does
  not call `AutomationService`).
- **Database tables**: `automation.automations`.

### 3.4 The capability gate

Every route under `/api/v1/automation/*` requires not just a valid JWT but a **capability check**
(`sendlo_shared.capabilities.build_capability_dependency`), enforced as a router-level FastAPI
dependency (not per-endpoint). In order, it requires:

1. `email_verified` — the account's email has been verified (always true once registration
   completes/Google returns a verified email).
2. `phone_verified` — the account's phone has been verified (always true once classic OTP
   registration completes; **may be false for a Google-only account that never added a phone**).
3. `has_credential` — the account has a usable password OR a linked Google account.
4. (if `REQUIRE_INSTAGRAM_CONNECTION=true`, the default) — the user has a **connected** Instagram
   account with a **non-expired** token.

This is enforced entirely from **Redis**, not from claims embedded in the JWT — see
[Authentication → Capability Gate](01-authentication.md#9-the-capability-gate) for why, and for the exact
403 response shapes the frontend must special-case.

### 3.5 `webhook-service`

- **Purpose**: The single ingress point for Meta's Instagram webhooks. **Never** calls the frontend,
  never issues/consumes JWTs, and — like every service here — is never called by frontend code
  directly.
- **Responsibilities**: Meta's `GET /webhook` verification handshake, `X-Hub-Signature-256` HMAC
  verification on every inbound POST, durable + idempotent storage of each comment event
  (transactional outbox pattern), and (via its worker) publishing them to RabbitMQ for
  automation-service to consume.
- **Routes**: `GET /api/v1/webhook`, `POST /api/v1/webhook/meta` — both public, unauthenticated (Meta
  cannot present a Sendlo bearer token), and both irrelevant to frontend integration except to
  understand where the pipeline that a frontend polls (`GET /instagram/status`,
  automation list/detail) ultimately gets its data from.
- **Events published**: `CommentReceivedEvent` (via `outbox_worker`, not the API route itself).
- **Database tables**: `webhook.events`.

### 3.6a `payment-service`

> **Real and implemented** — an earlier pass over this codebase incorrectly listed billing under
> "does not exist" (§3.6 below, now corrected). Full endpoint contracts are in
> [Chapter 8: Payment Service](08-payment-service.md).

- **Purpose**: Owns `payment.plans`, `payment.subscriptions`, `payment.payments`, `payment.invoices`,
  `payment.webhook_events`, and `payment.audit_log`. The only service that talks to Razorpay.
- **Responsibilities**: plan listing (read-only — no authoring API; rows are seeded by an operational
  script), checkout (Razorpay Orders API for one-time plans, Razorpay Subscriptions API for recurring
  plans), subscription cancel/resume, payment history, invoice history (a read-model mirror of
  Razorpay's own Invoice objects).
- **Routes**: `GET /api/v1/plans`, `GET /api/v1/plans/{id}`, `POST /api/v1/checkout/order`,
  `GET /api/v1/subscription`, `POST /api/v1/subscription/cancel`, `POST /api/v1/subscription/resume`,
  `GET /api/v1/payments`, `GET /api/v1/payments/{id}`, `GET /api/v1/invoices`,
  `POST /api/v1/webhook/razorpay` (Razorpay-only, never the frontend).
- **Dependencies**: PostgreSQL (`payment` schema), Redis (checkout idempotency lock + cached response,
  checkout rate limiting), RabbitMQ (publishes and — indirectly, via its own outbox — reacts to
  Razorpay webhooks), Razorpay (`api.razorpay.com/v1`).
- **Events published**: `PaymentSucceededEvent`, `PaymentFailedEvent`, `SubscriptionCreatedEvent`,
  `SubscriptionActivatedEvent`, `SubscriptionRenewedEvent`, `SubscriptionCancelledEvent`,
  `SubscriptionExpiredEvent`, `TrialStartedEvent`, `TrialEndedEvent`, `EntitlementChangedEvent`.
  payment-service **consumes no events** from other services.
- **Not tied to the capability gate or to automation-service.** `EntitlementChangedEvent` is a
  current-state snapshot (is the subscription active, in trial, until when) published on every
  subscription transition, but **nothing consumes it today** — automation-service's capability gate
  (§3.4) checks only email/phone verification, credential presence, and Instagram connection.
  **An active/paid subscription is not currently required to create or use automations.**
- **Idempotency**: `POST /checkout/order` accepts an `Idempotency-Key` header; a duplicate request
  (same user, same key) returns the exact same cached checkout artifacts rather than creating a second
  charge. Amount/currency are never client-supplied — always derived server-side from the referenced
  `plans` row.

### 3.6b `analytics-service`

> **Real and implemented** — an earlier pass over this codebase incorrectly listed analytics under
> "does not exist" (§3.6 below, now corrected). Full endpoint contracts are in
> [Chapter 9: Analytics Service](09-analytics-service.md).

- **Purpose**: Owns `analytics.raw_events`, `analytics.daily_workspace_metrics`,
  `analytics.daily_platform_metrics`, `analytics.daily_active_entities`. Consumes domain events from
  every other service via RabbitMQ and rolls them into daily aggregates — never scans raw events on the
  request path.
- **Responsibilities**: creator-facing analytics (`GET /api/v1/analytics/*` — overview, messaging,
  engagement, automation, followers, content, conversions, metric-definitions), client-side product
  event ingestion (`POST /api/v1/analytics/events`), and platform-wide analytics for the future Admin
  Panel (`GET /api/v1/platform-analytics/*` — internal network only, no public route).
- **Routes exposed publicly (via Nginx)**: `GET/POST /api/v1/analytics/*` only. `/api/v1/platform-analytics/*`
  has **no public route at all** — reachable exclusively from inside the `sendlo-network` Docker network.
- **Dependencies**: PostgreSQL (`analytics` schema), Redis (client-event rate limiting), RabbitMQ
  (consumes nearly every domain event published anywhere in this backend).
- **Events published**: none. **Events consumed**: `user.registered`, `user.logged_in`,
  `auth.security_event`, `instagram_account.connected`, `instagram_account.profile_snapshot`,
  `instagram_status.changed`, `comment.received`, `automation.matched`, `workflow.published`, `dm.sent`,
  `workflow_step.started/completed/failed`, `workflow.completed`, `instagram_message.received`,
  `instagram_postback.received`, `payment.succeeded/failed/refunded/dispute_created`,
  `subscription.created/activated/renewed/cancelled/expired`, `trial.started/ended` — see
  [Chapter 9](09-analytics-service.md) and [Event Flow](06-events-and-sequence-diagrams.md).
- **Not realtime.** A background worker recomputes a trailing 3-day aggregate window hourly; today's day
  is never aggregated. See [Chapter 9 § Data freshness](09-analytics-service.md#data-freshness) before
  building any chart.
- **No admin/role system of its own.** Platform analytics is deliberately unauthenticated at the service
  level, relying entirely on not being publicly routed — see
  [Chapter 9 § Platform analytics](09-analytics-service.md#platform-analytics-admin-only).

### 3.6c `usage-service`

> **New.** Did not exist in any earlier pass over this codebase. Full contract, including the exact 403
> error shape a plan-limit rejection returns, is in [Chapter 10: Usage & Plan Limits](10-usage-service.md).

- **Purpose**: Owns `usage.usage_periods`/`usage.usage_ledger` — a durable, read-only record of
  billing-period plan-usage consumption. **Deliberately not on the hot enforcement path** — actual
  limit checks happen inside instagram-service/automation-service's own request handlers, calling
  `sendlo_shared.usage.check_and_consume`/`enforce_resource_limit` directly (the former against a
  shared Redis instance, the latter a live `COUNT(*)`), never an HTTP call to this service.
- **Responsibilities**: `GET /api/v1/usage` / `GET /api/v1/usage/{metric}` — the caller's own
  consumption for the four billing-period "usage" metrics (`monthly_messages`, `monthly_dm`,
  `monthly_comments`, `automation_runs`) only. The other five plan-limit metrics (`accounts`,
  `automations`, `workflow_steps`, `message_templates`, `active_workflows` — point-in-time resource
  counts) have **no summary endpoint anywhere**, in this service or any other.
- **Routes exposed publicly (via Nginx)**: `GET /api/v1/usage/*` only. `/api/v1/internal/*` has **no
  public route at all** — admin-service-only, gated by a shared service credential
  (`ADMIN_SERVICE_CREDENTIAL`), same internal-network-only pattern as analytics-service's
  `/platform-analytics/*`.
- **Dependencies**: PostgreSQL (`usage` schema), Redis (reads the same entitlement-limits cache
  `get_effective_limits` populates for every other consumer), RabbitMQ (consumes
  `AutomationMatchedEvent`/`DMSentEvent`/`PublicReplySentEvent` to build the durable ledger this
  service's own read API queries — a separate `usage-event-consumer` worker process, not the API).
- **Events published**: none. **Events consumed**: `automation.matched`, `dm.sent`,
  `public_reply.sent` (only `success=true` for the latter two — a failed send already had its Redis
  reservation released, so it's never ledgered).
- **The actual enforcement points are spread across other services**, not this one: `POST /automation`
  (`automations`), `POST /message-templates` (`message_templates`), `POST /automation/{id}/workflow`
  (`workflow_steps`/`active_workflows`), `GET /oauth/callback` (`accounts`, surfaced via a redirect
  `reason`, not JSON), plus `monthly_dm`/`monthly_comments`/`automation_runs` enforced silently inside
  async workers with no live-request signal at all. See [Chapter 10](10-usage-service.md) for the
  complete map.

### 3.6d `notification-service`

> **New.** Did not exist in any earlier pass over this codebase. Creator-facing contract is in
> [Chapter 11: Notification Service](11-notification-service.md); the much larger Super Admin control
> plane (template authoring, campaigns, delivery analytics) is documented separately in
> `docs/admin-frontend-integration/06-notifications.md`, since it's an admin-only surface reached through
> admin-service, not directly.

- **Purpose**: The platform's single notification pipeline — EMAIL/IN_APP/PUSH delivery driven by a
  data-driven rule engine (event-triggered or scheduled-check-triggered), per-user preferences, and
  Super Admin manual campaigns.
- **Responsibilities (creator-facing)**: `GET`/`PATCH /api/v1/notifications/preferences`,
  `POST`/`DELETE /api/v1/notifications/device-tokens`, and the in-app feed
  (`GET /api/v1/notifications`, `/unread-count`, `POST .../read`, `POST .../read-all`). See
  [Chapter 11](11-notification-service.md) for the full contract.
  **Admin-facing** (not reachable directly, only via `admin-service`): template/version authoring,
  rules, delivery log + retry, manual campaigns, dashboard/analytics/provider-health.
- **Routes exposed publicly (via Nginx)**: `GET`/`PATCH`/`POST`/`DELETE /api/v1/notifications/*` only.
  `/api/v1/internal/*` has **no public route at all** — admin-service-credential-gated, docker-network
  only, same pattern as every other service's internal surface.
- **Dependencies**: PostgreSQL (`notification` schema), Redis, RabbitMQ (consumes a 17-key domain-event
  routing-key allowlist — `workflow_step.failed`, every `subscription.*`/`payment.*` event, `user.
  registered`, `auth.security_event`, `instagram_account.connected`, `instagram_status.changed`, and
  more), plus real HTTP calls to payment-service/usage-service/instagram-service for its three scheduled
  checks (subscription/usage/Instagram-token expiring soon). Three dedicated worker containers: an event
  consumer, a scheduled-check + campaign-batch poller, and a delivery dispatch worker.
- **Push delivery status**: code-complete and correct up to the provider boundary (an unconfigured
  provider fails safely as retryable, never silently), but **no real APNs/FCM/VAPID credentials are
  wired into any environment as of this writing** — real delivery to a physical device is not yet
  production-verified. See `docs/NOTIFICATION_PLATFORM_FINAL_READINESS_REPORT.md` for the full status.

### 3.6 Services requested in the original brief that do not exist in this backend

For completeness, and per this guide's "don't invent APIs" mandate, the following services/features
named in typical product briefs for a platform like this **are not implemented anywhere in this
codebase**. Do not build frontend integrations for them yet:

- Creator profile service beyond `auth.users` (no bio/social-links table — but as of Profile
  Management, `auth.users` itself now has `avatar_url`/`avatar_source`; see
  `docs/frontend-handbook/05-api-integration-guide.md`'s `PATCH /auth/me` / `POST /auth/me/avatar`)
- General-purpose media/content service (no image/video/post management). MinIO now exists, but scoped
  narrowly to the avatar feature above — not a general upload capability.
- Messaging/chat inbox **for Instagram** (no DM *reading* — only outbound automated DMs are sent).
  **Correction (2026-10-03):** a **WhatsApp** inbox with conversations, history, queued replies and a
  realtime WebSocket does exist — see [Chapter 12](12-whatsapp-service.md).
- Permission/Role service for creators (no creator RBAC). **Correction:** Super Admin RBAC exists in
  `admin-service` (admin console only).
- **Also now real (2026-10-03):** Google Business Profile automation ([Chapter 14](14-gmb.md)) and the
  Review Collector ([Chapter 13](13-review-collector.md)).
- Verification service beyond OTP email/phone (no KYC, no creator "verified badge")
- ~~Notification service~~ — **no longer accurate, corrected below.** A real `notification-service`
  exists: in-app notification feed, per-user preferences, push-device registration, plus the Super Admin
  template/rule/campaign control plane; see [Chapter 11: Notification Service](11-notification-service.md).
  Real push delivery to a physical device is the one still-unverified piece — see that chapter.
  `AuthSecurityEvent` itself is unrelated and still has no consumer of its own (auth-service sends its own
  separate best-effort security email directly, see [Event Flow](06-events-and-sequence-diagrams.md)).
- ~~Analytics service~~ — **no longer accurate, corrected below.** A real `analytics-service` exists
  with a creator-facing reporting API; see [§3.6b](#36b-analytics-service) and
  [Chapter 9: Analytics Service](09-analytics-service.md).
- Outbound Webhook service for third-party developers (the only "webhook" concept in this codebase is
  *inbound* — Meta calling Sendlo, not Sendlo calling a customer's URL)
- Campaign service (an "automation" is the closest concept; there is no separate campaign/broadcast
  entity)
