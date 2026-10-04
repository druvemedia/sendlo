# Sendlo Frontend Integration Handbook

> **Audience**: any frontend engineer building a Sendlo client — Next.js Web Dashboard, Expo React
> Native mobile app, or a future Flutter / native Android / native iOS app. You should be able to build
> the entire product end-to-end from this handbook alone, without asking a backend engineer anything.
>
> **Ground truth policy**: every endpoint, field, status code, and behavior in this handbook is taken
> directly from the Sendlo backend source code (`auth-service`, `instagram-service`,
> `automation-service`, `webhook-service`, `shared-lib`). Nothing is invented. Anywhere the backend does
> not support something a typical SaaS product would have, this handbook says exactly that:
> **"Not implemented in backend."** — see [Chapter 18](18-not-implemented.md) for the full list. Do not
> build against anything marked that way; build the UI shell for it per Chapter 18's placeholder
> strategy instead.
>
> **Scope update (2026-10-03, `main` @ `9ce9b53`).** This handbook started with the four services named
> above. It now also covers, by reference, `payment-service`, `analytics-service`, `usage-service`,
> `notification-service`, `gmb-service`, `review-service` and `whatsapp-service`. Their contracts live in
> [`../frontend-integration/`](../frontend-integration/README.md) chapters 8–14. Start with
> [Chapter 23](23-endpoint-index.md), a generated index of every route, who may call it and where it's
> documented. Production base URL: **`https://api.sendlo.app`** ([Chapter 3](03-environment-setup.md)).
> [Chapter 18](18-not-implemented.md) was rewritten the same day; several "not implemented" claims in
> older revisions (AI, inbox, pagination, realtime, uploads, admin) were wrong.

## Table of Contents

1. [Project Overview](01-project-overview.md)
2. [Frontend Architecture](02-frontend-architecture.md)
3. [Environment Setup](03-environment-setup.md)
4. [Authentication Guide](04-authentication-guide.md)
5. [Complete API Integration Guide](05-api-integration-guide.md)
6. [Complete Screen Flow](06-screen-flows.md)
7. [State Management](07-state-management.md)
8. [API Layer](08-api-layer.md)
9. [TypeScript Models](09-typescript-models.md)
10. [Error Handling](10-error-handling.md)
11. [Loading States](11-loading-states.md)
12. [Forms](12-forms.md)
13. [React Query Guide](13-react-query-guide.md)
14. [Navigation Guide](14-navigation-guide.md)
15. [Mobile Integration (Expo)](15-mobile-integration.md)
16. [Web Integration (Next.js)](16-web-integration.md)
17. [Reusable Components](17-reusable-components.md)
18. [Backend Feature Status: What Exists, What's Partial, What's Missing](18-not-implemented.md)
19. [Development Rules](19-development-rules.md)
20. [Testing Guide](20-testing-guide.md)
21. [Production Checklist](21-production-checklist.md)
22. [Integration Checklist](22-integration-checklist.md)
23. [Endpoint Index (generated)](23-endpoint-index.md)

## How to use this handbook

- **Starting a new client from scratch?** Read 1 → 2 → 3 → 4 → 5 in order, then implement Chapter 8's
  API layer verbatim before writing a single screen.
- **Building the Expo app specifically?** Read 15 alongside 4–9, then 6 for screen-by-screen behavior, then 23 and the integration chapters 12–14 for WhatsApp, Review Collector and GMB.
- **Building the Next.js dashboard specifically?** Read 16 alongside 4–9, then 6.
- **Onboarding a new engineer?** 1, 2, 19.
- **QA / release manager?** 20, 21, 22.

## What Sendlo is, in one paragraph

Sendlo is an Instagram comment-to-DM automation platform. A creator connects their Instagram
Professional account and defines rules such as *"if someone comments the word `link` on my post, DM
them this message and URL."* Everything downstream of "comment arrives on Instagram" is handled
entirely by the backend (webhook receipt → keyword match → DM send) — the frontend's job is: get the
creator authenticated, get their Instagram account connected, and let them manage automation rules.
Around that core, the product now also has billing, analytics, notifications, a WhatsApp inbox, Google
Business Profile review/post automation, and a Review Collector (QR-driven customer reviews). See
Chapter 18 §18.0 for the current status of every capability and Chapter 23 for every route.
