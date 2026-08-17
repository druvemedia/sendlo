"""Builds `GET /api/v1/platform-analytics/*` responses from
`daily_platform_metrics`/`daily_active_entities` — platform-wide, never
scoped to a single workspace. This service has no authorization logic of
its own; see `app/api/v1/platform_analytics.py`'s module docstring for why
(Analytics Platform, Phase 1 review: admin authorization is intentionally
out of scope here, owned entirely by the future Admin Panel).
"""

from datetime import timedelta

from app.models.daily_platform_metric import DailyPlatformMetric
from app.repositories.daily_metrics_repository import DailyMetricsRepository
from app.services.growth import growth_pct
from sendlo_shared.period import DateRange

_SUM_METRICS = [
    "new_users", "messages_sent", "automation_executions", "workflow_completions", "workflow_failures",
    "payments_succeeded", "payments_failed", "new_subscriptions", "cancelled_subscriptions",
    "expired_subscriptions", "new_instagram_connections", "new_mrr", "churned_mrr", "net_new_mrr",
]
_GAUGE_METRICS = ["mrr", "arr", "arpu", "paid_subscribers"]


def _sum(rows: list[DailyPlatformMetric], metric_name: str) -> float:
    return sum(float(r.value) for r in rows if r.metric_name == metric_name)


def _latest(rows: list[DailyPlatformMetric], metric_name: str) -> float | None:
    matching = sorted((r for r in rows if r.metric_name == metric_name), key=lambda r: r.metric_date)
    return float(matching[-1].value) if matching else None


def _metric_block(current: float | None, previous: float | None) -> dict:
    return {
        "value": current,
        "previous_period": previous,
        "growth_pct": growth_pct(current, previous) if current is not None else None,
    }


def _daily_series(rows: list[DailyPlatformMetric], metric_name: str, date_range: DateRange) -> list[dict]:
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


async def _sum_block(repo: DailyMetricsRepository, metric_name: str, date_range: DateRange) -> dict:
    rows = await repo.get_platform_metrics(metric_names=[metric_name], date_from=date_range.date_from, date_to=date_range.date_to)
    prev = date_range.previous()
    prev_rows = await repo.get_platform_metrics(metric_names=[metric_name], date_from=prev.date_from, date_to=prev.date_to)
    return _metric_block(_sum(rows, metric_name), _sum(prev_rows, metric_name))


async def _gauge_block(repo: DailyMetricsRepository, metric_name: str, date_range: DateRange) -> dict:
    """Point-in-time metrics (MRR, paid subscribers, ...) compare the
    latest value *as of* the period's end against the latest value as of
    the previous period's end — never summed, unlike a flow metric."""
    rows = await repo.get_platform_metrics(metric_names=[metric_name], date_from=date_range.date_from, date_to=date_range.date_to)
    prev = date_range.previous()
    prev_rows = await repo.get_platform_metrics(metric_names=[metric_name], date_from=prev.date_from, date_to=prev.date_to)
    return _metric_block(_latest(rows, metric_name), _latest(prev_rows, metric_name))


async def get_users(*, date_range: DateRange, repo: DailyMetricsRepository) -> dict:
    dau_today = await repo.count_distinct_active_workspaces(date_from=date_range.date_to, date_to=date_range.date_to)
    wau = await repo.count_distinct_active_workspaces(
        date_from=date_range.date_to - timedelta(days=6), date_to=date_range.date_to
    )
    mau = await repo.count_distinct_active_workspaces(
        date_from=date_range.date_to - timedelta(days=29), date_to=date_range.date_to
    )
    prev = date_range.previous()
    mau_previous = await repo.count_distinct_active_workspaces(
        date_from=prev.date_to - timedelta(days=29), date_to=prev.date_to
    )
    return {
        "dau": dau_today,
        "wau": wau,
        "mau": mau,
        "mau_growth_pct": growth_pct(mau, mau_previous),
        "new_users": await _sum_block(repo, "new_users", date_range),
    }


async def get_revenue(*, date_range: DateRange, repo: DailyMetricsRepository) -> dict:
    mrr = await _gauge_block(repo, "mrr", date_range)
    arr = await _gauge_block(repo, "arr", date_range)
    arpu = await _gauge_block(repo, "arpu", date_range)
    paid_subscribers = await _gauge_block(repo, "paid_subscribers", date_range)
    new_mrr = await _sum_block(repo, "new_mrr", date_range)
    churned_mrr = await _sum_block(repo, "churned_mrr", date_range)
    net_new_mrr = await _sum_block(repo, "net_new_mrr", date_range)

    succeeded_rows = await repo.get_platform_metrics(
        metric_names=["payments_succeeded"], date_from=date_range.date_from, date_to=date_range.date_to
    )
    failed_rows = await repo.get_platform_metrics(
        metric_names=["payments_failed"], date_from=date_range.date_from, date_to=date_range.date_to
    )
    succeeded = _sum(succeeded_rows, "payments_succeeded")
    failed = _sum(failed_rows, "payments_failed")
    total_attempts = succeeded + failed

    return {
        "mrr": mrr,
        "arr": arr,
        "arpu": arpu,
        "paid_subscribers": paid_subscribers,
        "new_mrr": new_mrr,
        "churned_mrr": churned_mrr,
        "net_new_mrr": net_new_mrr,
        "payment_success_rate_pct": round(succeeded / total_attempts * 100, 2) if total_attempts else None,
    }


async def get_messaging(*, date_range: DateRange, repo: DailyMetricsRepository) -> dict:
    rows = await repo.get_platform_metrics(
        metric_names=["messages_sent", "automation_executions", "workflow_completions", "workflow_failures"],
        date_from=date_range.date_from, date_to=date_range.date_to,
    )
    completions, failures = _sum(rows, "workflow_completions"), _sum(rows, "workflow_failures")
    total = completions + failures
    return {
        "messages_sent": await _sum_block(repo, "messages_sent", date_range),
        "automation_executions": await _sum_block(repo, "automation_executions", date_range),
        "workflow_completion_rate_pct": round(completions / total * 100, 2) if total else None,
        "trend_messages_sent": _daily_series(rows, "messages_sent", date_range),
    }


async def get_channels(*, date_range: DateRange, repo: DailyMetricsRepository) -> dict:
    """Per-channel breakdown of the same underlying metrics — `channel` is
    a plain dimension column, not a per-channel table, so a future
    WhatsApp/Facebook channel appears here automatically with zero schema
    change (approved plan's core extensibility requirement)."""
    rows = await repo.get_platform_metrics(
        metric_names=["messages_sent", "automation_executions"], date_from=date_range.date_from, date_to=date_range.date_to
    )
    by_channel: dict[str, dict[str, float]] = {}
    for r in rows:
        channel = r.channel or "unknown"
        by_channel.setdefault(channel, {"messages_sent": 0.0, "automation_executions": 0.0})
        by_channel[channel][r.metric_name] = by_channel[channel].get(r.metric_name, 0.0) + float(r.value)
    return {"channels": [{"channel": k, **v} for k, v in by_channel.items()]}


async def get_growth(*, date_range: DateRange, repo: DailyMetricsRepository) -> dict:
    """Consolidated period-over-period growth across users/revenue/messaging
    in one call, for a single "growth" dashboard tab — per the approved
    plan's API design (not one endpoint per metric, but not a mega-endpoint
    duplicating every other route either)."""
    users = await get_users(date_range=date_range, repo=repo)
    revenue = await get_revenue(date_range=date_range, repo=repo)
    messaging_msg = await _sum_block(repo, "messages_sent", date_range)
    return {
        "new_users": users["new_users"],
        "mau_growth_pct": users["mau_growth_pct"],
        "mrr": revenue["mrr"],
        "net_new_mrr": revenue["net_new_mrr"],
        "messages_sent": messaging_msg,
    }


async def get_overview(*, date_range: DateRange, repo: DailyMetricsRepository) -> dict:
    users = await get_users(date_range=date_range, repo=repo)
    revenue = await get_revenue(date_range=date_range, repo=repo)
    messaging_msg = await _sum_block(repo, "messages_sent", date_range)
    return {
        "dau": users["dau"],
        "wau": users["wau"],
        "mau": users["mau"],
        "new_users": users["new_users"],
        "mrr": revenue["mrr"],
        "arr": revenue["arr"],
        "messages_sent": messaging_msg,
    }
