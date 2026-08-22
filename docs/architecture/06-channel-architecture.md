# 06 — Channel Architecture

## 1. The contract

A Channel is anything that lets a business send or receive a message
through an external surface. Every channel — existing or future —
implements the same contract; the platform core never has
channel-specific logic in it.

```mermaid
flowchart TB
    subgraph Contract["Channel Framework contract (shared-lib)"]
        direction TB
        C1["Connect / OAuth or credential setup"]
        C2["Send action(s)"]
        C3["Inbound ingestion\n(webhook or poll)"]
        C4["Identity resolution hook\n(external id → Contact)"]
        C5["Capability declaration\n(what node types this channel offers\nthe Flow Engine)"]
    end

    subgraph Existing["Existing channel adapters (unchanged)"]
        IG["instagram-service\n+ webhook-service"]
        GMB["gmb-service"]
    end

    subgraph Future["Future channels (not built)"]
        WA["WhatsApp\n(not implemented)"]
        Other["Email / SMS / RCS / Facebook / ..."]
    end

    Contract --> Existing
    Contract --> Future

    Existing -->|events| Bus[[sendlo.events]]
    Future -.->|events, same contract| Bus
    Bus --> Core["Contact / Conversation Core"]
    Bus --> FlowRuntime["Flow Runtime"]
```

A channel adapter:

- **Owns its own credentials and OAuth/connection flow** — never shares
  credential storage with another channel (`instagram-service` and
  `gmb-service` already each own their own `EncryptedString`-protected
  tokens; this is unchanged).
- **Owns its own inbound ingestion**, following the `webhook-service`
  reference pattern (raw-body signature verification → durable outbox row
  → separate worker → typed event) for any channel that receives
  webhooks, or a polling pattern (like `gmb-service`'s review sync) for
  channels whose provider has no push mechanism.
- **Publishes typed events** (`<channel>.message.received`,
  `<channel>.message.sent`, etc.) — it never calls Contact Core or the
  Flow Runtime synchronously to report what happened.
- **Exposes a small set of send actions** the Flow Runtime can call
  through the node contract (`05-automation-architecture.md` §2) — it
  never decides *when* to send, only *how*.
- **Resolves or hands off external identity** so Contact Core can link a
  `contact_identity` row — it does not maintain its own notion of "who
  this person is" beyond the one external ID it needs to call the
  provider's API.

## 2. Instagram and GMB today, mapped onto the contract

| Contract responsibility | Instagram (existing) | GMB (existing) |
|---|---|---|
| Connect | Instagram Login OAuth, one identity = one account | Google OAuth, one identity = many locations |
| Send | Event-driven (`automation.matched`/`workflow.published` → executor), no public send endpoint | Not yet built (Phase 3+: AI reply generation and publishing) |
| Inbound ingestion | `webhook-service`: HMAC-verified webhook → outbox → event | Polling: `gmb-review-sync-worker`, legacy My Business API v4 has no push option |
| Identity resolution hook | Redis-cached `instagram_user_id → user_id/instagram_account_id` mapping, read by webhook-service | None today — nothing outside gmb-service currently needs to resolve a Google identity |
| Capability declaration | `StepType` enum (today, Instagram-only — generalizes per `05-automation-architecture.md`) | None yet (no send capability built) |

Both keep working completely unchanged. This mapping is descriptive, not a
change instruction — it shows that the contract above is discovered from
what already works, not invented from scratch.

**Two structurally different external-auth shapes already coexist** in
this codebase, and a future channel should pick one deliberately rather
than assume either: Instagram Login (one identity per account, worker-based
proactive token refresh) vs. Google OAuth (one identity spans many
locations, on-demand refresh only). WhatsApp Business API's own account
model (a WABA can span multiple phone numbers) is structurally closer to
the Google shape than the Instagram shape — worth deciding explicitly when
that work is scoped, not defaulting to copying instagram-service's pattern
just because it's more heavily used today.

## 3. Where WhatsApp will fit (placement only — not implemented)

Per `AGENTS.md` §10, this is explicitly a "where," not a "how," and no
WhatsApp code is written as part of this task.

```mermaid
flowchart TB
    Meta2["Meta / WhatsApp Business Platform"]

    subgraph WAChannel["whatsapp-service (future, not built)"]
        WAOAuth["WABA connection / phone number management"]
        WAWebhook["Inbound webhook ingestion\n(same outbox pattern as webhook-service)"]
        WATemplates["Template sync"]
        WASend["Send action\n(session messages + template messages)"]
    end

    Meta2 -->|webhook| WAWebhook
    WAWebhook -->|"whatsapp.message.received event"| Bus[[sendlo.events]]
    Bus --> Core["Contact Core\n(resolve/create Contact +\nwhatsapp contact_identity)"]
    Bus --> FlowRuntime["Flow Runtime\n(trigger a flow on inbound message)"]
    FlowRuntime -->|"send action via\nChannel Framework contract"| WASend
    WASend --> Meta2
```

Expected shape when this is eventually built (from the product vision,
not yet designed in detail):

- A new service, `whatsapp-service`, following the same skeleton every
  existing service already uses (`app_factory.create_app`, its own
  schema, its own Alembic history, its own Dockerfile/worker containers).
- Inbound ingestion reuses `webhook-service`'s exact pattern — a strong
  candidate for actually **generalizing `webhook-service` into a shared,
  reusable ingestion pattern** (a library function, not a shared runtime)
  rather than copy-pasting it, once a second webhook-based channel is
  actually being built.
- Template sync, rate limits, and compliance requirements are
  WhatsApp-specific concerns that live entirely inside `whatsapp-service`,
  never leaking into the Flow Engine or Contact Core.
- Everything downstream (appointment booking, food ordering, payment
  links, invoice delivery) is expressed as **flows** using the generic
  node contract — WhatsApp-specific work is only the channel adapter
  itself (OAuth, send, receive, templates), not the business logic on top
  of it. A salon's "select service → select staff → select date → select
  time → payment → confirmation → reminder" flow is the same kind of flow
  object regardless of which channel triggers it.

## 4. Future channel extension model

Adding any new channel (Email, SMS, RCS, Facebook, or WhatsApp) requires,
at most:

1. A new channel adapter service (or a module in an existing one, if truly
   lightweight) implementing the contract in §1.
2. New node type registrations for whatever send actions it offers.
3. New event names in its own namespace (`<channel>.*`), added to
   `EVENT_REGISTRY` per `04-event-architecture.md` §5.

It must **never** require changes to Contact Core, the Flow Engine core,
the Integration Framework, or another channel's code — this is the
concrete test for whether a channel has been built correctly against the
contract.

## 5. Note on Email/SMS overlap with `notification-service`

`notification-service` already has real, working Email/SMS-capable
provider code (`aiosmtplib` for email; SMS has no provider yet) — but it
exists for **system notifications** ("your subscription is expiring"),
not customer-facing conversational channels. If Email or SMS is later
built as a customer-engagement Channel (per this document's contract), it
is a **separate concern** from `notification-service`'s existing job, even
though the underlying SMTP/SMS-gateway code might reasonably be shared.
Don't conflate "notification-service sends you a system email" with "a
business messages its customer over email as a channel" — they have
different senders, different opt-in/consent rules, and different data
models (system notification vs. Conversation). Decide explicitly which
one owns the provider code if this is ever built; don't assume.
