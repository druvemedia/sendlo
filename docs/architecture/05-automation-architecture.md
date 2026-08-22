# 05 — Automation / Flow Engine Architecture

## 1. What exists today (verified, not aspirational)

Two services, two responsibilities, connected by an event:

- **`automation-service` owns flow *definitions*.** An `Automation` (a
  comment-keyword trigger) can optionally point at a `Workflow` — a
  versioned, ordered list of `WorkflowStep` rows. Publishing a workflow
  bumps its version, snapshots the compiled steps plus a content hash into
  a `workflow.published` event, and never mutates a published version in
  place.
- **`instagram-service` owns flow *execution*.** It materializes published
  definitions (`WorkflowVersion`) purely from that event — never a live
  call back to automation-service — and runs them via a `WorkflowExecution`/
  `WorkflowExecutionStep` state machine behind a `StepExecutor` protocol
  already defined generically in `shared-lib` (`sendlo_shared.workflow.executor`).

This split — author in one place, execute in another, connected only by an
immutable, versioned, event-published definition — is a genuinely good
precedent and is **reused, not replaced**, by the target design below.

What today's engine does **not** have, confirmed directly in code:

- **No branching.** `WorkflowStep.condition` is a real JSONB column that
  is never read by any code path.
- **No time-based delay/wait**, only `WAIT_FOR_MESSAGE` (pause until an
  inbound event or a timeout).
- **No retry policy on step failure.**
- **No loops, switches, or subflows.**
- **Step types are hardcoded and Instagram-only**: `SEND_DM`,
  `PUBLIC_REPLY`, `HIDE_COMMENT`, `WAIT_FOR_MESSAGE`, `FOLLOW_GATE`, all in
  one shared enum imported by both services.

## 2. Target: a channel-independent Flow Engine

The target design keeps the "definitions vs. runtime" split and the
event-published, versioned-snapshot pattern, and generalizes three things
that are hardcoded today: step types, branching, and channel/integration
coupling.

```mermaid
flowchart TB
    subgraph Definition["Flow Definition (automation-service, generalized)"]
        Trigger["Trigger\n(event, schedule, manual, campaign)"]
        FlowDef["Flow Definition\n(versioned, immutable once published)"]
        NodeDef["Node\n(type + config + input/output schema)"]
    end

    subgraph Runtime["Flow Runtime (generalized from instagram-service's executor)"]
        Exec["Flow Execution\n(one per trigger firing)"]
        StepState["Node Execution\n(status, attempt count, output)"]
        Scheduler["Scheduling / Wait system\n(delay, wait-for-event, cron)"]
    end

    subgraph NodeTypes["Node contract implementations"]
        ChannelNode["Channel action node\n(via Channel Framework)"]
        IntegrationNode["Integration action node\n(via Integration Framework)"]
        ConditionNode["Condition / Branch / Switch"]
        LoopNode["Loop"]
        AINode["AI node\n(via AI Gateway)"]
        SubflowNode["Subflow"]
        HandoffNode["Human handoff"]
    end

    Trigger --> FlowDef --> NodeDef
    FlowDef -->|"flow.published event\n(versioned snapshot + content hash)"| Exec
    Exec --> StepState
    StepState --> NodeTypes
    StepState <--> Scheduler
    NodeTypes -.->|error / retry / timeout| StepState
```

### Node contract

Every node type — regardless of who implements it — satisfies the same
contract, generalizing `sendlo_shared.workflow.executor.StepExecutor`
(which already exists and is already channel-agnostic in its typing, just
not yet in its registered implementations):

```
Node type            e.g. "channel.send_message", "integration.razorpay.create_order"
Input schema          typed, validated against the execution's variable context
Output schema         typed, made available to later nodes as variables
Configuration schema  what the flow author fills in the builder UI
Execution handler      the actual code that runs
Required capability    a Channel or Integration Connection ID this node needs
Retry policy           attempts, backoff
Timeout                 max wall-clock time before treated as failed
Error behavior          fail the branch / fail the flow / route to an error branch
```

The engine core dispatches to a node purely by looking up its type in a
registry — **the core file contains no `if channel == "whatsapp"` or `if
integration == "shopify"` branches**, exactly as `AGENTS.md` §8 requires.
Today's `StepType` enum (`SEND_DM`, `PUBLIC_REPLY`, ...) becomes one
concrete family of `channel.*` node types registered by the Instagram
channel adapter, not special-cased engine logic.

### Control flow node types (new capability, none exist today)

- **Condition / Branch**: evaluates an expression against the execution's
  variable context, routes to one of N branches. This is what
  `WorkflowStep.condition` was reserved for but never wired up — the
  target design should treat that field as superseded, not reused as-is
  (see `decisions/0006-flow-versioning.md` for why a reserved-but-unused
  field shouldn't be assumed to carry forward any implied semantics).
- **Switch**: multi-way branch on a single expression's value.
- **Loop**: iterate over a list variable (e.g. cart line items), bounded
  by a max-iteration safety limit.
- **Delay**: wait a fixed or computed duration before continuing — new;
  today's engine has no time-based wait at all.
- **Wait-for-event**: generalizes `WAIT_FOR_MESSAGE` — pause until a named
  platform event matching a correlation key arrives, or a timeout elapses.
  Implemented via the same Scheduling/Wait system as Delay.
- **Subflow**: invoke another published flow version as a step, with its
  own input/output mapping — enables reuse (e.g. a shared "collect
  address" subflow used by both a restaurant order flow and an e-commerce
  checkout flow).
- **Error branch**: a node's failure routes execution to a designated
  branch instead of failing the whole flow — new; today a step failure
  just marks the execution FAILED.
- **Human handoff**: pause automated execution and flag the conversation
  for a human agent, via Conversation Core / Inbox.

## 3. Flow versioning

Already proven, generalized:

```mermaid
sequenceDiagram
    participant Author as Flow author (API)
    participant FlowDef as automation-service (definitions)
    participant Bus as sendlo.events
    participant Runtime as Flow Runtime

    Author->>FlowDef: Edit flow
    Author->>FlowDef: Publish
    FlowDef->>FlowDef: New version row, content hash,\nprevious version untouched
    FlowDef->>Bus: flow.published (v2, full step snapshot)
    Bus->>Runtime: materialize FlowVersion v2
    Note over Runtime: Execution E1 already running on v1\ncontinues on v1 to completion
    Note over Runtime: New triggers after publish use v2
```

Rules, matching what `WorkflowVersion`/`WorkflowExecution` already
guarantee for Instagram workflows today:

- A published version is immutable. Editing a flow always creates a new
  version; it never mutates a version already in use.
- An in-flight execution is pinned to the version it started on
  (`WorkflowExecution.workflow_version` already does exactly this) —
  editing or even archiving the flow while an execution is mid-run must
  never change that execution's behavior.
- The runtime materializes a version from its published event snapshot,
  never by querying the definition service live — this is what lets the
  Flow Runtime scale/fail independently of the definition service, exactly
  as instagram-service does today.

## 4. AI nodes

An AI node calls the AI Gateway (`01-platform-architecture.md` §3, item
28) — a small, provider-abstracted service for generation/embeddings. It
is a node type like any other: input schema (prompt/context variables),
output schema (generated text/structured result), its own retry/timeout.
The engine core has no AI-specific logic; it's exactly as pluggable as a
channel or integration node. GMB's not-yet-built Phase 3 (AI-drafted
review replies) is a natural first consumer of this gateway, but it is not
being built as part of this task (see `AGENTS.md` §10 — no code changes;
this is placement only).

## 5. Relationship to Channels and Integrations

The Flow Runtime never talks to Meta, Google, Razorpay, or any other
external API directly. It only ever calls through the **Channel
Framework** contract (`06-channel-architecture.md`) or the **Integration
Framework** contract (`07-integration-architecture.md`). This is what
makes "Instagram Lead → find/create Contact → send WhatsApp → send Email →
update a Google Sheet" a single flow definition with five ordinary node
types, none of which the engine core needs to know anything special
about.

## 6. Campaign Engine

A campaign (bulk send to a segment) is modeled as a **flow triggered once
per matched Contact in a segment**, not a separate execution model — reuse
the same versioning, node contract, and Flow Runtime. This lives as a
module inside `automation-service` (see `01-platform-architecture.md`
§3, item 22), adding "segment" as a new trigger type alongside today's
`comment` trigger, not a parallel system.

## 7. Backward compatibility with today's Automation/Workflow model

- `Automation.message_template`/`link` (the legacy single-DM path, used
  when no workflow is attached) keeps working unchanged — the generalized
  engine is additive, not a replacement for existing automations.
- Today's `StepType` enum values become the Instagram channel adapter's
  registered node types under the hood; **no existing automation, workflow,
  or `WorkflowStep` row needs to change** for this generalization to
  happen — the migration is in the engine's extensibility surface, not in
  existing data.
- `workflow.published`/`workflow_step.*`/`workflow.completed` events keep
  their exact current shape and meaning; new `flow.*` events are additive
  (see `04-event-architecture.md` §5).
