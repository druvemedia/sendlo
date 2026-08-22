# ADR 0008 — Tenancy Is Introduced via an Implicit Personal Workspace

**Status**: Accepted (design-stage)

## Context

No `Workspace`/`Organization`/`Tenant` entity exists anywhere in the
codebase today — every table is scoped to a flat `user_id`, and every
existing API, JWT, and client integration assumes exactly that. The
product vision requires strict tenant isolation for everything new
(Contacts, Channels, Integrations, Flows). Introducing tenancy has to
happen without requiring every existing user, every existing row in 10
schemas, and every undocumented external client to be migrated on a
single cutover — that would violate the core compatibility constraint of
this entire task.

## Decision

Introduce `workspaces`/`workspace_members` in the `auth` schema, and
**backfill every existing user an implicit personal workspace where they
are sole owner**, at the same time the tables are introduced. New domains
(Core Platform Service, `integration-service`) are workspace-native from
birth. Existing tables gain `workspace_id` only later, only when a
concrete need arises, added as nullable first (defaulting to the owner's
personal workspace when absent) and only made required once fully
backfilled — full staged plan in `03-data-architecture.md` §4.

## Consequences

- Every existing API call keeps working unchanged on day one of this
  migration — a user's JWT still resolves to exactly one workspace
  automatically (their personal one), the same way it resolves to exactly
  one `user_id` today. No existing client needs to learn about workspaces
  to keep functioning.
- New multi-member functionality (adding a teammate) only becomes
  meaningful once a real product surface for it exists — the data model
  supports it from the start, but nothing forces early adoption.
- The "implicit personal workspace" pattern gives every future
  `workspace_id`-scoped table a safe default from day one, so partial
  rollout (some tables workspace-aware, most not yet) is never in an
  inconsistent state — a table without `workspace_id` simply hasn't needed
  the concept yet, not "broken tenancy."

## Alternatives considered

- **A single big-bang migration**: add `workspace_id` to every existing
  table at once, require it everywhere immediately. Rejected — directly
  violates the "no forced rewrite, no destructive migration, existing
  clients keep working" constraints this entire architecture task was
  scoped under, for a benefit (uniform tenancy everywhere) that isn't
  needed by any concrete product requirement yet.
- **Require workspace creation as a new mandatory signup step.** Rejected
  for the same reason — it would change existing registration behavior
  (`auth-service`'s OTP-first registration flow) for zero immediate
  product benefit; the implicit-workspace backfill achieves the same end
  state without touching the live registration flow at all.
