# AGENTS.md — Rules for Anyone (Human or AI) Working on This Codebase

This file exists because Sendlo is growing from a single-purpose Instagram
automation backend into a multi-channel business platform (WhatsApp,
Instagram, GMB, and future channels; universal contacts; a generic
automation engine; pluggable integrations). That growth must happen
**without breaking anything that already works**. This document is the
first thing to read before touching architecture-level code.

## 1. Read the architecture docs before making architectural changes

- Start with [`docs/architecture/README.md`](docs/architecture/README.md).
- [`docs/architecture/00-current-state.md`](docs/architecture/00-current-state.md)
  is the audited, code-verified inventory of what exists today. Trust it
  over older docs (`docs/architecture.md`, individual `frontend-integration/`
  chapters) where they disagree — those are known to have drifted from the
  code in places (see `13-compatibility-rules.md`).
- [`docs/architecture/01-platform-architecture.md`](docs/architecture/01-platform-architecture.md)
  is the target architecture. It is a direction, not a mandate to rewrite
  everything now — read `14-future-extension-guide.md` for how to move
  toward it incrementally.
- `docs/architecture/decisions/` holds ADRs for the load-bearing decisions
  (universal contact, channel abstraction, event-driven automation,
  workspace-owned integrations, credential isolation, flow versioning,
  modular-monolith-first, tenancy backfill). If a change contradicts an
  ADR, either the change or the ADR is wrong — resolve that explicitly,
  don't silently diverge.

**When architecture changes, update these docs in the same change.** Stale
architecture docs are worse than no architecture docs — they actively
mislead the next person (see the MinIO/"no object storage" example in
`13-compatibility-rules.md`).

## 2. Audit before you change

Before modifying an existing service:

1. Read the actual code (models, routers, services, migrations) — not just
   a doc about it. Docs in this repo have repeatedly drifted from code
   (see `13-compatibility-rules.md` for concrete examples).
2. Check `docs/architecture/00-current-state.md` for that service's current
   responsibilities, dependents, and "safe to change" notes.
3. Grep for every consumer: other services' HTTP clients (`app/clients/`),
   RabbitMQ consumers bound to events this service publishes, and any
   documented frontend contract (`docs/frontend-integration/`,
   `docs/admin-frontend-integration/`).

## 3. Never break existing contracts

- **Never remove or change the meaning of an existing API field, status
  code, or endpoint path.** Add new fields/endpoints/versions instead.
- **Never change an existing event's meaning or remove a field other
  services already consume.** Bump `event_version` and add fields instead;
  see `04-event-architecture.md`.
- **Never run a destructive or backward-incompatible migration** (dropping
  a column/table another service or a live frontend may depend on,
  renaming without a compatibility window). Additive migrations only,
  unless explicitly asked to do otherwise with full understanding of the
  blast radius.
- **Never change the JWT claim shape, response envelope
  (`{success, message, data, errors, metadata}`), or `/api/v1` prefix**
  without treating it as a platform-wide breaking change requiring
  explicit sign-off.
- The frontend and mobile clients for this backend **do not live in this
  repository** — you cannot grep them to check for breakage. Treat every
  documented contract in `docs/frontend-integration/` and
  `docs/admin-frontend-integration/` as if a real, unmodifiable client
  depends on it exactly as documented, because one does.

## 4. Prefer additive change

- New capability → new endpoint, new event, new table, new optional field.
  Not a rewrite of an existing one.
- New channel (WhatsApp, etc.) → a new channel adapter implementing the
  contract in `06-channel-architecture.md`. Never a special case inside
  Contact Core, the automation engine, or another channel's service.
- New payment/CRM/ERP/POS provider → a new connector implementing the
  contract in `07-integration-architecture.md`. Never a new hardcoded
  `if provider == "x"` branch in a shared service.

## 5. Do not rewrite working services without approval

`auth-service`, `instagram-service`, `webhook-service`, `payment-service`,
and `admin-service` are mature, tested, and — for `payment-service` and
`webhook-service` especially — handling real money and real third-party
webhooks in production today (see "production-critical" markers in
`00-current-state.md`). A cleaner design is not sufficient justification to
rewrite one. Propose the change, show the compatibility story, get
explicit approval, migrate incrementally.

## 6. Do not duplicate existing functionality

Before adding a new table, endpoint, or utility, check whether `shared-lib`
(`sendlo_shared`) or an existing service already provides it — see the
inventory in `00-current-state.md` §"shared-lib". In particular:

- Event envelope/registry pattern → `sendlo_shared.event_bus`.
- Idempotency → `sendlo_shared.redis` (locks) or a DB unique constraint +
  outbox pattern (see `webhook-service`/`payment-service` for the
  reference implementation) — don't invent a third idempotency mechanism.
- Rate limiting → `sendlo_shared.redis.rate_limit`.
- Encryption at rest for OAuth tokens/secrets → `sendlo_shared.security.encryption.EncryptedString`.
- Cross-service auth → `sendlo_shared.security.service_credential` (admin
  and peer-service dependencies already exist).

## 7. Do not couple Contacts to a channel

There is currently no universal Contact entity (see `08-contact-architecture.md`
for why and how that changes). When one is introduced:

- Do not create `WhatsAppContact`, `InstagramContact`, etc. A channel
  identity is a row linked to one Contact, never a parallel contact type.
- Do not let a channel service own contact data. A channel adapter reads
  and writes through Contact Core's contract, it does not maintain its own
  copy of "who this person is."

## 8. Do not couple automation to a specific provider or channel

The automation/flow engine (present today as `automation-service` +
`instagram-service`'s workflow executor, see `05-automation-architecture.md`)
must not grow `if whatsapp` / `if shopify` / `if razorpay` branches in its
core. New actions are new node types implementing a shared contract
(input schema, output schema, execution handler, retry/timeout policy),
resolved through the channel/integration frameworks — never hardcoded.

## 9. Keep integrations workspace-scoped, keep secrets out of flow definitions

- A connected third-party account (Razorpay, Shopify, Google Sheets, a
  custom REST API, etc.) belongs to a workspace/tenant, never to the
  platform globally and never embedded in a flow's JSON definition.
- Flows reference a connection **by ID**. The connection's credentials are
  resolved at execution time from a secrets store, never serialized into
  the flow, never returned to a frontend verbatim.
- See `07-integration-architecture.md` and
  `docs/architecture/decisions/0005-credential-isolation.md`.

## 10. WhatsApp: scoped, phased development only — not a free-for-all

`whatsapp-service` exists and is in active, phased development (see
`06-channel-architecture.md` §3 and `docs/architecture/00-current-state.md`
for what's actually built today: manual account connection, inbound
message + delivery-status ingestion, an authenticated inbox/manual-reply
API, a realtime WebSocket notification channel, and — since `590a39a` —
**durable queued outbound delivery for manual replies** (the
`whatsapp_outbound_sends` table, `whatsapp-outbound-worker`, bounded
retry, stale-claim recovery, and a read-only per-send status endpoint).
This is **not** a green light to build arbitrary further WhatsApp
functionality.

Embedded Signup, templates, outbound **campaigns/bulk** sends, contacts,
and automation integration are explicitly **not yet built** (the
outbound queue above only carries one-to-one manual replies typed into
an existing conversation). If a task seems
to require any of those — or any other WhatsApp work beyond an already
-approved, in-flight phase — stop and confirm scope first.

## 11. Explain compatibility impact before implementing

For any change that touches an existing service's API, database, or
events, state explicitly before writing code:

- What exists today, and what breaks if you get this wrong.
- What stays unchanged, what gets extended, what's new.
- Whether the change is backward compatible, and if not, why that's
  acceptable and how the blast radius is contained.
- Whether it can be rolled back.

If you believe a genuinely destructive or breaking change is required
(schema drop, API removal, event contract change consumers can't
tolerate), **stop and say so explicitly** rather than making it silently.

## 12. Known live issues (not architectural, but real — check before assuming they're fixed)

- `secrets/AuthKey_*.p8` and `secrets/*firebase-adminsdk*.json` are real
  credential material currently committed to git; the `.gitignore` patterns
  meant to exclude them are present but commented out. See
  `09-security-tenancy.md`. Do not add more real secrets to that directory
  or anywhere else in the tree.
- A CI test-gate exists (`.github/workflows/ci.yml`, Phase 0B): every
  service's existing test suite runs on PRs and pushes to `main`, against
  real Postgres/Redis/RabbitMQ/MinIO. There is still no lint/format/type-check
  stage (none existed in the codebase to reuse) and no deployment
  automation — see `docs/ci-and-quality-gates.md`. Don't assume a merge is
  gated by anything beyond tests passing plus manual review.

## 13. AI Ads Manager (Google Ads / Meta Ads) — PROPOSED, NOT IMPLEMENTED

**What exists today: nothing.** As of 2026-10-18 (`c344c8b`) there is no
advertising code, schema, route, event, worker, dependency or credential
anywhere in this repository. Everything below is a **proposal** awaiting
explicit owner approval (`Approved — start implementation.`). Do not
write ads code before that approval, and then only within the approved
phase.

Read first: [`docs/ADS_MANAGER_READINESS_REPORT.md`](docs/ADS_MANAGER_READINESS_REPORT.md)
(audit evidence, platform research, risks, phases, open decisions) and
[`docs/architecture/15-ads-architecture.md`](docs/architecture/15-ads-architecture.md)
(design). ADRs 0010–0012 are **Proposed**, not Accepted.

Rules for any future ads work:

- **Placement.** Proposed home is a new `ads-service` (schema `ads`). Do not
  add ads scopes, tables or logic to `instagram-service`, `gmb-service`,
  `payment-service` or `automation-service` (§5).
- **Existing OAuth grants are not ads grants.** Instagram uses Instagram
  Login (`graph.instagram.com`) and cannot call the Meta Marketing API;
  GMB holds only `business.manage`. Ads needs its own Google (`adwords`)
  and Meta (Facebook Login for Business, `ads_management`/`ads_read`)
  grants, stored only in `ads-service`.
- **Central budget authority.** Only the Budget Authority writes budget
  pools, allocations and ledger entries, in one Postgres transaction with
  the pool row locked; the ledger is append-only with unique idempotency
  keys. No agent, worker or adapter allocates money on its own. Redis is
  never the source of truth for money.
- **Never raise an authorized budget** without an owner approval record.
  Autopilot must have no code path to do so.
- **Every platform write goes through the durable `platform_operations`
  outbox**, created paused then enabled, with `UNKNOWN` outcomes resolved by
  reading platform state — never blindly retried (WhatsApp outbound pattern).
- **LLMs propose, deterministic code decides.** LLM output is
  schema-bound and validated; an LLM never decides spend, authorization,
  tenant access, policy clearance or publishing, and never sees credentials.
- **No invented business claims.** Prices, offers, guarantees, statistics
  and testimonials must come from owner-confirmed brief facts.
- **Do not copy Google Business Profile API Content into `ads`** (30-day,
  in-project-only policy; see `gmb-service/app/models/gmb_location.py`).
  Owner-authored context is reusable via new `/internal` reads.
- **No real spend in tests or development.** Use Google Ads test accounts
  and Meta development-tier test ad accounts only; nothing that mutates a
  real ad account runs in CI.
- **Do not claim exact real-time spend caps** in code, docs or UI copy;
  platforms overdeliver within documented limits and report with delay.
- **Secrets:** a separate `ADS_TOKEN_ENCRYPTION_KEY`, never committed,
  never logged, never returned by an API, never in an event or prompt.
- **External prerequisites** (Google Cloud project access level, brand
  verification, Meta App Review / Business Verification / Tech Provider)
  are tracked in the readiness report §13; don't assume they're done.
