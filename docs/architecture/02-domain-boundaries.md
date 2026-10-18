# 02 — Domain Boundaries

This maps each domain to its owning service, what it is and is not
responsible for, and how domains are allowed to talk to each other. It's
the reference to check before adding a field, endpoint, or call that
might cross a boundary that shouldn't be crossed.

## 1. Domains and owners

| Domain | Owning service | Responsible for | Never responsible for |
|---|---|---|---|
| Identity | `auth-service` | Who a user is; credentials; sessions; JWT issuance | Roles/permissions beyond identity; what a user can do in any other domain |
| Tenancy | `auth-service` (new module) | Which workspace(s) a user belongs to, and with what role | Business data itself |
| Platform operations | `admin-service` | Platform-operator identity/RBAC; audited cross-service admin actions | Owning or duplicating any other service's data |
| Contact | Core Platform Service | The channel-independent person/organization record and its channel identities | Channel-specific message delivery; billing |
| Conversation | Core Platform Service | Threaded message history across channels, tied to a Contact | Sending the message (that's the Channel's job) |
| Business Objects | Core Platform Service | Appointment/Order/Invoice/Product/Cart/Ticket/Booking/Deal + custom objects, and their relationships to a Contact | Payment processing; channel messaging |
| Automation / Flow definitions | `automation-service` | What should happen, as a versioned, channel-independent flow definition; campaigns as bulk-triggered flows | Actually calling a channel or integration (that's the Flow Runtime + adapters) |
| Flow Runtime | Generalized from `instagram-service`'s workflow executor | Executing a published flow version step by step, calling channel/integration adapters through their contracts | Owning flow authoring; owning channel credentials |
| Channels (Instagram, GMB, WhatsApp-future, ...) | One service per channel | Everything specific to one external messaging surface: OAuth, API calls, webhook ingestion, rate limits | Contact identity resolution beyond "here is an identity, resolve or create the Contact"; automation logic |
| Integrations (Razorpay, Shopify, custom REST, ...) | `integration-service` (new) + `payment-service` for the payment-provider case | Workspace-owned third-party connections, their credentials, and generic trigger/action execution | Business logic about *when* to call an integration (that's a Flow's job) |
| Payments | `payment-service` | Checkout, subscriptions, refunds, platform billing | Storing a customer-owned payment gateway's credentials for a business's own checkout flows (that's an Integration connection) |
| Usage | `usage-service` | Recording/reporting consumption against plan limits | Enforcing limits (enforcement is a synchronous Redis gate called by the producing service directly) |
| Notifications | `notification-service` | Templated, multi-channel (email/in-app/push) system notifications, triggered by events or schedules | Customer-facing conversational messaging (that's a Channel's job, even if it happens to use email/SMS) |
| Analytics | `analytics-service` | Ingesting and aggregating domain events for reporting | Being a dependency of any write path — it must always be safe to fall behind or be down |
| Advertising (**proposed**, not implemented) | `ads-service` (new, see `15-ads-architecture.md`) | Owner-owned Google Ads / Meta ad-account connections, campaign briefs/plans/creatives, the central ad-budget authority and ledger, platform publishing, performance sync, bounded optimization | Organic channel messaging/posting (Instagram, GMB); Sendlo's own billing (payment-service); storing Google Business Profile API Content |
| AI | AI Gateway (new) | Provider-abstracted generation/embedding calls, used by GMB reply-drafting and future Flow AI nodes | Deciding when to use AI (that's the caller's business logic) |

## 2. Allowed dependency directions

```mermaid
flowchart TB
    Identity --> Tenancy
    Tenancy --> Core["Contact / Conversation / Business Objects"]
    Tenancy --> Channels
    Tenancy --> Integrations
    Tenancy --> Automation

    Core -->|events only| Automation
    Channels -->|events only| Automation
    Automation -->|contract call| Channels
    Automation -->|contract call| Integrations
    Automation -->|contract call| Core

    Channels -->|events| Core
    Integrations -->|events| Core

    Payments -->|events| Usage
    Payments -->|events| Analytics
    Payments -->|events| Notification
    Channels -->|events| Analytics
    Automation -->|events| Analytics
    Automation -->|events| Notification
    Automation -->|events| Usage

    AdminOps["admin-service"] -->|"audited HTTP,\nnever the reverse"| Identity
    AdminOps -->|"audited HTTP"| Payments
    AdminOps -->|"audited HTTP"| Channels
    AdminOps -->|"audited HTTP"| Core
```

Rules encoded in this diagram, matching what's already true of the 10
existing services:

- **Nothing calls `admin-service`.** It only calls out, on `/internal/*`
  routes, exactly as today.
- **`analytics-service` is a pure event sink.** Nothing depends on it
  synchronously, exactly as today (confirmed: analytics-service makes zero
  outbound calls to any other Sendlo service).
- **Payments never gates automation/channel behavior via a live call.**
  Entitlement checks are always through the Redis-cached
  entitlement/capability pattern already in place, populated by
  `entitlement.changed`/`plan.free_changed` events — never a synchronous
  call to `payment-service` from a hot path.
- **A Channel never calls another Channel.** Cross-channel behavior (e.g.
  "Instagram lead → send WhatsApp message") is expressed as a Flow, driven
  by events into Contact Core and back out through the Flow Runtime — not
  a direct instagram-service → whatsapp-service call.
- **The Flow Runtime is the only thing that calls into a Channel or an
  Integration to *take an action*.** Channels and Integrations only ever
  *emit events* into the platform; they never decide business logic.

## 3. Where today's services sit against these boundaries

Nothing here requires moving code between services immediately — it's a
map for future decisions:

- `instagram-service` currently mixes two domains: **Channel** (OAuth,
  Graph API, media sync) and **Flow Runtime** (the workflow executor). This
  is fine to leave combined for now (see `01-platform-architecture.md` §5
  on when to extract), but any *new* channel-independent runtime logic
  should be written so it could move out without touching
  Instagram-specific code, per `05-automation-architecture.md`.
- `automation-service` currently mixes **Flow definitions** with
  **Message Templates** (a small, self-contained library) — no change
  needed; templates are a natural sub-module of Flow definitions.
- `webhook-service`'s pattern (raw-body signature verification → durable
  outbox → typed event) is the reference implementation for **any** future
  Channel's inbound ingestion, not just Instagram's.
- `notification-service`'s rules engine (event/schedule → template →
  N channel providers) is the reference implementation for **Notifications**
  domain dispatch, and a useful model to study when designing the Flow
  Runtime's own multi-channel action dispatch — but they remain two
  separate domains (system notifications vs. customer-facing automation).
