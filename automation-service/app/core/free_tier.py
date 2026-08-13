"""Usage & Limits Tracking, Phase 5: automation-service's own copy of
Free tier's numeric limits, used only as the fallback when a user has no
entry in the `entitlement:{user_id}` Redis cache (i.e. no `Subscription`
row — see `sendlo_shared.entitlement.get_effective_limits`'s docstring).

Deliberately duplicated from payment-service's own
`DEFAULT_FREE_TIER_LIMITS` (`payment-service/app/core/config.py`) rather
than fetched over the network on every automation/template/workflow
creation — same "small, deliberately duplicated constant, keep in sync if
either ever changes" tradeoff `instagram-service/app/services/
delivery_manager.py`'s `_FREE_TIER_WATERMARK` already makes for the exact
same reason (this service must never make a synchronous call to
payment-service on a creation path just to answer "what's the Free-tier
cap").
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

# Follow Gate / Phase 2: Free tier has no plan-gated features at all (no
# Subscription row exists to publish an EntitlementChangedEvent in the
# first place) - same fail-open-to-Free-tier reasoning as FREE_TIER_LIMITS
# above, just an empty dict since nothing is enabled by default.
FREE_TIER_FEATURES: dict = {}
