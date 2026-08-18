"""Persistence for `UsageLedger`. Pure CRUD — the event-consumption
business logic (which domain events map to which metric rows) is Phase
6/7's job, not this scaffold's."""

import uuid
from datetime import date, datetime, time, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.usage_ledger import UsageLedger
from app.models.usage_period import UsagePeriod


class UsageLedgerRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record_if_not_duplicate(
        self,
        *,
        event_id: str,
        user_id: uuid.UUID,
        usage_period_id: uuid.UUID,
        metric: str,
        channel: str = "",
        channel_account_id: str = "",
        quantity: int = 1,
        occurred_at: datetime,
        source_event_name: str,
    ) -> UsageLedger | None:
        """Returns `None` on a duplicate `(event_id, metric)` rather than
        raising — the same redelivery-tolerance idiom as
        `WorkflowExecutionRepository.create_if_not_duplicate`
        (instagram-service): a nested savepoint means one duplicate insert
        doesn't roll back anything else in the same transaction."""
        entry = UsageLedger(
            event_id=event_id,
            user_id=user_id,
            usage_period_id=usage_period_id,
            metric=metric,
            channel=channel,
            channel_account_id=channel_account_id,
            quantity=quantity,
            occurred_at=occurred_at,
            source_event_name=source_event_name,
        )
        try:
            async with self._session.begin_nested():
                self._session.add(entry)
                await self._session.flush()
        except IntegrityError:
            return None
        return entry

    async def sum_for_period(self, *, usage_period_id: uuid.UUID, metric: str) -> int:
        stmt = select(func.coalesce(func.sum(UsageLedger.quantity), 0)).where(
            UsageLedger.usage_period_id == usage_period_id, UsageLedger.metric == metric
        )
        return int(await self._session.scalar(stmt) or 0)

    async def list_for_period(self, *, usage_period_id: uuid.UUID, offset: int = 0, limit: int = 100) -> list[UsageLedger]:
        stmt = (
            select(UsageLedger)
            .where(UsageLedger.usage_period_id == usage_period_id)
            .order_by(UsageLedger.occurred_at.desc())
            .offset(offset)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def sum_for_current_periods(self) -> dict[str, int]:
        """Usage & Limits Tracking, Phase 10: total consumption per metric
        across every user's CURRENT period at once - the platform usage
        screen's data source. Joins on `UsagePeriod.is_current` rather than
        a date-range filter so this always matches exactly what each
        user's own `GET /usage` would report as "used" right now, with no
        risk of the two drifting apart from slightly different period math.
        """
        stmt = (
            select(UsageLedger.metric, func.coalesce(func.sum(UsageLedger.quantity), 0))
            .join(UsagePeriod, UsagePeriod.id == UsageLedger.usage_period_id)
            .where(UsagePeriod.is_current.is_(True))
            .group_by(UsageLedger.metric)
        )
        rows = await self._session.execute(stmt)
        return {metric: int(total) for metric, total in rows.all()}

    async def sum_current_period_by_user(self, *, metric: str) -> list[tuple[uuid.UUID, int, datetime]]:
        """Notification Platform project, Gate 6: every user's CURRENT-
        period consumption of one metric in a SINGLE query — the batched
        (not per-user) counterpart `sum_for_current_periods` already
        established the join shape for, just not collapsed across users
        here. This is what makes the usage-threshold scheduled check
        avoid an N+1 (one query per metric — 4 total — never one per
        user). Returns `(user_id, total_quantity, period_start)` rows;
        `period_start` is the dedup key ingredient that makes the
        resulting notification fire once per usage period, not once per
        poll tick."""
        stmt = (
            select(UsagePeriod.user_id, func.coalesce(func.sum(UsageLedger.quantity), 0), UsagePeriod.period_start)
            .join(UsagePeriod, UsagePeriod.id == UsageLedger.usage_period_id)
            .where(UsagePeriod.is_current.is_(True), UsageLedger.metric == metric)
            .group_by(UsagePeriod.user_id, UsagePeriod.period_start)
        )
        rows = await self._session.execute(stmt)
        return [(user_id, int(total), period_start) for user_id, total, period_start in rows.all()]

    async def sum_by_day_in_range(
        self, *, date_from: date, date_to: date
    ) -> list[tuple[date, str, int]]:
        """Super Admin Control Plane project, Part J3: platform-wide daily
        usage trend, queried directly against this durable ledger at
        request time — no new rollup table, matching this service's
        existing "query-time aggregation, no cron" design (`sum_for_period`/
        `sum_for_current_periods` above are the same pattern). Every
        consumed metric across every user is included (not scoped to
        `is_current` periods) since a historical trend must show what was
        consumed on a given day regardless of any one user's present
        billing-period boundary. Returns `(day, metric, total_quantity)`
        rows; `day` is a UTC calendar date (`date_trunc('day', occurred_at
        AT TIME ZONE 'UTC')`)."""
        start = datetime.combine(date_from, time.min, tzinfo=timezone.utc)
        end = datetime.combine(date_to, time.max, tzinfo=timezone.utc)
        day = func.date_trunc("day", UsageLedger.occurred_at.op("AT TIME ZONE")("UTC")).label("day")
        stmt = (
            select(day, UsageLedger.metric, func.coalesce(func.sum(UsageLedger.quantity), 0))
            .where(UsageLedger.occurred_at >= start, UsageLedger.occurred_at <= end)
            .group_by(day, UsageLedger.metric)
            .order_by(day)
        )
        rows = await self._session.execute(stmt)
        return [(bucket.date(), metric, int(total)) for bucket, metric, total in rows.all()]
