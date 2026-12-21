"""Task 16: Instagram automation for the Analytics screens, `GET /analytics/automation-summary`.

The older `/analytics/*` endpoints keep their shape. This one uses the comparison rules every service shares and says
what isn't known: days are UTC, the day in progress is never included (it isn't aggregated yet), a day without a
follower reading is empty rather than 0, and a period from before Sendlo recorded anything is no history rather than 0.
"""

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from app.models.daily_workspace_metric import DailyWorkspaceMetric
from app.repositories.daily_metrics_repository import DailyMetricsRepository
from sendlo_shared.comparison import MetricBlock, daily_trend, metric_block, ratio_percent, resolve_comparison
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.period import DateRange, InvalidPeriodError

#: Name in the answer -> name in `daily_workspace_metrics`.
COUNTS = {
    "automations_run": "automation_executions",
    "messages_sent": "messages_sent",
    "workflows_completed": "workflow_completions",
    "workflows_failed": "workflow_failures",
}
FOLLOWERS = "followers_count"
CHANNEL = "instagram"


def _daily_counts(rows: list[DailyWorkspaceMetric], name: str) -> dict[date, float]:
    days: dict[date, float] = defaultdict(float)
    for row in rows:
        if row.metric_name == name:
            days[row.metric_date] += float(row.value)
    return days


def _readings(rows: list[DailyWorkspaceMetric]) -> dict[str, dict[date, float]]:
    accounts: dict[str, dict[date, float]] = defaultdict(dict)
    for row in rows:
        if row.metric_name == FOLLOWERS:
            accounts[row.channel_account_id][row.metric_date] = float(row.value)
    return accounts


def _latest(readings: dict[str, dict[date, float]], accounts: set[str]) -> float | None:
    """The last reading of each account, added up. None if one of them has no reading: a total without it would look
    like lost followers."""
    if not accounts or not all(readings.get(a) for a in accounts):
        return None
    return sum(readings[a][max(readings[a])] for a in accounts)


def _followers_by_day(readings: dict[str, dict[date, float]], accounts: set[str]) -> dict[date, float]:
    days = set.intersection(*(set(readings.get(a, {})) for a in accounts)) if accounts else set()
    return {day: sum(readings[a][day] for a in accounts) for day in days}


async def get_automation_summary(
    *, workspace_id: str, period: str, date_from: date | None, date_to: date | None, compare: str,
    repo: DailyMetricsRepository, today: date | None = None,
) -> dict:
    today = today or datetime.now(timezone.utc).date()
    aggregated = await repo.last_aggregated_day()
    through = min(aggregated, today - timedelta(days=1)) if aggregated else None
    try:
        # Without any aggregated day the period is still checked, and every value below is "not synced yet".
        comparison = resolve_comparison(period=period, today=today, date_from=date_from, date_to=date_to,
                                        compare=compare, data_through=through or today - timedelta(days=1))
    except InvalidPeriodError as exc:
        raise ValidationException(str(exc)) from exc

    names = [*COUNTS.values(), FOLLOWERS]
    first = await repo.first_metric_day(workspace_id=workspace_id, metric_names=names, channel=CHANNEL)
    has_data = through is not None and first is not None

    async def rows(window: DateRange | None) -> list[DailyWorkspaceMetric]:
        if window is None or not has_data:
            return []
        return await repo.get_workspace_metrics(workspace_id=workspace_id, metric_names=names, channel=CHANNEL,
                                                date_from=window.date_from, date_to=window.date_to)

    current, compared = await rows(comparison.current), await rows(comparison.compared)
    state = "ok" if has_data and comparison.current else "not_synced_yet"
    if state == "ok" and first > comparison.current.date_from:
        state = "partial"  # recording started within the period
    has_history = has_data and comparison.compared is not None and first <= comparison.compared.date_from

    metrics: dict[str, MetricBlock] = {}
    totals: dict[str, tuple[float, float | None]] = {}
    for key, name in COUNTS.items():
        now_, before = _daily_counts(current, name), _daily_counts(compared, name)
        totals[key] = (sum(now_.values()), sum(before.values()) if has_history else None)
        metrics[key] = metric_block(
            key, source="instagram", state=state, comparison=comparison, current=totals[key][0],
            previous=totals[key][1], data_through=through,
            trend=daily_trend(comparison.current, now_, missing=0),
            compared_trend=daily_trend(comparison.compared, before, missing=0) if has_history else None)

    done, failed = totals["workflows_completed"], totals["workflows_failed"]
    metrics["completion_rate"] = metric_block(
        "completion_rate", source="instagram", unit="percent", state=state, comparison=comparison,
        current=ratio_percent(done[0], done[0] + failed[0]),
        previous=ratio_percent(done[1], done[1] + failed[1]) if has_history else None, data_through=through)

    now_readings, before_readings = _readings(current), _readings(compared)
    accounts = set(now_readings)
    metrics["followers"] = metric_block(
        "followers", source="instagram", state="ok" if state == "partial" else state, comparison=comparison,
        current=_latest(now_readings, accounts), previous=_latest(before_readings, accounts), data_through=through,
        trend=daily_trend(comparison.current, _followers_by_day(now_readings, accounts), missing=None),
        compared_trend=daily_trend(comparison.compared, _followers_by_day(before_readings, accounts), missing=None))

    return {
        "time_zone": "UTC",
        "data_through": through.isoformat() if through else None,
        "recorded_since": first.isoformat() if first else None,
        # So that a quiet period reads as "nothing since ..." and not only as a row of zeros.
        "last_activity_on": _iso(await repo.last_metric_day(
            workspace_id=workspace_id, metric_names=list(COUNTS.values()), channel=CHANNEL)),
        "metrics": metrics,
    }


def _iso(day: date | None) -> str | None:
    return day.isoformat() if day else None
