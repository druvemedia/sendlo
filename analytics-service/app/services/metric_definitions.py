"""The metric dictionary — approved plan, Phase 5: a versioned constant in
code, not a database table. Definitions change only at deploy time and are
purely descriptive, so a table nobody writes to at runtime would just be
speculative infrastructure. Exposed read-only via `GET /api/v1/analytics/
metric-definitions` (and the platform equivalent) so a future developer
never has to invent a second definition of "active user" from scratch.
"""

from typing import Literal, TypedDict


class MetricDefinition(TypedDict):
    name: str
    description: str
    formula: str
    source: str
    dimensions: list[str]
    aggregation: Literal["count", "sum", "gauge", "ratio", "distinct_count"]
    update_frequency: str
    audience: Literal["admin", "creator", "both"]


METRIC_DEFINITIONS: dict[str, MetricDefinition] = {
    "dau": {
        "name": "Daily Active Users",
        "description": "Distinct workspaces with >=1 qualifying activity event in the UTC reporting day.",
        "formula": "count(distinct workspace_id) from daily_active_entities where activity_date = :date",
        "source": "user.logged_in, dm.sent, automation.matched, workflow.completed",
        "dimensions": ["channel"],
        "aggregation": "distinct_count",
        "update_frequency": "daily",
        "audience": "admin",
    },
    "wau": {
        "name": "Weekly Active Users",
        "description": "Distinct workspaces active at least once in the trailing 7-day window. Never derived by summing daily DAU counts.",
        "formula": "count(distinct workspace_id) from daily_active_entities where activity_date between :date-6 and :date",
        "source": "same as dau",
        "dimensions": ["channel"],
        "aggregation": "distinct_count",
        "update_frequency": "daily",
        "audience": "admin",
    },
    "mau": {
        "name": "Monthly Active Users (trailing 30 days)",
        "description": "Distinct workspaces active at least once in the trailing 30-day window.",
        "formula": "count(distinct workspace_id) from daily_active_entities where activity_date between :date-29 and :date",
        "source": "same as dau",
        "dimensions": ["channel"],
        "aggregation": "distinct_count",
        "update_frequency": "daily",
        "audience": "admin",
    },
    "new_users": {
        "name": "New Users",
        "description": "Count of user.registered events in the period.",
        "formula": "sum(daily_platform_metrics.value) where metric_name='new_users'",
        "source": "auth-service: user.registered",
        "dimensions": [],
        "aggregation": "count",
        "update_frequency": "daily",
        "audience": "admin",
    },
    "mrr": {
        "name": "Monthly Recurring Revenue",
        "description": (
            "Sum of normalized monthly value (INR, rupees) of subscriptions ACTIVE as of the metric date, "
            "using the billing-fact snapshot (amount, billing_interval) carried on the subscription "
            "lifecycle event itself, never payment-service's current Plan row — yearly plans normalized as "
            "amount/12, then paise converted to rupees (/100; the event's amount is paise, matching "
            "payment-service's Plan.amount)."
        ),
        "formula": "sum(monthly_amount(latest subscription.* event per subscription_id as of :date) where implied_status='ACTIVE')",
        "source": "payment-service: subscription.created/activated/renewed/cancelled/expired",
        "dimensions": [],
        "aggregation": "gauge",
        "update_frequency": "daily",
        "audience": "admin",
    },
    "arr": {
        "name": "Annual Recurring Revenue",
        "description": "MRR x 12.",
        "formula": "mrr * 12",
        "source": "derived from mrr",
        "dimensions": [],
        "aggregation": "gauge",
        "update_frequency": "daily",
        "audience": "admin",
    },
    "new_mrr": {
        "name": "New MRR",
        "description": "MRR contributed by subscriptions that became ACTIVE this period and were not ACTIVE the prior period.",
        "formula": "sum(monthly_amount) for subscriptions active today, not active yesterday",
        "source": "payment-service: subscription.activated/renewed",
        "dimensions": [],
        "aggregation": "gauge",
        "update_frequency": "daily",
        "audience": "admin",
    },
    "churned_mrr": {
        "name": "Churned MRR",
        "description": "MRR lost from subscriptions that were ACTIVE the prior period and are CANCELLED/EXPIRED this period.",
        "formula": "sum(monthly_amount as of yesterday) for subscriptions active yesterday, not active today",
        "source": "payment-service: subscription.cancelled/expired",
        "dimensions": [],
        "aggregation": "gauge",
        "update_frequency": "daily",
        "audience": "admin",
    },
    "net_new_mrr": {
        "name": "Net New MRR",
        "description": "new_mrr - churned_mrr. Does NOT include expansion/contraction/reactivated MRR (deferred — see Remaining Limitations).",
        "formula": "new_mrr - churned_mrr",
        "source": "derived",
        "dimensions": [],
        "aggregation": "gauge",
        "update_frequency": "daily",
        "audience": "admin",
    },
    "arpu": {
        "name": "Average Revenue Per Paid User",
        "description": "MRR divided by the count of ACTIVE paid subscribers as of the metric date.",
        "formula": "mrr / paid_subscribers",
        "source": "derived from mrr, paid_subscribers",
        "dimensions": [],
        "aggregation": "ratio",
        "update_frequency": "daily",
        "audience": "admin",
    },
    "messages_sent": {
        "name": "Messages Sent",
        "description": (
            "Successfully accepted outbound sends: dm.sent(success=true) plus workflow_step.completed"
            "(step_type=SEND_DM). Backend domain events only — never derived from client-side events."
        ),
        "formula": "count(dm.sent where success=true) + count(workflow_step.completed where step_type=SEND_DM)",
        "source": "instagram-service: dm.sent, workflow_step.completed",
        "dimensions": ["channel", "channel_account_id"],
        "aggregation": "count",
        "update_frequency": "daily",
        "audience": "both",
    },
    "automation_executions": {
        "name": "Automation Executions",
        "description": "Count of comments/triggers matched to an automation.",
        "formula": "count(automation.matched)",
        "source": "automation-service: automation.matched",
        "dimensions": ["channel", "channel_account_id"],
        "aggregation": "count",
        "update_frequency": "daily",
        "audience": "both",
    },
    "workflow_completions": {
        "name": "Workflow Completions",
        "description": "Count of workflow executions that reached a terminal COMPLETED state.",
        "formula": "count(workflow.completed where status='COMPLETED')",
        "source": "instagram-service: workflow.completed",
        "dimensions": ["channel", "channel_account_id"],
        "aggregation": "count",
        "update_frequency": "daily",
        "audience": "both",
    },
    "workflow_failures": {
        "name": "Workflow Failures",
        "description": "Count of workflow executions that reached a terminal FAILED state.",
        "formula": "count(workflow.completed where status='FAILED')",
        "source": "instagram-service: workflow.completed",
        "dimensions": ["channel", "channel_account_id"],
        "aggregation": "count",
        "update_frequency": "daily",
        "audience": "both",
    },
    "followers_count": {
        "name": "Followers",
        "description": "Current follower count as last reported by Meta, exactly as returned (no metric invented beyond what Meta provides).",
        "formula": "latest instagram_account.profile_snapshot.followers_count in the period",
        "source": "instagram-service: instagram_account.profile_snapshot",
        "dimensions": ["channel_account_id"],
        "aggregation": "gauge",
        "update_frequency": "~24h (profile_refresh_worker cadence)",
        "audience": "creator",
    },
}
