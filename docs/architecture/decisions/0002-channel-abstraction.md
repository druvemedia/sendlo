# ADR 0002 — Channels Are Adapters Behind a Shared Contract

**Status**: Accepted (design-stage)

## Context

Today, `instagram-service` and `gmb-service` each hardcode their own
OAuth flow, send/receive logic, and (for Instagram) step-type vocabulary
directly into shared enums (`sendlo_shared.enums.workflow.StepType`) that
the Flow Engine imports directly. This works for two channels. Adding
WhatsApp, Email, SMS, RCS, or Facebook the same way would mean the Flow
Engine core grows an `if channel == "whatsapp"` branch for every new
channel — exactly what the product vision rules out ("adding a new
channel should not require rewriting Contact Core, the Automation Engine,
the Integration Framework, or Business Objects").

## Decision

Define a Channel Framework contract (connect, send, inbound ingestion,
identity-resolution hook, capability declaration) in `shared-lib`,
analogous to the existing `sendlo_shared.workflow.executor.StepExecutor`
protocol. Every channel — including Instagram and GMB, described
retroactively against this contract — is an adapter implementing it. The
Flow Engine core dispatches to a channel's registered node types by
lookup, never by a channel-specific branch.

## Consequences

- A new channel requires a new adapter service/module and new node-type
  registrations — never a change to the Flow Engine core, Contact Core, or
  another channel's code.
- Instagram and GMB's existing code is **not rewritten** to fit the
  contract immediately — the contract is documented against how they
  already behave (`06-channel-architecture.md` §2), and only genuinely new
  channel-independent code needs to be written against it from the start.
- Today's `StepType` enum values become the Instagram adapter's registered
  node types under the hood — an internal categorization change with zero
  impact on existing data or behavior.

## Alternatives considered

- **A single "messaging service" handling all channels internally with
  per-channel `if` branches.** Rejected — this is the exact anti-pattern
  the product vision calls out, and it would make Instagram-specific rate
  limits/compliance/token-refresh logic (which today reasonably lives
  inside `instagram-service`) fight for space with unrelated channels'
  equally provider-specific logic in one codebase.
- **Rewrite `instagram-service`/`gmb-service` now to formally implement
  the contract.** Rejected — no product need justifies this yet, and it
  would touch mature, tested, production-critical code without a
  compatibility motive. Deferred to when a second channel is actually
  built and the contract's real shape is validated against a genuine
  second implementation.
