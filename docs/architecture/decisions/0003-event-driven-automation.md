# ADR 0003 — Automation Coordination Happens Over the Event Bus

**Status**: Accepted (reaffirms and generalizes an existing pattern)

## Context

`automation-service` (flow definitions) and `instagram-service` (flow
execution) already coordinate exclusively through RabbitMQ events
(`workflow.published`, `automation.matched`) — never a synchronous HTTP
call. This has already proven itself: it lets the two services scale and
fail independently, and it's what makes flow-version pinning
(`WorkflowExecution.workflow_version`) work correctly, since the runtime
never has to ask the definition service "what does this flow look like
right now."

As the platform adds Channels, Contact Core, and the Integration
Framework, there's a real risk of falling back to synchronous HTTP calls
between them for convenience (e.g. "Flow Runtime calls Contact Core's API
directly to check for a WhatsApp identity") — which would recreate tight
coupling and cascading-failure risk the existing event-driven design
avoids.

## Decision

Keep automation/flow coordination event-driven. The Flow Engine reacts to
events from Contact Core, Channels, and Integrations, and publishes its
own events (`flow.*`) — it does not make synchronous calls to those
domains to decide what happened. **Synchronous calls remain reserved for
the moment a Flow node actively takes an action** (calling a Channel's
send action, an Integration's action) — the same distinction
`instagram-service`'s executor already makes between reacting to events
and actively calling the Meta Graph API to send a DM.

## Consequences

- New domains slot into the existing event catalog/registry mechanism
  with zero new plumbing (`04-event-architecture.md`).
- A slow or down Integration/Channel doesn't block Contact Core or other
  flows from processing unrelated events — matches the existing
  reliability posture (`analytics-service` being safely allowed to fall
  behind is the reference example).
- Node *actions* (an explicit "do this now" step in a flow) remain
  synchronous calls through the Channel/Integration Framework contract —
  this ADR does not mean "everything is async"; it means "reacting to what
  happened elsewhere is event-driven, taking an action is a direct call
  through the contract."

## Alternatives considered

- **A synchronous orchestration layer calling into each domain's API
  directly.** Rejected — reintroduces the coupling this codebase has
  already deliberately avoided for automation-service/instagram-service,
  and would make Contact Core a hard runtime dependency for every flow
  trigger.
