# Admin Service → Full Control Plane: Implementation Plan

> **Status: PROPOSAL — NOT APPROVED. NO PRODUCTION CODE CHANGED.**
> This document is the output of Phase 0 (audit) and Phase 1 (documentation) of the Admin Service
> upgrade. Per the governing instructions, implementation does not begin until this document is
> explicitly approved.
>
> Companion reading: [`ADMIN_BACKEND_AUDIT_REPORT.md`](ADMIN_BACKEND_AUDIT_REPORT.md) (existing,
> code-grounded audit of admin-service as of the Phase 1.1 hardening pass — still current, this
> document does not repeat its findings, only builds on them) and
> [`admin-frontend-integration/`](admin-frontend-integration/) (the live API contract admin-service
> already exposes).

---

## 0. Headline finding from the audit

The task framing that motivated this document assumes admin-service is starting from close to zero.
**It is not.** admin-service already has: a full RBAC system (6 roles, 11 permission codes, role↔permission
join tables), session-backed JWT auth with refresh rotation, a dedicated audit log
(`admin.admin_audit_log`) that records every mutation (success *and* failure), and a working,
RBAC-gated, audited proxy layer in front of payment-service (plans, subscriptions, entitlement
overrides) and auth-service (read-only user list) and usage-service (usage). **Follow Gate is already
implemented exactly the way this task asks for it to be implemented**: it is a boolean leaf
(`workflow.follow_gate`) inside `Plan.features` JSONB, admin-editable today via the existing
`PATCH /admin/plans/{id}` endpoint, propagated to automation-service and instagram-service via an
event (`EntitlementChangedEvent`) + Redis cache, with zero possibility of the contradictory state the
task worries about (there is only one stored value, not two).

The real gaps are narrower than the task brief assumes:

1. **No user lifecycle management** — no suspend/activate/soft-delete/restore/edit-profile anywhere.
   `auth.users.is_active`/`deleted_at` columns exist but are **unused dead scaffolding**.
2. **No first-class Feature catalog** — feature keys are a hardcoded Python `frozenset`
   (`shared-lib/sendlo_shared/feature_registry.py`), not a database entity. Adding a new feature key
   today requires a shared-lib code change + deploy of every consuming service. This is the one place
   the task's "must not hard-code" requirement is genuinely unmet.
3. **No plan lifecycle beyond active/inactive** — no duplicate, no archive-with-protection, no delete.
4. **Entitlement overrides are subscription-scoped, not user-scoped** — a user with no subscription
   (i.e. every free-tier user) cannot receive an admin override today, because
   `subscription_entitlement_overrides.subscription_id` is `NOT NULL`.
5. **RBAC has no `users.*` permission codes** beyond `users.read`, and no permission codes at all for
   a feature catalog.

Everything below is scoped to closing exactly these gaps, **by extending the existing pattern**
(thin admin-service proxy + owning-service internal API + admin-service-local audit log + RBAC gate),
not by replacing it.

---

## 1. Current Architecture

```
                              ┌──────────────────────┐
   Admin Panel (frontend) ───▶│     admin-service      │
                              │  schema: admin          │
                              │  owns: admin_users,      │
                              │  admin_roles, permissions,│
                              │  role_permissions,        │
                              │  admin_user_roles,        │
                              │  admin_sessions,          │
                              │  admin_audit_log          │
                              └───────────┬───────────────┘
                                          │ HTTP, ADMIN_SERVICE_CREDENTIAL bearer
                                          │ + X-Admin-Service-Identity + X-Admin-User-ID
                     ┌────────────────────┼──────────────────────┬────────────────────┐
                     ▼                    ▼                      ▼                    ▼
             auth-service          payment-service          usage-service      analytics-service
          schema: auth            schema: payment          schema: usage      (unauthenticated,
          owns: users,            owns: plans,              (read-only         Docker-network-gated)
          sessions,                subscriptions,            proxy)
          login_attempts           payments, invoices,
                                    subscription_entitlement_
                                    overrides, webhook_events,
                                    audit_log
```

- **admin-service never touches another service's Postgres schema.** Every read/write to
  user/plan/subscription/payment/usage data goes through that service's own `/api/v1/internal/*`
  routes, authenticated by the shared `ADMIN_SERVICE_CREDENTIAL` (verified by
  `sendlo_shared.security.service_credential.build_admin_service_auth_dependency`). This is a hard
  architectural rule, stated in `service_client.py`'s own docstring, and it is the pattern every
  proposal below preserves.
- **Two independent authorization layers exist and must not be confused**: (a) admin-service's own
  RBAC (`require_permission(code)`) decides whether *this admin* may call *this admin-service route*;
  (b) the shared-secret dependency in the owning service only proves "the caller is admin-service,"
  never "this admin is allowed to do this" — that decision is made once, in admin-service, before the
  downstream call is ever issued.
- **Auth trust domains are deliberately separate.** Admin JWTs and creator JWTs are signed with
  different secrets/audiences (`JWT_AUDIENCE=sendlo-admin-api` vs `sendlo-api`) so a creator token can
  never authenticate to admin-service and vice versa. `AdminUser` lives in `admin.admin_users`, fully
  separate from `auth.users` — there is no way for creator signup/OAuth to produce an admin row.
- **Event bus / RabbitMQ**: admin-service does not publish or consume any event today — none of its
  mutations are asynchronous. payment-service publishes `entitlement.changed` (and the
  subscription-lifecycle event family) on every plan/subscription/override change; automation-service
  and instagram-service each run their own Redis-materializing consumer
  (`capability_cache_consumer.py`, `watermark_cache_consumer.py`) and never call payment-service
  synchronously on a hot path. This event-driven, cache-based entitlement propagation already exists
  and this proposal extends it, not replaces it.
- **Redis**: admin-service's only Redis usage today is rate limiting (login/bootstrap/refresh/password-
  reset), via `sendlo_shared.redis.build_rate_limit_dependency`. No caching, no session storage in Redis
  (sessions are Postgres-backed, `admin_sessions`).
- **Frontend contract**: `docs/admin-frontend-integration/` is the live, generated-from-source API
  contract for the Admin Panel (5 chapters: overview/auth, RBAC, API reference, TypeScript models,
  screens/errors). Every new endpoint in this proposal must be added there before/alongside ship,
  following its existing conventions (exact field names, the shared `APIResponse` envelope, permission
  codes documented per-route).
- **Shared-lib** (`sendlo_shared`) supplies, and every service reuses: JWT issue/verify, Argon2
  password hashing, the `APIResponse`/`AppException` envelope+hierarchy, `Database`/`UUIDPrimaryKeyMixin`/
  `TimestampMixin` (no `SoftDeleteMixin` or `AuditMixin` exists — soft-delete and audit trails are each
  implemented locally per service today), structured JSON logging with request-id propagation,
  `RabbitMQClient`/`EventPublisher`/`EventConsumer` + a typed `EVENT_REGISTRY`, `RedisClient` +
  per-domain cache-entry contracts (`cache/entitlement.py`, `cache/capability.py`, etc.), and the
  `feature_registry.FEATURE_PATHS` / `usage/metric_registry.METRIC_REGISTRY` code-defined catalogs this
  proposal replaces with a DB-backed one (§4, §5).

---

## 2. Current Capabilities

**Admin identity & auth** (`/admin/auth/*`) — bootstrap first Super Admin, login/refresh/logout with
rotating refresh tokens + reuse detection, self-service forgot/reset password (OTP via auth-service,
never learns the caller is an admin), `GET /me` (identity + effective permissions).

**Admin management** (`/admin/admins/*`, `/admin/roles`) — list/create admins, activate/deactivate,
force another admin's password reset, assign/revoke one of 6 fixed roles. Last-Super-Admin deletion/
demotion is guarded (`409 CONFLICT`). Roles themselves are fixed (seeded once, no `POST /roles`).

**Dashboard** (`/admin/dashboard/*`) — unauthenticated-downstream proxy to analytics-service's
platform-analytics endpoints (overview/users/revenue/messaging/channels/growth).

**Users** (`/admin/users/*`) — **read-only**: paginated/searchable list, single-user detail. Proxies
auth-service's `internal_users.py`, which already serializes through a curated `UserResponse` (never
leaks `password_hash`/raw `google_id`).

**Plans** (`/admin/plans/*`) — list, create, update (including editing the `features`/`limits` JSONB
directly — this is how Follow Gate is toggled today). Every create/update is written to
`admin_audit_log` on both success and failure.

**Subscriptions** (`/admin/subscriptions/*`) — list (filterable by status), get/set/delete a per-
subscription entitlement override, manually assign a plan to a user (no checkout), admin-cancel
(optional Razorpay refund). All mutations audited.

**Usage** (`/admin/usage/*`) — read-only, per-user and platform-wide.

**Payments** (`/admin/payments`) — read-only list.

**Audit logs** (`/admin/audit-logs`) — paginated view of admin-service's own audit trail.

---

## 3. Current Limitations

| # | Limitation | Impact |
|---|---|---|
| L1 | No user activate/suspend/soft-delete/restore/profile-edit endpoints anywhere (admin-service or auth-service) | Support/Trust&Safety admins cannot act on a bad-actor or requested-deletion account without direct DB access — exactly what this project exists to eliminate |
| L2 | Feature keys are a hardcoded `frozenset` in shared-lib (`FEATURE_PATHS`) | New feature = code change + deploy across every consuming service; no admin-visible feature metadata (description, type, default) |
| L3 | No plan duplicate/archive/delete | Creating "Pro 2027" from "Pro" requires manually re-typing every field; retiring a plan has no safe path other than `active=false`, which is not distinguishable from "temporarily paused" |
| L4 | Entitlement overrides require an existing `Subscription` row (`subscription_id NOT NULL`) | A free-tier user (no subscription) cannot receive an admin override at all today |
| L5 | RBAC has no `users.suspend`/`users.delete`/`users.restore`/`features.*` permission codes | Even after L1/L2 are built, there's no way to gate them independently of `users.read` |
| L6 | `GET /billing/status`'s and `get_current_plan`'s in-process feature resolution does not merge `features_override` (only `limits` goes through the override merge in that code path — confirmed in `billing_service.py::get_current_plan`), and the free-tier (no-subscription) branch of that same code path doesn't look up an override at all | **Reclassified from "out of scope" to in-scope, in-project**: once user-level overrides must work for free-tier/cancelled users (§8a, scenarios #2–#3), this stops being a cosmetic staleness bug and becomes the mechanism that makes the whole free-tier-override feature actually work end-to-end for the one synchronous read path (`/plans/current`, `/billing/status`) creators themselves see. Must be fixed as part of Phase 2, not deferred. |
| L7 | Updating an existing `Plan`'s `features`/`limits` does not re-publish `entitlement.changed` for already-subscribed users | Existing subscribers' Redis-cached entitlements go stale until their next natural subscription-lifecycle event (renewal, etc.). Pre-existing, out of scope, but directly relevant to plan-editing UX in this project — see §11 |
| L8 | No platform/system settings store | Not in this project's critical path (no concrete requirement given); noted as future work only |

---

## 4. Proposed Architecture

**Guiding principle: extend, don't replace.** Every new capability is built as (a) a new/extended
internal endpoint in the *owning* service, (b) a thin RBAC-gated + audited proxy route in
admin-service, (c) where the owning service already has an event/cache propagation path (payment-
service → `entitlement.changed` → Redis), reuse it — never add a second, parallel mechanism.

```
admin-service                 auth-service                payment-service
─────────────                 ────────────                ───────────────
/admin/users/{id}/status  ──▶ PATCH /internal/users/{id}/status   (NEW)
/admin/users/{id}         ──▶ PATCH /internal/users/{id}          (NEW, narrow field allow-list)
/admin/users/{id}/restore ──▶ POST  /internal/users/{id}/restore  (NEW)

/admin/features/*         ──▶ CRUD  /internal/features            (NEW table: payment.features)
/admin/plans/{id}/features──▶ PUT   /internal/plans/{id}/features (NEW; replaces ad-hoc features PATCH,
                                                                     validates against payment.features
                                                                     instead of the hardcoded frozenset)
/admin/plans/{id}/duplicate──▶ POST  /internal/plans/{id}/duplicate (NEW)
/admin/plans/{id}/archive  ──▶ PATCH /internal/plans/{id}/archive   (NEW; archived_at, additive column)
/admin/plans/{id}          ──▶ DELETE /internal/plans/{id}          (NEW; blocked if ever referenced)

/admin/users/{id}/feature-overrides ──▶ PUT/DELETE /internal/users/{id}/entitlement-overrides (NEW;
                                          generalizes existing subscription-keyed override to user-keyed)
```

No new tables or schema changes in **admin-service** are required except new `permissions` rows
(additive, via migration, exactly the existing pattern for `subscriptions.write`/`usage.read`). All
schema changes land in **auth-service** (none — reuses existing columns) and **payment-service** (one
new table, one additive column, one generalized-but-compatible override table). This must be called
out explicitly per the governing instructions ("if a change requires another service to be modified,
document it first") — it does, and this is that documentation.

**What is deliberately NOT proposed:**

- **No relational `Feature`↔`Plan` junction table.** `Plan.features` stays JSONB. The new
  `payment.features` table is a *catalog* (what feature keys exist, their metadata, default value) —
  assignment/configuration of a feature *on a plan* remains a JSONB write on `Plan.features`, validated
  against the catalog instead of the hardcoded frozenset. This preserves the exact mechanism Follow
  Gate already proves works end-to-end (deep-merge overrides, event propagation, Redis cache) and
  avoids a second parallel "is this feature on" representation that could disagree with the JSONB one
  — precisely the contradictory-state risk the task warns against.
- **No plan versioning system.** Audited and rejected: `Subscription`/billing events already snapshot
  the billing-relevant facts they need (`plan_name`, `amount`, `currency`, `billing_interval`) at
  transition time (`event_version=2`), so editing a live `Plan` row does not rewrite historical
  financial records. The one real risk — editing a plan's `features`/`limits` silently changes what
  *already-subscribed* users are entitled to (L7) — is better solved by fixing the existing
  re-publish gap (out of scope here, flagged for a follow-up) than by introducing full plan versioning,
  which would touch checkout, webhooks, and every consumer's cache-population logic for a problem this
  project did not observe evidence of being a real pain point.
- **No hard/permanent delete of users.** `auth.users.deleted_at` (soft delete) is the ceiling for this
  project. Permanent erasure is a data-retention/legal-compliance decision (right-to-erasure workflows
  typically need to cascade through instagram-service, automation-service, analytics-service, etc.,
  none of which were in scope of this audit) — flagged as an explicit open question for product/legal,
  not built speculatively.

---

## 5. Database Changes

### 5.1 payment-service (new migration chain, head = `e5b9c3a17d84`)

**New table `payment.features`** (replaces the hardcoded `FEATURE_PATHS` frozenset and the display-only
`_FEATURE_CATALOG` list in `plan_service.py` as the source of truth; shared-lib's `feature_registry.py`
becomes a thin cached read-through instead of a hardcoded set — see §11 for the compatibility shim):

| Column | Type | Notes |
|---|---|---|
| `id` | UUID PK | |
| `key` | `String(150)`, NOT NULL, UNIQUE | dotted leaf path, e.g. `workflow.follow_gate` — same namespace convention as today, just DB-backed |
| `name` | `String(255)`, NOT NULL | display label |
| `description` | `Text`, nullable | |
| `type` | `Enum(FeatureType)`, NOT NULL | `BOOLEAN \| NUMERIC \| CONFIG` (numeric/config feature values live at the same JSONB leaf, type is metadata for the admin UI to render the right input) |
| `default_value` | `JSONB`, NOT NULL, default `false` | value assumed when a plan's `features` JSON is silent on this key — new, closes the "default" gap left by pure-presence JSONB semantics |
| `status` | `Enum(FeatureStatus)`, NOT NULL, default `ACTIVE` | `ACTIVE \| DEPRECATED` — deprecated features are rejected on *new* writes but tolerated on read (existing plans referencing them keep working) |
| `is_configurable` | `Boolean`, NOT NULL, default `False` | whether a plan may attach a `configuration` object beyond enabled/disabled (matches the task's `follow_gate: {enabled, configuration}` shape) |
| `created_at`/`updated_at` | timestamps | |

Constraints: unique on `key`. Migration seeds one row per existing `FEATURE_PATHS` entry (16 rows),
`default_value=false` for all except `support.priority` (kept as-is, non-boolean today — audit needed
at implementation time to confirm its current value shape before assigning a default) — a pure data
migration, zero behavior change on day one.

**`payment.plans` — one additive column:**
- `archived_at: DateTime(timezone=True) | None` — nullable, same soft-delete convention as
  `auth.users.deleted_at`. `active` keeps its current meaning (visible in catalog / subscribable);
  `archived_at IS NOT NULL` means "retired, hidden from admin's default plan list, cannot be assigned to
  new subscriptions regardless of `active`, cannot be un-archived except by a Super Admin action that
  is itself audited." Fully additive — no existing query is affected until this project's new code
  starts filtering on it.

**`payment.subscription_entitlement_overrides` — generalize from subscription-keyed to user-keyed:**

| Change | Detail |
|---|---|
| Add `user_id: PG_UUID` | NOT NULL after backfill; backfilled from `subscriptions.user_id` for every existing row (1:1, since `subscription_id` was already unique) |
| Add unique index `uq_entitlement_overrides_user_id` on `user_id` | Replaces the uniqueness guarantee currently held by `subscription_id` |
| Relax `subscription_id` to nullable | Kept only as denormalized audit context (which subscription was active when the override was set) — no longer the join key. A free-tier user's override row simply has `subscription_id = NULL`. |
| Drop unique index on `subscription_id`, keep as plain indexed FK (nullable) | |

This is the change flagged in L4. It is the one genuinely structural change in this proposal and is
called out for explicit approval separately — see §11's rollout plan, which sequences it as an
additive/backward-compatible migration (old subscription-keyed reads/writes keep working during a
transition window) rather than a breaking one.

### 5.2 auth-service — no schema change

`is_active` and `deleted_at` already exist on `auth.users` (present since the very first migration,
`919b1777f43f_init.py`). `UserRepository.soft_delete()` already exists and is correctly implemented —
it is simply never called. This project wires it up; no migration needed.

Suspend and soft-delete (§8a, scenarios #7/#9) both require revoking every active `auth.sessions` row
for the target user in the same transaction as the status flip — a new `SessionRepository.revoke_all_for_user(user_id)`,
directly mirroring the existing `revoke_all_for_admin` used today by admin-service's own force-password-reset
flow. No new table; reuses `auth.sessions.revoked_at`, already present and already the exact mechanism
that column exists for.

Only a **narrow, explicit allow-list** of profile fields becomes admin-editable via the new
`PATCH /internal/users/{id}` (proposed: `name`, `phone`). `email` is deliberately excluded from this
first pass — auth-service's login/lookup path treats email as a verified, uniquely-indexed identifier
tied to `email_verified_at`; changing it as an admin needs its own reasoned design (does it reset
verification? notify the old address? is it audit-critical enough to need a two-step confirm?) that
this document should not decide speculatively. Flagged as an open question for follow-up, not blocked
entirely — just not in this first implementation slice.

### 5.3 admin-service — additive permission-catalog migrations only

New permission codes, seeded via new migrations (same pattern as `c3d8f2a591b7`/`d4e9f7a2b5c1`), no new
tables:

`users.update`, `users.suspend`, `users.delete`, `users.restore`, `features.read`, `features.write`,
`plans.delete` — see §7 for the full table with role grants.

---

## 6. API Specification

All new routes follow the existing `/api/v1/admin/*` mount, the shared `APIResponse` envelope, and the
existing audit convention (mutations always logged, both outcomes; reads never logged). "Downstream"
column shows the new/changed owning-service internal route each admin-service route proxies.

### 6.1 Users

| Method | Path | Purpose | Permission | Downstream | Audit event |
|---|---|---|---|---|---|
| GET | `/admin/users` | *(unchanged)* | `users.read` | `GET /internal/users` | — |
| GET | `/admin/users/{id}` | *(unchanged)* | `users.read` | `GET /internal/users/{id}` | — |
| PATCH | `/admin/users/{id}` | Edit `name`/`phone` | `users.update` | `PATCH /internal/users/{id}` (NEW) | `USER_UPDATED` |
| PATCH | `/admin/users/{id}/status` | Body `{active: bool, reason?: str}` — activate/suspend | `users.suspend` | `PATCH /internal/users/{id}/status` (NEW) | `USER_SUSPENDED` / `USER_ACTIVATED` |
| DELETE | `/admin/users/{id}` | Soft-delete. Body `{reason: str}` (required) | `users.delete` | `DELETE /internal/users/{id}` (NEW, sets `deleted_at`) | `USER_DELETED` |
| POST | `/admin/users/{id}/restore` | Undo soft-delete | `users.restore` | `POST /internal/users/{id}/restore` (NEW, clears `deleted_at`) | `USER_RESTORED` |
| GET | `/admin/users/{id}/plan` | Resolved plan + effective features/limits for this user | `users.read` | `GET /internal/subscriptions?user_id=` + plan lookup (existing routes, new admin-service composition) | — |
| GET | `/admin/users/{id}/feature-overrides` | Current override for this user | `users.read` | `GET /internal/users/{id}/entitlement-overrides` (NEW, user-keyed) | — |
| PUT | `/admin/users/{id}/feature-overrides` | Set/replace override. Body `{features_override, limits_override, note}` | `subscriptions.write` (reused — same mechanism, see §7 rationale) | `PUT /internal/users/{id}/entitlement-overrides` (NEW) | `FEATURE_OVERRIDE_CREATED` |
| DELETE | `/admin/users/{id}/feature-overrides` | Remove override | `subscriptions.write` | `DELETE /internal/users/{id}/entitlement-overrides` (NEW) | `FEATURE_OVERRIDE_REMOVED` |

Error cases (all new mutation routes): `404` unknown user id; `409` (e.g. suspending an already-
suspended account is idempotent-success, not an error — matches existing `set_active` pattern in
`AdminManagementService`, but restoring a never-deleted user is a `409 CONFLICT`); `422` invalid body
(e.g. `reason` empty on delete); `403` missing permission. Deleting a user does **not** cascade to
instagram/automation/payment data — those services keep their own `user_id` references intact (no FK
exists cross-service by design); a soft-deleted user's active subscription is left as-is by this
endpoint (a separate decision — cancel-on-delete vs. leave-running-until-period-end — is a product
call, not an engineering default; proposed default: **leave running**, matching "soft delete ≠
service termination," with a follow-up admin action (`subscriptions.write`) to cancel if desired).

### 6.2 Features (new resource)

| Method | Path | Purpose | Permission | Downstream | Audit event |
|---|---|---|---|---|---|
| GET | `/admin/features` | List feature catalog | `features.read` | `GET /internal/features` (NEW) | — |
| POST | `/admin/features` | Create a feature (`key`, `name`, `description`, `type`, `default_value`, `is_configurable`) | `features.write` | `POST /internal/features` (NEW) | `FEATURE_CREATED` |
| PATCH | `/admin/features/{id}` | Update metadata (never `key` — creation-only, like `Plan.slug`) | `features.write` | `PATCH /internal/features/{id}` (NEW) | `FEATURE_UPDATED` |
| PATCH | `/admin/features/{id}/status` | Deprecate/reactivate | `features.write` | `PATCH /internal/features/{id}/status` (NEW) | `FEATURE_UPDATED` |

`DELETE` is deliberately not offered — a feature key that has ever appeared in any `Plan.features` JSON
cannot be safely removed without risking silently orphaning that JSON (the same referential-integrity
concern the task raises for plans). `status = DEPRECATED` is the safe-destructive-operation substitute,
mirroring the `archived_at` pattern for plans.

### 6.3 Plans

| Method | Path | Purpose | Permission | Downstream | Audit event |
|---|---|---|---|---|---|
| GET | `/admin/plans` | *(unchanged)* | `plans.read` | `GET /internal/plans` | — |
| POST | `/admin/plans` | *(unchanged)* | `plans.write` | `POST /internal/plans` | `PLAN_CREATED` |
| PATCH | `/admin/plans/{id}` | *(unchanged — pricing/config fields, excluding `features`, see next row)* | `plans.write` | `PATCH /internal/plans/{id}` | `PLAN_UPDATED` |
| PUT | `/admin/plans/{id}/features` | Set a plan's full feature configuration. Body: `{"workflow.follow_gate": {"enabled": true, "configuration": {...}}, ...}`, keys validated against `payment.features` (replacing the current hardcoded-frozenset validation inline in the existing `PATCH` handler — same validation *point*, new validation *source*) | `plans.write` | `PUT /internal/plans/{id}/features` (NEW; existing `PATCH /internal/plans/{id}` keeps accepting `features` too, for one deprecation window — see §11) | `PLAN_UPDATED` |
| POST | `/admin/plans/{id}/duplicate` | Clone a plan. Body: `{new_slug, new_name}`. Copies `description, amount, currency, billing_interval, trial_days, limits, features, display, allow_auto_subscription, allow_manual_payment, customizable` — never `provider_plan_id` (Razorpay id, must be lazily recreated for the clone) and never any subscription linkage | `plans.write` | `POST /internal/plans/{id}/duplicate` (NEW) | `PLAN_CREATED` (with `metadata.duplicated_from`) |
| PATCH | `/admin/plans/{id}/archive` | Archive (sets `archived_at`); idempotent | `plans.delete` (see §7) | `PATCH /internal/plans/{id}/archive` (NEW) | `PLAN_UPDATED` (action detail: archived) |
| PATCH | `/admin/plans/{id}/restore` | Un-archive | `plans.delete` | `PATCH /internal/plans/{id}/restore` (NEW) | `PLAN_UPDATED` (action detail: restored) |
| DELETE | `/admin/plans/{id}` | Hard delete — **only if the plan has never been referenced** by any `subscriptions.plan_id` or `subscriptions.pending_plan_id` row (any status, including cancelled/expired — historical integrity) | `plans.delete` | `DELETE /internal/plans/{id}` (NEW, `409 CONFLICT` with a count if referenced) | `PLAN_DELETED` |
| GET | `/admin/plans/{id}/users` | Paginated list of users currently on this plan (via active subscriptions) | `plans.read` | `GET /internal/plans/{id}/subscriptions` (NEW) or compose from existing `GET /internal/subscriptions?plan_id=` (extend existing filter) | — |

### 6.4 Subscriptions — unchanged

Existing routes already cover admin-assign, admin-cancel, and (via the generalized §6.1 endpoints)
overrides. No new subscription routes proposed.

### 6.5 Audit logs — unchanged

`GET /admin/audit-logs` already exists and requires no change; every new `action` string above is a new
*value*, not a new *route*.

---

## 7. Authorization Model

**Extend, don't redesign.** The existing model — admin holds N roles, effective permission = union of
each role's permissions, `SUPER_ADMIN` implicitly holds all — is sound, tested, and matches this
project's needs. New permission codes, additive via migration:

| Code | Grants | Rationale for a *new* code vs. reusing an existing one |
|---|---|---|
| `users.update` | `PATCH /admin/users/{id}` | Distinct from `users.read`; a Support admin who can search users shouldn't automatically be able to rename them |
| `users.suspend` | `PATCH /admin/users/{id}/status` | Kept separate from `users.update` — suspension is a trust-and-safety action, not a profile edit, and deserves its own audit-visible grant (mirrors `admins.manage` vs `roles.manage` being split in the existing seed data for the same reason) |
| `users.delete` | `DELETE /admin/users/{id}` | Most destructive user action — separate code so it can be withheld even from an admin who can suspend |
| `users.restore` | `POST /admin/users/{id}/restore` | Kept separate from `users.delete` deliberately — "can undo a deletion" is a materially lower-trust grant than "can delete," useful for a Support role that should be able to reverse an accidental/appealed deletion without being able to perform one |
| `features.read` | `GET /admin/features` | New resource |
| `features.write` | `POST`/`PATCH /admin/features*` | New resource; kept separate from `plans.write` — defining what a feature *is* (global catalog) is a materially different blast radius than configuring it on one plan |
| `plans.delete` | archive/restore/hard-delete a plan | Separate from `plans.write` (create/update pricing) — deliberately higher bar, since archiving/deleting affects every future subscriber, not just the plan's own fields |
| *(reused)* `subscriptions.write` | user-level feature-override grant/revoke (§6.1) | The mechanism is unchanged (still an entitlement-override write) — only its key changed from subscription-id to user-id. Introducing a new permission code for the same operation with the same current grantees would be churn without a security benefit; documented here so the choice isn't mistaken for an oversight |

**Proposed role grants for the new codes** (extending, not replacing, the existing seed table in
`f3a8c2d1e6b9_init.py`):

| Role | users.update | users.suspend | users.delete | users.restore | features.read | features.write | plans.delete |
|---|---|---|---|---|---|---|---|
| SUPER_ADMIN | ✓ (implicit) | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| ADMIN | ✓ | ✓ | — | ✓ | ✓ | ✓ | — |
| SUPPORT | ✓ | ✓ | — | ✓ | ✓ | — | — |
| FINANCE | — | — | — | — | ✓ | — | — |
| ANALYST | — | — | — | — | ✓ | — | — |
| OPERATIONS | ✓ | ✓ | — | ✓ | ✓ | — | — |

Rationale: `users.delete` and `plans.delete` are withheld from every role except SUPER_ADMIN by
default — both are the two genuinely hard-to-reverse operations this project introduces, and the
existing codebase's own convention (last-Super-Admin guards, `admins.manage` restricted) is to keep the
truly destructive surface narrow at launch and widen it later if a real workflow need shows up, not
speculatively. This table is a proposal, not a decision — happy to adjust per product's actual support-
team structure before implementation.

**No changes to the authentication model, JWT scheme, session model, or trust-domain separation.**
None of this project's requirements touch identity — only what an already-authenticated, already-RBAC-
checked admin may do.

---

## 8. Feature/Plan Model

**Effective feature resolution — precedence (formalizing what §4/§5 build):**

```
Feature Catalog default_value          (payment.features.default_value)
        ↓  (used only when a key is entirely absent from the plan's JSON)
Plan Feature                            (payment.plans.features JSONB)
        ↓  (deep-merged, override wins per-key — existing compute_effective_features)
User Override                           (subscription_entitlement_overrides.features_override,
                                          now user_id-keyed per §5.1)
        ↓
Effective Feature
```

This is the existing `compute_effective_features` deep-merge (`app/services/effective_limits.py`),
**unchanged in mechanism** — the only new layer is the catalog default, which fills gaps rather than
overriding anything (a plan that explicitly sets a key always wins over the catalog default). No
contradictory-state risk: at every layer there is exactly one stored value per key, and the merge order
is fixed and total (every key resolves to exactly one effective value, never "undefined vs. false"
ambiguity, because the catalog guarantees a default for every known key).

**Response shape** (matches the task's own example, and existing `EntitlementChangedEvent`/cache-entry
shape — no new wire format invented):

```json
{
  "user_id": "...",
  "plan": "pro",
  "features": {
    "workflow": { "follow_gate": true, "builder": true },
    "instagram": { "public_reply": true }
  },
  "limits": { "automations": 100, "monthly_dm": 20000 },
  "period_start": "...",
  "period_end": "..."
}
```

For a `follow_gate`-style feature marked `is_configurable=true` on the catalog, the value at that leaf
becomes an object (`{"enabled": true, "configuration": {"required": true}}`) instead of a bare boolean
— `is_configurable` is metadata the admin UI uses to decide which input to render; storage/merge
mechanics are identical either way (JSONB deep-merge doesn't care about the leaf's internal shape).

**Follow Gate specifically**: no change to its current implementation. It already satisfies the task's
requirement in full — `payment.features` gets one new catalog row (`key="workflow.follow_gate"`,
backfilled from the existing frozenset entry), and every consumer (automation-service's
`_validate_follow_gate_availability`, instagram-service's `WorkflowEngine._start_follow_gate`) keeps
reading `features.workflow.follow_gate` from the Redis entitlement cache exactly as today. Zero changes
to automation-service or instagram-service are proposed by this project.

**Plans stay JSONB-configured, not relationally normalized** (§4's rejected-alternative). A plan is:
identity/pricing fields (typed columns, unchanged) + `limits` (flat JSONB, validated against
`METRIC_REGISTRY`, unchanged) + `features` (nested JSONB, validated against the new `payment.features`
table instead of the frozenset). "Arbitrary combination of features" (task requirement — custom plans)
is already fully supported by this shape today; this project only makes the *validation source* dynamic
instead of code-defined.

### 8a. Entitlement override precedence & lifecycle (required reading before the §5.1 migration)

**Precedence, restated unambiguously.** There is no independent "subscription-level" entitlement layer
in this system — a subscription carries no feature values of its own, only a `plan_id`. So the chain is:

```
Feature Catalog default_value        (payment.features.default_value — used only for keys the plan is silent on)
        ↓
Plan features                        (resolved plan: the user's active subscription's Plan.features,
                                       OR the Free-tier default if the user has no active subscription —
                                       these are the same JSONB shape, just a different source row)
        ↓
Admin user override                  (subscription_entitlement_overrides.features_override, user_id-keyed)
        ↓
Effective entitlement
```

The override is **user-keyed and plan-independent by design** — that is the entire point of the L4 fix.
It does not belong to a subscription, a plan, or a billing state; it is a statement about *this user*,
full stop. Every scenario below follows directly from that one sentence.

**The propagation gap this section exists to close.** Today, `entitlement.changed` only fires on a
*subscription* lifecycle transition (`SubscriptionService`'s existing transitions: create, activate,
renew, cancel, expire, admin-assign, admin-cancel, plus the existing `republish_entitlement` call on
override set/delete). A user who has **never** had a `Subscription` row — true free tier — triggers
**none** of those. If we ship user-keyed overrides without changing anything else, setting an override
for a never-subscribed user would write the row correctly but **no consumer would ever see it** — no
event fires, so automation-service's and instagram-service's Redis caches never populate, and
`get_effective_features` would keep returning the free-tier default forever, silently ignoring the
override. This is a real bug the naive version of this migration would ship, not a hypothetical.

**Required fix, added to §5.1/§6.1's scope**: `EntitlementOverrideService` (payment-service) gets a new
`republish_entitlement_for_user(user_id)` method — a generalization of the existing subscription-scoped
`republish_entitlement` — that resolves the user's *current* state (active subscription's plan, or the
free-tier default if none) exactly like `get_current_plan` does, merges in the override, and publishes
`EntitlementChangedEvent` with `subscription_id=None`/`subscription_active=False` when there is no
subscription. `PUT`/`DELETE /internal/users/{user_id}/entitlement-overrides` call this **unconditionally**
on every write, regardless of whether the user has a subscription. This is the one piece of new
*behavior* (not just schema) required to make user-keyed overrides actually work for the free-tier case
the whole change exists to support — calling it out explicitly since it's easy to migrate the table and
miss that the publish side also needs to stop assuming a subscription exists.

**The nine scenarios, answered explicitly:**

| # | Scenario | Effective-entitlement behavior | Mechanism |
|---|---|---|---|
| 1 | **User changes plan** (upgrade/downgrade, self-serve or admin-assign) | Override **persists unchanged** across the plan change — it's user-keyed, not plan- or subscription-keyed. New effective value = new plan's features deep-merged with the *same, untouched* override row. | Existing `_entitlement_event` construction (fires on every subscription transition) now looks up the override by `user_id` instead of `subscription_id` — same call site, new lookup key. No new logic needed beyond the key change. |
| 2 | **User cancels subscription** | Override **persists**. Effective features become free-tier defaults deep-merged with the still-active override — e.g. an admin-granted `follow_gate=true` survives a downgrade to Free unless explicitly removed. | Cancellation already fires `entitlement.changed` (existing `SubscriptionCancelledEvent`-adjacent `_entitlement_event` call) — override lookup by `user_id` picks it up automatically once the free-tier-default branch also merges the override (today's free-tier in-process path in `billing_service.py` does **not** merge overrides at all — L6 gap; this must be fixed as part of this change, not left as pre-existing, since it now controls whether admin overrides work for cancelled/free users at all, which is core to this feature, not a cosmetic bug) |
| 3 | **User becomes Free** (never subscribed, or subscription expired with no renewal) | Same as #2 — free-tier default deep-merged with override, override persists indefinitely until an admin removes it. | For a user who **never** subscribed, no lifecycle event exists to trigger this merge — this is exactly the propagation gap fixed above: the override-write endpoint itself must publish, since nothing else will. |
| 4 | **Admin removes override** | Row deleted; effective reverts immediately to plan-or-free-tier defaults, no residue. | `DELETE /internal/users/{user_id}/entitlement-overrides` → `republish_entitlement_for_user` (unconditional, per above) |
| 5 | **Admin changes the overridden feature** | `PUT` **replaces the row wholesale** (matches existing `EntitlementOverrideService` set semantics — not a partial patch; omitted keys in the new `features_override`/`limits_override` body revert to plan defaults, they are not preserved from the prior override). This must be surfaced clearly in the Admin Panel UI (pre-fill the form with the current override, don't submit a diff) since it's a common source of "I only meant to change one field and the rest silently reset" bugs. | `PUT /internal/users/{user_id}/entitlement-overrides` (idempotent replace) → republish |
| 6 | **Plan is archived** | **No effect** on any existing subscriber or override. `archived_at` only blocks *new* subscriptions/admin-assigns to that plan; it never touches `Subscription` rows already pointing at it, and never touches override rows (which don't reference a plan at all). | Purely additive column, read only at assignment time (checkout, admin-assign), never at resolution time |
| 7 | **User is suspended** | Entitlement *resolution* is unaffected — `is_active`/`deleted_at` are account-status flags, orthogonal to what plan/override a user has on file, and `GET /admin/users/{id}/plan` must keep working identically for a suspended user (support needs to see what they'd get back if reinstated). *Access* is cut off at a different layer: suspend must **revoke all of that user's active `auth.sessions` rows** (mirroring the existing `revoke_all_for_admin` pattern already used for admin password resets), not add a second enforcement check into every downstream service. One enforcement point (valid session required) is preferable to duplicating "is this user suspended" into automation-service's and instagram-service's hot-path entitlement checks. | New: `AuthService.suspend_user` calls `SessionRepository.revoke_all_for_user` (mirrors existing admin-side method) in the same transaction as setting `is_active=False` |
| 8 | **User is restored** | Entitlement/override state is untouched (was never modified by suspend). Sessions are **not** un-revoked — matches the existing "revoke on state change, re-authenticate to get back in" convention (same as admin force-password-reset) — the user must log in again post-restore. | `is_active=True`; no session or override side-effect |
| 9 | **User is soft-deleted** | Same session-revocation as suspend (#7) — deletion cuts off access immediately. The override row is **not** cascade-deleted — soft-delete is reversible via restore, and losing the override on delete would mean restore doesn't actually restore prior state. (If permanent/hard delete is ever built — explicitly out of scope today, §4 — *that* operation would need to cascade-delete the override row along with everything else; not a concern while only soft-delete exists.) | `deleted_at` set + session revocation; override row untouched |

**One consequence worth stating plainly**: because overrides are user-keyed and plan-independent,
**an override is the single most durable piece of state in this whole model** — it outlives plan
changes, cancellations, and even (soft) deletion. The only things that remove it are an admin explicitly
deleting it (#4) or replacing it (#5). This is the correct design for "an admin override is a statement
about the user," but it means the Admin Panel's user detail screen must always surface "this user has an
active override" prominently (not buried in a separate tab) precisely because it's easy for a second
admin, months later, to be confused why a Free-tier or newly-downgraded user still has `follow_gate`
enabled.

---

## 9. Audit Model

No schema change to `admin.admin_audit_log` — its existing shape (`admin_user_id, action, target_type,
target_id, payload JSONB, created_at`) already accommodates everything this project adds; it is
intentionally generic. New `action` values only:

`USER_UPDATED`, `USER_SUSPENDED`, `USER_ACTIVATED`, `USER_DELETED`, `USER_RESTORED`, `FEATURE_CREATED`,
`FEATURE_UPDATED`, `PLAN_CREATED` (extended, now also fires on duplicate), `PLAN_UPDATED` (extended, now
also fires on features-PUT/archive/restore), `PLAN_DELETED`, `FEATURE_OVERRIDE_CREATED`,
`FEATURE_OVERRIDE_REMOVED`.

**Convention carried forward unchanged** (from `PlanAdminService`/`EntitlementOverrideAdminService`,
already proven): every proxied mutation writes its own admin-service audit record **before or
immediately after** the downstream call, **on both success and failure** (`payload.success: bool`,
`payload.error` on failure), correlated with the owning service's own audit trail (payment-service's
`payment.audit_log`, or auth-service's — auth-service does not currently have one, see §11) via a shared
`action_id`, never merged into one record. Destructive operations (`USER_DELETED`, `PLAN_DELETED`,
`USER_SUSPENDED`) require a non-empty `reason`/`note` field in the request body, stored in `payload` —
extending the pattern `EntitlementOverrideRequest.note` already established (currently optional there;
proposed as **required** for the new destructive actions specifically, optional elsewhere).

**Never logged**: `password_hash`, raw tokens/OTP codes, `google_id`. Every new payload is built from
already-curated response schemas (`UserResponse`, `PlanResponse`, `FeatureResponse`) — the same
guarantee auth-service's existing `UserResponse` already provides (§3, "confirmed safe today" in the
audit) — never from raw ORM `__dict__`/`model_validate` on an internal model.

**auth-service gap worth flagging (not blocking)**: unlike payment-service, auth-service has no
`payment.audit_log`-equivalent table today — its own mutations (once §6.1's new endpoints exist) will
only be visible via admin-service's audit log, with no independent auth-service-side record to cross-
reference. This asymmetry already exists implicitly (auth-service's other internal writes, e.g. via
OTP-driven password reset, aren't separately audited in auth-service either) and is out of scope to fix
here, but is worth auth-service's own team knowing about before this ships.

---

## 10. Security Model

- **Authentication**: unchanged. All new admin-service routes sit behind the existing
  `get_current_admin_token` dependency; all new owning-service internal routes sit behind the existing
  `build_admin_service_auth_dependency` shared-credential check. No new auth mechanism introduced.
- **Authorization**: every new route gated by `require_permission(code)` per §7's table — no route is
  ever reachable by "being logged in" alone, matching existing convention (100% of current mutation
  routes are permission-gated; this project maintains that invariant at 100%).
- **Privilege escalation prevention**: unchanged guard pattern (last-Super-Admin protection) extends
  naturally — no new escalation surface is introduced by this project (it adds no new admin-role/
  permission-editing capability; role/permission catalogs remain fixed, per `ADMIN_BACKEND_AUDIT_REPORT.md`
  §3's explicit finding that this is deliberate for the current MVP scope. If a future phase wants
  dynamic roles, that is a separate proposal).
- **Input validation**: all new request bodies are Pydantic schemas with explicit field allow-lists
  (mirroring `PlanUpdateRequest`'s existing pattern of excluding creation-only fields). Feature/limit
  keys validated against the DB-backed catalog at write time (server-side, not just client-side),
  exactly like today's frozenset check — the validation *point* doesn't move, only its *source*.
- **IDOR prevention**: every user/plan/feature/subscription lookup is by UUID (non-guessable), and every
  admin-service route re-derives the target from the URL path, never trusts a client-supplied id
  embedded in the body for authorization purposes (matches existing `entitlement_override_admin_service.py`
  pattern, which takes `subscription_id` from the path, not the body).
- **Rate limiting**: no new rate-limited surface needed — these are all authenticated, RBAC-gated admin
  actions behind a login that's already rate-limited; volumetric abuse risk is materially different from
  the public `/auth/*` surface these limits currently protect. Not proposing new limits without a
  demonstrated need.
- **Sensitive-data protection**: covered in §9 (audit) and unchanged from existing `UserResponse`/`PlanResponse`
  serialization discipline — no raw ORM objects ever cross a service boundary.
- **Destructive-operation protection**: soft-delete only for users (never hard delete, §4); plan hard-
  delete is reference-count-gated (`409` if ever subscribed, at any status); required `reason`/`note`
  for delete/suspend; audit trail on every attempt including failed ones. No frontend-only confirmation
  is relied upon — every guard above is enforced server-side.
- **Audit integrity**: unchanged from the existing `AuditLogRepository.record()` pattern, which commits
  immediately (not deferred to the outer request transaction) specifically so a "record, then re-raise"
  call site's audit entry survives the exception it's about to propagate — this project's new mutation
  services reuse that exact repository/pattern, not a new one.
- **Transaction handling**: each new admin-service mutation follows the existing shape — RBAC check →
  downstream HTTP call (payment-service/auth-service's own transaction owns its row-level atomicity) →
  admin-service audit write (its own, immediately-committed transaction). No new distributed-transaction
  risk is introduced beyond what already exists for plan/subscription mutations today (i.e., an audit
  write can in principle fail after a successful downstream mutation — an existing, accepted risk, not
  newly introduced).

---

## 11. Migration/Compatibility Plan

**Sequencing, to avoid ever breaking a running admin-service or a running Admin Panel frontend mid-
deploy:**

1. **payment-service**: ship `payment.features` table + seed migration (pure additive, zero behavior
   change — nothing reads it yet). Ship `plans.archived_at` (additive column, default NULL, zero
   behavior change). Ship `subscription_entitlement_overrides.user_id` as **nullable** initially, with a
   backfill migration populating it from `subscriptions.user_id`, *before* flipping it to `NOT NULL` +
   unique in a second migration — standard two-phase nullable-then-tighten pattern to avoid locking/
   failing on any row inserted between deploy and backfill.
2. **payment-service**: ship the new internal routes (`/internal/features/*`, `/internal/plans/{id}/duplicate`,
   `/internal/plans/{id}/archive`, `/internal/plans/{id}/features`, `/internal/users/{id}/entitlement-overrides`)
   **additively** — the existing `/internal/subscriptions/{id}/entitlement-overrides` routes and the
   existing inline `features` validation inside `PATCH /internal/plans/{id}` keep working unchanged
   through a deprecation window (proposed: until the Admin Panel frontend has migrated, then removed in
   a follow-up cleanup PR, not this one).
3. **auth-service**: ship the new internal routes (`PATCH /internal/users/{id}`,
   `PATCH /internal/users/{id}/status`, `DELETE /internal/users/{id}`, `POST /internal/users/{id}/restore`)
   — purely additive, no schema change, wires up the already-existing `UserRepository.soft_delete()`.
4. **admin-service**: ship new permission-code migrations, new schemas/services/routes calling the
   now-live downstream endpoints, new audit `action` values. This is the only step where admin-service's
   own deployable changes — and it depends on steps 1–3 already being live in the target environment,
   same dependency ordering the existing admin-service already has on payment-service/auth-service today
   (admin-service's tests already run against the real downstream services, per `ADMIN_BACKEND_AUDIT_REPORT.md`).
5. **Admin Panel frontend**: update `docs/admin-frontend-integration/` chapters 3/4 with the new routes/
   models *before* frontend implementation starts (matching the existing "generated from source, ground
   truth contract" discipline), then build against it.

**Nothing in this plan requires downtime, a maintenance window, or invalidates any existing session,
subscription, or plan.** Existing `/admin/plans` `PATCH` behavior for `features` keeps working during
the transition (step 2) so no in-flight Admin Panel deploy breaks. The `subscription_entitlement_overrides`
migration (step 1c) is the only one that touches existing data — it is purely additive/backfill, not
destructive, and existing subscription-keyed reads/writes are unaffected until admin-service's own
code (step 4) switches to the user-keyed routes.

**Explicit non-goals for this rollout**: no change to checkout, webhooks, Razorpay integration, the
`entitlement.changed` event schema, or any consumer (automation-service, instagram-service, analytics-
service) — confirmed zero code changes needed in any of those three services for this entire project.

---

## 12. Testing Strategy

Following the existing `admin-service/tests/` convention exactly (real Postgres/Redis via
`db_session` savepoint-rollback fixture, `TestClient(app)` for API-layer tests, `_helpers.py`'s
`create_real_admin(roles=[...])`):

**Users** (new `test_users_management_api.py` + service-layer test): update profile (name/phone) audits
correctly and rejects unknown fields; suspend/activate toggles `is_active` and is idempotent; suspend
requires `users.suspend` (403 for a role without it); delete sets `deleted_at`, requires non-empty
`reason`, requires `users.delete`; restore clears `deleted_at`, 409 on a never-deleted user; every
mutation appears in `admin_audit_log` with the correct `action`.

**Features** (new `test_features_api.py`): create rejects duplicate `key`; update never allows changing
`key`; status-deprecate is idempotent and a deprecated feature is still readable (existing plans keep
resolving); `features.write` required for mutation, `features.read` sufficient for list.

**Plans** (extend `test_plans_api.py`): duplicate copies all expected fields and excludes
`provider_plan_id`/subscription linkage; duplicate rejects a colliding `new_slug`; archive/restore
round-trip and are idempotent; `PUT /plans/{id}/features` rejects an unknown feature key (mirrors the
existing "ANALYST cannot update plan features" / "unknown key" tests, now against the DB catalog instead
of the frozenset); delete succeeds for a never-subscribed plan and returns `409` with the reference
count for a plan any subscription (including cancelled) has ever referenced.

**Overrides** (extend `test_subscriptions_overrides_api.py` → also add `test_user_feature_overrides_api.py`):
set/get/delete round-trip by `user_id` directly (no subscription required — the L4 fix, tested
explicitly for a free-tier user with zero subscriptions); precedence test — catalog default < plan
feature < user override, asserted via the actual `compute_effective_features` call, not a re-
implementation of the merge logic in the test; backward-compat test that an existing subscription-keyed
override (pre-migration data) still resolves correctly post-migration.

**Security** (extend `test_rbac_service.py` + new cross-cutting tests): unauthorized admin (no token)
403/401 on every new route; insufficient permission (e.g. SUPPORT calling `plans.delete`-gated routes)
403; IDOR — one admin cannot act on another admin-service tenant's data (N/A here, single-tenant, but
explicitly verify a random/non-existent UUID 404s rather than 500s or leaking existence via timing, for
every new `{id}` route); privilege escalation — confirm none of the new endpoints allow a non-SUPER_ADMIN
to grant themselves `users.delete`/`plans.delete` (they can't — role/permission assignment surface is
unchanged and still requires `roles.manage`, which none of the new codes grant).

**Audit**: parametrized test asserting every new mutation route, on both success and simulated-downstream-
failure, produces exactly one `admin_audit_log` row with the documented `action` and `payload.success`
value — same shape as the existing `test_plans_api.py::test_failed_plan_update_still_recorded` case,
extended to every new route.

**Regression**: full existing `admin-service/tests/`, `auth-service/tests/`, `payment-service/tests/`
suites must pass unchanged (no existing test should need modification — every change in this plan is
additive by design). Cross-service: confirm automation-service's and instagram-service's existing
follow-gate/entitlement test suites (`test_workflow_validation.py`, `test_workflow_engine.py`,
`test_capability_cache_consumer.py`) pass unmodified, proving zero behavioral change reached those
services.

---

## Open questions for approval (please weigh in explicitly before Phase 2 starts)

1. **§5.1 override generalization (L4 fix)** — approve the `subscription_entitlement_overrides` →
   user-keyed migration as scoped, or prefer a narrower interim fix (e.g. auto-creating a placeholder
   subscription for free-tier overrides, avoiding a schema change)?
2. **§6.1 role grants table** — the proposed SUPPORT/OPERATIONS access to `users.suspend`/`users.delete`-
   adjacent actions (delete withheld, suspend granted) — confirm this matches your actual support-team
   trust model, or adjust before the seed migration is written.
3. **§3 L7 only** (stale entitlement cache for already-subscribed users after a plan's `features`/`limits`
   are edited) — confirmed out of scope for this project, flagging for a separate ticket. (L6 has been
   **moved in-scope** per §8a — the free-tier override-merge gap is now load-bearing for user-level
   overrides to work at all, so it ships as part of this project, not deferred. Flagging the reclassification
   here so it isn't missed when reviewing scope.)
4. **§4 permanent user deletion** — confirmed out of scope (soft-delete only). Confirm, or point us at
   an existing data-retention/legal requirement that changes this.

---

**End of Phase 1 document. Awaiting explicit approval ("Approved, start implementation") before any
Phase 2 code, migration, or test is written.**
