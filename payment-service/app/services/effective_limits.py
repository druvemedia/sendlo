"""Usage & Limits Tracking, Phase 2: the one place `Plan.limits` gets merged
with a subscription-level entitlement override into the number a consuming
service is actually allowed to see. `override` is `None` until Phase 3 adds
`subscription_entitlement_overrides` — every call site already routes
through here so Phase 3 only has to change what gets *passed in*, not this
merge logic or any of its callers (`_entitlement_event`,
`BillingService.get_current_plan`).

Override wins per-key; a key absent from `override` falls back to the
plan's own value untouched. `-1` (unlimited) and `0` (disabled) are just
integers here — the sentinel meaning is interpreted downstream (the usage
gate, resource-count checks), not by this merge.
"""


def compute_effective_limits(*, plan_limits: dict[str, int], override: dict[str, int] | None = None) -> dict[str, int]:
    effective = dict(plan_limits)
    if override:
        effective.update(override)
    return effective
