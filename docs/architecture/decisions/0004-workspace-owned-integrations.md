# ADR 0004 — Integration Connections Are Workspace-Owned

**Status**: Accepted (design-stage)

## Context

The product vision is explicit: "a business/customer connects THEIR OWN
external accounts. Sendlo provides connectors, but does not centrally own
the customer's third-party business accounts." Today's only integration
(`payment-service`'s Razorpay integration) is Sendlo's own platform
billing relationship, not a customer-owned connection — there's no
existing precedent in this codebase for a customer-owned third-party
account, but there's a clear, wrong way to build one: sharing connections
across workspaces, or storing credentials such that one workspace could
ever see another's.

## Decision

Every `Connection` in `integration-service` belongs to exactly one
workspace. There is no platform-shared or cross-workspace connection of
any kind. A `Connection` row's credentials, in the Credential Vault, are
retrievable only in the context of that workspace's own flow executions.

## Consequences

- One business's Razorpay/Shopify/Zoho connection is structurally
  invisible to every other workspace — not just access-controlled, but
  never queryable across the boundary in the first place (the same
  discipline `payment-service`'s webhook/subscription data already
  applies to a single `user_id`, extended to a `workspace_id`).
- A flow definition can be shared/templated across workspaces (a "salon
  appointment flow" template), but its `connection_id` references are
  workspace-specific — copying a flow template to a new workspace requires
  that workspace to create its own connections, never inherits another's.
- This is what makes the multi-tenancy requirement ("one business must
  never access another business's ... Shopify connection, Razorpay
  connection ...") concretely enforceable rather than aspirational.

## Alternatives considered

- **Sendlo-managed shared connections for common providers (e.g. one
  Sendlo-wide Google Sheets app credential, with per-workspace
  authorization tokens).** Not rejected outright — this is a legitimate
  *implementation* detail for OAuth-based connectors (one registered OAuth
  app, many per-workspace access tokens) and doesn't violate this ADR: the
  **app registration** can be Sendlo-owned while the **authorized
  connection/token** remains workspace-owned, exactly like Instagram Login
  today (one Sendlo Meta app, many per-creator `InstagramAccount` tokens).
  The ADR's boundary is about the connection/credential, not the OAuth
  client registration.
