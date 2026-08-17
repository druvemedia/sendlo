"""Builds `GET /api/v1/analytics/*` responses from `daily_workspace_metrics`
— never from `raw_events` directly. Every function here is scoped by the
caller-supplied `workspace_id`; enforcing that it's the *authenticated*
caller's own id is the API layer's job (`app/api/v1/analytics.py`), not
this service's.

Known limitation (Analytics Platform, Phase 3 report): `daily_workspace_metrics`
dimensions by `channel`/`channel_account_id` only, not by individual
automation/post — "top-performing automation" / "top-performing post"
breakdowns are NOT available in this first implementation (would need
per-entity dimensioning added to the aggregate table). `content`/
`automation` below report aggregate totals only, not a per-item ranking.
"""

from datetime import timedelta

from app.models.daily_workspace_metric import DailyWorkspaceMetric
from app.repositories.daily_metrics_repository import DailyMetricsRepository
from app.services.growth import growth_pct
from sendlo_shared.period import DateRange

_COUNT_METRICS = ["messages_sent", "automation_executions", "workflow_completions", "workflow_failures"]
_GAUGE_METRICS = ["followers_count", "media_count"]


def _sum(rows: list[DailyWorkspaceMetric], metric_name: str) -> float:
    return sum(float(r.value) for r in rows if r.metric_name == metric_name)


def _latest(rows: list[DailyWorkspaceMetric], metric_name: str) -> float | None:
    matching = sorted((r for r in rows if r.metric_name == metric_name), key=lambda r: r.metric_date)
    return float(matching[-1].value) if matching else None


def _metric_block(current: float | None, previous: float | None) -> dict:
    return {
        "value": current,
        "previous_period": previous,
        "growth_pct": growth_pct(current, previous) if current is not None else None,
    }


def _daily_series(rows: list[DailyWorkspaceMetric], metric_name: str, date_range: DateRange) -> list[dict]:
    by_date: dict = {}
    for r in rows:
        if r.metric_name == metric_name:
            by_date[r.metric_date] = by_date.get(r.metric_date, 0.0) + float(r.value)
    series = []
    d = date_range.date_from
    while d <= date_range.date_to:
        series.append({"date": d.isoformat(), "value": by_date.get(d, 0.0)})
        d += timedelta(days=1)
    return series


def _group_by_account(rows: list[DailyWorkspaceMetric], metric_name: str) -> list[dict]:
    totals: dict[str, float] = {}
    for r in rows:
        if r.metric_name == metric_name and r.channel_account_id:
            totals[r.channel_account_id] = totals.get(r.channel_account_id, 0.0) + float(r.value)
    return [{"channel_account_id": k, "value": v} for k, v in totals.items()]


async def get_overview(*, workspace_id: str, date_range: DateRange, repo: DailyMetricsRepository) -> dict:
    all_metrics = _COUNT_METRICS + _GAUGE_METRICS
    rows = await repo.get_workspace_metrics(
        workspace_id=workspace_id, metric_names=all_metrics, date_from=date_range.date_from, date_to=date_range.date_to
    )
    prev = date_range.previous()
    prev_rows = await repo.get_workspace_metrics(
        workspace_id=workspace_id, metric_names=all_metrics, date_from=prev.date_from, date_to=prev.date_to
    )

    result = {name: _metric_block(_sum(rows, name), _sum(prev_rows, name)) for name in _COUNT_METRICS}
    for name in _GAUGE_METRICS:
        result[name] = _metric_block(_latest(rows, name), _latest(prev_rows, name))

    completions, failures = result["workflow_completions"]["value"], result["workflow_failures"]["value"]
    total = completions + failures
    result["workflow_completion_rate_pct"] = round(completions / total * 100, 2) if total else None
    return result


async def get_messaging(
    *, workspace_id: str, date_range: DateRange, repo: DailyMetricsRepository, channel_account_id: str | None = None
) -> dict:
    rows = await repo.get_workspace_metrics(
        workspace_id=workspace_id, metric_names=["messages_sent"], date_from=date_range.date_from,
        date_to=date_range.date_to, channel_account_id=channel_account_id,
    )
    prev = date_range.previous()
    prev_rows = await repo.get_workspace_metrics(
        workspace_id=workspace_id, metric_names=["messages_sent"], date_from=prev.date_from, date_to=prev.date_to,
        channel_account_id=channel_account_id,
    )
    return {
        "messages_sent": _metric_block(_sum(rows, "messages_sent"), _sum(prev_rows, "messages_sent")),
        "trend": _daily_series(rows, "messages_sent", date_range),
        "by_channel_account": _group_by_account(rows, "messages_sent") if channel_account_id is None else [],
    }


async def get_engagement(*, workspace_id: str, date_range: DateRange, repo: DailyMetricsRepository) -> dict:
    metrics = ["automation_executions", "workflow_completions", "workflow_failures"]
    rows = await repo.get_workspace_metrics(
        workspace_id=workspace_id, metric_names=metrics, date_from=date_range.date_from, date_to=date_range.date_to
    )
    prev = date_range.previous()
    prev_rows = await repo.get_workspace_metrics(
        workspace_id=workspace_id, metric_names=metrics, date_from=prev.date_from, date_to=prev.date_to
    )
    return {
        name: _metric_block(_sum(rows, name), _sum(prev_rows, name)) for name in metrics
    } | {"trend": _daily_series(rows, "automation_executions", date_range)}


async def get_automation(*, workspace_id: str, date_range: DateRange, repo: DailyMetricsRepository) -> dict:
    metrics = ["workflow_completions", "workflow_failures"]
    rows = await repo.get_workspace_metrics(
        workspace_id=workspace_id, metric_names=metrics, date_from=date_range.date_from, date_to=date_range.date_to
    )
    completions, failures = _sum(rows, "workflow_completions"), _sum(rows, "workflow_failures")
    total = completions + failures
    return {
        "workflow_completions": completions,
        "workflow_failures": failures,
        "completion_rate_pct": round(completions / total * 100, 2) if total else None,
        "trend_completions": _daily_series(rows, "workflow_completions", date_range),
        "trend_failures": _daily_series(rows, "workflow_failures", date_range),
    }


async def get_followers(*, workspace_id: str, date_range: DateRange, repo: DailyMetricsRepository) -> dict:
    rows = await repo.get_workspace_metrics(
        workspace_id=workspace_id, metric_names=["followers_count"], date_from=date_range.date_from, date_to=date_range.date_to
    )
    sorted_rows = sorted((r for r in rows if r.metric_name == "followers_count"), key=lambda r: r.metric_date)
    current = float(sorted_rows[-1].value) if sorted_rows else None
    earliest = float(sorted_rows[0].value) if sorted_rows else None
    gained = (current - earliest) if current is not None and earliest is not None else None
    return {
        "current_followers": current,
        "followers_gained": gained,
        "growth_pct": growth_pct(current, earliest) if current is not None else None,
        "trend": _daily_series(rows, "followers_count", date_range),
        "by_channel_account": _group_by_account(rows, "followers_count"),
    }


async def get_content(*, workspace_id: str, date_range: DateRange, repo: DailyMetricsRepository) -> dict:
    """Aggregate-only — see module docstring for the per-post/per-automation
    ranking limitation."""
    metrics = ["automation_executions", "workflow_completions"]
    rows = await repo.get_workspace_metrics(
        workspace_id=workspace_id, metric_names=metrics, date_from=date_range.date_from, date_to=date_range.date_to
    )
    return {
        "automation_executions": _sum(rows, "automation_executions"),
        "workflow_completions": _sum(rows, "workflow_completions"),
        "by_channel_account": _group_by_account(rows, "automation_executions"),
    }


async def get_conversions(*, workspace_id: str, date_range: DateRange, repo: DailyMetricsRepository) -> dict:
    """Funnel is intentionally shallow: `automation_executions` (a trigger
    matched) -> `messages_sent` (a message actually went out). Click/button-
    level conversion is NOT available — `WorkflowStepCompletedEvent` does
    not carry interaction/button-tap details on the wire today (confirmed
    against `sendlo_shared.event_bus.events`), only instagram-service's own
    `workflow_execution_steps.resolved_by` column does, and that isn't part
    of the event stream this service consumes. Adding it would be a new,
    small, additive event field — deferred rather than fabricated here.
    """
    metrics = ["automation_executions", "messages_sent"]
    rows = await repo.get_workspace_metrics(
        workspace_id=workspace_id, metric_names=metrics, date_from=date_range.date_from, date_to=date_range.date_to
    )
    triggered = _sum(rows, "automation_executions")
    sent = _sum(rows, "messages_sent")
    return {
        "automations_triggered": triggered,
        "messages_sent": sent,
        "trigger_to_send_rate_pct": round(sent / triggered * 100, 2) if triggered else None,
    }
