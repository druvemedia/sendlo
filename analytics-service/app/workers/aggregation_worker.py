"""Rolls `raw_events` up into the three precomputed aggregate tables
(`daily_workspace_metrics`, `daily_platform_metrics`, `daily_active_entities`)
so no API request ever scans raw events directly.

Unlike `profile_refresh_worker`/`media_url_refresh_worker` (poll a queue of
individually-due items), this worker recomputes a fixed trailing window of
whole days on every pass — `settings.aggregation_lookback_days` days ending
"yesterday" (today is never aggregated; it isn't over yet). Recomputing
(not incrementally adding to) each day is what makes a late-arriving or
redelivered event safe to fold in on the next pass: `run_once` always
derives a day's numbers fresh from that day's `raw_events`, then upserts by
exact identity — never accumulates on top of a previous run's output.

MRR/ARR are the one metric NOT derived from a single day's events — a
subscription's contribution to MRR "as of" a given date depends on its
entire lifecycle history up to that point (see `_aggregate_mrr`), per the
approved plan's explicit requirement that historical revenue must be
reconstructed from the billing-fact snapshot carried on each
`subscription.*` event, never from payment-service's *current* `Plan`/
`Subscription` rows.

Deliberately NOT computed in this phase: expansion MRR, contraction MRR,
reactivated MRR. `new_mrr`/`churned_mrr`/`net_new_mrr` (churn-only) are
implemented and are what `GET /platform-analytics/revenue` reports; a plan
upgrade/downgrade on an already-active subscription is not yet split out
from ordinary "still active" — see the Phase 3 final report's Remaining
Limitations for why this was deliberately scoped out of the first pass
rather than shipped half-correct.
"""

import asyncio
import contextlib
from datetime import date, datetime, time, timedelta, timezone

from app.core.config import Settings, get_settings
from app.db.session import database
from app.models.raw_event import RawEvent
from app.repositories.daily_metrics_repository import DailyMetricsRepository
from app.repositories.raw_event_repository import RawEventRepository
from app.services.event_mapper import QUALIFYING_ACTIVITY_EVENT_NAMES
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.worker_shutdown import run_worker, shutdown_requested, shutdown_sleep, until_shutdown

logger = get_logger("analytics-service.aggregation_worker")

_ACTIVE_SUBSCRIPTION_EVENT_NAMES = {"subscription.activated", "subscription.renewed"}
_TERMINAL_SUBSCRIPTION_EVENT_NAMES = {"subscription.cancelled", "subscription.expired"}


def _monthly_amount(event: RawEvent) -> float | None:
    """Normalizes `event.properties["amount"]` to a monthly *rupee* figure
    using the billing-fact snapshot carried on the event itself — never
    re-derived from a live `Plan` row (see module docstring). Returns `None`
    (skip, don't guess) if the event predates the Phase 2 payload enrichment
    (`event_version` 1) and lacks these fields.

    `amount` is snapshotted straight from `payment-service`'s `Plan.amount`,
    which is paise (smallest currency unit) — see
    docs/MRR_ARR_CALCULATION_AUDIT.md. This is the single point in the
    mrr/arr/arpu/new_mrr/churned_mrr/net_new_mrr pipeline where paise is
    converted to rupees; nothing upstream or downstream does it.
    """
    amount = event.properties.get("amount")
    interval = event.properties.get("billing_interval")
    if amount is None or interval is None:
        return None
    monthly_paise = amount / 12 if interval == "YEARLY" else float(amount)
    return monthly_paise / 100


def _is_active(event: RawEvent) -> bool:
    return event.event_name in _ACTIVE_SUBSCRIPTION_EVENT_NAMES


async def _aggregate_activity(day: date, events: list[RawEvent], metrics_repo: DailyMetricsRepository) -> None:
    await metrics_repo.delete_active_entities_for_date(day)
    seen: set[tuple[str, str, str | None]] = set()
    for event in events:
        if event.event_name not in QUALIFYING_ACTIVITY_EVENT_NAMES or event.workspace_id is None:
            continue
        key = (event.workspace_id, event.event_name, event.channel)
        if key in seen:
            continue
        seen.add(key)
        await metrics_repo.upsert_active_entity(
            activity_date=day, workspace_id=event.workspace_id, activity_type=event.event_name, channel=event.channel
        )


def _workflow_status(event: RawEvent) -> str | None:
    return event.properties.get("status")


async def _aggregate_workspace_metrics(day: date, events: list[RawEvent], metrics_repo: DailyMetricsRepository) -> None:
    counts: dict[tuple[str, str, str | None, str | None], float] = {}
    gauges: dict[tuple[str, str, str | None, str | None], float] = {}

    def bump(workspace_id: str, metric_name: str, channel: str | None, channel_account_id: str | None, amount: float = 1.0) -> None:
        key = (workspace_id, metric_name, channel, channel_account_id)
        counts[key] = counts.get(key, 0.0) + amount

    for event in events:
        if event.workspace_id is None:
            continue
        if event.event_name == "dm.sent" and event.properties.get("success", True):
            bump(event.workspace_id, "messages_sent", event.channel, event.channel_account_id)
        elif event.event_name == "workflow_step.completed" and event.properties.get("step_type") == "SEND_DM":
            bump(event.workspace_id, "messages_sent", event.channel, event.channel_account_id)
        elif event.event_name == "automation.matched":
            bump(event.workspace_id, "automation_executions", event.channel, event.channel_account_id)
        elif event.event_name == "workflow.completed":
            status = _workflow_status(event)
            if status == "COMPLETED":
                bump(event.workspace_id, "workflow_completions", event.channel, event.channel_account_id)
            elif status == "FAILED":
                bump(event.workspace_id, "workflow_failures", event.channel, event.channel_account_id)
        elif event.event_name == "instagram_account.profile_snapshot":
            followers = event.properties.get("followers_count")
            media = event.properties.get("media_count")
            if followers is not None:
                gauges[(event.workspace_id, "followers_count", event.channel, event.channel_account_id)] = followers
            if media is not None:
                gauges[(event.workspace_id, "media_count", event.channel, event.channel_account_id)] = media

    for (workspace_id, metric_name, channel, channel_account_id), value in {**counts, **gauges}.items():
        await metrics_repo.upsert_workspace_metric(
            workspace_id=workspace_id,
            metric_date=day,
            metric_name=metric_name,
            value=value,
            channel=channel,
            channel_account_id=channel_account_id,
        )


async def _aggregate_platform_counts(day: date, events: list[RawEvent], metrics_repo: DailyMetricsRepository) -> None:
    counts: dict[tuple[str, str | None], float] = {}

    def bump(metric_name: str, channel: str | None = None, amount: float = 1.0) -> None:
        key = (metric_name, channel)
        counts[key] = counts.get(key, 0.0) + amount

    for event in events:
        if event.event_name == "user.registered":
            bump("new_users")
        elif event.event_name == "dm.sent" and event.properties.get("success", True):
            bump("messages_sent", event.channel)
        elif event.event_name == "workflow_step.completed" and event.properties.get("step_type") == "SEND_DM":
            bump("messages_sent", event.channel)
        elif event.event_name == "automation.matched":
            bump("automation_executions", event.channel)
        elif event.event_name == "workflow.completed":
            status = _workflow_status(event)
            if status == "COMPLETED":
                bump("workflow_completions", event.channel)
            elif status == "FAILED":
                bump("workflow_failures", event.channel)
        elif event.event_name == "payment.succeeded":
            bump("payments_succeeded")
        elif event.event_name == "payment.failed":
            bump("payments_failed")
        elif event.event_name == "subscription.created":
            bump("new_subscriptions")
        elif event.event_name == "subscription.cancelled":
            bump("cancelled_subscriptions")
        elif event.event_name == "subscription.expired":
            bump("expired_subscriptions")
        elif event.event_name == "instagram_account.connected":
            bump("new_instagram_connections")

    for (metric_name, channel), value in counts.items():
        await metrics_repo.upsert_platform_metric(metric_date=day, metric_name=metric_name, value=value, channel=channel)


async def _aggregate_mrr(day: date, *, raw_repo: RawEventRepository, metrics_repo: DailyMetricsRepository) -> None:
    cutoff = datetime.combine(day, time.max, tzinfo=timezone.utc)
    previous_cutoff = datetime.combine(day - timedelta(days=1), time.max, tzinfo=timezone.utc)
    lifecycle_events = await raw_repo.get_subscription_lifecycle_events_up_to(cutoff)

    latest_as_of: dict[str, RawEvent] = {}
    latest_as_of_previous: dict[str, RawEvent] = {}
    for event in lifecycle_events:  # already ordered by (entity_id, occurred_at asc) — last write per id wins
        if event.entity_id is None:
            continue
        latest_as_of[event.entity_id] = event
        if event.occurred_at <= previous_cutoff:
            latest_as_of_previous[event.entity_id] = event

    def total_active_monthly(latest: dict[str, RawEvent]) -> tuple[float, int]:
        total, count = 0.0, 0
        for event in latest.values():
            if not _is_active(event):
                continue
            monthly = _monthly_amount(event)
            if monthly is None:
                continue
            total += monthly
            count += 1
        return total, count

    mrr, active_count = total_active_monthly(latest_as_of)
    previous_ids_active = {sub_id for sub_id, ev in latest_as_of_previous.items() if _is_active(ev)}

    new_mrr = 0.0
    for sub_id, event in latest_as_of.items():
        if _is_active(event) and sub_id not in previous_ids_active:
            monthly = _monthly_amount(event)
            if monthly is not None:
                new_mrr += monthly

    churned_mrr = 0.0
    current_ids_active = {sub_id for sub_id, ev in latest_as_of.items() if _is_active(ev)}
    for sub_id, event in latest_as_of_previous.items():
        if _is_active(event) and sub_id not in current_ids_active:
            monthly = _monthly_amount(event)
            if monthly is not None:
                churned_mrr += monthly

    await metrics_repo.upsert_platform_metric(metric_date=day, metric_name="mrr", value=mrr)
    await metrics_repo.upsert_platform_metric(metric_date=day, metric_name="arr", value=mrr * 12)
    await metrics_repo.upsert_platform_metric(metric_date=day, metric_name="paid_subscribers", value=active_count)
    await metrics_repo.upsert_platform_metric(
        metric_date=day, metric_name="arpu", value=(mrr / active_count) if active_count else 0.0
    )
    await metrics_repo.upsert_platform_metric(metric_date=day, metric_name="new_mrr", value=new_mrr)
    await metrics_repo.upsert_platform_metric(metric_date=day, metric_name="churned_mrr", value=churned_mrr)
    await metrics_repo.upsert_platform_metric(metric_date=day, metric_name="net_new_mrr", value=new_mrr - churned_mrr)


async def aggregate_day(day: date, *, raw_repo: RawEventRepository, metrics_repo: DailyMetricsRepository) -> None:
    events = await raw_repo.get_for_day(day)
    await _aggregate_activity(day, events, metrics_repo)
    await _aggregate_workspace_metrics(day, events, metrics_repo)
    await _aggregate_platform_counts(day, events, metrics_repo)
    await _aggregate_mrr(day, raw_repo=raw_repo, metrics_repo=metrics_repo)
    logger.info("aggregation.day_completed", extra={"date": day.isoformat(), "events": len(events)})


async def run_once(*, settings: Settings | None = None, today: date | None = None) -> int:
    """Recomputes each day in the trailing lookback window (ending
    "yesterday"). Returns how many days were processed. `today` is
    injectable so tests can drive a deterministic window without depending
    on wall-clock time.
    """
    settings = settings or get_settings()
    today = today or datetime.now(timezone.utc).date()

    async with database.session_scope() as session:
        raw_repo = RawEventRepository(session)
        metrics_repo = DailyMetricsRepository(session)
        for offset in until_shutdown(range(1, settings.aggregation_lookback_days + 1)):
            day = today - timedelta(days=offset)
            await aggregate_day(day, raw_repo=raw_repo, metrics_repo=metrics_repo)

    return settings.aggregation_lookback_days


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.aggregation-worker", settings.log_level, protect_credentials=True)

    heartbeat_task = asyncio.create_task(run_heartbeat())
    logger.info(
        "aggregation_worker.started",
        extra={"poll_interval": settings.aggregation_poll_interval_seconds, "lookback_days": settings.aggregation_lookback_days},
    )

    try:
        while not shutdown_requested():
            # Always recomputes the same fixed trailing window every pass —
            # there is no "due backlog" to drain (unlike
            # profile_refresh_worker/media_url_refresh_worker), so this
            # always sleeps the full interval rather than the "sleep only
            # if 0 processed" anti-hot-loop pattern those workers use.
            try:
                await run_once(settings=settings)
            except Exception:
                logger.exception(
                    "aggregation_worker.run_once_failed",
                    extra={"poll_interval": settings.aggregation_poll_interval_seconds},
                )
            await shutdown_sleep(settings.aggregation_poll_interval_seconds)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await database.dispose()


if __name__ == "__main__":
    run_worker(run_forever)
