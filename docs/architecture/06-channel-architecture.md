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

## 3. WhatsApp today, and what's still ahead

`whatsapp-service` exists and is in active, phased development (per
`AGENTS.md` §10 — each further phase still needs its scope confirmed
before starting). What's built today (Phase 1A–1D) vs. still ahead:

```mermaid
flowchart TB
    Meta2["Meta / WhatsApp Business Platform"]

    subgraph WAChannel["whatsapp-service (Phase 1A-1D + H3 outbound queue, built)"]
        WAConnect["Manual account connection\n(pasted System User token + WABA id +\nphone_number_id — no Embedded Signup yet)"]
        WAInbox["Authenticated inbox +\nmanual-reply API\n(POST .../messages -> 201 QUEUED)"]
        WAQueue["Durable outbound queue\n(whatsapp_outbound_sends +\nwhatsapp-outbound-worker)"]
        WARealtime["Realtime WebSocket\nnotification channel"]
    end

    subgraph WAFuture["whatsapp-service (not yet built)"]
        WAOAuth["Embedded Signup / OAuth"]
        WATemplates["Template sync + send"]
        WACampaigns["Outbound campaigns / bulk sends"]
    end

    Meta2 -->|webhook| WebhookSvc["webhook-service\n(HMAC verify -> outbox)"]
    WebhookSvc -->|"whatsapp_message.received /\nwhatsapp_message.status_updated"| Bus[[sendlo.events]]
    Bus --> WAConnect
    Bus --> WAInbox
    WAInbox --> WAQueue
    WAQueue -->|"Cloud API send"| Meta2
    WAQueue --> WARealtime
    WAInbox --> WARealtime
    WAChannel -.->|"still to be wired"| Core["Contact Core\n(not built)"]
    WAFuture -.->|"still to be wired"| FlowRuntime["Flow Runtime\n(not built)"]
```

### 3.1 Outbound delivery as built (H3, `590a39a`)

Manual replies are **asynchronous**. The API never calls Meta inside the
request:

1. `POST /api/v1/whatsapp/conversations/{id}/messages` `{text, idempotency_key}`
   checks ownership (conversation **and** a currently-connected account),
   inserts one `whatsapp_outbound_sends` row in `QUEUED` (durable
   idempotency = `UNIQUE(user_id, idempotency_key)`; a same-key/same-payload
   retry returns the existing row, a same-key/different-payload retry is
   `409`), commits, and returns `201`.
2. `whatsapp-outbound-worker` claims the row (`SENDING`), calls the Cloud
   API with no DB transaction open, and classifies the outcome: `SENT`
   (wamid known) · `FAILED` retryable (`NOT_SENT`; Meta rate-limit codes 4,
   80007, 130429, 131056 on any 4xx; HTTP 429 without a permanent code) ·
   `FAILED` terminal (credentials rejected, other 4xx) · `UNKNOWN` (timeouts, 5xx,
   2xx without a wamid — Meta *may* have received it, so it is **never**
   auto-resent). Retryable failures are requeued with capped exponential
   backoff (60s × 2ⁿ⁻¹, max 1h) while `attempt_count <
   WHATSAPP_OUTBOUND_MAX_ATTEMPTS` (default 3). A `SENDING` claim older than
   `WHATSAPP_OUTBOUND_SENDING_STALE_TIMEOUT_SECONDS` (default 900) is
   recovered to `UNKNOWN`, never back to `QUEUED`.
3. For each `SENT` row the worker reconstructs the normal
   `ConversationMessage` + realtime `message.created` (idempotent), after
   which Meta's delivery statuses flow in through the existing inbound
   `whatsapp_message.status_updated` path.
4. Clients read a send's state via `GET …/conversations/{cid}/outbound/{sid}`
   (DB-only, read-only). Operators can inspect any send via the
   internal-only `GET /api/v1/internal/whatsapp-outbound-sends/{id}`
   (admin service credential; not routed by Nginx, not proxied by
   admin-service).

The previous synchronous path (`ConversationService.send_reply`) still
exists in code and tests but is **not reachable from any route**. Client
contract: `docs/frontend-integration/12-whatsapp-service.md`.

### 3.2 Account model and inbound path

Sendlo is an approved Meta Tech Provider and runs **one Meta app**.
Customers let that app manage their WhatsApp Business Accounts (WABAs); they
never bring an app of their own. Meta therefore signs every webhook with
Sendlo's `META_APP_SECRET`, and only sends webhooks for a WABA that is
**subscribed to Sendlo's app**.

Since WA-3, `whatsapp-service` owns that subscription. Connecting checks the
token with Meta (Sendlo's app, permissions, WABA, number), subscribes the
app and reads the subscription back. `whatsapp-outbound-worker` repeats the
check about every six hours and restores a lost subscription. The result is
the account's `health`. All of it is off until `META_APP_ID` and
`META_APP_SECRET` are set for `whatsapp-service`.

Disconnecting in Sendlo does not unsubscribe the WABA. Events for a
disconnected number stay in `webhook-service`'s outbox as `HELD` and are
delivered in the order they were sent once the same Sendlo user reconnects.
After 90 days without delivery their content is deleted (`EXPIRED`).
Only the account purge unsubscribes, and only if no other Sendlo user has a
number in that WABA.

Inbound events survive outages at each step (WA-2): the raw webhook is
stored first; the outbox worker retries for about two hours, then marks the
event `FAILED`; the consumer retries database and Redis outages for about
1 h 40 min, then dead-letters. `FAILED` and dead-lettered events are kept
and can be replayed (`docs/operations/runbook.md` §5.9). Redis holds only a
copy of the number routing, repaired from Postgres every minute.

Expected shape for what's still ahead (from the product vision, not yet
designed in detail):

- Inbound webhook ingestion already reuses `webhook-service`'s exact
  pattern (raw-body HMAC verification → durable outbox row → separate
  worker → typed event) — this is built, not just planned. Whether to
  actually **generalize `webhook-service` into a shared, reusable
  ingestion pattern** (a library function, not a shared runtime) rather
  than having kept the WhatsApp-specific parsing/handling alongside the
  Instagram-specific parsing/handling in the same service remains an open
  question, not yet decided.
- Template sync, rate limits, and compliance requirements are
  WhatsApp-specific concerns that belong entirely inside `whatsapp-service`,
  never leaking into the Flow Engine or Contact Core — none of this is
  built yet.
- Contact Core and the Flow Runtime (automation triggers/actions) do not
  exist yet in this codebase (see `08-contact-architecture.md` and
  `05-automation-architecture.md`), so `whatsapp-service` cannot yet be
  wired into either. Everything downstream of that (appointment booking,
  food ordering, payment links, invoice delivery) is meant to eventually
  be expressed as **flows** using the generic node contract — WhatsApp-
  specific work would then only be the channel adapter itself (OAuth,
  send, receive, templates), not the business logic on top of it — but
  this is target design, not current behavior.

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
