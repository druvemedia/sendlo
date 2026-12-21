"""Persistence for the three precomputed aggregate tables
(`DailyWorkspaceMetric`, `DailyPlatformMetric`, `DailyActiveEntity`).
Writes are used only by `app/workers/aggregation_worker.py`; reads are used
only by the two read APIs (`app/api/v1/analytics.py`,
`app/api/v1/platform_analytics.py`) — no endpoint ever queries `raw_events`
directly (see the approved plan's raw/aggregate split).
"""

from datetime import date

from sqlalchemy import distinct, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.daily_active_entity import DailyActiveEntity
from app.models.daily_platform_metric import DailyPlatformMetric
from app.models.daily_workspace_metric import DailyWorkspaceMetric


class DailyMetricsRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ------------------------------------------------------------------
    # Writes — aggregation worker only. Each is a full recompute-and-
    # upsert of one (date, ...) identity, never an incremental add, so a
    # re-run for an already-aggregated day is always safe and idempotent.
    # ------------------------------------------------------------------
    async def upsert_workspace_metric(
        self,
        *,
        workspace_id: str,
        metric_date: date,
        metric_name: str,
        value: float,
        channel: str | None = None,
        channel_account_id: str | None = None,
        dimensions: dict | None = None,
    ) -> None:
        # Normalize None -> "" before the insert: the unique constraint
        # these on_conflict_do_update index_elements target is NOT NULL
        # (see DailyWorkspaceMetric's docstring for why a nullable
        # dimension column would silently defeat the upsert).
        channel = channel or ""
        channel_account_id = channel_account_id or ""
        stmt = (
            pg_insert(DailyWorkspaceMetric)
            .values(
                workspace_id=workspace_id,
                metric_date=metric_date,
                metric_name=metric_name,
                channel=channel,
                channel_account_id=channel_account_id,
                value=value,
                dimensions=dimensions or {},
            )
            .on_conflict_do_update(
                index_elements=["workspace_id", "metric_date", "metric_name", "channel", "channel_account_id"],
                set_={"value": value, "dimensions": dimensions or {}},
            )
        )
        await self._session.execute(stmt)

    async def upsert_platform_metric(
        self,
        *,
        metric_date: date,
        metric_name: str,
        value: float,
        channel: str | None = None,
        dimensions: dict | None = None,
    ) -> None:
        channel = channel or ""
        stmt = (
            pg_insert(DailyPlatformMetric)
            .values(
                metric_date=metric_date,
                metric_name=metric_name,
                channel=channel,
                value=value,
                dimensions=dimensions or {},
            )
            .on_conflict_do_update(
                index_elements=["metric_date", "metric_name", "channel"],
                set_={"value": value, "dimensions": dimensions or {}},
            )
        )
        await self._session.execute(stmt)

    async def upsert_active_entity(
        self, *, activity_date: date, workspace_id: str, activity_type: str, channel: str | None = None
    ) -> None:
        channel = channel or ""
        stmt = (
            pg_insert(DailyActiveEntity)
            .values(activity_date=activity_date, workspace_id=workspace_id, activity_type=activity_type, channel=channel)
            .on_conflict_do_nothing(index_elements=["activity_date", "workspace_id", "activity_type", "channel"])
        )
        await self._session.execute(stmt)

    async def delete_active_entities_for_date(self, activity_date: date) -> None:
        """Clears one day before recomputing it — unlike the metric tables
        (upserted by exact identity), a day whose set of active workspaces
        shrinks between runs (a redelivered/corrected event) would
        otherwise leave a stale row with no corresponding upsert to
        overwrite it."""
        await self._session.execute(
            DailyActiveEntity.__table__.delete().where(DailyActiveEntity.activity_date == activity_date)
        )

    # ------------------------------------------------------------------
    # Reads — creator/platform APIs only.
    # ------------------------------------------------------------------
    async def get_workspace_metrics(
        self,
        *,
        workspace_id: str,
        metric_names: list[str],
        date_from: date,
        date_to: date,
        channel: str | None = None,
        channel_account_id: str | None = None,
    ) -> list[DailyWorkspaceMetric]:
        stmt = select(DailyWorkspaceMetric).where(
            DailyWorkspaceMetric.workspace_id == workspace_id,
            DailyWorkspaceMetric.metric_name.in_(metric_names),
            DailyWorkspaceMetric.metric_date >= date_from,
            DailyWorkspaceMetric.metric_date <= date_to,
        )
        if channel is not None:
            stmt = stmt.where(DailyWorkspaceMetric.channel == channel)
        if channel_account_id is not None:
            stmt = stmt.where(DailyWorkspaceMetric.channel_account_id == channel_account_id)
        return list((await self._session.scalars(stmt)).all())

    async def last_aggregated_day(self) -> date | None:
        """Task 16: the last day the aggregation worker has finished. It writes `mrr` last and for every day, also one
        without events, so this isn't mistaken for a day on which nothing happened."""
        return await self._session.scalar(
            select(func.max(DailyPlatformMetric.metric_date)).where(DailyPlatformMetric.metric_name == "mrr")
        )

    async def first_metric_day(self, *, workspace_id: str, metric_names: list[str], channel: str) -> date | None:
        return await self._metric_day(func.min, workspace_id, metric_names, channel)

    async def last_metric_day(self, *, workspace_id: str, metric_names: list[str], channel: str) -> date | None:
        return await self._metric_day(func.max, workspace_id, metric_names, channel)

    async def _metric_day(self, pick, workspace_id: str, metric_names: list[str], channel: str) -> date | None:
        return await self._session.scalar(
            select(pick(DailyWorkspaceMetric.metric_date)).where(
                DailyWorkspaceMetric.workspace_id == workspace_id,
                DailyWorkspaceMetric.metric_name.in_(metric_names),
                DailyWorkspaceMetric.channel == channel,
            )
        )

    async def get_platform_metrics(
        self, *, metric_names: list[str], date_from: date, date_to: date, channel: str | None = None
    ) -> list[DailyPlatformMetric]:
        stmt = select(DailyPlatformMetric).where(
            DailyPlatformMetric.metric_name.in_(metric_names),
            DailyPlatformMetric.metric_date >= date_from,
            DailyPlatformMetric.metric_date <= date_to,
        )
        if channel is not None:
            stmt = stmt.where(DailyPlatformMetric.channel == channel)
        return list((await self._session.scalars(stmt)).all())

    async def count_distinct_active_workspaces(
        self, *, date_from: date, date_to: date, channel: str | None = None
    ) -> int:
        """The one true DAU/WAU/MAU query — `count(distinct workspace_id)`
        over a date range, never a sum of per-day counts (see
        `DailyActiveEntity`'s docstring)."""
        stmt = select(func.count(distinct(DailyActiveEntity.workspace_id))).where(
            DailyActiveEntity.activity_date >= date_from, DailyActiveEntity.activity_date <= date_to
        )
        if channel is not None:
            stmt = stmt.where(DailyActiveEntity.channel == channel)
        return (await self._session.scalar(stmt)) or 0
