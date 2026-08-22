# ADR 0005 — Secrets Never Live in a Flow Definition or Reach a Frontend Verbatim

**Status**: Accepted (design-stage; formalizes an existing implicit
practice)

## Context

Existing OAuth-token handling (`instagram-service`, `gmb-service`) already
follows this rule without it being written down: `access_token`/`refresh_token`
columns are `EncryptedString`, never returned in any API response, and
`WorkflowStep.config` references `instagram_account_id`, never a raw
token. As the Integration Framework introduces workspace-owned,
customer-supplied credentials (API keys, OAuth tokens, webhook secrets)
referenced directly from flow definitions, the risk of a credential
leaking into a flow's JSON, an API response, or a log line becomes much
higher — a Flow author is a business user configuring their own
automations, not a developer who understands the platform's internals.

## Decision

- A flow definition never contains a raw credential — only a
  `connection_id`, resolved to credentials at execution time by the
  Integration Framework, inside `integration-service`'s own process
  boundary.
- A `Connection`'s read API returns metadata only (connector type,
  connected-at, status, masked identifiers) — never the underlying secret,
  in any response, ever.
- Credentials are encrypted at rest using the same `EncryptedString`
  primitive already used for OAuth tokens — no new encryption mechanism.
- Logs must never contain a raw credential value — this is already the
  practice for OAuth tokens today and extends unchanged.

## Consequences

- A compromised flow-definition export/import, or a compromised frontend
  session, cannot leak a credential — the worst it can expose is a
  `connection_id`, which is meaningless without execution-time access
  inside `integration-service`.
- Revoking a compromised credential is a single operation on one
  `Connection` row, immediately affecting every flow that references it,
  without touching any flow definition.

## Alternatives considered

- **Store credentials directly on the flow step's config, encrypted
  in-place.** Rejected — this duplicates a credential across every flow
  step that uses it, makes rotation require touching every flow, and
  makes a flow-definition export (e.g. for templating/sharing) an
  accidental credential-exfiltration vector unless every export path
  remembers to strip it. A single `Connection` indirection avoids the
  entire class of mistake.
