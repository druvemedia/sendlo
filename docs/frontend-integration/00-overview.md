# Sendlo — Frontend Integration Guide

> **Scope of this documentation.** This guide is generated directly from the Sendlo backend source
> (`backend/auth-service`, `backend/instagram-service`, `backend/automation-service`,
> `backend/webhook-service`, `backend/shared-lib`) as it exists today. Every endpoint, field, event,
> and behavior described here has a corresponding line of code cited next to it. Where the original
> product brief asked for something that does **not** exist in the backend (payments, subscriptions,
> media/file upload, chat, analytics, notifications, WebSockets, pagination, admin roles, etc.), this
> guide says so explicitly with **"Not implemented in backend."** rather than inventing a contract the
> API does not honor. Do not build frontend code against anything marked that way.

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

Sendlo is split into **four independently deployable FastAPI microservices** plus one shared Python
library (`sendlo_shared`), all behind their own HTTP ports (no API gateway exists yet — see
[§2.3](#23-no-api-gateway-yet)). They communicate synchronously over HTTP only for inbound frontend
traffic, and asynchronously with each other over **RabbitMQ** for the comment → automation → DM
pipeline.

| Service | Responsibility | Owns Postgres schema | Default port (docker-compose) |
|---|---|---|---|
| `auth-service` | Registration, login (password/OTP/Google), JWT issuance & refresh, sessions, password/email/phone change | `auth` | `8015` → container `8000` |
| `instagram-service` | Meta OAuth connect flow, Instagram account storage, all Graph API calls, sending DMs | `instagram` | `8016` → container `8000` |
| `automation-service` | Automation rule CRUD, keyword-matching engine, cooldown/trigger-limit enforcement | `automation` | `8017` → container `8000` |
| `webhook-service` | Meta webhook verification & signature check, durable intake of comment events | `webhook` | `8018` → container `8000` |

All four services share one physical PostgreSQL database (`sendlo`) but each is confined to its own
schema; there are **no cross-service database foreign keys** — a `user_id` column on
`instagram.instagram_accounts` or `automation.automations` is a plain UUID trusted only because it
came out of a verified JWT, not a foreign key into `auth.users`.

### 2.1 Request flow (frontend-facing)

```
Frontend
  │  HTTPS, JSON, Bearer JWT
  ▼
┌─────────────────────────────────────────────────────────────┐
│  auth-service          instagram-service   automation-service│
│  :8015/api/v1/auth/*   :8016/api/v1/*      :8017/api/v1/*    │
└─────────────────────────────────────────────────────────────┘
  │                         │                     │
  ▼                         ▼                     ▼
 auth schema          instagram schema      automation schema
 (PostgreSQL)          (PostgreSQL)          (PostgreSQL)
                              │
                              ▼
                        Meta Graph API
```

The frontend talks to **three** of the four services directly: `auth-service`,
`instagram-service`, and `automation-service`. It never talks to `webhook-service` — that service
only receives server-to-server callbacks from Meta.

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

There is **no database or storage layer the frontend touches directly** — no MinIO/S3 object storage
and no media/file service exist in this backend (see [§2.5](#25-storage-minios3)). Redis is used only
as backend-internal cache/rate-limit/idempotency state; RabbitMQ is used only for backend-internal
event delivery. The frontend never connects to Postgres, Redis, or RabbitMQ directly.

### 2.3 No API gateway (yet)

There is no reverse proxy / API gateway service in this codebase. In development, the frontend must
call each service's own port directly (see the table above). Each service has CORS configured via
`CORS_ORIGINS` (defaults to `["*"]` — see [§18](07-env-vars-best-practices-checklist.md)). If you
introduce a gateway later (nginx, Kong, an edge worker) it should be treated as a routing-only layer;
today, treat the three base URLs as three separate API roots your frontend config must know about:

```
NEXT_PUBLIC_AUTH_API_URL=http://localhost:8015/api/v1
NEXT_PUBLIC_INSTAGRAM_API_URL=http://localhost:8016/api/v1
NEXT_PUBLIC_AUTOMATION_API_URL=http://localhost:8017/api/v1
```

`webhook-service` (`:8018`) is never called by frontend code.

### 2.4 Storage (MinIO/S3)

**Not implemented in backend.** There is no object storage client, no MinIO/S3 SDK dependency, no
upload endpoint, and no media table anywhere in the four services. If the product brief mentions
image/video/thumbnail upload, that feature does not exist yet — see
[§8 File Upload](05-errors-realtime-pagination-uploads.md#8-file-upload) for what a future
implementation would need.

### 2.5 Background workers

Five long-running worker **processes** (same Docker images as their API services, different
entrypoint command) do all of the asynchronous work; none of them expose HTTP:

| Worker | Lives in | Consumes | Purpose |
|---|---|---|---|
| `outbox_worker` | webhook-service | polls `webhook.events` table | Publishes durably-stored webhook events to RabbitMQ (`CommentReceivedEvent`) with retry/backoff |
| `comment_consumer` | automation-service | RabbitMQ `comment_events` | Runs the keyword-matching engine per comment, publishes `AutomationMatchedEvent` |
| `automation_matched_consumer` | instagram-service | RabbitMQ `automation_matched_events` | Records a `MessageDelivery` intake row (idempotent) |
| `dm_delivery_worker` | instagram-service | polls `instagram.message_deliveries` table | Sends the actual DM via Graph API, with eligibility/rate-limit checks and retry/backoff |
| `capability_cache_consumer` | automation-service | RabbitMQ `capability.changed`, `instagram_status.changed` | Materializes auth-service/instagram-service state into Redis for the capability gate |

Two more scripts exist purely as **manual, one-off operational recovery tools** (not part of normal
request handling, no HTTP surface): `auth-service/app/workers/rebuild_capability_cache.py` and
`instagram-service/app/workers/rebuild_instagram_status.py`. They re-publish current-state events so
a flushed Redis cache can be rebuilt by replay. Frontend engineers only need to know they exist in
case a capability check ever looks stale in a lower environment.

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
  claims. **"Admin Login" is not implemented in backend.**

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
[Authentication → Capability Gate](01-authentication.md#capability-gate) for why, and for the exact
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

### 3.6 Services requested in the original brief that do not exist in this backend

For completeness, and per this guide's "don't invent APIs" mandate, the following services/features
named in typical product briefs for a platform like this **are not implemented anywhere in this
codebase**. Do not build frontend integrations for them yet:

- Creator profile service beyond `auth.users` (no bio, avatar, social links table)
- Media/content service (no image/video/post management, no MinIO/S3)
- Messaging/chat inbox (no DM *reading* — only outbound automated DMs are sent; there is no
  conversation/thread model)
- Payments / Subscription / Billing service (no Stripe/Razorpay integration, no plan/quota model
  beyond Redis rate limits)
- Permission/Role service (no RBAC, no admin role)
- Verification service beyond OTP email/phone (no KYC, no creator "verified badge")
- Notification service (no push notifications, no in-app notification feed — `AuthSecurityEvent` is
  published but **nothing consumes it yet**, see [Event Flow](06-events-and-sequence-diagrams.md))
- Analytics service (no metrics/reporting API surface for the frontend)
- Outbound Webhook service for third-party developers (the only "webhook" concept in this codebase is
  *inbound* — Meta calling Sendlo, not Sendlo calling a customer's URL)
- Campaign service (an "automation" is the closest concept; there is no separate campaign/broadcast
  entity)
