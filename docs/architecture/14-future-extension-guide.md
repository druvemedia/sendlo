# 14 — Future Extension Guide

Practical checklists for the most common kinds of future change, each
cross-referencing the doc that defines the underlying contract. If a
change doesn't fit one of these shapes, stop and write a new ADR before
proceeding (see `decisions/README.md`).

## Adding a new Channel (e.g. WhatsApp)

Per `06-channel-architecture.md`:

1. New service, standard skeleton (`app_factory.create_app()`, own schema,
   own Alembic history, own Dockerfile + worker containers).
2. Implement the Channel Framework contract: connect/OAuth, send actions,
   inbound ingestion, identity-resolution hook, capability declaration.
3. Inbound ingestion follows `webhook-service`'s exact pattern if the
   provider pushes (signature verification on the raw body → durable
   outbox row → separate worker → typed event), or `gmb-service`'s polling
   pattern if it doesn't.
4. Register new events in your own `<channel>.*` namespace
   (`04-event-architecture.md` §5) — never repurpose another channel's
   event names.
5. Register your send actions as Flow node types
   (`05-automation-architecture.md` §2) — the Flow Engine core needs zero
   changes to call them.
6. New Nginx location block for your public routes only.
7. **Do not** touch Contact Core, the Flow Engine core, the Integration
   Framework, or any other channel's code. If you find yourself needing
   to, the contract is missing something — fix the contract, not the
   boundary.

## Adding a new Integration connector (e.g. a CRM, an ERP, a custom API)

Per `07-integration-architecture.md`:

1. Register a new connector type in `integration-service`'s Connector
   Registry: identity, auth mechanism, connection-setup schema, triggers,
   actions, input/output schemas, rate limits, error mapping.
2. Credentials go in the Credential Vault (`EncryptedString`), scoped to a
   `Connection` row owned by exactly one workspace. Never embed credentials
   in a flow definition; flows reference the `connection_id` only.
3. If the provider has webhooks, reuse the outbox pattern
   (`04-event-architecture.md` §7) exactly — durable row, separate worker,
   typed `integration.*` event.
4. Register the connector's actions as Flow node types, same as a channel.
5. If no purpose-built connector exists yet for a given provider, the
   `custom_rest` connector type already covers it — don't build a
   one-off before checking whether the generic REST connector suffices.

## Adding a new Business Object type (e.g. Membership, Deal)

Per `03-data-architecture.md` §2:

1. Start as a new `object_type` value in the generic `business_objects`
   table, with your type-specific shape in the `data` JSONB column — no
   migration needed for a genuinely new object type.
2. Only graduate to a dedicated table/columns once real write volume or a
   real need for DB-level referential integrity justifies it (the same bar
   `usage-service`'s metric registry and `payment-service`'s `Plan.limits`/
   `features` JSONB columns already apply) — this is an additive migration
   when the time comes, never a prerequisite to ship the object type at
   all.
3. Link the object to a Contact via `contact_id`, and to other objects via
   `business_object_relations` — never a new ad hoc FK-less string column
   for "the other thing this relates to."
4. If your object type needs a Flow trigger ("Order placed", "Appointment
   completed"), add `<object>.*` events per `04-event-architecture.md` §5.

## Adding a new Flow node type (condition, action, AI, etc.)

Per `05-automation-architecture.md` §2:

1. Define input schema, output schema, configuration schema.
2. Implement the execution handler behind the generalized `StepExecutor`
   contract (`sendlo_shared.workflow.executor`) — the same interface
   `instagram-service`'s executors already implement.
3. Declare retry policy, timeout, and error behavior explicitly — don't
   silently inherit defaults meant for a different node type.
4. Register the node type; the engine core dispatches by type lookup, no
   new `if` branch in shared engine code.
5. If the node calls a Channel or Integration, it does so only through
   those frameworks' contracts — never a direct provider SDK call from
   inside the Flow Engine.

## Introducing workspace-scoping to an existing table

Per `03-data-architecture.md` §4 and `09-security-tenancy.md` §5:

1. Confirm there's a concrete product need (not "it would be more
   consistent") — e.g. a business wants a teammate, or per-workspace
   rather than per-creator channel ownership.
2. Add `workspace_id` as **nullable**. Application code treats `NULL` as
   "the owner's personal workspace."
3. Backfill existing rows from the implicit personal-workspace mapping
   created in Stage 1 of the tenancy rollout.
4. Only make the column required once every row is backfilled and every
   write path supplies it — and only if there's a reason to require it
   (e.g. enforcing at the DB level that a resource can never be
   ownerless), not by default.

## Adding a new event

Per `04-event-architecture.md` §6:

1. New optional field on an existing event → no version bump.
2. New required field or changed meaning → bump `event_version`, keep the
   old shape's consumers working until they're migrated.
3. Never remove or repurpose an existing event name — check every
   consumer (grep `app/workers/` across every service, and admin-service's
   `/internal/*` proxying) before assuming nothing depends on it.
4. If the event represents a state change with reporting/commercial
   significance, carry the relevant facts in the event payload itself
   (like `subscription.*`'s billing-fact snapshot), not just a
   soon-to-be-stale reference ID.

## Before any of the above: the compatibility check

Write down, before implementing (`13-compatibility-rules.md` §1):
what exists today, what stays unchanged, what's extended, what's new, what
could break, how backward compatibility is preserved, and whether it's
rollback-able. If the honest answer to "could this break an existing
client" is anything other than "no," stop and get explicit sign-off before
proceeding — don't implement first and explain after.
