# Free Plan Customization — Audit & Implementation Plan

> **SUPERSEDED — see [`SUPER_ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md`](SUPER_ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md).**
> This document's audit content (§0–§5 below) remains accurate and is incorporated by reference in that
> document's §A8. Its "Open decisions" section (§6a–§6h / end of file) is superseded — all four decisions
> are resolved in the other document's Part D (D1–D4) and Part H (H1). Do not treat this file's "Open
> decisions" as still open; treat the other document as the single source of truth for this project going
> forward. Kept here for its audit detail only.

> **Status: AUDIT COMPLETE — AWAITING APPROVAL. NO PRODUCTION CODE CHANGED.**
> Per the governing instructions ("Audit first. Document second. Wait for approval. Then implement."),
> this document is Gate 1 + Gate 2 output. Gate 4 onward does not start until this is explicitly approved.

---

## 0. Headline finding — this task is narrower than it looks

A separate, already-fully-implemented project (**Admin Control Plane**, see
[`ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md`](ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md), migrations
`a1c4f8e2b6d3`→`c9f5a3e7b204`, all applied — confirmed live, not just proposed) already built almost
every piece of infrastructure this task assumes needs to be built:

| What this task asks for | Already exists |
|---|---|
| A DB-backed feature catalog instead of a hardcoded frozenset | ✅ `payment.features` table (55 rows incl. the 16 real `FEATURE_PATHS` entries), `feature_validation.py` replaces `shared-lib/feature_registry.py` for plan-write validation |
| Entitlement overrides that work for users with **zero subscriptions** | ✅ `subscription_entitlement_overrides.user_id` (unique, NOT NULL), `subscription_id` now nullable — fully user-keyed |
| A mechanism to publish an entitlement snapshot for a free-tier user | ✅ `SubscriptionService.republish_entitlement_for_user(user_id)` — already synthesizes a free-tier `EntitlementChangedEvent` (`subscription_id=None`, `subscription_active=False`) from `Settings.free_tier_limits/features` merged with the user's override |
| Plan lifecycle: duplicate, archive/restore, delete-with-protection | ✅ `AdminPlanService.duplicate_plan/archive_plan/restore_plan/delete_plan`, admin-service routes already live |
| SUPER_ADMIN implicit-all-permissions RBAC | ✅ `rbac_service.py`: `SUPER_ADMIN` special-cased to hold every permission with no explicit grant row |
| Cached-entitlement-is-trusted read behavior (task §9) | ✅ **Already fixed** — `shared-lib/sendlo_shared/entitlement.py`'s own docstring documents this exact prior bug and its fix, under this same Admin Control Plane project |

**What is genuinely missing** — and the actual scope of this task — is narrow:

1. The **Free Plan itself is not a `Plan` row at all.** It is three independently-hardcoded Python dicts
   (payment-service, automation-service, instagram-service — usage-service has a fourth, read-only copy)
   that don't even agree with each other (below).
2. There is **no permission that separates "edit the Free Plan" from "edit any plan"** — today's
   `plans.write` is granted to both SUPER_ADMIN and ADMIN.
3. There is **no propagation path at all** for a change that isn't tied to a specific user or
   subscription — `republish_entitlement_for_user` is per-user; nothing today can reach "every free-tier
   user" without an N-query, N-event fan-out, which the task correctly says to avoid.
4. There is **no protection preventing the Free Plan from being deleted/archived**, because nothing
   marks any plan as "the Free Plan" in the first place.

---

## 1. Current Free Plan source of truth

**There is no single source of truth. There are four, and they already disagree.**

| File | Limits shape | Features shape |
|---|---|---|
| `payment-service/app/core/config.py` → `DEFAULT_FREE_TIER_LIMITS`/`DEFAULT_FREE_TIER_FEATURES` | 8 keys, no `automation_runs` | **Populated**: `instagram.{enabled,interactive_buttons,public_reply,hide_comment}`, `workflow.{builder,wait_step,media_specific_automation}`, `branding.watermark.{...}`, `support.priority` |
| `instagram-service/app/core/free_tier.py` → `FREE_TIER_LIMITS`/`FREE_TIER_FEATURES` | 8 keys, no `automation_runs` | **`{}`** (empty — comment: "Free tier has no plan-gated features at all") |
| `automation-service/app/core/free_tier.py` → same names | 9 keys, **has** `automation_runs` | **`{}`** (empty) |
| `usage-service/app/core/free_tier.py` → `FREE_TIER_LIMITS` only | 9 keys, has `automation_runs` | (usage-service reads no features) |

Concretely: `workflow.follow_gate` is **absent** from every one of these (never `true`, structurally
cannot be enabled for a free user today — `automation-service`'s own check,
`features.get("workflow", {}).get("follow_gate", False)`, always resolves `False`). Meanwhile
payment-service's copy claims free users get `branding.watermark` config and `instagram.public_reply`,
etc. — values `automation-service`/`instagram-service` never see, because they use their own empty-`{}`
fallback instead. This divergence is real, live, and exactly the "two/three/four independent sources of
truth" problem this task exists to close.

## 2. Every code path that uses it

```
BillingService.get_current_plan (payment-service)
  no active subscription → compute_effective_limits/features(settings.free_tier_limits/features, override)

SubscriptionService.republish_entitlement_for_user (payment-service)
  no active subscription → same settings.free_tier_limits/features, merged with user override,
  published as EntitlementChangedEvent(subscription_id=None, subscription_active=False)

sendlo_shared.entitlement.get_effective_limits / get_effective_features (shared-lib, read side)
  Redis key entitlement:{user_id} missing entirely → caller's own free_tier_default parameter
  (this is the ONLY path a genuinely never-subscribed, never-overridden user's request takes —
  it never touches payment-service, the DB, or even the fact that a "Free Plan" concept exists)

  Callers, each with their OWN copy of the constant passed as free_tier_default:
    - automation-service: workflow_validation.py (_validate_follow_gate_availability),
      automation_service.py, message_template_service.py, workflow_service.py (resource limits)
    - instagram-service: workflow_engine.py (_start_follow_gate entitlement check),
      oauth_service.py (accounts limit), follow_gate_prompter.py / delivery_manager.py (quota)
    - usage-service: usage_query_service.py (creator-facing GET /usage)

capability_cache_consumer.py (automation-service) / watermark_cache_consumer.py (instagram-service)
  handle_entitlement_changed(event) → writes entitlement:{event.user_id} verbatim from whatever the
  event carries. Never fires for a user who has NEVER had a Subscription row and NEVER had an override
  (republish_entitlement_for_user is the only thing that can produce that event for such a user, and it
  is currently only called from EntitlementOverrideService's set/delete paths — never from anywhere
  "the Free Plan changed").
```

## 3. Existing database representation

**None.** `seed_plans.py`'s own docstring is explicit: *"Free is deliberately NOT seeded as a row
here — it's represented as 'no non-terminal Subscription exists'."* `payment.plans` has no `slug='free'`
row, and nothing in the `Plan` model marks canonical identity beyond `slug` (no `is_free`, no
`is_default`, no reserved-id concept of any kind).

## 4. Existing feature/limit structure (for the Free Plan to slot into)

Already fully reusable, confirmed live:
- `Plan.limits` — flat JSONB, keys validated against `sendlo_shared.usage.METRIC_REGISTRY`
  (`is_known_metric`) at write time.
- `Plan.features` — nested/domain-grouped JSONB, keys validated against **`payment.features`** (the DB
  catalog, via `feature_validation.find_unknown_feature_paths`) — not the shared-lib frozenset, which is
  now vestigial for this purpose.
- `compute_effective_limits`/`compute_effective_features` (`effective_limits.py`) — shallow merge for
  limits, deep merge for features; identical function already used for subscribed plans, overrides, and
  the free-tier branch (`BillingService.get_current_plan`).
- `workflow.follow_gate` is a plain boolean leaf in this same JSONB — **zero change needed to make it
  Free-Plan-configurable once Free is a real `Plan` row**, exactly as the task requires.

## 5. How subscribed users differ from free-tier users, today

| | Subscribed | Free-tier |
|---|---|---|
| DB row | `Subscription.plan_id → Plan` | none |
| Entitlement source | `Plan.limits`/`Plan.features` (a real row, editable via `PATCH /admin/plans/{id}`) | hardcoded Python constant, editable only by code change + deploy |
| Redis cache population | Every lifecycle transition fires `entitlement.changed` | **Only** if the user has an admin override (via `republish_entitlement_for_user`); otherwise **never populated**, reads always fall through to the hardcoded constant |
| Admin override | Applies via `EntitlementOverrideService`, user-keyed | Applies identically (already user-keyed) — this part already works correctly today |

## 6–11. Proposed migration / DB / API / RBAC / propagation / compatibility

Covered together below as the actual design, since they're one coherent decision, not six independent ones.

### 6a. Free Plan identity — **recommendation: `slug = "free"`, immutable**

Reuse the existing `slug` column (already unique, already the "permanent, never renamed" identity per
`seed_plans.py`'s own documented convention for every other plan — `slug` stays `pro-monthly` forever
even when `display_name` changes to "Gold"). No new column needed. `AdminPlanService.update_plan` already
excludes `slug` from `_MUTABLE_FIELDS` for every plan — this already prevents renaming-the-identity for
free. The only new rule: **`slug == "free"` is a reserved value `create_plan`/`duplicate_plan` must
reject for any plan other than the one canonical row** (prevents a second plan from ever claiming it),
and the free row's `slug` is additionally excluded even from the archive/delete methods (§6d).

### 6b. Free Plan as a real `Plan` row — configuration source only, never checkout-referenceable

One row, `slug="free"`, `amount=0`, `allow_auto_subscription=False`, `allow_manual_payment=False`,
`display.show_in_pricing=False` (or omitted from the public catalog entirely — reuses the exact
`customizable`/`display` pattern Enterprise already uses to stay out of the purchasable catalog while
still being a real row). **No subscription ever points at it** — `no active subscription` continues to
mean Free, exactly as today; the row is read directly by slug, never joined through `Subscription`. This
means **zero changes to checkout, Razorpay, webhooks** — same explicit non-goal the Admin Control Plane
project already established and proved safe for the same reason.

### 6c. Resolution — replace the hardcoded fallback, not the merge logic

`BillingService.get_current_plan`, `SubscriptionService.republish_entitlement_for_user`, and every
`free_tier_default=` call site change from *"pass a hardcoded constant"* to *"resolve the canonical Free
`Plan` row (cached, see §6e) and pass its `limits`/`features"`*. `compute_effective_limits`/
`compute_effective_features` — unchanged. The override merge — unchanged. Only the *source* of the base
layer changes, exactly the same posture the Admin Control Plane project already took for `Plan.features`
validation (validation *point* unchanged, validation *source* moved from code to DB).

`GET /plans/current`'s response for a free-tier user changes from:
```json
{"plan": "Free", "limits": {...}, "features": {...}}
```
to (reusing the existing `PlanResponse`-shaped `plan` object other branches likely already imply, not a
new format — exact shape confirmed against `CurrentPlanResponse`/`PlanResponse` schemas at
implementation time):
```json
{"plan": {"id": "<free-plan-uuid>", "name": "Free", "slug": "free"}, "limits": {...}, "features": {...}}
```
This is a **breaking response-shape change** (`plan` goes from `str` to an object) — flagged explicitly
in §11 below; needs frontend coordination before ship.

### 6d. Deletion/archive protection

`AdminPlanService.delete_plan`/`archive_plan` gain one additional guard, checked before the existing
reference-count check: `if plan.slug == "free": raise ConflictException(...)` → `409`. This is a pure
business-rule check, independent of RBAC, so it protects the Free Plan even though `ADMIN` already holds
`plans.delete` today (per the existing role grant table) — the task's requirement to "prevent destructive
operations" must hold regardless of who is calling, not just gate who is allowed to try.

**Duplication** (§13 of the task): explicitly **allowed** (cloning Free as a starting point for a new
real plan is legitimate), but `duplicate_plan`'s existing signature takes an explicit `new_slug` — as
long as `new_slug != "free"` is enforced (same reserved-value rule as §6a), a duplicate can never become
a second canonical Free Plan. No change needed to `duplicate_plan` itself beyond that one check.

### 6e. Propagation — **the central design decision, and the one genuinely new mechanism**

Two populations need different treatment; conflating them is exactly the "enormous uncontrolled event
storm" risk the task warns against.

**Population A — free-tier users with no override (the overwhelming majority).** They have **no**
`entitlement:{user_id}` Redis entry today (confirmed in §2) and never will under the current design —
they always fall through to `free_tier_default`. Proactively publishing/writing a per-user cache entry
for every such user (potentially the entire free-tier user base) is exactly the fan-out the task says to
avoid, and it's unnecessary: **recommendation** — introduce one new, well-known (not per-user) Redis key,
e.g. `entitlement:free_plan`, holding the *current* Free Plan's `limits`/`features` verbatim (same
`EntitlementCacheEntry`-shaped payload, `subscription_active=False`, no `user_id`). `get_effective_limits`/
`get_effective_features` gain one new fallback step, inserted **between** "per-user cache miss" and
"caller's hardcoded constant": try `entitlement:free_plan` first; only if *that* is also missing (cold
boot, before first population — a real but rare bootstrap case) fall back to the hardcoded constant,
which then becomes a pure disaster-recovery default, not a live-configuration source. **This single key
is written once, by one consumer, on one event — O(1) regardless of free-tier population size**, and every
Population-A user's very next request sees the new value with no per-user work at all.

**Population B — free-tier users who already have an admin override.** Already a small, bounded,
directly-queryable set (`SELECT user_id FROM subscription_entitlement_overrides WHERE subscription_id IS
NULL` — or more precisely, every override row belonging to a user with no *current* active subscription,
a join against `subscriptions`). Their Redis entry is a **fully-merged, per-user snapshot**
(`republish_entitlement_for_user`'s existing output) — it must be recomputed when the Free Plan's base
values change, or it goes stale exactly like any other cached derived value would. **Recommendation**:
when the Free Plan is updated, after writing the new `entitlement:free_plan` key, enumerate this bounded
set and call the *existing* `republish_entitlement_for_user(user_id)` once per row — safe, bounded,
reuses 100% existing machinery, no new event type needed for this part.

**New event needed for Population A only**: `EntitlementChangedEvent` is user-keyed by design
(`user_id` is required, non-nullable in the schema) — reusing it with a sentinel would be exactly the
kind of hack the task warns against. **Recommendation**: a new, small event,
`FreePlanChangedEvent(limits, features, period-agnostic)`, published once by `AdminPlanService`/
`PaymentServiceClient` (admin-service → payment-service) when the Free Plan row is saved.
`capability_cache_consumer.py` and `watermark_cache_consumer.py` each gain one new handler
(`handle_free_plan_changed`) writing the single shared key — same file, same worker, same event-consumer
registration pattern as every existing handler in those two files, no new worker/queue needed.

### 6f. RBAC — new permission `plans.free.write`

Confirmed necessary (§0/finding 2): today's `plans.write` is ADMIN+SUPER_ADMIN. **Recommendation**: new
permission code `plans.free.write`, seeded via a migration in the exact style of
`e6a2c9f3d817_control_plane_permissions.py` (same file shape, same `PERMISSION_CODES`/`ROLE_PERMISSIONS`
tables), granted to **zero roles explicitly** — SUPER_ADMIN holds it implicitly (the existing
special-case in `rbac_service.py` requires no code change), every other role is denied by the existing
default-deny behavior. The route `PATCH /admin/plans/free` (or `PATCH /admin/plans/{id}` when `id` is the
Free Plan's id — see §"Open decisions" below) is gated by `require_permission("plans.free.write")`
**instead of** `plans.write` — the ONLY plan-mutation route with a different permission than the rest of
`/admin/plans/*`, which is exactly the point.

### 6g. API shape — reuse `/admin/plans/{id}`, add one convenience alias

**Recommendation**: `GET /admin/plans/free` and `PATCH /admin/plans/free` as thin aliases that resolve
`slug="free"` to its id and delegate to the existing `get_plan`/`update_plan` service methods — avoids a
parallel Free-Plan-only service/schema/route file (matching "do not create a parallel Free Plan
subsystem" and "prefer reusing the existing plan endpoint"). The **only** behavioral difference at the
route layer: the permission dependency (`plans.free.write` instead of `plans.write`) and, inside
`update_plan`, one extra branch — if the resolved plan's `slug == "free"`, after the existing DB write,
also perform §6e's propagation (publish `FreePlanChangedEvent` + bounded Population-B republish) instead
of (or possibly in addition to — open decision) the plan's current behavior for a normal plan edit (which
today does **not** republish to existing subscribers at all — L7, already documented as a known,
out-of-scope gap for *subscribed* users; the Free Plan needs it because "no subscription" users have no
other propagation path, whereas subscribed users' caches refresh at their next natural lifecycle event).

### 6h. Concurrency (§18 of the task)

No optimistic-locking/version column exists anywhere in `payment.plans` today (confirmed — no `version`/
`row_version` field on `Plan`). Building one specifically for this one plan would be inconsistent with
every other plan mutation in the system and disproportionate to the actual risk (Free Plan edits are a
rare, deliberate, single-super-admin-population action, not a high-contention hot path).
**Recommendation**: document the risk (last-write-wins, same as every other `PATCH /admin/plans/{id}`
today), no new locking mechanism — matches "do not introduce an unnecessarily complex locking system."
If concurrent-edit collisions become a real observed problem later, a generic `updated_at`-based
`If-Match` check could be added to `update_plan` for *all* plans at once, not specially for Free.

## 12. Tests required

Full breakdown deferred to the implementation ticket per-file, but categories, mapped to what already
exists to extend vs. what's new:

- **Extend** `test_admin_plan_service.py`/`test_plans_api.py`: reserved-slug rejection (create/duplicate
  can't produce a second `slug="free"`), delete/archive `409` on the Free Plan specifically, `ADMIN`
  denied on the new permission while still allowed on ordinary `plans.write` routes.
- **New**: `plans.free.write` RBAC matrix (SUPER_ADMIN ✓, ADMIN/SUPPORT/OPERATIONS/FINANCE/ANALYST ✗) —
  same parametrized shape as `test_rbac_permission_matrix.py`.
- **Extend** `billing_service.py` tests: free-tier resolution now reads the DB row, not `settings.*`;
  existing override-merge tests must keep passing unchanged (regression proof the merge logic itself
  didn't move).
- **New**: `get_effective_limits`/`get_effective_features` — three-tier fallback test (per-user hit →
  shared free-plan-key hit → hardcoded constant only when *both* are absent).
- **New**: propagation — Free Plan update → `FreePlanChangedEvent` published → both consumers write the
  shared key → a Population-A user's next `get_effective_limits` call reflects the new value with **zero**
  per-user event; a Population-B (overridden free-tier) user's existing override is proven to still take
  precedence after the base changes.
- **Regression**: full `payment-service`, `admin-service`, `automation-service`, `instagram-service`,
  `usage-service` suites — this project's own explicit goal (task §20/§21) is **zero behavior change**
  for existing Free users on first deploy; the seeded Free Plan row's initial values must be captured from
  today's `DEFAULT_FREE_TIER_LIMITS`/`DEFAULT_FREE_TIER_FEATURES` (payment-service's copy — the fullest,
  most-populated of the four existing constants) verbatim, not redesigned, so this is provable.

## Backward compatibility risks (task §11 "Production Safety" + §20)

1. **The four existing constants disagree** (§1) — seeding the canonical row from payment-service's
   `DEFAULT_FREE_TIER_FEATURES` (the only non-empty one) is a **real behavior change** for
   automation-service/instagram-service, which currently see `{}` and would start seeing
   `instagram.public_reply=true` etc. This must be called out and either (a) accepted as "this was
   already the documented intent, automation-service/instagram-service's `{}` was the actual bug," or (b)
   the canonical row is seeded from the **empty**/narrower shape instead, preserving today's actual
   enforced behavior exactly, and payment-service's richer constant is treated as the thing that was
   wrong. **This is a product decision, not an engineering one — needs your explicit call before Gate 4.**
2. **`GET /plans/current`'s `plan` field type change** (`str` → object) is breaking for any existing
   frontend consumer reading `response.plan` as a string. Needs a coordinated frontend change or a
   transition period returning both (`plan_name` kept alongside a new `plan` object) — flagged, not
   decided here.
3. Until `entitlement:free_plan` is first populated (deploy-time bootstrap), free-tier resolution must
   keep working via the existing hardcoded-constant fallback — this is why §6e keeps that constant as a
   final safety net rather than deleting it in the same deploy that introduces the DB row (matches task
   §20 step 6: "keep compatibility fallback only if required for safe deployment").

## Open decisions requiring your explicit approval before Gate 4

1. **Seed values** — payment-service's populated `DEFAULT_FREE_TIER_FEATURES`, or the empty `{}` every
   consuming service currently actually enforces? (risk #1 above)
2. **Route shape** — `/admin/plans/free` alias vs. requiring the frontend to already know the Free Plan's
   UUID and just use `/admin/plans/{id}` with the new permission enforced server-side regardless of path?
3. **`FreePlanChangedEvent` vs. reusing `EntitlementChangedEvent`** with `user_id` made nullable — the
   plan above proposes a new, narrow event to avoid loosening an existing schema's guarantees; confirm
   this is preferred over relaxing `EntitlementChangedEvent.user_id`.
4. **Do ordinary (non-Free) plan edits also start republishing to existing subscribers as part of this
   work**, closing L7 opportunistically, or does this project touch *only* the Free Plan's propagation
   path and leave L7 exactly as documented/deferred? Recommendation: leave L7 alone — out of scope, called
   out already, not blocking.

---

**End of audit/plan. Awaiting explicit approval before any Gate 4+ code, migration, or test is written.**
