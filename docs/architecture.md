# Sendlo Backend Architecture

## Overview

Sendlo automatically sends an Instagram DM when someone comments a trigger
keyword on a creator's post. The backend is split into independently
deployable FastAPI microservices plus a shared library, communicating over
HTTP (synchronous, service-to-service) and RabbitMQ (asynchronous, event-driven).

**Milestone 11 added a fifth service, `payment-service`** (Razorpay-backed
billing — one-time payments, auto/manual subscriptions, refunds, webhooks),
plus two of its own background workers. **A sixth service, `analytics-service`,
has since been added** — it consumes domain events from every other service
over RabbitMQ, rolls them into daily aggregate tables, and exposes a
creator-facing reporting API plus a separate internal-only platform-analytics
API for a future Admin Panel; it runs two of its own background workers (an
event consumer and an hourly aggregation worker), the same "API process never
does slow background work" pattern every other service here follows. The
diagram and event-flow below predate both additions and describe the original
four-service comment→DM core; they're left as-is rather than redrawn, since
that flow is unchanged. For `payment-service`'s own architecture see
[`frontend-integration/08-payment-service.md`](frontend-integration/08-payment-service.md#architecture)
and [`payment-service/RUNBOOK.md`](../payment-service/RUNBOOK.md); for
`analytics-service`'s own architecture (ingestion/aggregation pipeline
diagram, DB schema, data-freshness model) see
[`frontend-integration/09-analytics-service.md`](frontend-integration/09-analytics-service.md#architecture).

```
                                   ┌────────────────┐
                                   │  Meta / IG API │
                                   └───────▲────────┘
                                           │ webhook (comment)
                                           │
┌──────────────┐   register/login   ┌─────┴──────────┐
│    Client    │────────────────────▶  webhook-service │
│ (creator app,│                     └─────┬──────────┘
│  no frontend │                           │ publish CommentReceived
│  built here) │                           ▼
│              │                     ┌──────────────┐
│              │                     │   RabbitMQ   │
│              │                     └─────┬────────┘
│              │                           │ consume
│              │                     ┌─────▼─────────────┐
│              │  CRUD automations   │ automation-service │
│              │────────────────────▶│ (keyword matching) │
└──────┬───────┘                     └─────┬──────────────┘
       │ register/login/me                 │ POST /send-dm
       ▼                                    ▼
┌──────────────┐                    ┌───────────────────┐
│ auth-service │                    │ instagram-service  │
└──────────────┘                    │ (OAuth, Graph API, │
                                     │  send DM)          │
                                     └────────────────────┘
```

## Services

| Service              | Responsibility                                                                 | Owns schema  |
|----------------------|---------------------------------------------------------------------------------|--------------|
| `auth-service`       | User registration/login, JWT issuance & refresh, sign-in codes (OTP)          | `auth`       |
| `instagram-service`  | Meta OAuth, access token storage/refresh, all Graph API calls, sending DMs      | `instagram`  |
| `webhook-service`    | Webhook verification (GET challenge), signature verification, publish to MQ    | `webhook`    |
| `automation-service` | Automation rule CRUD, keyword matching worker, orchestrates sending DMs         | `automation` |
| `payment-service`    | Razorpay-backed billing: checkout, subscriptions, webhooks, refunds (Milestone 11) | `payment`    |
| `analytics-service`  | Consumes domain events, aggregates daily creator + platform metrics, client-event ingestion | `analytics`  |

All six services connect to one physical PostgreSQL database (`sendlo`),
but each is confined to its own Postgres schema (`auth`, `instagram`,
`automation`, `webhook`, `payment`, `analytics`) — set via `POSTGRES_SCHEMA` and baked into
that service's SQLAlchemy model metadata (`sendlo_shared.models.build_base`),
so generated SQL is always schema-qualified regardless of `search_path`.

This is a deliberate MVP-stage tradeoff: one database keeps operational
overhead low (one connection pool to size, one instance to back up, cheap
cross-schema joins/reporting if ever needed) while the schema boundary still
enforces logical ownership — no service's ORM models can reference another
service's tables. Each service still migrates its own schema independently
via its own Alembic history (see Milestone 2). Splitting into physically
separate databases remains a straightforward later step (change
`DATABASE_URL` per service, no application code changes) if a service's
write volume ever demands it — revisit around the 100k+ creators mark, not
before.

## Why this split

- **webhook-service never sends DMs.** It only verifies and republishes
  events to RabbitMQ. This keeps Meta's webhook response time low (Meta
  expects a fast 200 OK) and decouples ingestion from processing.
- **automation-service never talks to Meta directly.** It matches keywords
  against automation rules and delegates the actual DM send to
  `instagram-service` over HTTP. This keeps all Meta Graph API logic (auth,
  rate limits, token refresh) in one place.
- **auth-service is fully independent.** Every other service only verifies
  JWTs (shared secret/algorithm); none of them call auth-service at request
  time, avoiding a hard runtime dependency.

## Event flow

1. Someone comments "link" on a creator's Instagram post.
2. Meta sends a webhook POST to `webhook-service` `/webhook/meta`.
3. `webhook-service` verifies the `X-Hub-Signature-256` header, stores the raw
   event (`events` table + Redis idempotency key to dedupe retries), and
   publishes a `CommentReceived` message to the `comment_events` RabbitMQ queue.
4. `automation-service`'s worker consumes the message, looks up the creator's
   enabled automations, and matches the comment text against each
   automation's keyword.
5. On a match, `automation-service` calls `instagram-service`'s
   `POST /send-dm` with the recipient and message/URL.
6. `instagram-service` resolves the creator's stored page access token and
   calls the Instagram Graph API to send the DM.

## Shared library (`shared-lib`)

All cross-cutting infrastructure lives in the `sendlo-shared` package,
installed editable (`pip install -e ../shared-lib`) into every service. This
is what keeps four services from drifting into four different conventions.

| Subpackage       | Responsibility                                                                 |
|------------------|---------------------------------------------------------------------------------|
| `config`         | `BaseServiceSettings` — env-driven config, feature flags, every service extends it |
| `database`       | Async SQLAlchemy engine/session management (`Database`)                        |
| `models`         | `build_base(schema)`, `UUIDPrimaryKeyMixin`, `TimestampMixin`                    |
| `redis`          | `RedisClient` (cache, idempotency, temp storage) + Redis-backed rate limiting    |
| `rabbitmq`       | Low-level `RabbitMQClient` (connect/publish/consume/bind)                        |
| `event_bus`      | Typed domain events (`CommentReceivedEvent`, `DMSentEvent`, ...) over `rabbitmq`, with correlation-id propagation |
| `clients`        | Internal service-to-service HTTP clients (e.g. `InstagramServiceClient`) built on `httpx`, correlation-id-aware |
| `security`       | Argon2 hashing, JWT create/decode, the shared "current user id" FastAPI dependency |
| `exceptions`     | Typed exception hierarchy + centralized FastAPI exception handlers               |
| `responses`      | The standard `{success, message, data, errors, metadata}` envelope              |
| `logging`        | Structured JSON logging + request/correlation-id context vars                    |
| `middleware`     | Request logging + security headers ASGI middleware                              |
| `constants`      | Shared literal values (header names, the events exchange name) — one source of truth so producers/consumers/middleware can't drift |
| `enums`          | Shared enums (e.g. `Environment`)                                                |
| `validators`     | Shared text sanitization/normalization (`sanitize_text`, `normalize_keyword`)     |
| `tracing`, `metrics` | Call sites for OpenTelemetry/Prometheus, wired for real in Milestone 9        |
| `app_factory`    | `create_app()` — the one place `/health`, `/docs`, CORS, middleware, versioning, and error handling are assembled |

### Correlation IDs

Every inbound HTTP request gets an `X-Request-ID` (or reuses one supplied by
the caller), held in a context var for the lifetime of the request. Any
event published via `event_bus` or HTTP call made via `clients` during that
request automatically carries the same id — through RabbitMQ's native
`correlation_id` message property for events, and the `X-Request-ID` header
for internal HTTP calls — so one comment-to-DM flow can be traced across
webhook-service → automation-service → instagram-service in the logs.

### API versioning

`create_app()` mounts every service's router under `/api/v1` (e.g.
`POST /api/v1/auth/login/otp/request`). `/health`, `/docs`, and `/openapi.json` stay
unversioned, since those are infrastructure endpoints, not part of the
product API surface.

## API response envelope

Every endpoint in every service returns the same shape:

```json
{
  "success": true,
  "message": "Success",
  "data": { "...": "..." },
  "errors": [],
  "metadata": null
}
```

## Milestone-based delivery

The system is being built incrementally; see the top-level task description
for the full milestone list. Each milestone is additive — later milestones
wire real logic into the placeholders left by earlier ones (e.g. empty
`api_router`s, `/health` checks without dependency pings yet).
