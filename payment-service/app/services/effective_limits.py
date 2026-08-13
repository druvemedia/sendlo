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


def _deep_merge(base: dict, override: dict) -> dict:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def compute_effective_features(*, plan_features: dict, override: dict | None = None) -> dict:
    """`features` counterpart to `compute_effective_limits` - but a DEEP
    merge, not a shallow one: `features` is nested/domain-grouped (e.g.
    {"workflow": {"follow_gate": ..., "wait_step": ...}}), so a shallow
    `dict.update()` would let a features_override of
    {"workflow": {"follow_gate": true}} silently wipe out the plan's own
    workflow.wait_step/workflow.builder values for that one subscription -
    wrong for what's meant to be a surgical, single-key exception. Override
    wins per-leaf-key, recursively; a key absent from override falls back
    to the plan's own value untouched, same as compute_effective_limits.
    """
    if not override:
        return dict(plan_features)
    return _deep_merge(plan_features, override)
