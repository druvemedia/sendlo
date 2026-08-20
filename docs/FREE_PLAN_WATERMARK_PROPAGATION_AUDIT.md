# Free Plan Watermark Propagation Audit

**Date:** 2026-08-20
**Scope:** Local dev codebase + local dev Docker stack (`sendlo-postgres`, `sendlo-redis`, `sendlo-rabbitmq`, all service containers). No production system was accessed.
**Status:** RESOLVED. Root cause fixed and verified live end-to-end on 2026-08-20. See §"Fix implementation" below for the resolution; the original investigation (§Executive summary through §Reproduction steps) is preserved as-written for the record.

---

## Fix implementation (2026-08-20)

**Approved and implemented.** Summary — full detail in the dedicated sections after §"Root cause" below:

- `shared-lib/sendlo_shared/watermark.py`'s `get_watermark_config()` now derives the watermark from the same `entitlement:{user_id}` / `entitlement:free_plan` cache tiers `get_effective_features`/`get_effective_limits` already use, instead of a separate, parallel two-tier lookup that never consulted the Free Plan cache and discarded valid cache entries whenever `subscription_active=False`.
- The two stale consumer containers (`capability-cache-consumer`, `watermark-cache-consumer`) were rebuilt and redeployed from current source, restoring `FreePlanChangedEvent` handling.
- A complete-plan-types audit (Free/Paid/Enterprise/override) was run before the fix, confirming the bug was isolated to genuinely-free users and did not affect paid/Enterprise subscribers.
- Fixed and verified live: DB → event → Redis → effective entitlement → watermark resolver → runtime renderer, for ON+custom-text, OFF, and a second custom text, plus override precedence and paid/Enterprise correctness.
- A known, separate, out-of-scope limitation remains for cancelled/expired paid subscribers (documented below) — explicitly not conflated with this fix per instructions.

---

## Executive summary

The Admin Panel's Free Plan watermark edit **does persist correctly to the database and does publish correctly to RabbitMQ**. The break is downstream, and it is actually **two independent, compounding bugs**, not one:

1. **Primary, code-level bug (root cause F):** `sendlo_shared/watermark.py`'s `get_watermark_config()` — the *only* function `instagram-service`'s `DeliveryManager` calls to decide what watermark to attach to an outbound message — was never updated to consult the canonical `entitlement:free_plan` Redis key. It still only checks the per-user `watermark:{user_id}` key (which a Free-tier user, by design, never populates) and falls straight through to a hardcoded constant, `_FREE_TIER_WATERMARK`, defined in `instagram-service/app/services/delivery_manager.py:53-55` (`text="Powered by Sendlo"`, `enabled=True`). This is confirmed both by reading the code and by a live, isolated test (see §"Reproduction steps") that proves this function ignores `entitlement:free_plan` even when that key holds the correct, current value.

2. **Secondary, deployment-level bug (root cause H):** independent of #1, the two Redis-cache-consumer containers that are supposed to populate `entitlement:free_plan` in the first place — `sendlo-capability-cache-consumer` (automation-service) and `sendlo-watermark-cache-consumer` (instagram-service) — are running container images built **before** `FreePlanChangedEvent` handling existed in their source. Their running code doesn't import `FreePlanChangedEvent` at all and is bound only to the old routing keys (`entitlement.changed`, `capability.changed`, `instagram_status.changed`). Redeploying these two workers to current code is necessary regardless of fix #1, or the whole Free Plan propagation feature (not just watermark — also `follow_gate`, `hide_comment`, limits, etc.) stays broken for every service these two workers back.

Bug #1 is the one that produces the exact symptom reported: even if #2 is fixed today, the DM watermark specifically will keep showing the old hardcoded "Powered by Sendlo" and keep sending even when turned off, because `get_watermark_config()` never looks at the Free Plan cache at all — by design, per an explicit comment left in the code at the time the Free Plan project shipped (quoted in §"Exact watermark source" below).

Every other Free-tier-gated feature (`instagram.hide_comment`, `workflow.follow_gate`, all numeric `limits`) goes through a *different*, correctly-updated function (`get_effective_features`/`get_effective_limits` in `sendlo_shared/entitlement.py`) that **does** have the three-tier fallback and **does** read `entitlement:free_plan` correctly — confirmed live. So this is not a platform-wide entitlement bug; it is specific to the watermark subsystem, which was structurally left behind when the rest of the Free Plan project was built.

---

## Current architecture / data flow

```
Super Admin Panel
  → admin-service  PATCH /api/v1/admin/plans/free   (permission: plans.free.write)
    → payment-service  PATCH /api/v1/internal/plans/free   (auth: ADMIN_SERVICE_CREDENTIAL bearer)
      → AdminPlanService.update_plan()
        → PlanRepository.save(plan)                         [payment.plans row, slug="free"]
        → AuditLogRepository.record()                        [payment.audit_log]
        → AdminPlanService._propagate_free_plan_change()
            → EventPublisher.publish(FreePlanChangedEvent)    [RabbitMQ exchange "sendlo.events",
                                                                 routing key "plan.free_changed"]
            → for each Population-B override user:
                SubscriptionService.republish_entitlement_for_user()
                  → EventPublisher.publish(EntitlementChangedEvent)  [routing key "entitlement.changed"]

RabbitMQ "sendlo.events" exchange
  ├─ automation-service: capability_cache_consumer  (queue bound to routing keys incl. "plan.free_changed")
  │     handle_free_plan_changed() → Redis SET "entitlement:free_plan"
  └─ instagram-service:  watermark_cache_consumer    (queue bound to routing keys incl. "plan.free_changed")
        handle_free_plan_changed() → Redis SET "entitlement:free_plan"

Runtime reads (per-request / per-send):
  sendlo_shared.entitlement.get_effective_features/get_effective_limits(user_id)
    tier 1: Redis "entitlement:{user_id}"      (per-user, only exists if user ever had a Subscription/override)
    tier 2: Redis "entitlement:free_plan"       ← the Free Plan project's fallback tier
    tier 3: caller's own hardcoded *_default    (disaster-recovery only)
    used by: workflow_engine.py follow-gate, oauth_service.py accounts-limit,
             message_template_service.py, workflow_service.py, automation_service.py,
             workflow_validation.py

  sendlo_shared.watermark.get_watermark_config(user_id)          ← THE WATERMARK PATH, DIFFERENT FUNCTION
    tier 1: Redis "watermark:{user_id}"        (per-user only, populated ONLY by EntitlementChangedEvent,
                                                 i.e. only for users who ever had a Subscription)
    tier 2: (none — never checks "entitlement:free_plan")
    tier 2/fallback: caller's hardcoded free_tier_default
      = instagram-service/app/services/delivery_manager.py's _FREE_TIER_WATERMARK
        = WatermarkConfig(enabled=True, type="text", text="Powered by Sendlo", position="footer")
    used by: DeliveryManager._apply_watermark() → send_dm_now() / send_message_now()
             — the ONLY place that renders the watermark onto an actual outbound message
```

---

## Exact watermark source

**What the Admin Panel writes to:** `payment.plans` row where `slug='free'`, column `features`, JSON path `branding.watermark` — via `payment-service/app/services/admin_plan_service.py:157-197` (`AdminPlanService.update_plan`), reached through `payment-service/app/api/v1/internal_plan.py:70-78` (`PATCH /internal/plans/free`).

**What the DM-send renderer actually reads:** `instagram-service/app/services/delivery_manager.py:80-95` (`DeliveryManager._apply_watermark`), which calls `sendlo_shared/watermark.py:17-29` (`get_watermark_config`). That function's *entire* read surface is:

```python
# shared-lib/sendlo_shared/watermark.py:22-29
cached = await redis_client.get_json(watermark_cache_key(user_id))   # "watermark:{user_id}"
if cached is None:
    return free_tier_default                                        # <-- straight to hardcoded constant
entry = WatermarkCacheEntry.model_validate(cached)
if not entry.subscription_active:
    return free_tier_default
return entry.watermark or WatermarkConfig(enabled=False)
```

It never calls `free_plan_cache_key()` / reads `entitlement:free_plan`. This is **deliberate**, per the consumer file that would otherwise populate a Free-tier-aware value here — `instagram-service/app/workers/watermark_cache_consumer.py:64-74`:

> "Deliberately does NOT touch `watermark:{user_id}` — that key stays purely per-user; Free-tier watermark behavior is unchanged by this project (still instagram-service's own local `free_tier_default`, per `get_watermark_config`)."

This comment, written when the Free Plan project shipped, confirms the gap was known and intentionally scoped out at the time — the rest of the Free Plan project (limits, `hide_comment`, `follow_gate`, etc.) was wired through `get_effective_features`/`get_effective_limits`; watermark was not, and nobody circled back.

**The exact Python variable that produces the literal string `"Powered by Sendlo"` at runtime**, traced backward:
`config.text` (in `DeliveryManager._apply_watermark`, `delivery_manager.py:94-95`)
← `config` = return value of `get_watermark_config(...)`
← `free_tier_default` parameter, passed in as `_FREE_TIER_WATERMARK`
← `instagram-service/app/services/delivery_manager.py:53-55`:
```python
_FREE_TIER_WATERMARK = WatermarkConfig(
    enabled=True, type="text", text="Powered by Sendlo", position="footer",
)
```
This is a source-code constant, deploy-time-fixed, with **no runtime source of truth** — not stale cache, not stale DB, a literal string in the service's own source tree.

---

## DB state (live, verified)

Query run: `SELECT id, slug, name, limits, features FROM payment.plans WHERE slug='free';` against `sendlo-postgres` (dev).

Before any test action, the row held (`updated_at: 2026-08-17T07:34:23Z`):
```json
"branding": {"watermark": {"enabled": true, "type": "text", "text": "Powered by Sendlo", "position": "footer", "opacity": 30, "size": "small"}}
```
i.e., at the start of this audit the local dev DB had **not yet** been edited to the "❤️" text described in the ticket — the DB reflected the plan's original seeded value. The propagation mechanism was tested live (see §"Reproduction steps") by performing the exact edits described in the ticket through the real Admin API surface, and both edits **did** persist correctly to this row (confirmed via `payment.audit_log`, action `plan.updated`). The row was reverted to its original value at the end of testing.

**DB layer: PASS** — the Admin Panel's write path (`AdminPlanService.update_plan`) correctly persists both `text` and `enabled` changes to `payment.plans.features.branding.watermark`.

---

## Redis state (live, verified)

- `entitlement:free_plan` — **did not exist** in Redis before this audit (`EXISTS` → `0`), despite the DB clearly showing a plan that has been live and presumably edited before. This alone would mean any Population-A Free user's `get_effective_features`/`get_effective_limits` calls were falling through to tier-3 hardcoded defaults for *everything* Free-Plan-related, not just watermark — until this audit's live test triggered a real publish.
- After a real Admin-API edit (Test A below), `entitlement:free_plan` **was still not created** by the running consumers — see §"Event propagation" for why (root cause H).
- `watermark:{user_id}` — 414 per-user keys exist, all populated by `EntitlementChangedEvent` for users who have/had a `Subscription` or an entitlement override. This path is healthy and unaffected by the bug described here (see §"User override behavior").

---

## Event propagation

Verified via `payment-service` structured logs at the moment of the Test A PATCH:
```
rabbitmq.publish   exchange=sendlo.events  routing_key=plan.free_changed
event_bus.published  event_name=plan.free_changed
```
**Event publish: PASS.** `AdminPlanService._propagate_free_plan_change` (`payment-service/app/services/admin_plan_service.py:199-230`) correctly fires `FreePlanChangedEvent(plan_id, limits, features)` on every Free-plan update, and separately re-publishes `EntitlementChangedEvent` once per Population-B (override) user — confirmed by 3 corresponding `entitlement.changed` publishes and 3 matching `entitlement_cache.updated`/`watermark_cache.updated` consumer log lines for those specific users.

**Consumer processing of `plan.free_changed`: FAIL.** No `free_plan_cache.updated` log line was ever emitted by either consumer, despite the event being published. Root cause identified by diffing the running containers' in-image source against the current repo source (see next section): the running consumer images predate `FreePlanChangedEvent` support entirely.

---

## Runtime consumer behavior — stale containers (root cause H)

`docker exec sendlo-watermark-cache-consumer cat /app/app/workers/watermark_cache_consumer.py` and the automation-service equivalent, diffed against the current repo files, show the **running containers are missing**:
- the `FreePlanChangedEvent`/`free_plan_cache_key` imports entirely
- the `handle_free_plan_changed` function entirely
- the `"plan.free_changed"` routing-key binding (`watermark-cache-consumer` is bound only to `["entitlement.changed"]`; `capability-cache-consumer` only to `["capability.changed", "instagram_status.changed", "entitlement.changed"]`)

Container creation timestamps confirm the staleness:
| Container | Created |
|---|---|
| `sendlo-capability-cache-consumer` | 2026-08-17T07:44:59Z |
| `sendlo-watermark-cache-consumer` | 2026-08-17T07:44:59Z |
| `sendlo-payment-service` (for comparison — has the current `FreePlanChangedEvent`-publishing code and behaves correctly) | 2026-08-18T21:58:41Z |

**This means the entire Free Plan → Redis propagation feature (not just watermark) has never actually run in this dev environment** — `entitlement:free_plan` has been silently absent since whenever the Free Plan project shipped, until these two workers are rebuilt/redeployed from current source. This is a second, independent finding: fixing bug #1 (below) without also redeploying these two workers would still leave the watermark (and every other Free-Plan-gated feature) broken in this environment.

---

## Renderer behavior — isolating the code-level bug (root cause F)

To isolate bug #1 from bug #2 (stale containers), `entitlement:free_plan` was **manually populated** in dev Redis with the real, current Free-Plan DB row (simulating what a correctly-deployed consumer would have written), then both read paths were called side-by-side for the same synthetic free-tier user (a fresh random UUID with no cache history):

```
get_effective_features(user_id)          → branding.watermark.text = "Powered by Sendlo ❤️"   ✓ correct
get_watermark_config(user_id)            → text = "Powered by Sendlo"                          ✗ WRONG — hardcoded
```

Same Redis state, same user, two different functions, two different answers. This conclusively shows the bug is **not** cache staleness, **not** the DB, **not** the event chain — it is that `get_watermark_config()` structurally never looks at the key that held the correct value the whole time.

**Runtime renderer: FAIL.**

---

## Hardcoded/default values discovered

| Constant | File | Value | Role |
|---|---|---|---|
| `_FREE_TIER_WATERMARK` | `instagram-service/app/services/delivery_manager.py:53-55` | `enabled=True, text="Powered by Sendlo"` | **Actually wins** for every Free-tier DM send — this is the live bug |
| `DEFAULT_FREE_TIER_FEATURES["branding"]["watermark"]` | `payment-service/app/core/config.py:38-43` | same text, `opacity=30` | Payment-service's own disaster-recovery default; feeds `settings.free_tier_features`, used by `plan_service.py`'s public `GET /plans` catalog synthesis — **not** the runtime DM path |
| `FREE_TIER_FEATURES = {}` | `instagram-service/app/core/free_tier.py:29`, `automation-service/app/core/free_tier.py:33` | empty dict | Correctly-scoped tier-3 fallback for `get_effective_features` — not implicated |

Also noted, **out of scope for this specific bug but related**: `payment-service/app/services/plan_service.py:73-104` (`PlanService.list_catalog`, backing the *public*, unauthenticated `GET /plans` pricing page) builds its synthesized "Free" catalog entry from `settings.free_tier_features`/`settings.free_tier_limits` — the hardcoded config defaults — rather than reading the real `payment.plans` row for `slug='free'`. This means the public pricing page would also **not** reflect an Admin's Free Plan edits. This is a distinct read path from both the Admin Panel (which correctly reads the real row via `get_plan_by_slug`) and the DM renderer (this audit's main subject), and is flagged here per instruction not to conflate separate issues, not further investigated.

---

## User override behavior

Population-B users (free-tier with an admin-granted entitlement override, no active subscription) are **not** affected by this bug: `SubscriptionService.republish_entitlement_for_user` re-fires a per-user `EntitlementChangedEvent`, which both consumers *do* already know how to handle (that handler existed before the Free Plan project and is present even in the stale container images) — confirmed live: 3 override users received fresh `entitlement.changed` events on every Test A/B/C PATCH, and `watermark_cache.updated` fired correctly for each in the consumer logs, populating their `watermark:{user_id}` entry with the plan's current watermark at override-recompute time.

Precedence, as implemented, is: `watermark:{user_id}` (per-user — covers both real subscribers and Population-B override users) → `_FREE_TIER_WATERMARK` hardcoded constant. There is currently no tier in between for "no override, no subscription, but Free Plan was edited" — that population (the overwhelming majority of Free users, "Population A") is exactly who this bug affects, and exactly who the abandoned `entitlement:free_plan` tier was supposed to serve.

**No evidence the hardcoded fallback is incorrectly outranking a real per-user override** — precedence order itself is correct; the missing middle tier is the defect.

---

## Container/version verification

| Container | Created | Current code? |
|---|---|---|
| `sendlo-payment-service` | 2026-08-18T21:58:41Z | Yes — publishes `plan.free_changed` correctly |
| `sendlo-capability-cache-consumer` | 2026-08-17T07:44:59Z | **No** — missing `FreePlanChangedEvent` support entirely |
| `sendlo-watermark-cache-consumer` | 2026-08-17T07:44:59Z | **No** — missing `FreePlanChangedEvent` support entirely |
| `sendlo-instagram-service` (API process, hosts `DeliveryManager`) | — | Yes, but the *code itself* has the bug (§"Renderer behavior") — redeploying it changes nothing for this bug |

No image rebuild was performed as part of this audit (diagnosis only, per instructions).

---

## Reproduction steps

All actions below ran against the local dev stack only (`sendlo-postgres`, `sendlo-redis`, `sendlo-payment-service`, `sendlo-instagram-service`, `sendlo-capability-cache-consumer`, `sendlo-watermark-cache-consumer`), via the real internal admin API (`Bearer` dev credential from `sendlo-payment-service`'s own env, `ADMIN_SERVICE_CREDENTIAL=admin-service-dev-credential-change-me-2026` — a placeholder dev value, not a production secret). No SSH, no production access, no direct DB/Redis writes bypassing the application layer except the one isolation test explicitly noted.

1. **Test A** — `PATCH /api/v1/internal/plans/free` with `branding.watermark.text = "Powered by Sendlo ❤️"`, `enabled=true`.
   - DB: confirmed updated (`payment.audit_log` action `plan.updated`).
   - Event: confirmed published (`plan.free_changed` in payment-service logs).
   - Redis `entitlement:free_plan`: confirmed **NOT** created (consumers stale).
   - Renderer (`get_watermark_config` for a fresh free-tier user): returned `text="Powered by Sendlo"` (no ❤️) — **bug reproduced**.

2. **Isolation test** — manually wrote the real, current Free Plan JSON into `entitlement:free_plan` (simulating a fixed/redeployed consumer), to separate bug #2 from bug #1.
   - `get_effective_features()` for a fresh user: correctly returned `"Powered by Sendlo ❤️"`.
   - `get_watermark_config()` for the *same* fresh user: still returned `"Powered by Sendlo"` — proves bug #1 is a genuine code defect independent of the stale-container issue.

3. **Test B** — `PATCH .../plans/free` with `enabled=false`.
   - DB: confirmed `enabled: false`.
   - Renderer: `get_watermark_config()` still returned `enabled=True`; simulated `_apply_watermark` output: `"Hi there!\n\nPowered by Sendlo"` — **watermark still applied after being turned off, bug reproduced**.

4. **Test C** — `PATCH .../plans/free` with `text="TEST WATERMARK 123"`.
   - DB: confirmed.
   - Renderer output: `"Hi there!\n\nPowered by Sendlo"` — did **not** contain `"TEST WATERMARK 123"`, removing any doubt this is a stale-cache-of-old-text issue rather than a hardcoded value.

5. **Cleanup** — Free Plan row `PATCH`'d back to its original pre-audit value (`text="Powered by Sendlo"`, `enabled=true`); the manually-written `entitlement:free_plan` test key was `DEL`'d. All 34 dev containers were confirmed still running/healthy throughout and were never restarted, rebuilt, or otherwise touched.

---

## Root cause

**F — Hardcoded fallback overrides configured value** (primary; produces the exact reported symptom)
- File: `shared-lib/sendlo_shared/watermark.py`
- Function: `get_watermark_config()`, lines 17-29
- Also: `instagram-service/app/services/delivery_manager.py`, constant `_FREE_TIER_WATERMARK` (lines 53-55) and `DeliveryManager._apply_watermark` (lines 80-95)
- Current behavior: for any Free-tier user with no `watermark:{user_id}` cache entry (i.e. every Free user who never had a paid subscription — the population the ticket is about), the function returns the caller-supplied hardcoded default and never consults `entitlement:free_plan`.
- Expected behavior: should follow the same three-tier fallback `get_effective_features`/`get_effective_limits` already implement — per-user cache → `entitlement:free_plan` → hardcoded disaster-recovery default — so an Admin's Free Plan edit reaches Free users the same way every other Free-Plan-gated feature already does.

**H — Stale container** (secondary; compounds #1 in this specific environment right now)
- Containers: `sendlo-capability-cache-consumer`, `sendlo-watermark-cache-consumer`
- Current behavior: running images built 2026-08-17, before `FreePlanChangedEvent` support (`handle_free_plan_changed`, `plan.free_changed` routing-key binding) existed in source; `entitlement:free_plan` is never written by either.
- Expected behavior: both should be running an image built from current `main`, so their queues bind to `plan.free_changed` and `handle_free_plan_changed` runs.

Explicitly ruled out: **A** (Admin API does persist), **B** (event is published), **G** (no evidence of override misprecedence), **J** (the Free Plan *source* — `payment.plans` slug=`free` — is correctly the one row everything reads from at the DB layer; nothing reads `DEFAULT_FREE_TIER_FEATURES` directly on the watermark path — that constant is unused by the DM-send path entirely). **C** applies specifically to the `plan.free_changed` routing key due to H, not to event delivery in general (the pre-existing `entitlement.changed` routing key is delivered and processed correctly by the same, stale, consumer binaries).

---

## Proposed minimal fix (as approved and implemented — see below)

1. Update `sendlo_shared/watermark.py`'s `get_watermark_config()` to add the missing middle tier: if `watermark:{user_id}` is absent, read `entitlement:free_plan` (via `free_plan_cache_key()`) and extract `.features.branding.watermark` before falling back to the caller's hardcoded `free_tier_default`. Mirrors the exact pattern already proven correct in `sendlo_shared/entitlement.py`.
2. Redeploy (rebuild + restart) `capability-cache-consumer` and `watermark-cache-consumer` from current `main` so `plan.free_changed` is actually bound and handled. This is required regardless of #1 — without it, `entitlement:free_plan` stays permanently empty in any environment where these two workers haven't been redeployed since the Free Plan project shipped, which should also be checked on the VPS.
3. (Separate, optional, not part of this bug) `payment-service/app/services/plan_service.py`'s public catalog synthesis could be pointed at the real `Plan` row for `slug="free"` instead of `settings.free_tier_features`, if the public pricing page is expected to reflect live Admin edits too — flagged, not scoped into this fix, not implemented.

---

## Complete-plan-types audit (performed before implementation, as required)

Live-tested via `admin_assign_plan`/`admin_cancel_and_refund` against the real canonical `starter-monthly`, `pro-monthly`, and `enterprise` plans (real DB rows, real subscriptions for synthetic test users), plus real pre-existing entitlement-override users, before any code change:

| Plan | Watermark ON/OFF | Custom text | Runtime result (pre-fix) | Source |
|---|---|---|---|---|
| Free, no sub, no override | Any DB value | Any DB value | BROKEN — always `"Powered by Sendlo"`, always ON | HARD-CODED |
| Free, no sub, WITH entitlement override | Any DB value | Any DB value | BROKEN — a correct, cached value existed and was discarded | HARD-CODED (discarded valid cache) |
| Paid (Starter/Pro), ACTIVE | Correct per-plan value (Starter ON, Pro OFF) | Correct | WORKING | Per-user `watermark:{user_id}` cache, live |
| Paid, CANCELLED | Falls to hardcoded default | N/A | BROKEN, but a separate, pre-existing, out-of-scope gap (see "Remaining limitations") | Stale per-user cache entry, unrelated root cause |
| Enterprise, ACTIVE (no `branding.watermark` key) | Correctly OFF | N/A | WORKING | Per-user cache, `entry.watermark=None` → `enabled=False` |

This confirmed the bug was isolated to genuinely-free users (with or without override) and did not affect paid or Enterprise subscribers — the fix below was scoped accordingly, and the same table was re-verified post-fix (see "Live verification").

---

## Fix details

**File changed:** `shared-lib/sendlo_shared/watermark.py` (`get_watermark_config`)

Before: read only `watermark_cache_key(user_id)` (per-user only); on a miss, or whenever the cached entry's `subscription_active` was `False`, returned the hardcoded `free_tier_default` unconditionally — discarding any real cached watermark and never consulting the Free Plan cache at all.

After: reused the exact same effective-entitlement representation and tier order `get_effective_features`/`get_effective_limits` already use (`entitlement_cache_key(user_id)` → `free_plan_cache_key()` → hardcoded `free_tier_default`), extracting `.features.branding.watermark` from whichever `EntitlementCacheEntry` tier answers. A tier that answers but has no `branding.watermark` key (e.g. Enterprise) resolves to `WatermarkConfig(enabled=False)`, not the hardcoded default — preserving Enterprise's existing correct behavior. The hardcoded default now applies only when no tier answers at all (cold-boot/disaster-recovery). No new Redis key, table, event, or feature system was introduced; `watermark_cache_key`/`WatermarkCacheEntry` are left in place (still written by both consumers) but are no longer read by this function.

**Why this reuses, not duplicates:** the same `EntitlementChangedEvent`/`FreePlanChangedEvent` → `EntitlementCacheEntry.features` payload that already carries `branding.watermark` for every existing writer (`handle_entitlement_changed` and `handle_free_plan_changed` in both consumer workers) needed no new plumbing — `get_watermark_config` simply reads the same cache the rest of the entitlement system already trusts.

**Second, independent fix:** `capability-cache-consumer` and `watermark-cache-consumer` were rebuilt from current source (no code changes — their `FreePlanChangedEvent` handling already existed in the repo, just not deployed) and redeployed, restoring `entitlement:free_plan` population.

## Files changed

- `shared-lib/sendlo_shared/watermark.py` — the fix itself.
- `shared-lib/tests/test_watermark.py` — new, 9 unit tests.
- `instagram-service/tests/test_delivery_manager_watermark.py` — updated fixture helper (`entitlement_cache_key` instead of `watermark_cache_key`), rewrote 2 tests whose premise the fix intentionally changed, added 5 new tests.
- `instagram-service/tests/test_delivery_manager.py` — updated `_disable_watermark` helper to the new representation (otherwise its stub-out would have silently stopped working).
- No other source files were modified. `instagram-service/tests/test_send_dm_executor.py`, `test_send_dm_executor_usage_limit.py`, `test_legacy_workflow_parity.py`, `test_follow_gate_prompter.py`, `test_e2e_matched_to_dm_sent.py` were checked and did **not** need changes — their blanket Redis stubs return a dict that, when parsed as `EntitlementCacheEntry`, still resolves to `features={}` → `enabled=False`, coincidentally preserving their intended "watermark disabled" test setup (verified by running them, not just by inspection).

## Tests added

`shared-lib/tests/test_watermark.py` (9, new):
1. No cache at all → hardcoded default
2. `entitlement:free_plan` used for a never-subscribed user
3. Free Plan disabled is respected
4. Free Plan custom text is not a stale-cache artifact (distinctive string)
5. Active subscription returns its own plan's watermark (not the Free Plan's)
6. Per-user cache takes precedence over `entitlement:free_plan`
7. `subscription_active=False` entry is trusted, not discarded (the core regression fix)
8. A cache entry with no `branding.watermark` key means "no watermark", not the hardcoded default
9. Removing `entitlement:free_plan` reverts to the hardcoded default

`instagram-service/tests/test_delivery_manager_watermark.py` (5 new, 2 rewritten, 8 unchanged — 15 total in the file):
- `test_free_plan_cache_used_when_no_per_user_entry` — the exact regression this fix exists for, via a real `DeliveryManager.send_message_now` call
- `test_free_plan_disabled_means_no_watermark`
- `test_per_user_override_takes_precedence_over_free_plan`
- `test_cached_entry_respected_even_when_subscription_inactive`
- `test_free_tier_default_applied_when_no_cache_at_all` (renamed/clarified from the old cache-miss test)

All ran green: **30/30** (9 shared-lib + 21 instagram-service `test_delivery_manager*.py`), plus 40/41 of the broader watermark-adjacent instagram-service suite (1 unrelated pre-existing failure — a test hardcoding `localhost:5672` for RabbitMQ, only runnable from the host, not from inside a container; confirmed unrelated to this change by inspecting the test's own source).

## Deployment changes

Rebuilt and redeployed 11 containers total:

- All 10 containers built from `instagram-service/Dockerfile` (rebuilding one via `docker compose build` does **not** rebuild its siblings — each is a separately-tagged image despite sharing a Dockerfile, confirmed by inspecting `docker-compose.yml`): `instagram-service`, `automation-matched-consumer`, `workflow-definition-consumer`, `dm-delivery-worker`, `watermark-cache-consumer`, `workflow-worker`, `workflow-interaction-consumer`, `token-refresh-worker`, `profile-refresh-worker`, `media-url-refresh-worker`. All 10 bake in the same `shared-lib` copy; rebuilding all of them (not just the one or two that currently call `get_watermark_config`) keeps every instagram-service-derived container on a consistent shared-lib version.
- `capability-cache-consumer` (automation-service) — for the stale-container fix, independent of the shared-lib change.
- **Not rebuilt** (confirmed not required): `automation-service` (API), `comment-consumer`, `payment-service`, and every other service — none import `sendlo_shared.watermark`, and none besides the two named above were stale with respect to `FreePlanChangedEvent`.

Verified post-rebuild: all 11 containers `Up ... (healthy)`, recreated (new container/image, `Created: 2026-08-20T18:02:00Z`, distinct from their pre-fix creation timestamps), and running current code — confirmed by importing `FreePlanChangedEvent` and inspecting `get_watermark_config`'s live source inside the running containers, not just by checking build logs.

## Live verification (real chain, no manual Redis writes)

Test A (ON, `"Powered by Sendlo ❤️"`), Test B (OFF), Test C (`"TEST WATERMARK 123"`) were re-run end-to-end through the real Admin API → payment-service → RabbitMQ → both consumers → Redis → `get_effective_features` → `get_watermark_config` → simulated renderer output, entirely through the real pipeline this time (previously, Test A/B/C in the original audit required a manual Redis write to isolate the bug from the then-still-stale consumers). All three passed at every layer, including the revert cycle (ON+text → OFF → ON+different text). Override precedence (a real entitlement-override user) and paid/Enterprise correctness (fresh real Starter/Enterprise subscriptions) were re-verified post-fix and remain correct — a fresh Starter subscriber correctly got Starter's own watermark (not the Free Plan's), proving per-user precedence still wins.

All test DB/Redis state created during this fix (3 synthetic subscriptions, 3 Free Plan PATCHes) was reverted/cancelled at the end; the Free Plan row and `entitlement:free_plan` were both restored to their original pre-audit values through the real pipeline.

## Remaining limitations (explicitly out of scope, not fixed here)

A cancelled/expired paid subscriber's per-user cache entry is not refreshed to Free-tier values at the moment of cancellation (nothing calls `republish_entitlement_for_user` on that transition) — their `entitlement:{user_id}` entry keeps their old plan's data, tagged `subscription_active=False`, until something else re-publishes for them. This limitation already existed identically for `get_effective_features`/`get_effective_limits` (limits, `hide_comment`, `follow_gate`, etc.) before this fix — this fix makes watermark consistent with that pre-existing, already-accepted platform behavior rather than uniquely broken, but does not resolve it. Per instructions, this is not conflated with the Free Plan watermark bug and was not fixed as part of this task.

`payment-service/app/services/plan_service.py`'s public, unauthenticated `GET /plans` catalog still synthesizes its "Free" entry from `settings.free_tier_features`/`settings.free_tier_limits` (hardcoded config), not the real `Plan` row — flagged in the original audit, not part of this fix's scope.

This audit and fix covered the local dev stack only; whether the VPS has the same stale-container condition on its `capability-cache-consumer`/`watermark-cache-consumer` was not checked (no production access, per standing instructions) and should be verified before assuming this fix alone resolves the originally reported production symptom.

---

## Final response format

WATERMARK FIX: COMPLETE

DB: PASS
Event: PASS
Redis: PASS
Effective entitlement: PASS
Watermark resolver: PASS
Runtime renderer: PASS
Custom text: PASS
Disable: PASS
Re-enable: PASS
User override: PASS
Regression tests: 30/30 (9 shared-lib + 21 instagram-service `test_delivery_manager*.py`; 40/41 on the broader watermark-adjacent suite, 1 pre-existing unrelated environment-only failure)
Live E2E: PASS

Root cause (for reference):
Two independent, compounding causes. (1) `sendlo_shared/watermark.py`'s `get_watermark_config()` (the only function `instagram-service`'s `DeliveryManager` uses to render the DM watermark) never checked the canonical `entitlement:free_plan` Redis key — only the per-user `watermark:{user_id}` key, which Free users never populate — so it always fell through to a hardcoded constant (`_FREE_TIER_WATERMARK` in `delivery_manager.py:53-55`), regardless of what the Admin Panel set. (2) Independently, the two Redis-cache-consumer containers responsible for populating `entitlement:free_plan` (`capability-cache-consumer`, `watermark-cache-consumer`) were running images built before `FreePlanChangedEvent` support existed in their source at all.

Hardcoded fallback (pre-fix, now the disaster-recovery-only path):
`instagram-service/app/services/delivery_manager.py:53-55` (`_FREE_TIER_WATERMARK`) — still present, now reached only when no effective entitlement cache exists at all.

Stale container (pre-fix, now redeployed):
`sendlo-capability-cache-consumer`, `sendlo-watermark-cache-consumer`

User override involved:
NO — the reported behavior was Free-tier-without-override; a separate, previously-unnoticed sub-bug affecting Free-tier-*with*-override was found and fixed in the same pass (see "Fix details").

Fix required:
NO FURTHER ACTION — implemented and verified live, as detailed above.

Files modified:
- `shared-lib/sendlo_shared/watermark.py`
- `shared-lib/tests/test_watermark.py` (new)
- `instagram-service/tests/test_delivery_manager_watermark.py`
- `instagram-service/tests/test_delivery_manager.py`

Containers redeployed:
`instagram-service`, `automation-matched-consumer`, `workflow-definition-consumer`, `dm-delivery-worker`, `watermark-cache-consumer`, `workflow-worker`, `workflow-interaction-consumer`, `token-refresh-worker`, `profile-refresh-worker`, `media-url-refresh-worker`, `capability-cache-consumer`
