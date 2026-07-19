# Sendlo Frontend Integration Documentation

Generated directly from the backend source in this repository (`auth-service`, `instagram-service`,
`automation-service`, `webhook-service`, `shared-lib`) — not from a generic product brief. Every claim
in these documents is traceable to a specific file/line in the backend; anything the brief asked for
that isn't implemented is explicitly labeled **"Not implemented in backend."**

This directory is structured for direct publishing to GitBook, Docusaurus, or Mintlify — each numbered
file is one page/section.

## Contents

1. [Overview](00-overview.md) — what Sendlo is, architecture, request flow, microservice-by-microservice
   breakdown, and what the brief asked for that doesn't exist in this backend.
2. [Authentication](01-authentication.md) — every login method, registration state machine, token
   model, refresh rotation/reuse detection, the capability gate, password policy, state diagrams.
3. [API Reference](02-api-reference.md) — every real endpoint across all four services: method, URL,
   auth requirement, request/response shapes, every documented error, rate limits, frontend notes.
4. [Data Models & TypeScript Interfaces](03-data-models-and-types.md) — every response shape and the
   underlying table fields that explain frontend-visible behavior (nullability, uniqueness conflicts,
   optimistic locking), plus the RabbitMQ event shapes.
5. [Frontend Architecture Guide](04-frontend-architecture.md) — recommended folder structure, Zustand
   store boundaries, React Query key/cache/retry strategy, optimistic updates, route-protection
   middleware, silent refresh.
6. [Errors, Real-Time, Pagination & Upload](05-errors-realtime-pagination-uploads.md) — the full error
   catalog and UI mapping, and an explicit accounting of what's **not implemented** (file upload,
   WebSocket/SSE, pagination) so you don't build against assumed contracts.
7. [Event Flow & Sequence Diagrams](06-events-and-sequence-diagrams.md) — every domain event, which
   ones currently have zero consumers, and Mermaid sequence diagrams for every real flow (login,
   registration, OTP, Google sign-in, refresh rotation, Instagram OAuth, the full comment→DM pipeline,
   the capability gate check).
8. [Environment Variables, Best Practices & Checklist](07-env-vars-best-practices-checklist.md) — what
   the frontend actually needs configured, production best practices scoped to this backend's real
   behavior, and a ship-readiness checklist.

## Reading order

- **New to the project?** Read 1 → 2 → 3 in order.
- **Building the API client layer?** Jump to 3 and 4.
- **Building state management/hooks?** Jump to 5.
- **Debugging an error in QA?** Jump to 6.
- **Wiring up diagrams for a design review?** Jump to 7.
- **Pre-launch review?** Jump to 8.
