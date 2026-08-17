"""Cross-service cache contract for plan entitlement/usage limits (Usage &
Limits Tracking, Phase 2). Same "contract lives in shared-lib, hot path
only talks to Redis" reasoning as `sendlo_shared.cache.watermark`:
payment-service publishes `EntitlementChangedEvent` (now carrying `limits`
+ billing period, Phase 1) on every subscription-status-relevant
transition; each consuming service's own `entitlement_cache_consumer`
worker materializes it into this Redis key, and resource-count checks
(Phase 5) / the usage gate (Phase 6/7) read it directly - no HTTP call to
payment-service on any enforcement path.

Free-tier users never have a `Subscription` row, so - exactly like
watermark - they never fire `EntitlementChangedEvent` and never populate
this cache. Callers fall back to their own already-established free-tier
default (see `get_effective_limits`), deliberately mirroring
`get_watermark_config`'s fail-open-to-free-tier behavior rather than
`capabilities.py`'s fail-closed default.
"""

from datetime import datetime

from pydantic import BaseModel, Field


def entitlement_cache_key(user_id: str) -> str:
    return f"entitlement:{user_id}"


def free_plan_cache_key() -> str:
    """The single, well-known (not per-user) key holding the canonical Free
    `Plan` row's current `limits`/`features`, written by every consuming
    service's own cache consumer on `FreePlanChangedEvent`
    (`sendlo_shared.event_bus.events.FreePlanChangedEvent`) and read by
    `get_effective_limits`/`get_effective_features` as the fallback tier
    between "this user has a per-user cache entry" and "caller's own
    hardcoded free-tier constant". O(1) to write and read regardless of
    free-tier population size - see
    docs/SUPER_ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md §A8/§6e."""
    return "entitlement:free_plan"


class EntitlementCacheEntry(BaseModel):
    """The value stored at `entitlement_cache_key(user_id)`. `limits` is
    already the *effective* limits (plan defaults merged with any
    subscription-level override) at the moment payment-service published
    the event - never the raw `Plan.limits` row. A consumer must never
    re-derive limits from `plan_id` by calling payment-service; this
    snapshot is the one source of truth."""

    subscription_active: bool
    plan_id: str | None = None
    limits: dict[str, int] = Field(default_factory=dict)
    # Effective (plan defaults merged with any subscription-level
    # features_override) plan feature flags, domain-grouped exactly like
    # Plan.features itself (e.g. {"workflow": {"follow_gate": true}}) - a
    # generic passthrough, not a bespoke per-feature field, so a new
    # plan-gated feature never needs another shared-lib/event/cache change.
    features: dict = Field(default_factory=dict)
    # The billing period - informational only (see EntitlementChangedEvent's
    # docstring). The usage gate uses sendlo_shared.usage.current_usage_period
    # instead, never these fields.
    period_start: datetime | None = None
    period_end: datetime | None = None
