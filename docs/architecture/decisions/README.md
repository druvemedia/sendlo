# Architecture Decision Records

ADRs for the load-bearing decisions in this architecture set — the ones
where a different choice would ripple through multiple docs, not
implementation details. Each is short: context, decision, consequences,
alternatives considered.

| ADR | Decision |
|---|---|
| [0001](0001-universal-contact.md) | One Contact per person, channel identities as child rows |
| [0002](0002-channel-abstraction.md) | Channels are adapters behind a shared contract, never special-cased in the core |
| [0003](0003-event-driven-automation.md) | Automation/Flow coordination happens over the event bus, not synchronous cross-service calls |
| [0004](0004-workspace-owned-integrations.md) | Integration connections are owned by a workspace, never global or platform-shared |
| [0005](0005-credential-isolation.md) | Secrets never live inside a flow definition or reach a frontend verbatim |
| [0006](0006-flow-versioning.md) | Published flow versions are immutable; in-flight executions pin to their starting version |
| [0007](0007-modular-monolith-first.md) | New tightly-coupled domain data starts as one modular-monolith service, not several microservices |
| [0008](0008-tenancy-backfill-strategy.md) | Tenancy is introduced via an implicit personal workspace, not a forced migration |
| [0009](0009-external-identity-linking.md) | External sign-in identities (Sign in with Apple) live in `auth.user_identities`, resolved by provider subject, never merged by email |
| [0010](0010-ads-service-boundary.md) | **Proposed:** advertising lives in one new `ads-service`, separate from channel services |
| [0011](0011-central-ad-budget-authority.md) | **Proposed:** one central Budget Authority with a durable Postgres ledger controls every ad-budget allocation |
| [0012](0012-ads-autonomy-and-llm-boundary.md) | **Proposed:** LLMs propose, deterministic code decides; ads autonomy is granted, bounded and revocable |

New ADRs go here when a future decision is genuinely load-bearing — not
for routine implementation choices, which belong in code comments or PR
descriptions instead.
