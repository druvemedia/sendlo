"""Resource-count limit enforcement (Usage & Limits Tracking, Phase 5) —
the other half of the split the Phase 0 audit's architecture recommendation
turns on: `accounts`/`automations`/`workflow_steps`/`message_templates`/
`active_workflows` have no time dimension and no concurrency-sensitive hot
path (creating an automation is a low-frequency, user-initiated request),
so they're enforced by the owning service doing a live `SELECT COUNT(*)`
against its own table and comparing to the effective limit resolved from
the Redis entitlement cache (`sendlo_shared.entitlement.get_effective_limits`)
— no Redis gate, no usage-service ledger, unlike the flow-metric gate in
`sendlo_shared.usage.gate`.
"""

from sendlo_shared.exceptions import UsageLimitExceededException


def enforce_resource_limit(*, metric: str, current_count: int, limit: int) -> None:
    """Raises `UsageLimitExceededException` if creating one more of `metric`
    would exceed `limit`. `limit < 0` means unlimited (always passes) — the
    same `-1` sentinel convention as everywhere else in the registry.
    """
    if limit < 0:
        return
    if current_count >= limit:
        raise UsageLimitExceededException(
            f"Plan limit reached for {metric} ({current_count}/{limit})",
            metric=metric,
            limit=limit,
            current=current_count,
        )
