# Super Admin Control Plane — Full Audit & Implementation Plan

> **Status: APPROVED 2026-08-17 — GATE 4 IN PROGRESS.** See Part I for the approval record and binding
> implementation guardrails. Parts A–C remain the Gate 1 audit; Parts D, G, H, I record three rounds of
> stakeholder review, all resolved.
>
> **This is the single authoritative planning document for the Super Admin project.**
> [`FREE_PLAN_IMPLEMENTATION_PLAN.md`](FREE_PLAN_IMPLEMENTATION_PLAN.md) is superseded by this document
> (its audit content is incorporated by reference in §A8; its open decisions are resolved in Part D and
> Part H below) — do not treat that file as carrying any still-open decision. This document has been
> through two rounds of stakeholder review; **Part D** records the first round's resolutions and **Part H**
> records the second round's refinements. Read Part H alongside Parts A–G, not as a replacement for them.

---

## 0. Headline finding — read this first

**The Admin Control Plane is not a green-field build. A prior project already built most of it, and it
is live, not just planned.** `admin-service` today exposes **46 real API routes across 11 route groups**,
backed by a DB-driven RBAC system (6 roles, 18 permission codes), its own admin authentication/session
system fully isolated from creator auth, a synchronous audit log with success/failure tracking, and
working plan/feature/subscription/entitlement-override lifecycles. Two existing docs
(`docs/ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md`, `docs/ADMIN_BACKEND_AUDIT_REPORT.md`) describe this
prior work and were independently verified against the live code for this audit — they are unusually
accurate (one real bug found, §4 below).

What this audit adds on top of that prior work:

1. A **verified, current, code-grounded classification** of every capability the new spec (this task)
   asks for — EXISTS / PARTIALLY EXISTS / MISSING / BROKEN / NEEDS EXTENSION — checked directly against
   source, not against docs.
2. Explicit identification of the **structural gaps**: automation-service and instagram-service have
   **zero** admin-service integration today (no client, no internal routes, no admin auth dependency) —
   this is the single biggest gap relative to the requested scope. A dedicated **notification system does
   not exist anywhere** in the codebase — only synchronous, untemplated, untracked OTP/security email+SMS
   inside auth-service.
3. Folding in the **already-completed, still-unapproved Free Plan audit**
   (`docs/FREE_PLAN_IMPLEMENTATION_PLAN.md`, untracked in git) as this plan's Free Plan section, rather
   than re-deriving it — its findings were independently re-verified against current code during this
   audit and hold up.
4. A phased Gate 4–9 plan that **extends** the existing architecture (same RBAC table, same audit table,
   same `/internal` + `ADMIN_SERVICE_CREDENTIAL` pattern, same `/api/v1/admin/*` namespace) rather than
   introducing a second admin system alongside it.

**No frontend codebase exists anywhere in this repository.** This is a backend-only repo; `docs/admin-frontend-integration/*` and `docs/ADMIN_FRONTEND_KICKOFF_PROMPT.md` are specifications written for a
separate frontend repository/team, not descriptions of code present here. Frontend work in this plan is
therefore scoped as "backend API readiness for a frontend to consume," not "build the frontend."

---

## PART A — GATE 1: CURRENT STATE AUDIT

### A1. Current architecture

Nine backend services, one shared library, one shared physical PostgreSQL instance with **schema-per-service** isolation (`auth`, `instagram`, `automation`, `webhook`, `payment`, `analytics`, `admin`, `usage` — 8 schemas, `infra/postgres/init-schemas.sql`), one Redis instance, one RabbitMQ instance (topic exchange `sendlo.events`, dead-letter exchange `sendlo.dlx`), Nginx as the single public ingress.

| Service | Schema | Responsibility | Admin-service integration |
|---|---|---|---|
| `auth-service` | `auth` | users, sessions, JWT, OTP, password/email/phone security | **Yes** — `/internal/users/*`, `/internal/otp/*`, `AuthServiceClient` |
| `payment-service` | `payment` | plans, features, subscriptions, payments, entitlement overrides, Razorpay billing | **Yes** — `/internal/plans/*`, `/internal/features/*`, `/internal/subscriptions/*`, `/internal/payments`, `PaymentServiceClient` |
| `usage-service` | `usage` | usage ledger, per-user/platform consumption reporting | **Yes** — `/internal/usage/*`, `UsageServiceClient` |
| `analytics-service` | `analytics` | event aggregation, creator + platform-wide analytics | **Yes** — `/platform-analytics/*` (network-gated, no own auth), `AnalyticsServiceClient` |
| `automation-service` | `automation` | automation/workflow authoring, keyword matching | **No** — zero admin routes, zero internal auth, no client |
| `instagram-service` | `instagram` | Meta OAuth, Graph API, DM/workflow execution | **No** — zero admin routes, zero internal auth, no client |
| `webhook-service` | `webhook` | inbound Meta webhook verification/ingestion only | N/A — not an admin-relevant domain owner |
| `admin-service` | `admin` | admin identity, RBAC, audit, cross-service admin orchestration | *is* the control plane |
| `shared-lib` | — | config, DB, Redis, RabbitMQ/event-bus, JWT, admin-service-credential auth, logging, app factory | shared by all |

Event flow is RabbitMQ-based (`sendlo.events` topic exchange, ~35 typed Pydantic events in
`shared-lib/sendlo_shared/event_bus/events.py`), with an **outbox pattern** (at-least-once, not
exactly-once) independently implemented in `webhook-service` and `payment-service` for their inbound
webhook events, and direct-publish-with-broker-confirm everywhere else. No generic outbox module exists in
shared-lib — each service that needs it builds its own table + worker on the same pattern.

Full route table for Nginx confirms **`/api/v1/admin` is already publicly routed** to admin-service today
(`infra/nginx/conf.d/sendlo.conf:247-249`), gated by admin-service's own JWT/RBAC — not a future step.
`/api/v1/platform-analytics/*` and every service's `/api/v1/internal/*` are deliberately **not** in the
public route table (network-position-gated only).

### A2. Current Admin / A3. Current SUPER_ADMIN capabilities

There is no separate "Admin vs Super Admin capability set" baked into route design — every route is gated
by a **permission code**, and role→permission grants (not the route code) determine who can do what. See
the full permission matrix in A4. In practice, `SUPER_ADMIN` holds all 18 codes implicitly; `ADMIN` holds
16 of 18 (missing only `admins.manage`/`roles.manage`); `SUPPORT`/`OPERATIONS` hold 8; `FINANCE` holds 6;
`ANALYST` holds 3.

Full existing capability inventory (route-verified):

| Domain | Capability | Status |
|---|---|---|
| Dashboard | 6 KPI/overview routes, thin passthrough to analytics-service | EXISTS |
| Users | search/filter/list, detail, edit (name/phone), suspend/reactivate, soft-delete/restore, entitlement-override CRUD | EXISTS |
| Users | **hard delete** | MISSING |
| Plans | create, update, duplicate, archive, restore, **hard delete** (409-protected by reference count) | EXISTS |
| Free Plan | dedicated identity/protection/propagation | MISSING (see A8) |
| Features | create, edit, activate/deprecate (no hard delete, by design) | EXISTS |
| Subscriptions | list, entitlement overrides (2 equivalent paths), manual/enterprise assign, cancel+optional-refund | EXISTS |
| Subscriptions | **hard delete** | MISSING |
| Enterprise | real hidden `Plan` row (`slug=enterprise`), reachable only via admin-assign, per-deal overrides | EXISTS |
| Payments | list (read-only) | PARTIALLY EXISTS (no standalone refund-by-ID action) |
| Revenue | — | MISSING (no dedicated MRR/ARR/refund-rate rollup route; raw ingredients exist in payment-service + analytics-service) |
| Usage | platform aggregate + per-user (4 of 9 tracked metrics have any summary route; no "top users"/"near limit" route) | PARTIALLY EXISTS |
| Automations | — | MISSING (no client, no route, no internal auth in automation-service at all) |
| Instagram | — | MISSING (no client, no route, no internal auth in instagram-service at all) |
| Notifications | — | MISSING (no notification system exists anywhere to administer) |
| Admin management | create, activate/deactivate, force-password-reset, role assign/revoke, last-SUPER_ADMIN guard | EXISTS |
| RBAC | roles/permissions catalog (`GET /roles`), DB-backed, no dynamic role creation (by design) | EXISTS |
| Audit logs | own trail (24 action types), `GET /audit-logs`, no cross-service join | EXISTS, narrower than "audit log" in the new spec (see A5) |
| System health | per-service DB/Redis check only | PARTIALLY EXISTS |
| Queues (RabbitMQ) | — | MISSING |
| Redis (ops view) | — | MISSING |
| Database health (ops view) | — | MISSING |
| Alerts | — | MISSING |
| Global search | — | MISSING (only a per-resource `?search=` on `GET /users`) |
| Settings | — | MISSING |
| Feature flags (deploy-level) | — | MISSING — and see A-note below on terminology |

**Terminology note carried forward from the frontend audit**: the existing "Feature catalog"
(`/features/*`) is **plan/entitlement feature metadata** ("can this user access X"), not a **release
feature-flag system** ("is this product functionality currently on right now"). The new spec's §29
explicitly asks to keep these separate — they already are, structurally, but no release-flag system exists
at all yet (see Gate-2 §29 below).

### A4. Existing RBAC

DB-backed, five tables in schema `admin` (`admin_users`, `admin_roles`, `permissions`,
`role_permissions`, `admin_user_roles`). 6 fixed roles (`SUPER_ADMIN`, `ADMIN`, `SUPPORT`, `ANALYST`,
`FINANCE`, `OPERATIONS`), 18 fixed permission codes, no dynamic role creation/editing endpoint (by
design — roles are a closed set, permission *codes* are additively extensible via migration).
`SUPER_ADMIN` is special-cased in `RbacService.get_effective_permissions` to hold every current
permission code implicitly — no explicit grant rows, so it silently gains any newly-seeded code.
Authorization is a route dependency (`require_permission(code)`), resolved from the verified JWT's
`admin_id` — never from a request body. No IDOR pattern found: target-resource IDs in bodies (e.g.
`admin-assign`'s `user_id`) are legitimate action targets, not authorization claims.

**Verified doc bug**: `docs/ADMIN_BACKEND_AUDIT_REPORT.md` and `docs/admin-frontend-integration/02-rbac-and-permissions.md` both state `subscriptions.write` is SUPER_ADMIN-only. It is not — migration
`c3d8f2a591b7_subscriptions_write_permission.py` grants it to `ADMIN`, confirmed by the project's own
pinned test (`tests/test_rbac_permission_matrix.py`). Practical effect: `ADMIN` (not just `SUPER_ADMIN`)
can today set entitlement overrides, manually assign plans, and cancel+refund subscriptions. **This is a
documentation bug, not a code bug** — flagging it here so this plan doesn't propagate the same error, and
recommending the two docs get a one-line correction as part of Gate 2 documentation work.

Full permission catalog: `dashboard.read`, `users.{read,update,suspend,delete,restore}`,
`plans.{read,write,delete}`, `subscriptions.{read,write}`, `payments.read`, `audit_logs.read`,
`admins.manage`, `roles.manage`, `usage.read`, `features.{read,write}`.

**Gaps relative to the new spec's requested permission surface** (net-new resources need net-new codes,
following the exact same migration pattern as `c3d8f2a591b7`/`e6a2c9f3d817`):
`automations.read`/`automations.write`, `instagram.read`, `notifications.{read,write}`,
`system.read`, `settings.{read,write}`, `feature_flags.{read,write}`, `revenue.read`, `search.read`
(or reuse the resource-specific `.read` codes for global search — see Gate-2 §27), plus the Free-Plan-specific `plans.free.write` already scoped in the Free Plan sub-plan (A8).

### A5. Existing audit system

`admin.admin_audit_log` — synchronous, in-request, **committed immediately** (not just flushed) so a
failure-path entry survives the caller's own transaction rollback. 24 action types across every
`*AdminService`, uniform success/failure tracking (`payload.success: true/false` + `payload.error` on
failure) — **the spec's explicit requirement "never record a failed operation as success" is already
met**, verified in code, not just claimed. Read-only routes are deliberately not audited (documented
convention). `target_id` is a **plain string column, not a foreign key** — this is a quiet but important
existing property: a hard-deleted user's audit trail is not at risk of cascade-deletion, because nothing
in the audit table FKs to the users table at all (auth-service owns that table in a different schema
anyway).

**Two real gaps**, both flagged as MEDIUM severity in Gate 2 §21/§35:
- **No PII/secret redaction layer.** `payload` stores raw request bodies/responses as plaintext JSONB.
  No secret leakage observed today only because each call site happens to hand-pick safe fields (e.g.
  `admin.create`'s payload is `{email, name}`, never a password) — there is no systematic guard preventing
  a future call site from logging something sensitive.
- **No retention/pruning policy.** Table grows unbounded; no TTL, cron, or archival job exists anywhere.

**Scope gap relative to the new spec**: today's audit log is admin-service's own action trail only. It
has no cross-service audit join — a plan edit's audit entry and payment-service's own separate audit log
for the same action (correlated only by a shared `action_id` embedded in both payloads) are never surfaced
together in one view. The spec's Global Search §27 explicitly wants audit logs searchable alongside other
resources — this requires either a read-time join by `action_id`/`target_id` or continuing to treat each
service's audit log as authoritative for its own domain and admin-service's as the index. Recommendation
in Gate 2 §21/§27.

### A6. Existing user lifecycle

Auth-service owns `auth.users`. State: `is_active` (ACTIVE/SUSPENDED) × `deleted_at` (soft-delete).
State machine: ACTIVE↔SUSPENDED; ACTIVE/SUSPENDED→DELETED (soft); DELETED→ACTIVE via restore only (never
straight to SUSPENDED — enforced with a `409`). **No hard-delete anywhere** — `UserRepository.soft_delete`
only ever sets `deleted_at`; no `DELETE FROM users` exists in the codebase. Sessions: Postgres-backed
(`auth.sessions` doubles as the refresh-token store, rotated in place so the JWT `sid` claim survives
rotation), revoked on suspend/delete via admin-service's client call. Known, documented, accepted gap: an
already-issued short-lived (15 min default) access token stays valid until its own expiry even after
suspension — no per-request DB check to close that window instantly.

**No event is published when admin-service suspends/soft-deletes/restores a user today** — verified
absence in `admin_user_service.py`. This matters directly for the requested hard-delete workflow (A/Gate
2 §2): today, nothing outside auth-service+admin-service ever learns a user's state changed, so any
future cross-service cascade (hard delete needing payment-service/usage-service/automation-service/
instagram-service to react) has **no existing event to hook**; one must be added.

### A7. Existing plan system

Fully DB-backed (`payment.plans`), real authoring API (`POST/PATCH/DELETE /internal/plans/*`) — this
supersedes the older "no plan-authoring API exists on purpose" documentation, which is stale (confirmed
stale docstrings still present in `payment-service/app/api/v1/plan.py` and `plan_service.py`, harmless
since they describe the *creator-facing read* routes accurately, just not the admin-authoring surface
added alongside them). Fields include pricing, billing interval, trial days, `limits`/`features` JSONB,
`allow_auto_subscription`/`allow_manual_payment` (actually enforced, not just descriptive), `customizable`,
`display` (presentation metadata), `archived_at`. Full lifecycle: create, update, duplicate, archive,
restore, hard-delete (409-blocked if any subscription — any status — ever referenced the plan).
`AdminPlanService`'s own tests (`test_admin_plan_service.py`) cover repricing cache-invalidation,
unknown-limit/feature-key rejection against a live registry, and duplication semantics — this is
mature, not a stub.

**Feature catalog**: DB-backed (`payment.features`), validated at plan-write time via
`feature_validation.find_unknown_feature_paths` against the DB catalog — **not** the legacy
`shared-lib/sendlo_shared/feature_registry.FEATURE_PATHS` frozenset, which still exists but is vestigial
for this purpose (its continued use by automation-service, if any, is a separate, lower-priority cleanup
item, not blocking). 16 rows seeded by migration; if the live DB has more (one existing doc claims 55),
the rest were created at runtime via the already-working `POST /internal/features` route — plausible,
not independently re-verifiable from migrations alone.

**Follow Gate — confirmed single source of truth, exactly as required.** `Plan.features.workflow.follow_gate` is a plain JSONB boolean leaf. automation-service reads it at publish time
(`workflow_validation.py`); instagram-service **re-checks it live on every execution**, not just at
publish (`workflow_engine.py`) — both via the same shared `entitlement:{user_id}` Redis cache, populated
by `EntitlementChangedEvent`. The only thing resembling a duplicate field —
`Automation.follow_gate_enabled` — is explicitly a derived, read-only, display/analytics flag set once at
publish time from the step composition; it is never consulted for entitlement enforcement, and its
docstring says so. **No action needed here** — this part of the system already matches the spec's
explicit requirement (§FOLLOW GATE) precisely.

### A8. Existing Free Plan implementation

**Not a DB row. Four independently-hardcoded Python constants that already disagree with each other**,
confirmed unchanged from `docs/FREE_PLAN_IMPLEMENTATION_PLAN.md`'s own audit (re-verified against current
code, byte-for-byte, during this pass — nothing has landed since that document was written, it remains
untracked in git):

| Source | Limits | Features |
|---|---|---|
| `payment-service/app/core/config.py` (`DEFAULT_FREE_TIER_*`) | 8 keys, no `automation_runs` | Populated: instagram.*, workflow.{builder,wait_step,media_specific_automation}, branding.watermark.*, support.priority — **no `workflow.follow_gate` key at all** |
| `instagram-service/app/core/free_tier.py` | 8 keys, no `automation_runs` | `{}` empty |
| `automation-service/app/core/free_tier.py` | 9 keys, has `automation_runs` | `{}` empty |
| `usage-service/app/core/free_tier.py` | 9 keys, has `automation_runs` | (reads no features) |

This is a **real, live divergence** — automation-service/instagram-service currently enforce an empty
feature set for free users while payment-service's own copy (used only for the `GET /plans/current`
display) claims a richer one. `docs/FREE_PLAN_IMPLEMENTATION_PLAN.md` already contains a full Gate 1+2
audit and design for closing this — canonical `slug="free"` `Plan` row, reserved-slug protection,
`plans.free.write` permission, a new `FreePlanChangedEvent` + shared `entitlement:free_plan` Redis key for
O(1) propagation to the (large, unbounded) non-overridden free-tier population, and a bounded per-user
republish for the (small, already-queryable) overridden free-tier population. **This audit adopts that
document's design as this plan's Free Plan implementation**, rather than re-deriving it, and folds its
three open decisions into this document's own "Open decisions" section (Part D) so they're approved
together with everything else. All of that document's infrastructure prerequisites (DB-backed feature
catalog, user-keyed entitlement overrides, `republish_entitlement_for_user`, SUPER_ADMIN implicit-all RBAC,
cached-entitlement-is-trusted-read) are independently confirmed live in this audit's A7/A11 findings.

### A9. Existing Enterprise plan implementation

**More advanced than the older docs describe.** A real, hidden `payment.plans` row exists
(`slug="enterprise"`, fixed id, migration `e5b9c3a17d84_enterprise_plan_row.py`) — `amount=0` (never
charged, checkout disabled via `allow_auto_subscription=False`/`allow_manual_payment=False`),
`customizable=True`, `limits` all `-1` (unlimited baseline), `features={}` (nothing forced; set per-deal).
Reachable only via `SubscriptionService.admin_assign_plan` → `POST /internal/subscriptions/admin-assign`.
Per-deal customization goes through the same `SubscriptionEntitlementOverride` mechanism as any other
user override, not a bespoke Enterprise-specific schema. Because `display.show_in_pricing=False`, this row
is excluded from the public catalog; a **second, fully synthetic** "Contact Sales" catalog entry
(`id=None`) is what customers actually see on the pricing page. **Net effect: two independent "Enterprise"
concepts coexist today** — the real assignable row, and the fake catalog-display entry — which is correct
behavior (matches the spec's "MANUAL/CUSTOM, never falsely represented as Razorpay-created"), just worth
naming explicitly so future work doesn't conflate them. `seed_plans.py`'s own docstring is stale here
(still says Enterprise "is also NOT seeded as a row") — a one-line documentation fix, not a code issue.

### A10. Existing subscription lifecycle

`payment.subscriptions` — full lifecycle: `PENDING→TRIAL/ACTIVE→PAST_DUE→CANCELLED/EXPIRED`, one
non-terminal subscription per user enforced by a partial unique index. `RenewalMode` (`AUTO`/`MANUAL`)
chosen independently of billing cadence — AUTO carries a real Razorpay `provider_subscription_id`; MANUAL
carries none (renew-by-paying-again, admin/manual/Enterprise path). `grace_until` gives a PAST_DUE
subscription continued entitlement past a failed charge, not an instant cutoff. `pending_plan_id` supports
scheduled next-cycle upgrade/downgrade. Admin-facing: list (read-only, no filters beyond status),
entitlement-override CRUD (2 equivalent route shapes, one deprecated), manual/Enterprise assign,
cancel+optional-refund. **No hard-delete route exists** — see Gate 2 §7 for the dependency-mapping
requirement before adding one.

### A11. Existing payment system

`payment.payments` — full CAPTURED/FAILED/REFUNDED lifecycle, 12 distinct Razorpay webhook event types
dispatched via a documented `_HANDLERS` map (`payment_outbox_worker.py`), reconciled through an
at-least-once outbox pattern. Refunds are **recording-only** — `record_refunded` never auto-revokes
entitlement, called out in-code as a deliberate, deferred product decision (matches spec §8's "revenue"
framing: track, don't silently mutate access). One flagged, pre-existing risk (not introduced by this
plan): `refund.processed`/`payment.dispute.created` webhook event-type strings were never independently
confirmed against a live Razorpay test-mode delivery; an unrecognized event type is marked `PUBLISHED`
with only an info log — a silent-miss risk if either string is wrong, unrelated to the admin panel work
but worth a footnote since Revenue/Refunds dashboards would depend on this data being complete.

### A12. Existing entitlement system

`SubscriptionEntitlementOverride` — genuinely **user-keyed** (`user_id` unique, NOT NULL;
`subscription_id` nullable, denormalized audit context only) since migration
`c9f5a3e7b204_entitlement_override_user_scoped.py` — confirmed to already support a user with **zero**
subscriptions ever (exactly what Free Plan overrides need). Resolution order: `user_id →
entitlement_override (fetched once) → {subscription→plan.limits/features OR no-subscription→free_tier
defaults} → merge(base, override)`, unified across both the publish side (`EntitlementChangedEvent`) and
the read side (`GET /billing/status`, `GET /plans/current`) through the same `compute_effective_limits`
(shallow)/`compute_effective_features` (deep) functions. `republish_entitlement_for_user(user_id)` already
exists and already synthesizes a correct free-tier `EntitlementChangedEvent` — the one missing piece is a
population-wide propagation path for a *Free Plan* (not per-user override) change, exactly as scoped in A8.

### A13–A15. Existing notification / email / push system

**A dedicated notification system does not exist anywhere in this codebase.** Confirmed by exhaustive
repo-wide grep (all 9 services + shared-lib): zero hits for `NotificationService`, `notification_template`,
`fcm`/`apns`/`push_token`/web push, `sendgrid`, AWS SES/`boto3`. What exists is narrowly scoped to
**auth-service only**, for OTP delivery and ad-hoc security notices:

- **Email**: `EmailSender` — direct synchronous `aiosmtplib.send()`, in-request, no queue. Two methods
  (`send_otp_email`, `send_security_notice`), bodies are hardcoded Python f-strings — no template engine.
- **SMS**: `SmsSender` — direct synchronous HTTP call to MSG91's own hosted OTP-template API — MSG91's
  "template" is their infrastructure, not a Sendlo-owned template.
- **Push**: does not exist. No provider, no device-token model, no send path — zero code anywhere.
- **In-app notifications**: do not exist. No table, no feed, no unread-count endpoint anywhere.
- **Delivery tracking**: does not exist. No `email_log`/`notification_log`/`sms_log` table anywhere;
  the only trace of a send attempt is a `logger.warning` on *failure* — success is not persisted or
  logged at all. Admin-service has zero visibility into whether any email/SMS actually reached anyone.
- **Templating**: `shared-lib`'s `TemplateRenderer` exists (dumb `{{token}}` regex substitution, no
  Jinja2, so no template-injection surface) but is wired exclusively to automation DM/workflow message
  copy — never to `EmailSender`/`SmsSender`.
- No other service sends any notification of any kind today — payment-service has no "payment
  succeeded"/"subscription expiring" email; admin-service's own password-reset flow re-uses
  auth-service's OTP machinery via a dedicated internal channel, rather than a separate notification path.

**Classification: MISSING as a system.** The transport code that exists (SMTP, MSG91) is real
infrastructure worth reusing, not replacing — but "Notifications" as described in the new spec (templates,
catalog, rules, multi-channel, delivery logs, preferences) is a from-scratch build, scoped in full in
Gate 2 §12–§18.

### A16–A17. Existing dashboard / usage analytics

`analytics-service` already does real aggregation work relevant here: consumes domain events from every
other service, rolls them into `daily_workspace_metric`/`daily_platform_metric`/`daily_active_entity`
tables (hourly aggregation worker, not real-time), and exposes a **dedicated internal-only
`/platform-analytics/*` API** (`overview`, `users`, `revenue`, `messaging`, `channels`, `growth`,
`metric-definitions`) purpose-built for an Admin Panel — its own code comments say so explicitly.
admin-service's existing `/dashboard/*` routes are a thin, RBAC-gated passthrough to exactly this API. This
is a strong foundation for the spec's Dashboard §1 requirements — the "value / source / timestamp /
freshness" framing the spec demands maps directly onto "hourly-aggregated, not realtime" which
analytics-service already documents about itself. Usage-service separately provides real per-user/platform
usage totals (durable ledger, not Redis counters) but only exposes 4 of the 9 tracked metrics through any
summary route today, and has no "top users"/"users over/near limit" route — both real, scoped gaps
(Gate 2 §9).

### A18. Existing system health

Each service exposes a standard, unversioned `/health` (DB + Redis ping). No cross-service health rollup,
no RabbitMQ queue-depth visibility, no worker-liveness surface exposed via any API (workers *do* maintain
a filesystem heartbeat file for Docker's own healthcheck, but nothing reads/exposes that to an admin API).
No git-SHA/build-timestamp exposure found. **Classification: PARTIALLY EXISTS** — the per-service
primitive exists; the aggregating admin view does not.

### A19. Existing admin management

Covered fully in A2–A4. `POST /admins` creates an admin with **zero roles** by default (must be granted
separately); `admins.manage` and `roles.manage` are deliberately separate permissions, both SUPER_ADMIN
-only by seed, so a lower-tier admin who can create accounts still cannot self-escalate. A last-SUPER_ADMIN
guard exists on both deactivation and role-revocation (`409` if it would leave zero active SUPER_ADMINs)
— explicitly documented as not race-proof under true concurrency, an accepted MVP-scale tradeoff.

### A20. Existing logs

Covered in A5 (admin audit log) and A13 (no delivery logs exist because no notification system exists).
No generic "system logs" viewer exists in any service — each service's own structured JSON logs
(`shared-lib`'s logging module) go to stdout/Docker logs only, not to any admin-queryable store.

### A21. Existing event architecture

Single topic exchange `sendlo.events`, ~35 typed Pydantic event classes in
`shared-lib/sendlo_shared/event_bus/events.py`, correlation-id propagated end-to-end (RabbitMQ's native
`correlation_id` property for events, `X-Request-ID` header for internal HTTP calls). Dead-letter exchange
`sendlo.dlx` is opt-in per consumer, actually wired in most (not all) consumers. Outbox pattern used only
where inbound-webhook reliability matters (`webhook-service`, `payment-service`); everywhere else,
`EventPublisher.publish` awaits the broker's own publisher-confirm before returning, so a request-time
failure to publish surfaces synchronously rather than silently vanishing — at-least-once, not
exactly-once, consumers expected to dedupe via each event's stable id.

### A22. Existing Redis architecture

Single shared instance, four real roles across the platform: (1) entitlement/capability/instagram-account
/watermark **cache** (materialized views populated by event consumers, read by hot paths without a
network call), (2) **idempotency locks** (webhook dedupe), (3) **rate limiting** (fixed-window, generic +
OTP-specific), (4) **atomic usage-quota gating** (Lua script, `sendlo_shared.usage.gate`). No session-store
use (auth is stateless JWT + Postgres-backed refresh). admin-service/analytics-service/usage-service
themselves are light Redis users — mostly health-check pings — which matters for Gate 2 §24 (a Redis ops
view for the admin panel is new work, not exposing something these services already instrument deeply).

### A23. Existing RabbitMQ architecture

Per-service consumer queue names (`comment_events`, `capability_events`, `automation_matched_events`,
`workflow_published_events`, `workflow_interaction_events`, `watermark_events`, `analytics-service.raw_events`, `usage_events`), all bound to the one shared topic exchange. Failed *outbox* publishes get
capped exponential backoff with a max-attempts cutoff (row marked FAILED, stays queryable — never silently
dropped); failed *consumer* processing relies on RabbitMQ's native nack→DLX routing. No admin-facing
visibility into queue depth/consumer count/backlog exists today (Gate 2 §23).

### A24. Existing frontend admin architecture

**None exists in this repository.** Confirmed: no `frontend/`/`admin-frontend/`/`web/`/`apps/` directory,
no `package.json` outside `node_modules` anywhere. `docs/frontend-integration/00-overview.md` and
`04-frontend-architecture.md` both open by stating explicitly that no frontend is built here. The
`admin-frontend-integration/` doc set specifies a **React + Vite SPA** (explicitly not Next.js — no SSR
needed for an always-authenticated internal tool), React Query for server state, a suggested (not
mandated) component kit (shadcn/ui, Ant Design, or Mantine), and a fully isolated JWT/refresh-token trust
domain from the creator-facing app. It documents most of the *existing* backend surface accurately (per
the admin-service audit's cross-check) but predates several newer additions — Feature catalog and
cancel+refund are marked "corrected"/newly-documented in that doc set already; automation/instagram/
notifications/global-search/system-health/feature-flags are not mentioned in it at all (consistent with
this audit's finding that the backend for those doesn't exist yet either).

### A25–A26. Existing database schemas / migrations

8 Postgres schemas (A1 table), each independently migrated via its own Alembic history — no cross-schema
FKs found anywhere in any service's models (verified during the admin-service and payment-service audits
specifically, since those are the two most likely to accidentally reach across a boundary). admin-service
owns exactly 7 tables (`admin_users`, `admin_roles`, `permissions`, `role_permissions`,
`admin_user_roles`, `admin_sessions`, `admin_audit_log`) — no shadow copy of any other service's data
exists inside the `admin` schema, confirmed by direct migration inspection.

### A27. Existing APIs

46 admin-service routes (full table in Part B of the existing `docs/ADMIN_BACKEND_AUDIT_REPORT.md`,
re-verified route-by-route during this audit — see A2/A4 for the summarized capability view). Every
service-to-service admin call goes through `shared-lib`'s `build_admin_service_auth_dependency`
(shared-secret `ADMIN_SERVICE_CREDENTIAL` bearer + `X-Admin-User-ID`/`X-Admin-Action-ID` headers) — this
is an **authentication** mechanism (proves the caller is admin-service), not an authorization/RBAC system;
RBAC is enforced once, centrally, in admin-service before the downstream call is ever made. Four existing
HTTP clients in `admin-service/app/clients/`: `AuthServiceClient`, `PaymentServiceClient`,
`AnalyticsServiceClient` (unauthenticated, network-gated only), `UsageServiceClient`. No client exists for
automation-service or instagram-service.

### A28. Existing tests

admin-service: 17 files, 111 test functions, covering auth flows (login/bootstrap/refresh-rotation/reuse-
detection), admin management (last-SUPER_ADMIN guard), full user-lifecycle + override round-trips, plan
lifecycle with audit-trail assertions, RBAC permission-matrix pinning (the source used to catch the
`subscriptions.write` doc bug in A4), feature CRUD, subscription overrides/admin-assign/cancel. Not
covered: audit-log retention (nothing to test — doesn't exist), PII redaction (same), concurrent
last-SUPER_ADMIN race (explicitly flagged in-code as a known, untested gap). payment-service: ~26 test
files including deep, targeted coverage of the deep-vs-shallow entitlement merge, follow_gate path
validation, repricing cache-invalidation, and free-tier override propagation — substantial, not smoke-test
level. auth-service, usage-service, automation-service, instagram-service: not independently re-audited
test-by-test in this pass (out of the requested scope depth); each has its own `tests/` directory per the
root README's stated convention.

---

## PART B — GATE 2: REQUIREMENT-BY-REQUIREMENT CLASSIFICATION

Legend: **EXISTS** (already built, reuse as-is) · **PARTIALLY EXISTS** (real foundation, real gap) ·
**MISSING** (build from scratch) · **BROKEN** (exists but wrong) · **NEEDS EXTENSION** (existing pattern,
extend to new resource).

| § | Requirement | Status | Notes / owning service |
|---|---|---|---|
| 1 | Super Admin Dashboard (live metrics, value+source+timestamp+freshness) | PARTIALLY EXISTS | `admin-service` `/dashboard/*` + `analytics-service` `/platform-analytics/*` cover most metric groups; need explicit freshness/source metadata added to response shape, plus the metric groups below still missing |
| 1 | Users metrics (total/active/suspended/deleted/new-today-week-month/growth/free-paid-enterprise split) | PARTIALLY EXISTS | totals via auth-service+platform-analytics; free/paid/enterprise split needs a join against payment-service subscriptions, not present today |
| 1 | Subscription metrics (active/cancelled/expired/new/conversion/churn) | PARTIALLY EXISTS | raw data exists in `payment.subscriptions`; conversion/churn rollups don't exist as a route |
| 1 | Plan metrics (total/active/users-by-plan/subs-by-plan) | MISSING | no route aggregates subscriptions by plan today |
| 1 | Revenue metrics (today/week/month/lifetime/MRR/ARR/refunds/failed) | MISSING | `payment.payments` has the raw ledger; no MRR/ARR/revenue-rollup route exists |
| 1 | Product metrics (IG connections, automations, executions, comments, DMs, links, clicks, API usage) | PARTIALLY EXISTS | usage-service covers automations/DMs/comments; IG-connection counts need a new instagram-service admin route (§11); **link clicks are not tracked anywhere in the codebase at all** — `LinkClickedEvent` exists but is never published (dead code) |
| 1 | Notification metrics (sent/delivered/failed per channel) | MISSING | no notification system exists to measure (§12–§18) |
| 1 | Infrastructure metrics (service health, Redis, Postgres, RabbitMQ, backlog, workers) | MISSING | §22–§26 |
| 1 | Analytics time-range support (Live/Today/.../90d/Custom/All-time) | PARTIALLY EXISTS | analytics-service's aggregation is hourly, not live; "Live" needs explicit framing as "as of last aggregation run," not literal real-time, to satisfy the spec's own "never call cached data live" rule |
| 1 | Live dashboard mechanism | NEEDS EXTENSION | recommend polling on the existing hourly-aggregated data (matches spec's "use existing architecture, no unnecessary infra") — no WebSocket/SSE infra exists anywhere in the codebase today, and nothing in the audit suggests sub-hourly freshness is actually available to serve regardless of transport |
| 2 | User search/filter/columns | EXISTS | `GET /users` (auth-service passthrough) |
| 2 | User detail (profile/auth/security/plan/sub/entitlements/usage/automations/IG/notifications/activity/audit/payments) | PARTIALLY EXISTS | profile/auth/security/plan/sub/entitlements/usage/payments all have a data source today; automations/IG detail sections need §11's new clients; notifications section has nothing to show (§12); activity/audit need the cross-service audit correlation noted in A5 |
| 2 | No token/secret exposure in user detail | EXISTS (verified) | confirmed no access/refresh/OAuth/push-token field is ever serialized in any existing response schema checked |
| 2 | User actions: edit/suspend/restore/activate/revoke-sessions/delete | EXISTS | |
| 2 | User hard delete | MISSING | see §2 dependency-mapping requirement below |
| 3 | Plan CRUD, unlimited plans, DB-driven (no hardcoded set) | EXISTS | |
| 3 | Plan editing doesn't silently mutate existing subscriptions | EXISTS (verified) | `AdminPlanService.update_plan` only ever writes the `Plan` row; no code path touches `Subscription` rows on a plan edit — this is the documented, deliberate "plan = product definition, subscription = customer instance" separation the spec asks for, already true today |
| 4 | Free Plan as canonical DB row, protected, propagated | MISSING | full design already exists, unimplemented — see A8, adopted as this plan's design |
| 5 | Feature catalog DB-backed, deprecate not hard-delete | EXISTS | |
| 5 | Follow Gate single source of truth | EXISTS (verified) | see A7 — matches spec exactly, no work needed |
| 6 | Enterprise (custom pricing/limits/features/duration, manual, clearly marked) | EXISTS | see A9 |
| 6 | Enterprise subscription actions (create/assign/edit/renew/cancel/delete) | PARTIALLY EXISTS | create/assign/cancel exist; explicit "renew" convenience action doesn't exist as its own route (manual-renew exists creator-side, not admin-side); hard delete missing (shared with §7) |
| 7 | Subscriptions separate from Plans | EXISTS (verified) | |
| 7 | Subscription cancel vs. delete are distinct operations | PARTIALLY EXISTS | cancel exists and is correct (state transition, historical record retained); hard delete does not exist |
| 7 | Subscription hard delete, dependency-mapped | MISSING | requires the dependency audit below before any implementation |
| 8 | Payments list | EXISTS | read-only, as designed |
| 8 | Refunds view | PARTIALLY EXISTS | refund *events* are recorded (`PaymentStatus.REFUNDED`); no dedicated Refunds list/route separate from the Payments list |
| 8 | Revenue (daily/weekly/monthly/lifetime/MRR/ARR/refunds/failed/net) | MISSING | net-new rollup route(s) in payment-service, exposed via a thin admin-service passthrough — same pattern as Usage |
| 9 | Usage section (DMs/automations/executions/IG accounts/API/link-clicks/storage), top/near-limit/over-limit users | PARTIALLY EXISTS | per-metric summary exists for 4/9 metrics; no "top users"/"near-limit" aggregate route; link clicks untracked platform-wide (not an admin-panel-specific gap — the underlying event is dead code); storage isn't tracked as a metric anywhere (no file/media storage quota concept exists in the codebase at all today) |
| 10 | Automations inspection (counts, detail, executions, success rate) | MISSING | zero admin integration in automation-service/instagram-service today — needs the full new-resource pattern (internal routes + `AutomationServiceClient` + RBAC codes), following usage-service's exact existing pattern |
| 10 | Admin actions limited to operationally justified (no arbitrary workflow mutation) | N/A yet | no actions exist yet to over-scope; design read-only first, revisit if a real operational need surfaces |
| 11 | Instagram inspection (connections, status, token state, workflows), never expose tokens | MISSING | same structural gap as §10; token-exposure risk is *pre-emptively* well-guarded today (instagram-service's own schemas never serialize `access_token` anywhere, confirmed), so a new admin route just needs to not regress that, not fix an existing leak |
| 12–18 | Notification system (overview/templates/email/push/in-app/rules/delivery-logs/preferences/branding/providers/test) | MISSING (near-total) | see A13–A15 — this is the largest genuinely-from-scratch build item in the whole plan |
| 12 | Email template builder (block-based, HTML+text, variables, versioning) | MISSING | `TemplateRenderer` exists but is DM-copy-only, dumb-substitution (no injection risk, but also no conditionals/loops) — reusable as the *rendering* primitive, not as a template-authoring system |
| 12 | Email variable allowlist | PARTIALLY EXISTS (pattern) | `TemplateRenderer` + `WORKFLOW_SUPPORTED_VARIABLES` already establish the "explicit allowlist, regex substitution, no arbitrary code execution" pattern the spec asks for — same approach extends cleanly to notification templates |
| 12 | Email catalog (auth/onboarding/IG/workflow/billing/plans/security/product categories) | MISSING except the OTP+security-notice subset already sent | |
| 13 | Push notifications (iOS/Android/Web) | MISSING (total) | zero provider integration anywhere; needs a genuinely new capability, not an extension |
| 14 | In-app notification center | MISSING (total) | |
| 15 | Notification rules (event→type→rule→preference→template→channel) | MISSING | this is the actual architecture to design in Gate 4+, not merely a UI |
| 16 | Queue-based delivery, retry/backoff/DLQ/idempotency | NEEDS EXTENSION | the exact primitives already exist and are proven elsewhere (`shared-lib` RabbitMQClient DLQ helpers, `webhook-service`/`payment-service` outbox pattern) — a notification-service would reuse this pattern, not invent a new one |
| 17 | Delivery logs (never show OTP/password/tokens/secrets) | MISSING | no delivery log table exists anywhere today (A13) |
| 18 | User notification preferences (mandatory/optional/marketing) | MISSING | no preference model exists anywhere |
| 19 | Admin management (create/edit/activate/deactivate/revoke-sessions/assign-role/remove-role/view-activity) | EXISTS | see A19 — "view activity" maps to the existing audit log filtered by admin_user_id, already queryable |
| 19 | Privilege-escalation protection (ADMIN can't create SUPER_ADMIN) | EXISTS (verified) | `admins.manage`/`roles.manage` are both SUPER_ADMIN-only by seed; `POST /admins` creates zero-role accounts, role grant is a separate gated call |
| 20 | RBAC (resource+action+permission, no duplicate codes, SUPER_ADMIN implicit-all) | EXISTS | see A4 — extend with new codes for new resources, never duplicate existing ones |
| 21 | Audit logs (sensitive mutations, success=false tracked correctly, no secrets) | PARTIALLY EXISTS | mutation coverage + correct success/failure tracking already done (A5); no PII redaction layer, no retention policy — both real gaps to close, not new features to build |
| 22 | System health (per-service status/latency/version/last-check, git SHA/build time) | MISSING | per-service `/health` primitive exists; no aggregating view, no git-SHA/build-time exposure anywhere |
| 23 | Queues (RabbitMQ state: queues/consumers/ready/unacked/backlog/worker state) | MISSING | RabbitMQ management API is more likely to be a better source, discussed in Gate-2 recommendation below, than adding new instrumentation to every consumer |
| 24 | Redis (connection/memory/keyspace/entitlement-cache status) | MISSING | Redis `INFO` is a safe, read-only source; explicit spec requirement to never allow arbitrary command execution — no such thing exists today, keep it that way |
| 25 | Database health (connections/latency/size/migration version, no arbitrary SQL) | MISSING | Alembic's own `alembic_version` table per schema already gives "migration version" for free — no arbitrary-SQL surface exists anywhere today, keep it that way |
| 26 | Alerts (service down/error rate/backlog/Redis memory/DB conn/payment-failure spike/IG-error spike/notification failure/worker stopped) | MISSING (total) | no alerting infra exists anywhere; scope as its own phase, explicitly extensible (new alert *rule types* addable without touching the alert *delivery* mechanism) |
| 27 | Global search across users/subs/plans/payments/automations/IG/notification-logs/audit-logs | MISSING | today's only "search" is the single-resource `?search=` on `GET /users`; needs either a federated fan-out-and-merge query (simplest, matches "no unnecessary infra") or a dedicated search index (overkill at current scale — not recommended) |
| 28 | Settings (general/branding/auth/billing/IG/notifications/security/feature-flags/system), no infra secrets exposed | MISSING | no settings system of any kind exists; explicit non-goal already respected today by construction (env-var secrets like `JWT_SECRET`/`RAZORPAY_KEY_SECRET` are never read back through any existing API) |
| 29 | Feature flags (deploy-level, distinct from plan features) | MISSING | as a system; the *conceptual* separation from plan/entitlement features already exists cleanly (A2 terminology note) — just needs its own model, not a repurposing of `payment.features` |
| 30 | Extensible resource architecture (Resource→Permissions→Admin API→Owning Service→Audit→Frontend) | EXISTS (as a pattern) | this is exactly the shape `usage-service`'s admin integration already follows end-to-end — treat it as the canonical template for every new resource in this plan, including a literal worked example in Gate 3 below |
| 31 | Frontend architecture (React/Tailwind/shadcn, reusable components) | N/A to this repo | no frontend exists here to extend (A24); this plan's frontend-facing deliverable is a complete, versioned API contract per new resource, not UI code |
| 32 | Dangerous action UX (reason/confirmation/identity-confirm for destructive actions) | PARTIALLY EXISTS | delete-reason is already required server-side for user soft-delete; hard-delete flows (once built) need the same-or-stronger pattern; this is largely a frontend-contract concern once the backend enforces "reason required" at the API layer, which is straightforward to add consistently |
| 33 | API design (`/admin/*` namespace, don't duplicate existing routes) | EXISTS (namespace already correct) | `/api/v1/admin/*` is the live namespace; every new route in this plan follows it |
| 34 | Performance (indexes, aggregation, caching, freshness policy documented) | PARTIALLY EXISTS | analytics-service's hourly-aggregation-with-documented-staleness is exactly the right existing pattern to extend to new dashboard metrics rather than adding N raw per-request queries |
| 35 | Security review (authn/RBAC/IDOR/CSRF/XSS/SQLi/template-injection/SSRF/secret-exposure/audit-manipulation/hard-delete-auth/provider-creds) | PARTIALLY EXISTS | this audit did not find IDOR, template-injection (dumb-substitution renderer, no eval), or hard-coded secret exposure in what exists today; a dedicated `/code-review` / `/security-review` pass is recommended once Gate 5/6 code is written, per the spec's own Gate 8 |
| 36 | Hard-delete safety (map every FK, CASCADE/SET NULL/RESTRICT/SERVICE-DELETE/RETENTION per relationship) | MISSING (mapping not yet done) | see the dedicated dependency maps below — this is Gate 1 work this document completes; implementation is Gate 5 |
| 37 | Investor data integrity (definition/source/time-window/freshness per metric, no fabrication) | PARTIALLY EXISTS | analytics-service's existing "hourly, not realtime" self-documentation is the right model; needs to be applied uniformly to every new dashboard metric added in this plan, not just the ones analytics-service already owns |
| 38–41 | Testing / Deployment / Documentation / Future extensibility | PROCESS, not a code state | addressed as this plan's own Gate structure (Part C) and Part E (documentation set) |

---

## PART C — DEPENDENCY MAPS FOR HARD DELETE (required before any Gate 5 code)

### C1. User hard delete

Cross-service references to a `user_id` found during this audit (no cross-schema FK exists anywhere —
every reference below is either an application-level UUID column with no DB-enforced FK, or lives entirely
within one service):

| Service | Table(s) | Reference type | Recommended rule |
|---|---|---|---|
| auth-service | `sessions`, `login_attempt` | owns the row | SERVICE DELETE (auth-service deletes its own rows as part of the same operation) |
| payment-service | `subscriptions`, `payments`, `subscription_entitlement_overrides` | `user_id` column, no FK | **RETENTION** for `payments` (financial record — recommend never physically deleting a captured payment row; anonymize `user_id` reference instead of removing the row) — see open decision D1; `subscriptions`/`overrides` can be SERVICE DELETE or RETENTION depending on D1 |
| usage-service | `usage_periods`, `usage_ledger` | `user_id` column, no FK | RETENTION recommended (usage ledger may be needed for historical billing disputes) or SERVICE DELETE if genuinely not needed post-deletion — open decision |
| automation-service | `automations`, `workflows`, `workflow_steps`, `message_templates` | owns the row (creator-authored content) | SERVICE DELETE |
| instagram-service | `instagram_accounts`, `workflow_executions`, `workflow_execution_steps`, `message_delivery` | owns the row | SERVICE DELETE, but **disconnect the Instagram account and revoke tokens first** (this is a real external side-effect, not just a DB row) |
| analytics-service | `raw_events`, `daily_workspace_metric`, `daily_active_entity` | `workspace_id`/`user_id`-keyed aggregates | RETENTION strongly recommended — these are historical aggregates that other users'/the platform's rollups may depend on; anonymize rather than delete |
| admin-service | `admin_audit_log.target_id` | plain string, **no FK** | **already safe by construction** — hard-deleting a user cannot cascade-delete or orphan-break the audit trail, since there is no foreign key to begin with; the audit record survives naturally |

**Recommendation**: given RETENTION is the right answer for payments/usage/analytics (financial and
aggregate-historical data), a **true instantaneous `DELETE FROM users`** is not actually what "hard
delete" should mean end-to-end. Recommend a **controlled deletion workflow**: (1) admin-service orchestrates
a call to each owning service's own deletion endpoint (new `/internal/users/{id}/purge`-style routes,
one per service, added following the exact same pattern as today's `/internal/users/{id}` DELETE), (2)
each service applies its own retention rule (some hard-delete, some anonymize-in-place), (3) the operation
is **not** presented to the SUPER_ADMIN as atomic across services — it is a saga, and the UI/audit log
should say so explicitly (spec's own §HARD USER DELETE: "never pretend a distributed operation is atomic
if it is not" — this is the literal scenario that warning is for).

### C2. Subscription hard delete

| Service | Table(s) | Reference | Recommended rule |
|---|---|---|---|
| payment-service | `payments.subscription_id` | nullable FK | **RESTRICT** recommended — same pattern `Plan` hard-delete already uses (409 if referenced); a subscription with any payment history should not be physically removable |
| payment-service | `subscription_entitlement_overrides.subscription_id` | nullable, denormalized only (not the join key since the user-scoping migration) | safe to null out or leave — no functional dependency |
| payment-service | own audit log | need to confirm `target_id` is a plain string here too (payment-service was not deep-audited for this specific column in this pass) — **verify before implementing, don't assume** | |
| Razorpay (external) | `provider_subscription_id` | — | **local DB deletion must never imply deleting the Razorpay-side record** — spec's own explicit requirement; a hard-deleted local row with a still-live Razorpay subscription is a real reconciliation hazard that needs its own guard (e.g. refuse hard-delete while `provider_subscription_id` is still active, require cancel-first) |

**Recommendation**: mirror the Plan hard-delete pattern exactly — RESTRICT (409) if any `Payment` row
references the subscription, require the subscription be already CANCELLED/EXPIRED first, and refuse if
a Razorpay-side object is still active. This gives "delete" real teeth (removes a genuinely orphaned/
test/erroneous local record) without ever risking financial data loss or an unreconciled provider-side
subscription.

---

## PART D — OPEN DECISIONS (STATUS AFTER STAKEHOLDER REVIEW)

These carry forward from `docs/FREE_PLAN_IMPLEMENTATION_PLAN.md` (D1–D4) plus new ones surfaced by this
broader audit (D5–D7). Status updated after review of this document — see each item.

1. **D1 — Free Plan seed values — RESOLVED: richer set.** Seed the canonical `slug="free"` row from
   payment-service's populated `DEFAULT_FREE_TIER_FEATURES` (`instagram.public_reply`,
   `instagram.hide_comment`, `workflow.builder`/`wait_step`, `branding.watermark`, etc.). Today's empty
   `{}` in automation-service/instagram-service is treated as the bug being fixed, not the intended
   behavior — free users will gain these capabilities on rollout. This is a real, deliberate behavior
   change for existing free users and must be called out plainly in the release notes/changelog when
   Gate 5 ships.
2. **D2 — Free Plan route shape — RESOLVED: `/admin/plans/free` convenience alias.** Thin alias resolving
   `slug="free"` → id, delegating to the existing `get_plan`/`update_plan` service methods. No parallel
   Free-Plan-only subsystem.
3. **D3 — `FreePlanChangedEvent` vs. relaxing `EntitlementChangedEvent.user_id`** — **RESOLVED: new,
   narrow `FreePlanChangedEvent`.** Avoids loosening an existing schema's non-null guarantee for every
   other consumer of `EntitlementChangedEvent`.
4. **D4 — Do ordinary (non-Free) plan edits also start republishing to existing subscribers** — **RESOLVED:
   no.** Out of scope for this project; stays a documented, accepted, pre-existing gap (L7) elsewhere.
5. **D5 — Hard user/subscription delete semantics — RESOLVED per your instruction.** Confirmed: this is a
   **saga, not a single atomic cross-service transaction** (Part C's controlled-deletion-workflow
   framing), and financial/historical/audit records are **retained or anonymized, never physically
   deleted**: `payments` (RETENTION — a captured payment row is a financial record), `usage_ledger`
   (RETENTION), `analytics` daily aggregates (RETENTION/anonymize `user_id` reference). Only genuinely
   service-owned, non-financial content is hard-deleted: `sessions`/`login_attempt` (auth-service),
   `automations`/`workflows`/`workflow_steps`/`message_templates` (automation-service),
   `instagram_accounts`/`workflow_executions`/`message_delivery` (instagram-service, **after** a live
   token-revocation call to Meta — a real external side effect, not just a DB row). The admin UI/audit
   trail must say explicitly "records retained per policy," never imply full erasure.
6. **D6 — Notification system: scope, sequencing, and shape — RESOLVED, full scope including push.**
   Confirmed in scope for this project: email template system (block editor, catalog, versioning,
   variables), push (iOS/Android/Web), in-app notification center, rules engine
   (event→type→rule→preference→template→channel), delivery logs — sequenced as its own Priority-2 phase
   immediately after Priority 1 (core control-plane gaps), reusing the existing RabbitMQ/outbox/DLQ
   primitives rather than inventing new delivery infrastructure.
   - **D6a — RESOLVED: new standalone `notification-service` microservice.** Own Postgres schema
     (`notification`), own container, own Alembic history, own workers, its own row in System Health —
     matches the architecture diagram you specified and the original service-ownership model.
   - **D6b — RESOLVED: push ships in this project, with explicit provider-abstraction requirements.**
     Per your direction: **not coupled to Firebase**. iOS uses **direct APNs** (HTTP/2 token-based auth,
     no FCM intermediary). Android uses whatever the standard Android push transport is (FCM's HTTP v1
     API in practice, since that's the only viable Android push transport in production use today) but
     **only behind the same provider-abstraction interface as every other channel** — the notification
     pipeline never imports or depends on a Firebase-specific type outside that one provider
     implementation, so it stays swappable. Web uses **Web Push + VAPID**, no proprietary gateway. **No
     hardcoded provider credentials anywhere** — every credential (APNs key/cert, FCM server key, VAPID
     keypair) comes from environment/secrets configuration, following the exact same pattern
     `RAZORPAY_KEY_SECRET`/`SMTP_PASSWORD`/etc. already use in every existing service. **Credentials are
     not yet available** — implementation proceeds with the full provider abstraction, unit and
     integration tests (mocked provider responses), and device-token registration/refresh/invalid-token
     handling all built and tested now; **real end-to-end delivery verification against live APNs/FCM/Web
     Push endpoints is explicitly blocked and tracked as a known limitation until you supply the three
     credential sets** — this must be called out plainly in every Gate report touching push, not silently
     treated as "done."
7. **D7 — Automation/Instagram admin integration pattern** — **RESOLVED: yes, replicate usage-service's
   exact existing pattern** (`ADMIN_SERVICE_CREDENTIAL`-gated `/internal/*` router + dedicated
   admin-service HTTP client + new RBAC permission codes) for both automation-service and
   instagram-service. No deviation — this is the proven, already-working shape.

---

## PART E — PROPOSED PHASED PLAN (Gates 4–9, pending approval)

Sequencing follows the task's own dependency order, adjusted for what's already live:

1. **Free Plan** (Gate 4–5): the one plan/entitlement gap left after this audit; fully designed already
   (A8), smallest remaining piece of the Plans/Features domain. **DONE 2026-08-17** — canonical
   `slug="free"` row (migration `f1a9d3c7e264`), reserved-slug/archive/delete protection, `FreePlanChangedEvent`
   + `entitlement:free_plan` propagation (Population A) and bounded per-user republish (Population B),
   `plans.free.write` permission (migration `a9c2e5f708b4`, zero explicit role grants), `/admin/plans/free`
   route pair, `GET /plans/current`'s breaking `plan` shape change. Rebuilt and verified against the real
   dev stack (Postgres/Redis/RabbitMQ) — 49/49 targeted payment-service tests, 129/129 admin-service
   tests, 21/21 instagram-service watermark/entitlement tests, 23/23 automation-service capability tests,
   all green; zero regressions found in the broader suites (remaining failures there are pre-existing,
   environment-specific — hardcoded `localhost` broker URLs in a handful of E2E test files that only work
   run directly on the host, and one pre-existing stale test in shared-lib unrelated to this change — none
   touch code this project modified). Live dev containers rebuilt and redeployed.
2. **User hard delete** (Gate 4–5): dependency maps done (C1); implement the per-service purge routes +
   admin-service orchestration saga.
3. **Subscription hard delete** (Gate 5): dependency map done (C2); mirror the existing Plan-delete
   RESTRICT pattern.
4. **Automation + Instagram admin integration** (Gate 5): replicate usage-service's pattern (D7) —
   unlocks §10/§11 (Automations, Instagram admin views) and the Automations/Instagram sections of User
   Detail (§2).
5. **Revenue + expanded Usage rollups** (Gate 5): new aggregate routes in payment-service/usage-service,
   thin admin-service passthroughs — same shape as existing `/dashboard/*`.
6. **Dashboard metric completion + freshness metadata** (Gate 5–6): wire the above into `/dashboard/*`
   responses with explicit `source`/`timestamp`/`freshness` fields per metric, per spec §37.
7. **Notifications** (Gate 5–6, own sub-phases per D6): transport reuse (SMTP/MSG91) → template system →
   catalog → rules engine → delivery logs → (if confirmed in scope) push → in-app.
8. **Admin Management + RBAC extension** (Gate 5): new permission codes for every new resource above,
   following the existing migration pattern — no new RBAC *mechanism* needed, just new *codes*.
9. **Audit hardening** (Gate 5): PII redaction guard, retention policy — closing A5's two real gaps.
10. **Global Search** (Gate 6): federated fan-out across the now-complete resource set.
11. **System Health, Queues, Redis, DB Health, Alerts** (Gate 6–7): new observability surface, RabbitMQ
    management API as the queue-state source (avoids re-instrumenting every consumer), Redis `INFO`,
    Alembic version tables — all read-only, no destructive controls, per spec's own explicit constraint.
12. **Settings + Feature Flags** (Gate 6–7): new, small, explicitly excludes infra secrets by construction.
13. **Full E2E, security review, production readiness** (Gate 7–9): per the spec's own gate structure.

Every new resource above follows the same six-step shape already proven by usage-service (spec §30):
**Resource → Permission code(s) → Admin API route(s) → Owning service's `/internal/*` route → Audit action
type(s) → Frontend-consumable API contract.** No new admin *mechanism* is introduced anywhere in this
plan — every phase extends the existing RBAC table, the existing audit table, the existing
`ADMIN_SERVICE_CREDENTIAL` pattern, and the existing `/api/v1/admin/*` namespace.

---

## PART G — REVISED PLAN v2 (incorporating stakeholder priority/architecture guidance)

This section supersedes Part E's phase ordering and adds detail the original spec under-specified. It
does not change any Part A/B/C finding — only the sequencing and target shape of the work.

### G1. Revised priority order

**Priority 1 — Finish the core control plane** (Gate 4–5): Free Plan (§4/A8) · User hard delete (C1) ·
Subscription hard delete (C2) · Automation + Instagram admin integration (D7) · Revenue + expanded Usage
rollups (§8/§9). This is the highest-leverage work: it closes every gap in a domain that already has 90%
of its infrastructure live, and unblocks the User Detail page's Automations/Instagram/Usage/Revenue
sections in one pass.

**Status 2026-08-17**: Free Plan — DONE (see above). Automation + Instagram admin integration — DONE:
both services now have `/internal/automations|instagram-accounts` (list/detail/summary, read-only,
`ADMIN_SERVICE_CREDENTIAL`-gated, replicating usage-service's exact pattern per D7) and admin-service
proxies (`automations.read`/`instagram.read`, granted ADMIN/SUPPORT/FINANCE/OPERATIONS — same set as
`usage.read`). User hard delete — DONE: a full cross-service saga (`DeletionOperation`/
`DeletionOperationStep` in admin-service, `POST /admin/users/{id}/hard-delete` → `202` + `operation_id`,
`GET /admin/operations/{id}`, `POST /admin/operations/{id}/retry`) calls each owning service's new
`DELETE /internal/users/{id}/purge` in order (automation-service → instagram-service → payment-service →
auth-service). Retention implemented exactly per C1/H5: auth-service hard-deletes the user row (Session
cascades via FK, LoginAttempt untouched by design); automation-service hard-deletes
automations/workflows/workflow_steps/message_templates (FK-cycle-safe order); instagram-service makes a
best-effort Meta webhook-unsubscribe call per account before hard-deleting
accounts/workflow_executions/workflow_execution_steps/message_deliveries; payment-service hard-deletes
entitlement overrides and only those subscriptions with zero payment history, leaving payment-referenced
subscriptions and all `payments` rows untouched (retained). New `users.hard_delete` permission,
SUPER_ADMIN-only. Verified against the real dev stack: all five services rebuilt, three new/changed
migrations applied, full test suites re-run (auth 170+53, payment 263, automation 288, instagram 343+67,
admin 135 — all passing, zero regressions), and a live end-to-end purge proven against a real inserted
row (existed → purged → confirmed gone via both the API and direct SQL).

**Subscription hard delete (C2) — DONE.** `SubscriptionService.hard_delete_subscription` (payment-service)
blocks (409) unless the subscription is already CANCELLED/EXPIRED, and blocks (409) if any `Payment` row
references it — mirrors `AdminPlanService.delete_plan`'s exact reference-protection pattern. New
`DELETE /internal/subscriptions/{id}` route, new admin-service proxy `DELETE /admin/subscriptions/{id}`
gated by a new `subscriptions.hard_delete` permission (SUPER_ADMIN-only, zero explicit grants — same
pattern as `users.hard_delete`). Verified against the real dev stack: both services rebuilt, the new RBAC
migration applied, full suites re-run (payment 267, admin 141 — both up from before by exactly the new
tests added, zero regressions), and live-verified against real rows: a terminal, unreferenced subscription
was successfully hard-deleted (confirmed gone via SQL); a CANCELLED subscription with a real `Payment` row
was correctly refused with `409` and left untouched, then test data cleaned up.

**Revenue + expanded Usage rollups (§8/§9) — DONE.** Implemented exactly per Part J's approved design:
`sendlo_shared.period` (promoted from analytics-service, J5 option (b) — analytics-service's own 4 import
sites repointed, its `test_period.py` re-verified passing unchanged, its full 66-test suite re-run with
zero regressions); additive `Payment.refunded_amount`/`refunded_at` columns (migration `a4c8e1f9d372`,
J2) populated by `record_refunded`; new LIVE-tier `GET /internal/payments/summary` and
`GET /internal/subscriptions/summary` in payment-service; new LIVE-tier `GET /internal/usage/platform/
history` in usage-service (ledger-sourced, no new rollup table); thin admin-service proxies
(`GET /admin/payments/summary`, `GET /admin/subscriptions/summary`, `GET /admin/usage/platform/history`)
reusing the existing `payments.read`/`subscriptions.read`/`usage.read` permissions — zero new RBAC
migrations. `docs/SUPER_ADMIN_ANALYTICS.md` now documents every metric's source/calculation/freshness/
currency/timezone/completeness semantics, both the new LIVE-tier ones and the pre-existing AGGREGATED-tier
ones. Verified against the real dev stack: all four affected images (payment-service, usage-service,
analytics-service, admin-service) rebuilt and redeployed (including force-recreating the
payment/analytics/usage worker siblings sharing those images); the new migration applied; full suites
re-run (payment-service 303 passed, usage-service 41 passed, analytics-service 66 passed, admin-service
148 passed, shared-lib's new `test_period.py` 13 passed — all up from baseline by exactly the new tests
added, zero regressions in anything this phase touched). Live-verified against real inserted/updated rows
via direct SQL + curl with the dev `ADMIN_SERVICE_CREDENTIAL`: (1) a known Gross Revenue figure
(₹5,000.00 captured + a ₹3,000.00 attempted-and-failed payment) reconciled exactly against a direct
`SUM(amount) ... GROUP BY status` query; (2) a payment captured in one period and refunded in a later
period left the first period's Gross Revenue figure byte-for-byte unchanged after the refund landed,
proving no retroactive rewrite of closed-period history; (3) a pre-migration-shaped REFUNDED row
(`refunded_amount`/`refunded_at` both NULL) correctly contributed `0` to Refund Amount for every period
(never a false zero-but-tracked value) while still correctly counting toward Gross Revenue for its capture
period; (4) subscription status distribution and usage history endpoints both verified against real
inserted rows and cleaned up afterward.

**Pre-existing failures found during this phase's full-suite runs, NOT caused by this work** (confirmed via
`git status --porcelain` showing these files untouched): the previously-documented `localhost`-hardcoded
RabbitMQ/Redis test files in payment-service (`test_checkout_service.py`, `test_payment_outbox_worker.py`,
`test_subscription_worker.py`, `test_webhook_service.py`, plus `test_e2e_checkout_to_activation.py`/
`test_e2e_manual_checkout_to_activation.py`, newly observed as sharing the same root cause — 34 failures
total, unchanged count before/after this phase's changes); and, newly observed in shared-lib's own suite
(not run in earlier phases of this project), the same `localhost`-hardcoded pattern in
`test_usage_gate.py`, `test_capabilities.py`, `test_entitlement.py`, and `test_event_bus_idempotency.py`,
plus the already-known-stale `test_payment_events_registry.py` (collection error, pydantic schema drift)
and `test_resolve_usage_period.py::test_inactive_subscription_falls_back_to_free_tier_limits`. None of
these are fixed here, per instruction — recorded for whoever picks up test-infrastructure cleanup next.

This closes **Priority 1 — Finish the core control plane** in full: Free Plan, User hard delete,
Subscription hard delete, Automation + Instagram admin integration, and Revenue + Usage rollups are all
implemented, tested, and live-verified.

**Priority 2 — Notification Platform** (own phase, after P1): the largest genuinely new subsystem in this
project (D6). Sequenced second, not last, because every other phase's "send an email/push about X" need
(subscription expiring, payment failed, workflow failed, IG token expired) depends on it existing —
building it early avoids every P1 item growing a one-off notification hack of its own.

**Priority 3 — Dashboard completion with freshness tiers** (after P1+P2 data sources exist): wire
Revenue/Usage/Notification metrics into `/dashboard/*` with the three-tier freshness model (G2) applied
uniformly, not just to the metrics analytics-service already owns.

**Priority 4 — System Health** (Gate 6–7): the "no more manual `docker inspect`" deliverable — service
health rollup, RabbitMQ queue state (via its management API, not new per-consumer instrumentation), Redis
`INFO`, Postgres migration-version/connection state, build SHA/deploy timestamp exposure, worker liveness.
Sequenced after notification-service exists so its row appears in the health list from day one rather than
being bolted on later.

**Priority 5 — Global Search** (Gate 6–7, after every resource domain above is complete): federated
fan-out across users/subscriptions/plans/payments/automations/Instagram/notification-logs/audit-logs,
executed server-side in admin-service — never direct per-resource DB queries from a frontend.

Alerts, Settings, and Feature Flags (spec §26/§28/§29) remain Gate 6–7 items as in the original Part E,
unchanged by this revision — they're additive and don't block or get blocked by P1–P5.

### G2. Three-tier freshness model (replaces the binary "live vs. cached" framing)

Every dashboard metric must declare exactly one of these tiers, plus `source` and `timestamp`, in its API
response — never presented as generically "live":

| Tier | Definition | Examples | Update mechanism |
|---|---|---|---|
| **LIVE** | Reflects current system state at request time, no aggregation lag | Service health, RabbitMQ queue depth/consumer count, worker liveness, current Instagram-connected-account count | Direct read at request time (health checks, RabbitMQ management API, a `COUNT(*)` query cheap enough to run per-request) |
| **NEAR-REAL-TIME** | Reflects state as of the last write, typically seconds old, no batch aggregation step | Users, subscriptions, payments, workflow executions, notification sends | Direct DB read of the owning service's own table (not a materialized rollup) |
| **AGGREGATED** | Reflects the last completed batch aggregation run, genuinely stale by design | MRR, ARR, growth curves, historical revenue/users, DAU/MAU, conversion, churn | analytics-service's existing hourly aggregation worker; response must carry the aggregation run's own timestamp, not "now" |

This directly satisfies spec §37 (Investor Data Integrity: every metric needs definition + source +
time-window + freshness) without requiring new infrastructure for the tiers that are already
near-real-time or live today — only the *labeling* is new work for those; AGGREGATED-tier metrics are
where analytics-service's existing self-documentation already models the right behavior (A16).

**Every metric response is required to carry a `definition` field, not just `value`/`source`/`timestamp`/
`freshness`** — e.g. `{"value": 425000, "currency": "INR", "source": "payment.subscriptions", "timestamp": "...", "freshness": "AGGREGATED", "definition": "Monthly recurring revenue from active paid subscriptions"}`.
Small, mechanical addition to every dashboard/revenue/usage route built in this project — flagged
explicitly so it isn't dropped for looking "obvious."

### G3. Notification Platform architecture (final — D6/D6a/D6b resolved)

```
        sendlo.events (existing RabbitMQ topic exchange)
                        │
                        ▼
              notification-service
        (new schema `notification`, new container,
         own Alembic history, own workers)
                        │
        ┌───────────────┼───────────────────────┐
        ▼               ▼                       ▼
     Email          Push (provider-          In-App
   (SMTP, reuse      abstracted —              (new `notification`
   existing           see below)                schema table +
   provider                                     unread-count/
   config, new                                  mark-read API)
   template layer)
        │               │                       │
        └───────────────┼───────────────────────┘
                         ▼
                  Delivery Log table
          (status/attempts/provider-message-id;
           never OTP/password/token/secret values)
```

- **Consumes**, does not replace, existing domain events (`SubscriptionExpiredEvent`,
  `PaymentFailedEvent`, `WorkflowStepFailedEvent`, `InstagramStatusChangedEvent`, etc.) — no other
  service's publish side changes; notification-service is purely a new consumer plus its own new
  publish-nothing-back role (it never emits domain events other services react to).
- **Rules table** maps `event_name → notification_type → channels[] → template_id`, editable via the
  admin API (spec §15's own diagram) — this is what makes "workflow.execution.failed → workflow_failed →
  email+push+in-app" data-driven instead of hardcoded per-service, closing the exact gap the spec's §15
  calls out.
- **Template system**: new block-based email editor + versioning (draft/publish/rollback), reusing
  `shared-lib`'s existing allowlist-variable-substitution pattern (`TemplateRenderer`) as the *rendering*
  primitive — already proven safe (no code execution surface), just needs an authoring UI/API and a
  version-history table on top.
- **Push provider abstraction** (per D6b): a single `PushProvider` interface
  (`send(device_token, payload) -> DeliveryResult`) with three concrete implementations —
  `ApnsProvider` (direct HTTP/2 token-based auth to Apple, no FCM intermediary), `AndroidPushProvider`
  (FCM HTTP v1 API in practice — the only production-viable Android transport — but the pipeline
  (`device_registration`, `rules engine`, `delivery log`, `retry/backoff`) never imports anything
  Firebase-specific outside this one file, so a future alternate Android transport is a single-file
  swap), and `WebPushProvider` (Web Push protocol + VAPID, no proprietary gateway). All three read their
  credentials (APNs key/cert, FCM server key, VAPID keypair) from environment/secrets config only — same
  pattern as every existing `*_SECRET`/`*_KEY` setting in the codebase, never hardcoded. Device-token
  model: registration, refresh, multi-device-per-user, invalid-token pruning on provider rejection,
  removal on logout — all built and unit/integration-tested (mocked provider HTTP responses) regardless
  of credential availability. **Real end-to-end delivery against live Apple/FCM/Web-Push endpoints is
  explicitly out of reach until you supply the three credential sets** — every Gate report touching push
  must state this as a known limitation, not silently mark push "done."
- **Delivery**: reuses the existing outbox+DLQ+backoff pattern already proven in `webhook-service`/
  `payment-service` — no new delivery-infrastructure *pattern*, just a new consumer following it.
- **auth-service's existing `EmailSender`/`SmsSender`** are not thrown away — OTP and security-notice
  delivery are latency-sensitive and correctly synchronous today; **recommend leaving OTP/security-notice
  sync and in auth-service** unchanged, and scoping notification-service to every *other* email category
  in the spec's catalog (billing, plans, workflow, Instagram, onboarding) plus all of push/in-app. This
  avoids adding a queue hop to a security-critical, latency-sensitive path for no product benefit.

### G4. Revised navigation IA (supersedes the original spec's nav, reflecting what exists + what's planned)

```
SENDLO ADMIN
├── Dashboard (Overview · Users · Revenue · Messaging · Channels · Growth · Usage · System)
├── Users
├── Billing
│   ├── Plans (incl. Free Plan, Enterprise)
│   ├── Features
│   ├── Subscriptions
│   ├── Payments
│   └── Revenue
├── Product
│   ├── Automations
│   ├── Instagram
│   └── Usage
├── Notifications
│   ├── Overview
│   ├── Email Templates
│   ├── Push Templates
│   ├── In-App
│   ├── Rules
│   ├── Delivery Logs
│   └── Preferences
├── Administration (Admins · Roles · Permissions)
├── Audit Logs
├── Global Search
└── System (Services · PostgreSQL · Redis · RabbitMQ · Workers · Queues · Build Versions · Alerts)
```

Every leaf above already maps to a concrete Gate-2 classification in Part B — nothing here introduces a
navigation item without a corresponding backend work item already scoped.

---

## PART H — SECOND-ROUND REFINEMENTS (post stakeholder review)

Incorporates twelve "must change" items from a second review pass. Extends/sharpens Parts C, D, and G —
where this section adds detail, it does not contradict them.

### H1. Single source of truth

`docs/FREE_PLAN_IMPLEMENTATION_PLAN.md` is superseded by this document (banner added to that file). Its
audit content (§0–§5) remains accurate and is incorporated by reference in §A8; its "Open decisions" are
superseded by this document's Part D (D1–D4). This document is the only place open decisions are tracked
going forward.

### H2. Manual Notification Send (Composer)

New capability, additive to G3's automatic rules-engine path — both share the same delivery engine
(channel providers, template renderer, delivery log, outbox/DLQ), not two parallel systems.

- **Recipient targeting**: single user, explicit user-id list, or a segment filter (plan slug,
  subscription status, active/suspended, Instagram-connected true/false, created-date range,
  usage-threshold — the same filter vocabulary the Users list already exposes via auth-service's
  search/filter, extended with a payment-service plan/subscription join). "All users" is a real, explicit
  segment, never an unbounded default.
- **Channels**: any subset of email/push/in-app (SMS stays OTP-only, unchanged — no broader SMS-broadcast
  requirement exists).
- **Content**: an existing published template (variables auto-filled per recipient) OR ad-hoc content
  (subject/title, body, CTA text+URL, image, deep link) — ad-hoc content still renders through the same
  allowlisted-variable `TemplateRenderer`, never raw HTML injected into a stored, reusable slot.
- **Preview**: desktop/mobile email, push, in-app — reuses the template-authoring preview surface (G3),
  not a separate implementation.
- **Test send**: send-to-self (the acting SUPER_ADMIN's own account/device) required before any real send,
  audited as `notification.test_sent`.
- **Audience estimation**: before confirm, resolve the segment to a per-channel count, accounting for
  missing push tokens and marketing opt-outs (H8's preference tiers) — a read-only query against the same
  segment filter used for the real send, not a separate estimation pipeline.
- **Scheduling**: `send_at` (now or future, explicit timezone) plus `cancel scheduled` while still
  PENDING — a `scheduled_sends` table polled by a worker, same shape as every existing polling worker in
  the codebase (`subscription_worker`, `workflow_worker`), no new infra pattern.
- **Campaign history**: every manual send (and optionally every rule-triggered batch) gets a `Campaign`
  record — audience size, per-channel sent/delivered/failed, status
  (`DRAFT`/`SCHEDULED`/`SENDING`/`COMPLETED`/`CANCELLED`), timestamps — an aggregate rollup of that
  campaign's `Delivery Log` rows, not a separate source of truth.
- **Confirmation gate**: any send whose estimated audience exceeds a configurable threshold (default
  proposal: >100 recipients, tunable in Settings) requires an explicit second confirmation, mirroring the
  spec's own dangerous-action pattern (§32) already required for hard-delete.

### H3. RBAC — `notifications.send` split from `notifications.write`

`notifications.write` governs template/rule/provider authoring; `notifications.send` governs actually
dispatching a manual broadcast — an ADMIN could plausibly build templates without being able to blast the
user base; only SUPER_ADMIN holds both by default. Full updated new-permission list for this project
(extends A4's existing 18): `automations.read`, `instagram.read`, `notifications.read`,
`notifications.write`, `notifications.send`, `system.read`, `settings.read`, `settings.write`,
`feature_flags.read`, `feature_flags.write`, `revenue.read`, `plans.free.write`. (A4's earlier draft list
included a standalone `search.read` — dropped in favor of Global Search reusing each resource's own
existing `.read` permission per result type, so a SUPPORT admin's search results are naturally scoped to
what they can already see.)

### H4. OTP/security templates join the centralized catalog; delivery stays synchronous

Per your correction — "customize every email" includes OTP/security templates — their **content and
rendering** move into notification-service's catalog (editable like any other template), but **delivery
stays synchronous**: auth-service makes a direct internal call to notification-service (new
`POST /internal/render-and-send` or equivalent, same service-to-service credential pattern as every other
internal call in the codebase) rather than publishing an event and waiting on a queue+worker round-trip.
This is the one deliberate exception to "notifications flow through the async rules engine" — justified
because OTP has a real on-screen latency budget a queue hop risks blowing. Every other category in H7's
catalog goes through the standard async event→rule→template→channel→delivery path.

### H5. Hard-delete saga: operation/status tracking + retry/resume

Extends Part C. Every hard-delete creates an `Operation` row (`operation_id`, `type` =
`USER_HARD_DELETE`/`SUBSCRIPTION_HARD_DELETE`, `target_id`, `status` =
`IN_PROGRESS`/`COMPLETED`/`FAILED`/`PARTIALLY_FAILED`, timestamps) with one `OperationStep` child row per
owning service (`service`, `status`, timestamps, `error`). The API returns `202 Accepted` + `operation_id`
— never a bare `200` implying instant completion, keeping the spec's own "never pretend a distributed
operation is atomic" promise mechanically true rather than just documented. `GET /admin/operations/{id}`
reports live per-step status; a failed step is retryable individually
(`POST /admin/operations/{id}/retry`) without re-running already-`COMPLETED` steps, relying on the same
per-route idempotency every existing internal mutation route already has.

### H6. Audit hardening — now a hard requirement

- **`AuditRedactor`**: a shared-lib helper applied at the one place every `*AdminService` already builds
  its audit payload, stripping any key matching a fixed denylist (`password`, `password_hash`, `*_token`,
  `*_secret`, `otp`, `authorization`, `cookie`, `api_key`, `client_secret`) at any nesting depth —
  defense-in-depth on top of, not instead of, the existing hand-picked-safe-fields discipline (A5).
- **Retention policy**: a time-boxed archival job (default proposal: 24 months hot in
  `admin_audit_log`, older rows exported to cold storage — exact window is a compliance/product call,
  confirm before Gate 5) — closes A5's second flagged gap.
- **Mandatory `action_id`/`correlation_id` propagation**: admin-service already generates an `action_id`
  and forwards it as `X-Admin-Action-ID` to the one downstream service it calls per action (A5) — extended
  so every saga (H5) reuses one `action_id` across all of its `OperationStep`s and downstream calls, and
  every downstream service's own audit/log write includes that same id, making full-saga correlation a
  single-field join instead of the manual, per-payload archaeology A5 flagged as today's only option.

### H7. Expanded notification catalog and template blocks

Adopts the fuller catalog as the Gate-5+ target (same MISSING classification as Part B §12/§14, fuller
spec of what MISSING needs to become): Authentication (OTP, welcome, email/phone verification, password
changed/reset, new login, new device, security alert, account suspended/restored/deleted), Onboarding
(welcome, onboarding complete, Instagram connected/disconnected/token-expired), Automation (workflow
created/published/executed/failed/paused/limit-reached), Billing (payment succeeded/failed/refunded,
subscription activated/expiring/expired/cancelled, plan upgraded/downgraded, invoice generated, Enterprise
subscription created), Product (new feature, maintenance, announcement, outage, update), Security
(suspicious login, password/email changed, account locked). Template block palette: Text, Heading, Image,
Logo, Button, Divider, Spacer, Social links, Footer, OTP code, Plan card, Invoice summary, Security
warning, Feature list, Dynamic table — all rendered through the existing allowlist-variable substitution
primitive (G3), never arbitrary HTML/script injection.

### H8. Notification preference tiers

MANDATORY (OTP, security, payment-failure, account-deletion, critical billing — cannot be disabled) /
OPTIONAL (workflow status, Instagram updates, product updates, usage alerts) / MARKETING (promotions,
campaigns) — concrete category assignment for the three-tier framing already present in Part B §18.

### H9. Explicitly reconfirmed unchanged

DB-backed Free Plan / `slug=free` / delete-archive protection / `plans.free.write` /
`FreePlanChangedEvent` / `entitlement:free_plan` / richer seed values (D1) / Enterprise as
manually-managed / Plan≠Subscription separation / Follow Gate single source of truth / standalone
`notification-service` (D6a) / APNs-direct + abstracted-Android + Web-Push/VAPID (D6b) / no hardcoded
credentials / RabbitMQ-based async delivery with retry/DLQ/idempotency / three-tier dashboard freshness
(G2) / read-only-first Automation/Instagram admin (Part B §10/§11 — no mutation actions in the initial
build) / federated (not indexed) Global Search / System Health scope / Feature Flags kept conceptually
separate from plan features / Settings excluding infra secrets / SUPER_ADMIN implicit-all RBAC.

### H10. Deferred, not dropped

L7 (ordinary plan edits republishing to subscribers), platform-wide link-click tracking (currently dead
code — `LinkClickedEvent` is never published; fixing this is a product decision about whether link clicks
should be tracked at all, separate from this project), optimistic locking on `Plan`, a dedicated search
index, and alert-rule authoring beyond spec §26's fixed set all remain out of scope, unchanged from Parts
E/G.

---

## PART I — APPROVAL RECORD + IMPLEMENTATION GUARDRAILS

**Approved 2026-08-17.** Third review round raised no architectural blockers — four implementation-level
tightenings and five standing rules, both adopted as binding constraints on every phase below, not
optional style preferences.

### I1. Tightenings (apply wherever the relevant phase touches this)

- **Campaign/notification idempotency key**: unique constraint on `(campaign_id, recipient_id, channel)`
  for every delivery-log row — a retried "Send" click (e.g. after a client timeout) must not double-send.
- **Campaign `PAUSED` state**: add to H2's status enum (`DRAFT`/`SCHEDULED`/`SENDING`/`PAUSED`/
  `COMPLETED`/`CANCELLED`) — a SUPER_ADMIN can halt a large in-flight campaign mid-send (e.g. delivery
  failure rate spikes) and resume it later without restarting from zero.
- **Broadcast rate limiting**: the notification worker throttles per channel at send time (e.g. capped
  email sends/sec, provider-specific push concurrency, batched in-app inserts) — a 50,000-recipient "All
  Users" send must never fire as a burst of simultaneous provider calls.
- **Preference enforcement is an explicit contract, not implied**: for every manual send, MARKETING-tier
  recipients who opted out are excluded before send (not just before counting), MANDATORY-tier always
  sends, OPTIONAL respects the stored preference — and the audience estimator (H2) must show the
  eligible-vs-excluded breakdown, not just a total.

### I2. Standing implementation rules (every phase, every service)

1. Do not modify existing behavior unless this document explicitly specifies the change.
2. Reuse existing admin-service/RBAC/audit/`/internal/*`-plus-`ADMIN_SERVICE_CREDENTIAL` patterns — no
   new admin mechanism is introduced anywhere in this project (already stated in Part E, restated here as
   a hard rule).
3. Every new destructive or state-changing operation is idempotent and audited.
4. Every notification channel (email/push/in-app, manual or automatic) shares one delivery/idempotency/
   logging pipeline — no per-channel bespoke send path.
5. Never expose secrets/tokens/OTP/passwords in API responses, audit logs, notification logs, campaign
   records, or any admin UI surface — extends A5/H6's redaction requirement to every new surface this
   project adds, not just the audit log.

### I3. Explicitly out of scope, confirmed not to add

Elasticsearch/OpenSearch for admin search, WebSockets, an arbitrary-SQL console, arbitrary RabbitMQ/Redis
command execution, unrestricted workflow mutation from the admin panel, Instagram token viewing, ordinary
(non-Free) plan-edit subscriber propagation (L7), platform-wide link-click tracking, `Plan` optimistic
locking, and a complex alert-rule builder beyond spec §26's fixed set. Consistent with Part E/G/H —
recorded again here as the final scope boundary before implementation begins.

---

## PART J — REVENUE + USAGE ROLLUPS: GATE 4 AUDIT & METRIC DESIGN

**Status: APPROVED 2026-08-18, IMPLEMENTED AND LIVE-VERIFIED.** J1–J4 below record the audit and design as
originally proposed and approved; J5 was resolved as option (b) per explicit approval. See Part G1's
status tracker above for the implementation/verification record (rebuild, migration, full test suites,
live SQL+curl reconciliation).

### J1. Audit findings — what already exists (do not rebuild)

A full-codebase audit of payment-service, usage-service, analytics-service, and admin-service found that
a Revenue dashboard and a Usage dashboard **already exist and are backed by real data**, not
scaffolding/mocks:

- **`GET /admin/dashboard/revenue`** (admin-service, `dashboard.read`) → proxies analytics-service's
  `GET /platform-analytics/revenue`. Backed by `analytics.daily_platform_metrics`, populated hourly by
  `aggregation_worker.py` (3-day trailing lookback, never aggregates "today") from `analytics.raw_events`,
  which is itself fed by payment/subscription domain events off `sendlo.events`. Already computes: `mrr`,
  `arr`, `arpu`, `paid_subscribers`, `new_mrr`, `churned_mrr`, `net_new_mrr`, `payment_success_rate_pct`.
  This is the **AGGREGATED tier** (per Part G2's three-tier freshness model) and is left entirely unchanged
  by this design — it is the correct home for trend/growth data.
- **`GET /admin/usage/platform`** and **`GET /admin/usage/{user_id}`** (admin-service, `usage.read`) →
  proxy usage-service's `internal/usage/platform` / `internal/usage/{user_id}`. Backed by `SUM(quantity)`
  queried live against `usage.usage_ledger` (a durable, append-only, event-sourced ledger — not an
  approximation), scoped to each user's **current billing period only**. Covers `monthly_dm`,
  `monthly_comments`, `monthly_messages`, `automation_runs`. Left unchanged; extended (J3) rather than
  replaced.
- Neither payment-service nor usage-service currently exposes a **date-range aggregate/SUM query surface**
  — `PaymentRepository`/`SubscriptionRepository`/`UsageLedgerRepository` only support single-row lookup,
  pagination, or "current period" queries. This is the actual gap this phase closes — not a missing
  dashboard, but missing exact-figure and historical query methods underneath one.

**Full audit detail** (models, enums, exact fields, event registry) is preserved in this session's audit
agent report and is not reproduced verbatim here; the load-bearing facts are captured in J2 below wherever
they justify a design decision.

### J2. Critical finding that shapes the design: refunds overwrite `Payment.status` in place

`SubscriptionService`/`PaymentService.record_refunded` (payment-service) flips `Payment.status` from
`CAPTURED` straight to `REFUNDED` **on the same row** — there is no separate `Refund` model, and no
`refunded_amount`/`refunded_at` column exists today. Two consequences:

1. A payment captured in month X and refunded in month Y would, if gross revenue were computed as
   `SUM(amount) WHERE status = CAPTURED`, silently vanish from month X's already-closed books the moment
   the refund lands — a retroactive rewrite of historical revenue, which is the opposite of what "gross
   revenue must reconcile against payment-service financial records" requires.
2. The refunded amount and refund timestamp are only ever visible transiently in the webhook payload / the
   `PaymentRefundedEvent` — never persisted in payment-service's own table. This makes "distinguish
   refunds" impossible to answer accurately from the `payments` table as it stands today.

**Proposed fix (additive, non-breaking)**: add two nullable columns to `Payment` —
`refunded_amount: int | None` (paise) and `refunded_at: DateTime(timezone=True) | None` — populated by
`record_refunded` alongside the existing `status = REFUNDED` write. This is the only schema change
proposed in this phase; both columns are nullable and additive, no backfill required (historical refunds
predating this migration simply have `refunded_amount IS NULL`, which the summary query below treats as
"unknown," not zero — see J3).

### J3. New metrics — exact source, calculation, freshness, currency, timezone

All new metrics in this phase are **LIVE tier** (direct SQL against the owning service's own database at
request time) — deliberately, because "reconcile against payment-service financial records" and "usage
ledger rather than approximations" both call for point-in-time accuracy over pre-aggregation, and query
volume here is bounded to admin-dashboard load, not public traffic. This is consistent with, not a
departure from, Part G2's three-tier model: LIVE and AGGREGATED are meant to coexist and answer different
questions (exact reconciliation figures vs. trend charts), not be merged into one blended number.

All `date_from`/`date_to` range parameters are interpreted as **UTC day boundaries**, matching the existing
convention already established by analytics-service's `resolve_period()`. All monetary values remain in
**paise (integer, `Payment.amount`'s existing unit)** with an explicit `currency: "INR"` field echoed on
every response — the codebase is single-currency INR throughout with no FX handling anywhere, and this
phase does not introduce currency conversion; it makes the existing implicit assumption explicit at every
new response boundary instead of silently inheriting it.

**1. Gross Revenue** (payment-service, new)
- Source: `payment.payments`.
- Calculation: `SUM(amount) WHERE captured_at BETWEEN :date_from AND :date_to AND status IN (CAPTURED, REFUNDED)`.
  `REFUNDED` is included deliberately per J2 — the money genuinely arrived in this period; a later refund
  is reported separately (below), not by erasing the original capture from history.
- Freshness: LIVE. Definition: total money actually captured (Razorpay `payment.captured`/
  `subscription.charged`) in the window, before any refunds.

**2. Refund Amount** (payment-service, new — depends on J2's new columns)
- Source: `payment.payments.refunded_amount`/`refunded_at`.
- Calculation: `SUM(refunded_amount) WHERE refunded_at BETWEEN :date_from AND :date_to`. Rows with
  `refunded_amount IS NULL` (refunds recorded before this migration shipped) are excluded and the response
  carries a `refund_data_complete_since` timestamp (the migration's deploy time) so the dashboard can show
  "refunds tracked from this date" rather than implying a false zero for the period before it.
- Freshness: LIVE.

**3. Failed Payment Amount / Count** (payment-service, new)
- Source: `payment.payments`, `status = FAILED`.
- Calculation: `SUM(amount), COUNT(*) WHERE status = FAILED AND created_at BETWEEN :date_from AND :date_to`.
- Definition: attempted, not lost, revenue — no money ever moved. Field name in the response is
  `failed_attempted_amount`, deliberately not `failed_revenue`, so it can't be misread as a loss.
- Freshness: LIVE.

**4. Net Revenue** (derived, not stored)
- Calculation: `gross_revenue - refund_amount` for the same window, computed in the response payload only.

**5. Subscription status distribution** (payment-service, new)
- Source: `payment.subscriptions.status`.
- Calculation: `SELECT status, COUNT(*) FROM subscriptions GROUP BY status` — a live snapshot, not a
  range query (there is no `date_from`/`date_to`; "how many are in each state right now" is inherently a
  point-in-time question). Reports all six enum values explicitly: `PENDING`, `TRIAL`, `ACTIVE`,
  `PAST_DUE`, `CANCELLED`, `EXPIRED` — satisfying "must distinguish active, trial, cancelled, expired, and
  past-due" (plus `PENDING`, the not-yet-authenticated state, included for completeness rather than
  silently dropped).
- Freshness: LIVE. Historical trend of these transitions already exists (analytics-service's daily
  `new_subscriptions`/`cancelled_subscriptions`/`expired_subscriptions` counts) and is untouched.

**6. Usage history (ledger-sourced trend)** (usage-service, new)
- Source: `usage.usage_ledger` (already durable, already indexed on `occurred_at`).
- Calculation: `SELECT date_trunc('day', occurred_at) AS day, metric, SUM(quantity) FROM usage_ledger
  WHERE occurred_at BETWEEN :date_from AND :date_to GROUP BY day, metric`, for the same four metrics
  already exposed today (`monthly_dm`, `monthly_comments`, `monthly_messages`, `automation_runs`).
- Freshness: LIVE/on-demand — queried directly against the ledger at request time, no new rollup table.
  This is a deliberate choice to avoid introducing aggregation infrastructure that duplicates
  usage-service's existing "query-time aggregation, no cron" design (J1) — if admin-dashboard load ever
  makes this expensive, a precomputed daily-summary table is the documented future escalation, not
  something to build preemptively now.
- MRR/ARR/ARPU/new-MRR/churned-MRR/net-new-MRR/payment-success-rate/DAU/WAU/MAU/messages-sent/
  automation-executions/channel-breakdown: **unchanged**, already live via analytics-service.

### J4. New surface area (proposed, not yet built)

- **payment-service**: two new nullable columns on `Payment` (J2); `PaymentRepository` gains
  `sum_captured_in_range`, `sum_refunded_in_range`, `sum_failed_in_range`; `SubscriptionRepository` gains
  `count_by_status`; new route `GET /internal/payments/summary?date_from&date_to` (gross/refund/failed/net);
  new route `GET /internal/subscriptions/summary` (status distribution). `record_refunded` updated to
  populate the two new columns.
- **usage-service**: `UsageLedgerRepository` gains a range-grouped sum method; new route
  `GET /internal/usage/platform/history?date_from&date_to`.
- **admin-service**: `PaymentServiceClient` gains `get_payments_summary`, `get_subscriptions_summary`;
  `UsageServiceClient` gains `get_usage_history`; new routes `GET /admin/payments/summary`
  (`payments.read`), `GET /admin/subscriptions/summary` (`subscriptions.read`),
  `GET /admin/usage/platform/history` (`usage.read`) — all reuse existing permissions, no new RBAC
  migration needed for this phase.
- No new tables, no new worker, no new consumer, no new permission codes.

### J5. Period-resolution reuse — RESOLVED: option (b), approved 2026-08-18

`analytics-service/app/services/period.py`'s `resolve_period()` (accepts `period=today/yesterday/
last_7_days/.../custom` or explicit `date_from`/`date_to`, plus `previous()` for growth-pct comparison) was
the existing, working period-resolution convention, needed unchanged by the two new range-query endpoints
in J4. Two options were presented — (a) duplicate the ~20-line logic into payment-service and usage-service
independently, or (b) promote it into `shared-lib` and re-point analytics-service's import at it. **(b) was
approved and implemented**: the module now lives at `shared-lib/sendlo_shared/period.py`; all four import
sites in analytics-service (`app/api/v1/analytics.py`, `app/api/v1/platform_analytics.py`,
`app/services/creator_analytics_service.py`, `app/services/platform_analytics_service.py`) were repointed;
`app/services/period.py` was deleted; `tests/test_period.py` (analytics-service) now imports from
`sendlo_shared.period` and still passes unchanged, and the full analytics-service suite (66 tests) was
re-run with zero regressions, proving the move changed nothing behaviorally. `shared-lib/tests/
test_period.py` is the new canonical coverage for the shared implementation (13 tests, also passing).

---

## PART F — DOCUMENTATION TO PRODUCE ALONGSIDE IMPLEMENTATION

Per the governing instructions, once Gate 4+ is approved, maintain/create:
- `docs/SUPER_ADMIN_API.md` — full route catalog per phase, superseding the now-stale claims found in A4
- `docs/SUPER_ADMIN_RBAC.md` — permission catalog, corrected for the A4 `subscriptions.write` bug
- `docs/SUPER_ADMIN_AUDIT.md` — action-type catalog + the redaction/retention policy once built
- `docs/SUPER_ADMIN_ANALYTICS.md` — every dashboard metric's definition/source/freshness, per spec §37
- `docs/NOTIFICATION_ADMIN.md` — once the notification system (D6) is scoped and built
- One-line corrections to `docs/ADMIN_BACKEND_AUDIT_REPORT.md` and
  `docs/admin-frontend-integration/02-rbac-and-permissions.md` for the `subscriptions.write` bug (A4)
- One-line correction to `payment-service/app/scripts/seed_plans.py`'s Enterprise docstring (A9)
- Update `docs/frontend-handbook/18-not-implemented.md` §18.10, which is now stale — it says "no admin
  login... do not build any admin-specific navigation branch," contradicted by the entire live
  admin-service (found during the frontend audit)

---

**End of Gate 1 + Gate 2. No code, migration, or test has been written.** All open decisions (D1–D7,
including D6a/D6b) are now resolved and recorded in Part D above:

- Free Plan seeds from the richer feature set (D1); `/admin/plans/free` alias, new `FreePlanChangedEvent`,
  ordinary plan edits untouched (D2–D4).
- Hard user/subscription delete is a saga with per-service retention/anonymization for financial, usage,
  and analytics data — never a blind cross-service `DELETE` (D5).
- Notifications ship as a new standalone `notification-service`, full scope including push, with a strict
  provider-abstraction requirement (direct APNs, Firebase-decoupled Android transport, Web Push/VAPID,
  env-sourced credentials only, real E2E delivery blocked until you supply credentials) (D6/D6a/D6b).
- Automation/Instagram admin integration replicates usage-service's existing pattern exactly (D7).

**Part H (second-round refinements) is now also incorporated**: manual notification send/composer with
segmentation, preview, test-send, scheduling, audience estimation, and campaign history (H2); the
`notifications.send` permission split (H3); OTP/security templates joining the centralized catalog while
keeping synchronous delivery (H4); hard-delete saga operation/status tracking with per-step retry (H5);
audit redaction, retention, and mandatory cross-service correlation IDs as hard requirements, not
optional gaps (H6); the expanded notification catalog and template block palette (H7); and concrete
MANDATORY/OPTIONAL/MARKETING category assignment (H8). Part H §H9/§H10 record what stays unchanged and
what stays explicitly deferred.

**Nothing further is blocked on a decision.** Gate 4 (database foundation) begins as soon as you give
explicit approval to start implementation.
