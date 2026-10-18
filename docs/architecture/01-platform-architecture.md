# 01 — Target Platform Architecture

This describes where the platform is going. It is a direction to grow
into incrementally (see `14-future-extension-guide.md`), not a rewrite
plan. Every component below either already exists (and is extended) or is
new (and is added alongside, never in place of, what exists).

## 1. Design principles carried forward from the current system

The audit in `00-current-state.md` found a set of patterns that already
work well at 10-service scale. The target architecture keeps all of them
rather than inventing new ones:

1. **One Postgres instance, one schema per owning service, no cross-schema
   FKs.** Cross-service references are plain UUID columns, not foreign
   keys. This has scaled to 10 services without incident and is the
   reason splitting a schema into its own database later is a connection-string
   change, not a rewrite.
2. **One event bus, one exchange, typed events, registry-based
   deserialization.** New domains publish/consume through the same
   `sendlo.events` exchange and the same `EVENT_REGISTRY` pattern.
3. **The API process never does slow work.** Every service that needs
   background processing runs it in a separate worker container, health-checked
   via a filesystem heartbeat, not inline in a request handler.
4. **Outbox pattern for anything that must not lose a webhook or a
   billing event.** webhook-service and payment-service both prove this
   pattern out; any new inbound channel or provider should reuse it
   exactly, not reinvent it.
5. **Identity, not tenancy, in the JWT.** Authorization beyond "who is
   this" is each service's own decision, using a shared capability/entitlement
   cache pattern. The target architecture adds workspace-scoping without
   touching this shape (see `09-security-tenancy.md`).
6. **A shared library, not a shared framework.** `sendlo_shared` provides
   primitives (config, DB, events, security, responses) that every service
   composes for itself; it does not impose a single request-handling
   framework. New services follow the same rule.

## 2. Modular monolith vs. microservices — the actual decision

The instructions for this task explicitly require this analysis rather
than assuming everything becomes a microservice. Here it is, plainly:

**The existing system is already 10 microservices**, not a monolith, and
that split has held up: independent deploys, independent schemas,
independent test suites, no cross-schema FK debt. There is no reason to
consolidate any of the 10 existing services back together.

**The new domains this task is designing for are a different shape of
problem.** Contact, Conversation, Appointment, Order, Invoice, Product,
Cart, Ticket, Booking, Deal, and future custom business objects are
**densely relationally coupled to each other** — an Order references a
Contact and Products; an Invoice references an Order and a Payment; an
Appointment references a Contact and a bookable resource. Splitting these
into separate microservices from day one would force exactly the
cross-schema-FK workaround (plain UUID references, no referential
integrity, joins done in application code across HTTP calls) that the
existing schema-per-service design has successfully *avoided* for ten
services that are not this coupled to each other.

**Decision: introduce one new modular-monolith service — "Core Platform
Service" — for the tightly-coupled domain data (Contact, Identity
Resolution, Conversation, and generic Business Objects including
Appointment/Order/Invoice/Product/Cart/Ticket/Booking/Deal/custom
objects), internally organized into modules with clean internal
boundaries, sharing one schema (`core`) the same way `automation-service`
internally separates automations/workflows/templates within `automation`.**
This is not a permanent merger — each module is built behind the same
kind of internal interface (`repository` + `service` layering already used
everywhere in this codebase) so any one of them (e.g. Ticket, once support
tooling grows its own team and traffic profile) can be extracted into its
own service later using the module → interface → service path described
in §5.

Everything else new is either:
- **A capability added to an existing service** (payment-provider
  abstraction into `payment-service`; connector/campaign concepts into
  `automation-service`) when the new capability is a natural extension of
  what that service already owns, or
- **A new, narrowly-scoped microservice** (Integration/Connection
  Management, and each new Channel) when the capability is genuinely
  independent, has its own external API surface and its own scaling/failure
  profile (exactly like `webhook-service` is independent from
  `instagram-service` today), or
- **A cross-cutting contract, not a service at all** (the Channel
  Framework, the Flow Engine's node contract) — a shared interface every
  channel/integration implements, living in `shared-lib` next to
  `event_bus` and `workflow/executor.py`, which already do exactly this
  for events and workflow steps respectively.

This mirrors the team-size and traffic reality visible in the repo (small
team, no CI/CD yet, early-stage product, one payment provider, two
channels) — introducing 15 new microservices now would add operational
complexity with no corresponding scaling need, while jamming everything
into one monolith would abandon a schema-isolation discipline that is
already working.

## 3. Target component map

| # | Component (from the platform vision) | Where it lives | Status |
|---|---|---|---|
| 1 | API Gateway / API Layer | Nginx (existing) | Exists |
| 2 | Authentication | `auth-service` (existing) | Exists, extend claims only additively |
| 3 | Authorization / RBAC | `admin-service`'s RBAC (platform-operator side) + per-service capability gate (creator side) | Exists; extend to workspace-scoped roles, see `09-security-tenancy.md` |
| 4 | Workspace / Tenant Management | **New** — a module in `auth-service` (it already owns identity) | New |
| 5 | Universal Contact Core | **New** — Core Platform Service, `core.contacts` | New |
| 6 | Identity Resolution | **New** — Core Platform Service module | New |
| 7 | Conversation Core | **New** — Core Platform Service module | New |
| 8 | Business Object / Data Core | **New** — Core Platform Service, remaining modules | New |
| 9 | Event Platform | RabbitMQ + `sendlo_shared.event_bus` (existing) | Exists, extend catalog only |
| 10 | Automation / Flow Engine | `automation-service` (existing, generalized) | Extend |
| 11 | Flow Runtime | `instagram-service`'s workflow executor generalized into a channel-independent runtime | Extend/generalize |
| 12 | Scheduling / Wait system | **New** — a small scheduling module (delay/wait-for-event/cron) shared by the Flow Runtime and notification-service's scheduled poller | New, but modeled on notification-service's existing poller |
| 13 | Channel Framework | **New contract**, not a service — lives in `shared-lib` | New (contract only) |
| 14 | WhatsApp Channel | Not implemented — placement only, see `06-channel-architecture.md` | Out of scope |
| 15 | Instagram Channel | `instagram-service` + `webhook-service` (existing) | Exists, becomes the reference channel adapter |
| 16 | GMB Channel | `gmb-service` (existing, in progress) | Exists (Phase 1+2) |
| 17 | Future Channel Extension Model | Channel Framework contract (#13) | New |
| 18 | Integration Framework | **New microservice** — `integration-service` | New |
| 19 | Integration Connection Management | `integration-service` module | New |
| 20 | Custom API Integration | `integration-service` module (generic REST connector) | New |
| 21 | Webhook Framework | Generalization of `webhook-service`'s outbox pattern, reusable per channel/integration | Extend pattern, not a new central service |
| 22 | Campaign Engine | `automation-service` module (bulk-triggered flows) | Extend |
| 23 | Inbox | API surface over Core Platform Service's Conversation module | New (API only) |
| 24 | Payment abstraction | `payment-service`, add a `PaymentProvider` interface behind `RazorpayProvider` | Extend |
| 25 | Appointment/booking capability | Core Platform Service module (generic Business Object) | New |
| 26 | Order capability | Core Platform Service module | New |
| 27 | Invoice capability | Core Platform Service module, or `payment-service` extension — see note below | New |
| 28 | AI capability | **New, small** — an AI Gateway module (provider-abstracted: generation/embeddings), used by gmb-service Phase 3+ and future Flow AI nodes | New |
| 29 | Billing/usage | `payment-service` + `usage-service` (existing) | Exists, extend for connector model |
| 30 | Audit system | Per-service `audit_log` pattern (existing in `payment-service`, `admin-service`) | Exists, replicate pattern in new services |
| 31 | Observability | Cross-cutting: real OpenTelemetry + Prometheus wiring where today's hooks are no-ops | New implementation of an existing hook, see `12-observability.md` |
| 32 | PostgreSQL | Existing | Exists |
| 33 | Redis | Existing | Exists |
| 34 | RabbitMQ | Existing | Exists |
| 35 | MinIO / object storage | Existing (avatars only today) | Exists, generalize to a shared client if a second use case appears |
| 36 | AI Ads Manager (Google Ads / Meta Ads) | **Proposed** new `ads-service` — see `15-ads-architecture.md`, ADRs 0010–0012 | Proposed, not implemented (2026-10-18) |

**Note on Invoice (#27):** `payment-service` already owns an `invoices`
table mirroring Razorpay-generated invoices for subscription billing. A
*business-issued* invoice (e.g. a restaurant's order invoice, independent
of platform subscription billing) is a different concept that belongs in
Core Platform Service's Business Object module, referencing `payment-service`'s
`Payment`/`provider_payment_id` by plain ID the same way every other
cross-service reference in this codebase already works. Don't conflate the
two — see `03-data-architecture.md`.

## 4. Target architecture diagram

```mermaid
flowchart TB
    subgraph Edge["Edge"]
        Nginx["API Gateway (Nginx)"]
    end

    subgraph Identity["Identity & Tenancy"]
        Auth[auth-service\n+ Workspace module]
        AdminSvc[admin-service\nRBAC / platform ops]
    end

    subgraph Core["Core Platform Service (modular monolith, schema: core)"]
        Contact[Contact Core]
        IdRes[Identity Resolution]
        Conv[Conversation Core]
        BizObj["Business Objects\n(Appointment/Order/Invoice/\nProduct/Cart/Ticket/Booking/Deal/custom)"]
        Inbox["Inbox API"]
    end

    subgraph Automation["Automation Domain"]
        AutoSvc["automation-service\nFlow definitions + Campaign Engine"]
        FlowRuntime["Flow Runtime\n(generalized from instagram-service)"]
        Scheduler["Scheduling / Wait system"]
    end

    subgraph Channels["Channel Framework (contract)"]
        IGChannel[instagram-service]
        GMBChannel[gmb-service]
        WhatsAppChannel["WhatsApp Channel\n(future, not built)"]
        FutureChannel["... future channels"]
        WebhookGW["Webhook ingestion\n(webhook-service pattern,\nreused per channel)"]
    end

    subgraph Integrations["Integration Framework"]
        IntegrationSvc["integration-service\nConnections + Custom REST connectors"]
    end

    subgraph BizServices["Business Services"]
        Payment["payment-service\n+ PaymentProvider interface"]
        Usage[usage-service]
        Notification[notification-service]
        Analytics[analytics-service]
        AIGateway["AI Gateway\n(new, small)"]
    end

    subgraph Platform["Event Platform"]
        MQ[[RabbitMQ: sendlo.events]]
    end

    Infra[(PostgreSQL / Redis / MinIO)]

    Nginx --> Auth & AdminSvc & Core & Automation & Channels & Integrations & BizServices

    Channels -->|typed events| MQ
    Automation -->|typed events| MQ
    BizServices -->|typed events| MQ
    Core -->|typed events| MQ
    MQ -->|consume| Automation
    MQ -->|consume| Notification
    MQ -->|consume| Analytics
    MQ -->|consume| Core

    FlowRuntime -->|calls via Channel Framework contract| Channels
    FlowRuntime -->|calls via Integration Framework contract| Integrations
    AutoSvc --> FlowRuntime

    Core --> Infra
    Automation --> Infra
    Channels --> Infra
    Integrations --> Infra
    BizServices --> Infra
```

## 5. The "module → service later" migration path

Every new module in Core Platform Service, and every capability added to
an existing service, must be built behind the same shape of internal
boundary already used throughout this codebase (`repository` for data
access, `service` for business logic, a typed request/response schema at
the boundary). That boundary is what makes extraction later a contract
change, not a rewrite:

```mermaid
flowchart LR
    A["Core\n(module inside a service,\ncalled via Python function call)"] -->|"1. Boundary is already a\nrepository+service interface"| B["Same module,\nsame process"]
    B -->|"2. Add an HTTP or event contract\nat the same boundary"| C["Same module,\nexposed over the network too"]
    C -->|"3. Move the module's code\nto its own deployable,\ncontract unchanged"| D["Independent service"]
```

A module is a good candidate to extract later when it develops its own
scaling profile, its own on-call ownership, or a write volume that
justifies a separate database — not simply because it "feels like" it
should be a service. `payment-service` and `webhook-service` were split
out for exactly those reasons (Meta's fast-response requirement;
real-money operational discipline); apply the same bar here.

## 6. What does not change

- The 10 existing services keep their ports, schemas, APIs, and event
  contracts exactly as documented in `00-current-state.md`.
- The response envelope, `/api/v1` prefix, JWT shape, and correlation-id
  propagation are unchanged platform-wide.
- No existing table is dropped, renamed, or given a new required column.
- WhatsApp is not implemented as part of this design — only its future
  placement is defined.
