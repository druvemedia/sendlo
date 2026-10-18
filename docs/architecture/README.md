# Sendlo Architecture Documentation

This is the architectural source of truth for the Sendlo backend, alongside
[`AGENTS.md`](../../AGENTS.md) at the repo root. It was produced by a
full, code-verified audit of the repository (not from memory of prior
conversations, and not by trusting existing docs at face value — several
were found to be stale; see `13-compatibility-rules.md`).

Read `00-current-state.md` first if you need to know what exists today.
Read `01-platform-architecture.md` first if you need to know where the
platform is going. Everything else is detail underneath one of those two.

## Reading order

| Doc | What it answers |
|---|---|
| [00-current-state.md](00-current-state.md) | What actually exists today — services, APIs, DB, queues, integrations, frontend contracts, what's production-critical. |
| [01-platform-architecture.md](01-platform-architecture.md) | The target platform architecture, and the modular-monolith-vs-microservices reasoning behind it. |
| [02-domain-boundaries.md](02-domain-boundaries.md) | Bounded contexts / ownership map — current services mapped onto target domains. |
| [03-data-architecture.md](03-data-architecture.md) | Database structure today, and how it evolves (schemas, universal contact tables, tenancy) without a rewrite. |
| [04-event-architecture.md](04-event-architecture.md) | The existing event catalog (52 events as of 2026-10-12, one exchange) and how it extends to new domains/channels. |
| [05-automation-architecture.md](05-automation-architecture.md) | Today's automation/workflow engine, and the target channel-independent flow engine. |
| [06-channel-architecture.md](06-channel-architecture.md) | Channel adapter pattern; where WhatsApp/Instagram/GMB/future channels fit. |
| [07-integration-architecture.md](07-integration-architecture.md) | Pluggable third-party connectors, workspace-owned, credential-isolated. |
| [08-contact-architecture.md](08-contact-architecture.md) | The universal Contact model and identity resolution, and the migration path from today's per-service raw IDs. |
| [09-security-tenancy.md](09-security-tenancy.md) | Multi-tenancy introduction, RBAC, secrets, encryption, and two live security findings from the audit. |
| [10-api-architecture.md](10-api-architecture.md) | API gateway, versioning, backward-compatibility rules. |
| [11-infrastructure.md](11-infrastructure.md) | Current infra (Docker Compose, Nginx, Postgres/Redis/RabbitMQ/MinIO) and its evolution. |
| [12-observability.md](12-observability.md) | Current gaps (tracing/metrics are no-ops, no CI/CD) and the target observability stack. |
| [13-compatibility-rules.md](13-compatibility-rules.md) | The hard rules, and concrete examples of what's already drifted and why that matters. |
| [14-future-extension-guide.md](14-future-extension-guide.md) | Cookbook: how to add a new channel / integration / business object / node type without touching the core. |
| [15-ads-architecture.md](15-ads-architecture.md) | **Proposed, not implemented (2026-10-18):** AI Ads Manager — `ads-service`, Google Ads / Meta adapters, central budget authority, publishing outbox, optimization guardrails. Readiness report: [`../ADS_MANAGER_READINESS_REPORT.md`](../ADS_MANAGER_READINESS_REPORT.md). |
| [decisions/](decisions/) | ADRs for the load-bearing decisions. |

## How this was produced

Every factual claim in `00-current-state.md` and used elsewhere in this
set was verified against source: SQLAlchemy models, Alembic migrations,
FastAPI routers, RabbitMQ consumer/publisher code, and `docker-compose.yml`
— not inferred from filenames, READMEs, or prior planning documents. Where
a planning/audit doc's claim was cross-checked and confirmed, it's cited as
confirmed. Where a doc's claim conflicts with the code, the code wins and
the discrepancy is called out explicitly (`13-compatibility-rules.md`).

## Scope note

This documentation set is the output of an **architecture discovery, audit,
and design task only**. No application code, API, database schema, or
existing behavior was changed to produce it. WhatsApp is described only in
terms of where it will plug into the architecture (`06-channel-architecture.md`)
— it is explicitly not implemented, per `AGENTS.md` §10.
