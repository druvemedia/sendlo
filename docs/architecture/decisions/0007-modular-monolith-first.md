# ADR 0007 — New Tightly-Coupled Domain Data Starts as One Modular-Monolith Service

**Status**: Accepted (design-stage)

## Context

The platform vision lists Contact, Conversation, Appointment, Order,
Invoice, Product, Cart, Ticket, Subscription, Membership, Booking, Deal,
and custom objects as separate "components." A literal reading could
suggest a microservice per component. But these objects are densely
relationally coupled to each other (an Order references a Contact and
Products; an Invoice references an Order and a Payment; an Appointment
references a Contact and a bookable resource) — the existing
architecture's own success pattern (one schema per service, no
cross-schema FKs) works precisely *because* the 10 existing services are
not this coupled to each other. Splitting this new domain into a dozen
microservices from day one would force plain-UUID, no-FK references
between densely-related tables that genuinely benefit from real
relational integrity — recreating the exact problem schema isolation was
designed to avoid, just at a smaller and less justified scale.

## Decision

Build one new service, Core Platform Service, with one schema (`core`),
internally organized into clearly-bounded modules (Contact, Identity
Resolution, Conversation, Business Objects) using the same
repository/service layering already used throughout this codebase. This
is a deliberate modular monolith for this one domain, not a reversal of
the 10-microservices pattern elsewhere.

## Consequences

- Cross-object queries and referential integrity within Core Platform
  Service work the normal relational way (real FKs within the `core`
  schema), rather than needing application-level joins across service
  boundaries for data that's this interrelated.
- Any one module can still be extracted into its own service later,
  using the module → interface → service path in
  `01-platform-architecture.md` §5, once it develops its own scaling or
  ownership profile — the internal module boundary is designed to make
  that extraction a contract change, not a rewrite.
- This does not change how the 10 existing, already-independent services
  relate to each other or to Core Platform Service — they remain
  separate schemas/services, connected only by events and narrow
  `/internal/*` calls, exactly as today.

## Alternatives considered

- **One microservice per business-object type from the start.** Rejected
  per the Context above — no current scaling/ownership need justifies the
  operational cost, and it would recreate cross-schema-FK-avoidance pain
  for genuinely relational data.
- **Fold Core Platform Service's domain into an existing service** (e.g.
  `automation-service` or `auth-service`). Rejected — Contact/Conversation/Business
  Objects are a genuinely new, large domain with its own data model and
  its own future team ownership; bolting it onto an unrelated existing
  service's schema would blur ownership boundaries that are currently
  clean.
