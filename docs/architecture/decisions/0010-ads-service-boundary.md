# ADR 0010 — Advertising Lives in One New `ads-service`, Separate From Channel Services

**Status**: Proposed (2026-10-18) — awaiting owner approval. Not implemented.

## Context

Sendlo plans an AI Ads Manager that creates, funds and optimizes Google Ads
and Meta Ads campaigns in the business owner's own ad accounts
(`15-ads-architecture.md`). No advertising code exists today. The nearest
existing pieces are:

- `instagram-service` — Instagram Login (`graph.instagram.com`, scopes
  `instagram_business_basic`, `…_manage_messages`, `…_manage_comments`).
  These tokens cannot call the Meta Marketing API, which needs a Facebook
  Login (for Business) grant with `ads_management`/`ads_read` on a Business-type app.
- `gmb-service` — Google OAuth with `business.manage` only. Google Ads needs
  the `https://www.googleapis.com/auth/adwords` scope and a Google Cloud
  project approved for Google Ads API access.
- `integration-service` — proposed in `07-integration-architecture.md`,
  never built.

Advertising moves real money (through third-party billing), makes external
writes on a schedule, and needs its own OAuth grants, quotas, and failure
handling.

## Decision

1. Create one new service, `ads-service`, with its own schema `ads`, its
   own Alembic history, and its own worker containers. Internally it is a
   modular monolith (connections, briefs, planning, creative, compliance,
   budget, publishing, platform adapters, performance, optimization,
   authority, audit).
2. Do **not** add advertising scopes, tables or logic to `instagram-service`,
   `gmb-service`, `payment-service` or `automation-service`.
3. Ad-account connections live in `ads-service` but follow the connector
   contract of ADR 0004/0005 (owner-scoped connection row, encrypted
   credentials, ID-only references, metadata-only reads), so they can move
   to `integration-service` later without changing the public contract.
4. Reuse of other services' data is through new, narrow, additive
   `/internal/*` read endpoints on the owning service. `ads-service` never
   reads another schema. Google Business Profile API Content is not copied
   into `ads` (GBP content-use and 30-day storage policy).
5. Reuse `ai-lib` for generation, `sendlo_shared` for config/DB/events/
   security/storage, MinIO (new bucket) for creatives. No new AI or media
   infrastructure.

## Consequences

- A failure, quota exhaustion or bug in advertising cannot degrade the
  production Instagram DM automation or GMB publishing paths.
- One more service to deploy and operate (API + about 7 workers). Workers
  can be merged into fewer containers for the MVP if operations prefer.
- Image generation logic currently lives inside `gmb-service`
  (`app/services/image/*`). Ads needs similar validation/storage helpers;
  the reusable, domain-free parts should move to `ai-lib`/`shared-lib`
  additively rather than being copied — a small separate change.

## Alternatives considered

- **Extend `instagram-service` with Marketing API calls.** Rejected:
  different login product and token type, production-critical service,
  AGENTS.md §5.
- **Extend `gmb-service` with Google Ads.** Rejected: different API, scope
  and Cloud approval; GBP Content-use restrictions make co-location risky.
- **Build `integration-service` first and put ads connectors there.**
  Deferred, not rejected: it would block ads on a framework with no other
  consumer yet. Decision 3 keeps the migration path open.
- **One microservice per component (budget, planner, executors…).**
  Rejected: the data is densely related and transactional (budget ledger
  ↔ allocations ↔ operations); splitting it would turn I-1 (one
  transaction) into a distributed transaction.
