# 1. Project Overview

## 1.1 What Sendlo is

Sendlo automates Instagram engagement: a creator sets up a rule like *"if a comment on my post
contains the word `link`, send that commenter a DM with this message and URL."* Sendlo watches for
matching comments via Meta's webhook platform, evaluates the creator's rules, and sends the DM — fully
automatically, with no human in the loop after the rule is configured.

From a frontend engineer's perspective, the whole product surface is three things:

1. **Get the user authenticated** (email/phone + password, or Google).
2. **Get the user's Instagram account connected** (OAuth against Meta).
3. **Let the user manage automation rules** (create/edit/delete keyword → DM rules).

Everything else — receiving the webhook, matching the comment, sending the DM — happens entirely
backend-side, asynchronously, with nothing for the frontend to call or poll in real time (see
[§9 of the previous integration guide / Chapter 5](05-api-integration-guide.md) for what *is*
pollable).

## 1.2 System architecture

Sendlo's backend is four independently deployable services plus one shared library. There is
**no API gateway** — your app talks to each service's own base URL directly.

```mermaid
flowchart TB
    subgraph Clients
        Web["Next.js Web Dashboard"]
        Mobile["Expo React Native App"]
        Future["Future: Flutter / Native iOS / Native Android"]
    end

    Web -->|HTTPS + Bearer JWT| Auth
    Web -->|HTTPS + Bearer JWT| IG
    Web -->|HTTPS + Bearer JWT| Automation
    Mobile -->|HTTPS + Bearer JWT| Auth
    Mobile -->|HTTPS + Bearer JWT| IG
    Mobile -->|HTTPS + Bearer JWT| Automation
    Future -.-> Auth
    Future -.-> IG
    Future -.-> Automation

    subgraph Backend["Sendlo Backend (4 microservices)"]
        Auth["auth-service\n:8015 /api/v1/auth/*"]
        IG["instagram-service\n:8016 /api/v1/*"]
        Automation["automation-service\n:8017 /api/v1/automation/*"]
        Webhook["webhook-service\n:8018 (Meta-only, never called by frontend)"]
    end

    Auth --> DB[(PostgreSQL\nauth schema)]
    IG --> DB2[(PostgreSQL\ninstagram schema)]
    Automation --> DB3[(PostgreSQL\nautomation schema)]
    Webhook --> DB4[(PostgreSQL\nwebhook schema)]

    IG <-->|OAuth + Graph API| Meta["Meta / Instagram Graph API"]
    Webhook -->|inbound webhook| Meta

    Automation <-.->|RabbitMQ, backend-internal only| IG
    Webhook -.->|RabbitMQ, backend-internal only| Automation
```

| Service | Base URL (dev) | Frontend calls it? |
|---|---|---|
| `auth-service` | `http://localhost:8015/api/v1` | **Yes** — all authentication |
| `instagram-service` | `http://localhost:8016/api/v1` | **Yes** — OAuth connect + status + accounts |
| `automation-service` | `http://localhost:8017/api/v1` | **Yes** — automation CRUD |
| `webhook-service` | `http://localhost:8018/api/v1` | **No** — Meta-to-backend only, never call this from a client app |

## 1.3 Authentication model

- **Bearer JWT only.** No cookies, no server-side sessions. Every authenticated request sends
  `Authorization: Bearer <access_token>`.
- **Two tokens**: a short-lived **access token** (15 minutes by default) and a long-lived, single-use,
  **rotating refresh token** (30 days by default). Full detail in [Chapter 4](04-authentication-guide.md).
- **One account type.** There is no admin/staff/creator role distinction anywhere in the system — every
  authenticated user is the same kind of principal. There is no "role" field to branch UI on.
- **A capability gate**, not a subscription/plan gate, controls access to automation features: the
  account must have a verified email, a verified phone, a password or linked Google account, and (by
  default) a connected Instagram account. This is enforced server-side on every automation-service
  request and must be mirrored in your onboarding UI — see [Chapter 4 §Capability Gates](04-authentication-guide.md#capability-gates).

## 1.4 Request lifecycle

```mermaid
sequenceDiagram
    participant App as Frontend App
    participant API as Sendlo service (any of the 3)
    App->>App: ensureFreshAccessToken() — proactive silent refresh if expiring
    App->>API: HTTPS request, Authorization: Bearer <access_token>, X-Request-ID (optional)
    API->>API: decode + verify JWT (shared secret across all services)
    API->>API: run business logic / capability checks
    API-->>App: {success, message, data, errors, metadata} + X-Request-ID echoed
    App->>App: unwrap `data`, or map `errors` to UI
```

Every response — success or failure, from every service — has the **exact same envelope shape**:

```json
{
  "success": true,
  "message": "Success",
  "data": { "...": "..." },
  "errors": [],
  "metadata": null
}
```

Your API layer should have exactly one place that unwraps this envelope (see
[Chapter 8](08-api-layer.md)) — never let raw envelope-shaped JSON leak into component code.

## 1.5 API communication rules every client must follow

- All request/response bodies are `application/json`. **No endpoint anywhere accepts
  `multipart/form-data`** — there is no file upload capability in this backend (see
  [Chapter 18](18-not-implemented.md)).
- Every response carries an `X-Request-ID` header — capture it into your error/telemetry reporting; it
  is the single most useful piece of information when asking backend engineers to trace a request
  (though per this handbook's mandate, you should rarely need to).
- There is **no pagination** on any list endpoint today — every list returns its full result set in one
  response. Don't build cursor/offset pagination or infinite scroll against these lists (see
  [Chapter 5](05-api-integration-guide.md)).
- There is **no WebSocket/SSE channel** — the only thing worth polling is Instagram connection status
  right after an OAuth round trip (see [Chapter 5](05-api-integration-guide.md) and
  [Chapter 13](13-react-query-guide.md)).

## 1.6 Service responsibilities (frontend-relevant summary)

| Service | What it owns, from your app's point of view |
|---|---|
| `auth-service` | Registration (OTP-first, dual-identifier), login (password/Google), tokens, sessions, password/email/phone change, profile (`GET /me`) |
| `instagram-service` | Instagram OAuth connect flow, connection status, list/disconnect connected accounts |
| `automation-service` | Full CRUD on automation rules (keyword → DM), gated behind the capability check |
| `webhook-service` | Nothing you call. Exists purely to receive Meta's webhooks and feed the backend's internal pipeline. |

## 1.7 What does NOT exist yet (read this before designing screens)

No creator profile beyond name/email/phone, no media/content upload, no chat/DM-inbox reading, no
billing/subscription, no notifications feed, no analytics dashboard data, no admin/role system, no
outbound webhooks for third parties, no team/workspace concept. See
[Chapter 18](18-not-implemented.md) for the full list and how to handle each in your UI (never delete a
component for a missing feature — disable and label it, per that chapter's rules).
