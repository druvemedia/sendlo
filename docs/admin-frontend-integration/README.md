# Sendlo Admin Panel — Frontend Integration Docs

> **2026-12-15, read this first.** Admin *sign-in* in this backend changed from passwords to SMS codes, and this doc set
> describes the new API. The admin panel itself has not changed.
> **Migrated:** Sendlo backend, website and mobile application.
> **Not migrated and explicitly excluded:** Admin panel frontend and separate PHP landing-page CMS.
> The current panel was built for `POST /auth/login`, which answers `410` here (its source was not inspected), so this backend can't be released until
> the panel is updated in a separate, approved task.

Ground-truth reference for building the Admin Panel frontend against `admin-service`. Generated directly
from the backend source (`admin-service`, plus every `/api/v1/internal/*` route it calls in
`auth-service`/`payment-service`, and `analytics-service`'s `/platform-analytics/*`), not from a spec sheet.

This is the **Admin Panel's own** doc set — separate from
[`../frontend-handbook/`](../frontend-handbook/README.md) and [`../frontend-integration/`](../frontend-integration/README.md),
which cover the **creator-facing** app (auth-service/instagram-service/automation-service/webhook-service/
payment-service/analytics-service, for end users). The Admin Panel is a distinct application for internal
platform operators, with its own login, its own JWT trust domain, and its own backend service
(`admin-service`). Don't reuse the creator app's `api/` layer or token storage for this — see
[Chapter 1](01-overview-and-auth.md).

Read [`../ADMIN_BACKEND_AUDIT_REPORT.md`](../ADMIN_BACKEND_AUDIT_REPORT.md) once before starting, including
its revision notice — a backend hardening pass added a real refresh-token flow since the first version of this doc set, and it carries its own non-obvious behaviors (reuse
detection, a bounded post-logout token window, a two-separate-audit-records design for plan mutations)
that should shape how you build the auth layer and the Audit Logs screen.

## Chapters

1. [Overview & Authentication](01-overview-and-auth.md) — what the Admin Panel is, base URLs, the admin
   JWT trust domain, the access+refresh token model, sign-in by code, enrolment, refresh/logout/bootstrap/`me`.
2. [RBAC & Permissions](02-rbac-and-permissions.md) — the 6 roles, 21 permission codes, how to gate routes
   and UI, and the create-admin-then-assign-role flow.
3. [API Reference](03-api-reference.md) — every endpoint, request/response shape, query params, and
   permission required.
4. [Data Models (TypeScript)](04-data-models-typescript.md) — every response shape as a TypeScript
   interface, matching the wire format exactly (`snake_case`, exact nullability).
5. [Screens, Errors & Environment Checklist](05-screens-errors-and-checklist.md) — a suggested screen
   list mapped to endpoints, the shared error envelope, pagination, and a pre-build checklist.
6. [Notifications](06-notifications.md) — the Super Admin notification control plane: template authoring
   + versioning, rules, delivery log + retry, manual campaigns (with the `notifications.send`
   SUPER_ADMIN-only split), dashboard/analytics/provider-health, notification-scoped audit logs, and
   per-user preference/device-token visibility. New chapter — was entirely undocumented before, despite
   being fully implemented.
7. [Account deletion review](07-account-deletion-review.md) — Super Admin queue, detail, approve/reject
   with closed reason codes, pipeline health and step retry (Sendlo V1.1.4; feature flag OFF).

## Non-negotiable rules

1. **Never invent an endpoint, field, or behavior.** If it's not in Chapter 3, it doesn't exist. This
   backend is small and fully enumerated below — there is no "probably also has X" the way a larger REST
   API might.
2. **Match field names and types exactly** as given in Chapter 4 — `snake_case` on the wire, exact
   optionality/nullability. Don't reshape the response inside your `api/` layer beyond unwrapping the
   envelope.
3. **The response envelope is universal**: every endpoint returns
   `{success, message, data, errors, metadata}`. Unwrap it in exactly one place — see Chapter 5.
4. **Do not build UI for anything still listed as out-of-scope** in the audit report's §7 (no permanent
   user ban, no standalone refund-any-payment action, no cross-service audit view, no custom role
   creation) — there is no backend surface for any of it. **User suspend/edit/delete and subscription
   cancel/refund used to be on this list and no longer are** — check §7's own inline corrections before
   assuming anything here is still absent.
5. **If something isn't covered here, stop and ask** — don't guess a contract and move on.
