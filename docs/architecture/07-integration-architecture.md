# 07 — Integration Architecture

## 1. Current state: no integration framework exists

Every external provider integration today is bespoke, single-purpose code
living inside the one service that needs it: `payment-service`'s
`RazorpayProvider` is a concrete class with no interface, injected
directly into `SubscriptionService`/`CheckoutService`; Razorpay's own ID
formats (`pay_xxx`, `sub_xxx`, `order_xxx`) and webhook event-type strings
are hardcoded into domain models and the outbox worker's dispatch table.
This is explicitly flagged as a known gap in the codebase's own audit doc
(`docs/PAYMENT_SERVICE_V2_AUDIT.md` §12) — "recommended before a second
provider is actually scheduled," not urgent with one provider in
production. There is no generic connector concept anywhere else in the
codebase either.

## 2. Target: `integration-service` and the connector contract

A new, narrowly-scoped microservice (`01-platform-architecture.md` §3,
items 18-20), because integrations have a genuinely independent
scaling/failure/security profile from every other domain: they hold
customer-owned third-party credentials, make outbound calls to arbitrary
external systems, and must never let one workspace's broken integration
affect another's.

```mermaid
flowchart TB
    subgraph IntegrationSvc["integration-service"]
        Registry["Connector Registry\n(Razorpay, Stripe, Shopify, Zoho,\nGoogle Sheets, Custom REST, ...)"]
        Conn["Connection\n(workspace-owned instance of a connector)"]
        Vault["Credential Vault\n(encrypted at rest, never returned\nto a frontend or serialized into a flow)"]
        TriggerExec["Trigger execution\n(polls or receives connector webhooks)"]
        ActionExec["Action execution\n(called by the Flow Runtime)"]
    end

    Flow["Flow Runtime"] -->|"execute action(connection_id, params)"| ActionExec
    ActionExec --> Conn --> Vault
    Conn --> External["External API\n(Razorpay, Shopify, custom REST, ...)"]
    TriggerExec -->|"integration.* events"| Bus[[sendlo.events]]
    External -->|webhook, where applicable| TriggerExec
```

### Connector contract

Same shape as a Channel or a Flow node — a registered implementation, not
a special case in the engine:

```
Identity              connector type (razorpay, shopify, custom_rest, ...)
Authentication         API key, OAuth, custom headers — connector-specific
Connection setup       what a workspace fills in to create a Connection
Credentials             stored in the Vault, referenced by Connection ID only
Triggers                events the connector can raise (webhook or poll)
Actions                  operations a Flow can call
Input/output schema     typed, like a Flow node
Webhooks                verification mechanism, if the provider has one
Rate limits              connector-declared, enforced per Connection
Errors                   typed, mapped to the Flow's error-branch mechanism
```

**"The business owns the external account. Sendlo owns the connector
definition."** A `Connection` row is workspace-scoped, holds encrypted
credentials in the Vault, and is never shared across workspaces:

```mermaid
flowchart LR
    subgraph WSA["Workspace A"]
        A1["Razorpay Connection A"]
        A2["Shopify Connection A"]
        A3["Zoho Connection A"]
    end
    subgraph WSB["Workspace B"]
        B1["Razorpay Connection B"]
        B2["Shopify Connection B"]
    end
    A1 -.->|isolated, never visible to| WSB
    B1 -.->|isolated, never visible to| WSA
```

## 3. Credential isolation (the hard rule)

- **Flows reference a Connection by ID, never by embedding credentials.**
  A flow definition's JSON never contains an API key, OAuth token, or
  webhook secret — it contains a `connection_id` that the Flow Runtime
  resolves at execution time, exactly analogous to how a Flow node
  references a Channel by the platform's own internal account ID today,
  never by embedding a Meta/Google access token in the workflow step
  config (already true of `instagram-service`'s `WorkflowStep.config`,
  which references `instagram_account_id`, never a raw token).
- **Credentials are never returned to a frontend verbatim.** A Connection's
  read API returns metadata (connector type, connected-at, status,
  masked identifiers) — never the underlying secret, matching the existing
  pattern of `instagram-service`/`gmb-service` never exposing
  `access_token` in any API response today (confirmed: `EncryptedString`
  columns are write-only from the API's perspective).
- **Encryption at rest reuses `sendlo_shared.security.encryption.EncryptedString`**
  (Fernet-based), the same primitive `instagram-service` and `gmb-service`
  already use for OAuth tokens — no new encryption mechanism needed.
- See `decisions/0005-credential-isolation.md` and
  `09-security-tenancy.md` §"Secrets".

## 4. Custom / arbitrary integrations

A `custom_rest` connector type is a first-class connector, not a
workaround, because the platform must support integrations Sendlo never
specifically wrote:

- Connection setup: base URL, auth mechanism (API key header, bearer
  token, basic auth, or OAuth via a generic authorization-code flow),
  custom headers, custom request-body templates.
- Actions: a generic "HTTP request" action with a response-mapping step
  (JSONPath-style extraction into the Flow's variable context) — a Flow
  author declares what part of the response becomes a usable variable.
- Triggers: a generic inbound webhook endpoint per Connection, with
  provider-agnostic signature verification (HMAC with a configurable
  header/algorithm, since not every custom system uses Meta/Razorpay's
  exact scheme) — reusing the same outbox pattern
  (`04-event-architecture.md` §7) so a slow-to-process custom webhook
  never risks losing an event.

This is what makes "the architecture must not depend on a hardcoded list
of integrations" true in practice: `custom_rest` is not a fallback bolted
on later, it's one of the connector types from the start, held to the
exact same contract as Razorpay or Shopify.

## 5. Payment as a special case of Integration — and why it isn't merged in

`payment-service` handles Sendlo's **own platform billing** (charging a
business for their Sendlo subscription) — this is fundamentally different
from a business's **own payment gateway connection** (a restaurant taking
a customer's payment for an order via the business's own Razorpay/Stripe
account). The first stays exactly where it is, unchanged, forever tied to
platform billing. The second is a `Connection` in `integration-service`
like any other connector.

The one piece of technical debt this decision creates a strong incentive
to finally resolve: extracting a `PaymentProvider` interface out of
`payment-service`'s concrete `RazorpayProvider` becomes genuinely useful
groundwork, since `integration-service`'s payment-gateway connectors
(Razorpay/Stripe/Cashfree/PayU as customer-owned connections) can share
that interface shape even though they live in a different service and
serve a different purpose. This is not required before `integration-service`
can be built — it's a recommended follow-on once both exist, not a
blocker.

## 6. Backward compatibility

- Nothing about `payment-service`'s existing behavior changes. Its
  Razorpay coupling remains exactly as it is today; introducing
  `integration-service` does not require touching `payment-service`'s
  code, schema, or API at all.
- Existing automations/workflows are entirely unaffected — they don't
  reference connections and never will need to.
- `integration-service` is purely additive: a new service, a new schema, no
  changes to any existing service's contract.
