"""The fixed catalog of `Plan.limits` keys the platform understands (Usage &
Limits Tracking, Phase 1). `Plan.limits` itself stays a free JSONB dict —
that's deliberately preserved (Payment Service 2.0's own design) so a Super
Admin can configure numeric caps per plan without a migration — but nothing
downstream should have to guess what an arbitrary key *means*: whether it's
a point-in-time resource count (no reset, no ledger) or a billing-period
flow (resets, gets metered through the usage ledger), and whether one
metric is a sub-breakdown of another (see `TOTAL_OF`).

This registry is the single place that distinction is declared. Both
`internal_plan.py` (payment-service, admin-authored plan mutations) and the
usage gate (`sendlo_shared.usage.gate`) read it — a plan mutation rejects an
unknown key before it's ever saved, so the gate never has to handle a metric
it doesn't recognize.
"""

from typing import Literal

from pydantic import BaseModel

MetricType = Literal["resource", "usage"]
ResetCadence = Literal["never", "monthly"]


class MetricDefinition(BaseModel):
    key: str
    label: str
    type: MetricType
    unit: str
    reset: ResetCadence
    # Set only for a metric that is a sub-breakdown of a broader pool (e.g.
    # `monthly_dm` is a breakdown of `monthly_messages`) — consuming this
    # metric must also atomically consume `total_of` in the same gate call.
    # See the "total + sub-breakdown" model: `monthly_messages` caps overall
    # send volume, `monthly_dm`/`monthly_comments` separately cap each
    # channel-type's share of it.
    total_of: str | None = None


# Resource-count limits: "how many of X currently exist" — no time
# dimension, no ledger, enforced by the owning service doing a live
# `COUNT(*)` against its own table (see Phase 5). `Plan.features` (booleans
# like watermark) is a structurally separate mechanism and intentionally
# has no entry here — this registry only covers numeric `Plan.limits` keys.
_RESOURCE_METRICS: list[MetricDefinition] = [
    MetricDefinition(key="accounts", label="Connected Instagram Accounts", type="resource", unit="accounts", reset="never"),
    MetricDefinition(key="automations", label="Automations", type="resource", unit="automations", reset="never"),
    MetricDefinition(key="workflow_steps", label="Workflow Steps", type="resource", unit="steps", reset="never"),
    MetricDefinition(key="message_templates", label="Message Templates", type="resource", unit="templates", reset="never"),
    MetricDefinition(key="active_workflows", label="Active Workflows", type="resource", unit="workflows", reset="never"),
]

# Flow/usage limits: "how much of X happened this billing period" — resets
# each period, enforced via the atomic Redis gate (Phase 6/7) and metered
# into the durable usage ledger (usage-service, Phase 4).
_USAGE_METRICS: list[MetricDefinition] = [
    MetricDefinition(key="monthly_messages", label="Messages (Total)", type="usage", unit="messages", reset="monthly"),
    MetricDefinition(
        key="monthly_dm", label="Direct Messages", type="usage", unit="messages", reset="monthly", total_of="monthly_messages"
    ),
    MetricDefinition(
        key="monthly_comments",
        label="Public Replies",
        type="usage",
        unit="messages",
        reset="monthly",
        total_of="monthly_messages",
    ),
    MetricDefinition(key="automation_runs", label="Automation Runs", type="usage", unit="runs", reset="monthly"),
]

METRIC_REGISTRY: dict[str, MetricDefinition] = {m.key: m for m in (*_RESOURCE_METRICS, *_USAGE_METRICS)}


def is_known_metric(key: str) -> bool:
    return key in METRIC_REGISTRY


def get_metric(key: str) -> MetricDefinition | None:
    return METRIC_REGISTRY.get(key)


def resolve_consumption_keys(metric_key: str) -> list[str]:
    """The full set of registry keys one unit of `metric_key` consumes,
    atomically, in a single gate call — the metric itself plus its total
    pool if it has one (e.g. `monthly_dm` -> `["monthly_dm", "monthly_messages"]`).
    Raises `KeyError` for an unregistered metric rather than silently
    consuming nothing, since that would mean a plan-limit key with no
    corresponding enforcement — the exact bug class this registry exists
    to prevent.
    """
    metric = METRIC_REGISTRY[metric_key]
    keys = [metric.key]
    if metric.total_of is not None:
        keys.append(metric.total_of)
    return keys
