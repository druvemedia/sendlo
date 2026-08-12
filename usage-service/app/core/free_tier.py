"""Usage & Limits Tracking, Phase 9: usage-service's own copy of Free
tier's numeric limits, used only as the fallback when a user has no entry
in the `entitlement:{user_id}` Redis cache (i.e. no `Subscription` row —
see `sendlo_shared.entitlement.get_effective_limits`'s docstring).

Deliberately duplicated from payment-service's own `DEFAULT_FREE_TIER_LIMITS`
rather than fetched over the network — same "small, deliberately
duplicated constant, keep in sync if either ever changes" tradeoff every
other consuming service's own copy already makes (see automation-service's
`app/core/free_tier.py` for the canonical explanation).
"""

FREE_TIER_LIMITS: dict[str, int] = {
    "accounts": 1,
    "automations": 3,
    "workflow_steps": 5,
    "message_templates": 10,
    "active_workflows": 3,
    "monthly_messages": 1000,
    "monthly_comments": 1000,
    "monthly_dm": 1000,
    "automation_runs": 1000,
}
