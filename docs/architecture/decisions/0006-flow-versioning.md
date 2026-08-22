# ADR 0006 — Published Flow Versions Are Immutable; Executions Pin to Their Starting Version

**Status**: Accepted (reaffirms and generalizes an existing pattern)

## Context

`automation-service`/`instagram-service` already implement exactly this
for Instagram workflows: publishing creates a new `WorkflowVersion` row
with a content hash, never mutates a version in place, and
`WorkflowExecution.workflow_version` pins an in-flight execution to the
version it started on. This is proven and should generalize to the
channel-independent Flow Engine unchanged — not be redesigned.

A related, narrower question this ADR also resolves: `WorkflowStep` has a
`condition` JSONB column that was reserved for future branching but is
never read by any code path today. Does the generalized engine repurpose
this field, or supersede it?

## Decision

- Every flow publish creates a new immutable version with a content hash,
  exactly as today.
- An execution is pinned to the version it started on for its entire
  lifetime, even if the flow is edited or a new version published mid-execution.
- The `condition` field's existing, unused shape carries **no assumed
  semantics forward**. The generalized engine's Condition/Branch node type
  is designed fresh against the target contract in
  `05-automation-architecture.md` §2, not built by "finally wiring up"
  the old field — because nothing ever validated what shape that field
  was meant to hold, and building branching logic against unverified,
  never-executed assumptions is a real correctness risk.

## Consequences

- Editing a live flow is always safe for currently-running executions —
  matches user expectation and existing behavior.
- Rolling back a bad flow edit is "publish the previous version's
  content again as a new version" — never an in-place revert, keeping the
  version history append-only and auditable, exactly as today.
- The unused `condition` column can be left alone (harmless dead weight)
  or formally deprecated when the new engine ships — either is fine; it
  must not be silently reinterpreted as if it already meant something.

## Alternatives considered

- **Mutate the current version in place and let running executions see
  live edits.** Rejected — this is not how the existing system works, and
  changing it would be a real behavior change for existing automations,
  not just an internal refactor; it also makes debugging a specific
  customer's flow run non-reproducible.
- **Repurpose `WorkflowStep.condition` for branching immediately.**
  Rejected per the Decision above — an unvalidated, never-executed field
  is not a safe foundation to build correctness-critical branching logic
  on top of.
