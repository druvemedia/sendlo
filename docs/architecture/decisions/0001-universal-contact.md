# ADR 0001 — Universal Contact, Not Per-Channel Contact Types

**Status**: Accepted (design-stage; no code exists yet)

## Context

Today, a person interacting with a business exists only as raw strings on
per-service tables (`recipient_id` on `instagram-service`'s
`MessageDelivery`, denormalized reviewer fields on `gmb-service`'s
`GmbReview`). There is no way to know "is this Instagram commenter the
same person as this GMB reviewer" — and the product vision explicitly
requires cross-channel automation (an Instagram lead triggering a
WhatsApp message, an email, a CRM record) that depends on knowing exactly
that.

## Decision

Introduce one `Contact` entity per person/organization, with channel-specific
identities as child rows (`contact_identity`: channel type + external ID +
metadata) linked to it. **Never** create a parallel per-channel contact
type (`WhatsAppContact`, `InstagramContact`, `GmbReviewer`, etc.).

## Consequences

- A single query answers "what channels can I reach this person on" and
  "does this Contact have a WhatsApp identity" — the operations the
  cross-channel automation vision requires.
- Identity resolution becomes a single, centralized responsibility
  (Contact Core), not duplicated per channel.
- Existing services (`instagram-service`, `gmb-service`) need **no
  schema change** — Contact Core is built by consuming their already-published
  events, not by requiring them to write to a shared table. See
  `08-contact-architecture.md` §5.
- A future merge (discovering two identities belong to one person) is a
  well-defined operation on one entity, not a cross-table reconciliation
  problem.

## Alternatives considered

- **Per-channel contact tables with a cross-reference table linking
  them.** Rejected — this is functionally the same idea with worse
  ergonomics (every query needs a join through the cross-reference table
  instead of one join to `contact_identities`), and it's exactly the shape
  the product vision explicitly says not to build.
- **No unification; let each channel's automation stay siloed.** Rejected
  — this directly contradicts the stated product vision (cross-channel
  automation, universal Contact) and would make the platform's core
  differentiator impossible.
