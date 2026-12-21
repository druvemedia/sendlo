"""Persistence for the Google performance tables (Task 16, `app/models/gmb_performance.py`).

Every read takes `now` and leaves out expired rows, so Content past its retention is never shown even if the sweep
hasn't run yet.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import delete, func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import GmbPerformanceSyncStatus
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.gmb_performance import GmbPerformanceDaily, GmbPerformanceKeyword, GmbPerformanceSync

_INSERT_CHUNK = 2000


@dataclass(frozen=True)
class KeywordValue:
    keyword: str
    value: int | None
    threshold: int | None


class GmbPerformanceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ----------------------------------------------------------------------------------------------- schedule
    async def claim_due(
        self, *, now: datetime, limit: int, ttl_seconds: int, exclude_location_ids: set[uuid.UUID] | None = None
    ) -> list[tuple[uuid.UUID, uuid.UUID]]:
        """Claims up to `limit` locations whose sync is due and returns (location id, claim token). A claim expires,
        so a dead worker's locations are picked up again; the token stops that worker from saving afterwards."""
        sync = GmbPerformanceSync
        due = or_(
            sync.gmb_location_id.is_(None),
            sync.next_run_at.is_(None),
            sync.next_run_at <= now,
            # The account is connected again (only connected ones are selected), so waiting any longer is pointless.
            sync.status == GmbPerformanceSyncStatus.RECONNECT_REQUIRED.value,
        )
        free = or_(sync.claimed_until.is_(None), sync.claimed_until <= now)
        candidates = (
            select(GmbLocation.id)
            .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
            .outerjoin(sync, sync.gmb_location_id == GmbLocation.id)
            .where(
                GmbLocation.enabled.is_(True), GmbAccount.connected.is_(True),
                GmbLocation.google_location_resource.is_not(None),
                or_(GmbLocation.google_content_expires_at.is_(None), GmbLocation.google_content_expires_at > now),
                due, free,
            )
            .order_by(sync.next_run_at.asc().nulls_first(), GmbLocation.id)
            .limit(limit)
        )
        if exclude_location_ids:
            candidates = candidates.where(GmbLocation.id.not_in(list(exclude_location_ids)))
        claimed = []
        for location_id in list(await self._session.scalars(candidates)):
            token, until = uuid.uuid4(), now + timedelta(seconds=ttl_seconds)
            stmt = pg_insert(sync).values(gmb_location_id=location_id, claim_token=token, claimed_until=until)
            stmt = stmt.on_conflict_do_update(
                index_elements=[sync.gmb_location_id],
                set_={"claim_token": token, "claimed_until": until, "updated_at": func.now()},
                # Checked again on the locked row: another worker may have claimed or finished it since the select.
                where=free & or_(sync.next_run_at.is_(None), sync.next_run_at <= now,
                                 sync.status == GmbPerformanceSyncStatus.RECONNECT_REQUIRED.value),
            ).returning(sync.claim_token)
            if await self._session.scalar(stmt) == token:
                claimed.append((location_id, token))
        return claimed

    async def get_sync(self, location_id: uuid.UUID) -> GmbPerformanceSync | None:
        return await self._session.scalar(
            select(GmbPerformanceSync).where(GmbPerformanceSync.gmb_location_id == location_id)
            .execution_options(populate_existing=True)
        )

    async def finish(self, location_id: uuid.UUID, *, claim_token: uuid.UUID, **values) -> bool:
        """Records an attempt and releases the claim; False when the claim was lost meanwhile (nothing is written)."""
        result = await self._session.execute(
            update(GmbPerformanceSync)
            .where(GmbPerformanceSync.gmb_location_id == location_id, GmbPerformanceSync.claim_token == claim_token)
            .values(claim_token=None, claimed_until=None, updated_at=func.now(), **values)
            .execution_options(synchronize_session=False)
        )
        return bool(result.rowcount)

    async def sync_states(self, location_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, GmbPerformanceSync]:
        if not location_ids:
            return {}
        rows = await self._session.scalars(
            select(GmbPerformanceSync).where(GmbPerformanceSync.gmb_location_id.in_(location_ids))
            .execution_options(populate_existing=True)
        )
        return {row.gmb_location_id: row for row in rows}

    # --------------------------------------------------------------------------------------------- daily values
    async def replace_daily(
        self, location_id: uuid.UUID, *, metrics: Iterable[str], values: dict[str, dict[date, int | None]],
        fetched_at: datetime, expires_at: datetime,
    ) -> int:
        """Replaces everything stored for `metrics` with what Google just returned. Repeating it changes nothing."""
        metrics = list(metrics)
        await self._session.execute(
            delete(GmbPerformanceDaily).where(
                GmbPerformanceDaily.gmb_location_id == location_id, GmbPerformanceDaily.metric.in_(metrics)
            ).execution_options(synchronize_session=False)
        )
        rows = [
            {"gmb_location_id": location_id, "metric": metric, "date": day, "value": value,
             "fetched_at": fetched_at, "expires_at": expires_at}
            for metric in metrics for day, value in values.get(metric, {}).items()
        ]
        for start in range(0, len(rows), _INSERT_CHUNK):
            await self._session.execute(insert(GmbPerformanceDaily), rows[start:start + _INSERT_CHUNK])
        return len(rows)

    async def daily_values(
        self, location_ids: Collection[uuid.UUID], *, metrics: Collection[str], date_from: date, date_to: date,
        now: datetime,
    ) -> dict[uuid.UUID, dict[str, dict[date, int]]]:
        """{location: {metric: {day: value}}}; days Google didn't report are absent. A reported day without a value is
        0 (see the model)."""
        out: dict[uuid.UUID, dict[str, dict[date, int]]] = {}
        if not location_ids:
            return out
        daily = GmbPerformanceDaily
        rows = await self._session.execute(
            select(daily.gmb_location_id, daily.metric, daily.date, func.coalesce(daily.value, 0)).where(
                daily.gmb_location_id.in_(location_ids), daily.metric.in_(metrics),
                daily.date.between(date_from, date_to), daily.expires_at > now,
            )
        )
        for location_id, metric, day, value in rows:
            out.setdefault(location_id, {}).setdefault(metric, {})[day] = int(value)
        return out

    async def history(
        self, location_ids: Collection[uuid.UUID], *, now: datetime
    ) -> dict[tuple[uuid.UUID, str], tuple[date, date, bool]]:
        """{(location, metric): (first day, last day, whether any day has a value)}."""
        if not location_ids:
            return {}
        daily = GmbPerformanceDaily
        rows = await self._session.execute(
            select(daily.gmb_location_id, daily.metric, func.min(daily.date), func.max(daily.date),
                   func.bool_or(daily.value.is_not(None)))
            .where(daily.gmb_location_id.in_(location_ids), daily.expires_at > now)
            .group_by(daily.gmb_location_id, daily.metric)
        )
        return {(location_id, metric): (first, last, bool(has)) for location_id, metric, first, last, has in rows}

    # ------------------------------------------------------------------------------------------------- keywords
    async def replace_keywords(
        self, location_id: uuid.UUID, *, month: date, keywords: Iterable[KeywordValue], fetched_at: datetime,
        expires_at: datetime,
    ) -> int:
        await self._session.execute(
            delete(GmbPerformanceKeyword).where(
                GmbPerformanceKeyword.gmb_location_id == location_id, GmbPerformanceKeyword.month == month
            ).execution_options(synchronize_session=False)
        )
        unique = {k.keyword[:512]: k for k in keywords if k.value is not None or k.threshold is not None}
        rows = [
            {"gmb_location_id": location_id, "month": month, "keyword": term, "value": k.value,
             "threshold": None if k.value is not None else k.threshold, "fetched_at": fetched_at,
             "expires_at": expires_at}
            for term, k in unique.items()
        ]
        if rows:
            await self._session.execute(insert(GmbPerformanceKeyword), rows)
        return len(rows)

    async def keyword_months(self, location_ids: Collection[uuid.UUID], *, now: datetime) -> list[date]:
        """Months with stored keywords, newest first."""
        if not location_ids:
            return []
        rows = await self._session.scalars(
            select(GmbPerformanceKeyword.month).where(
                GmbPerformanceKeyword.gmb_location_id.in_(location_ids), GmbPerformanceKeyword.expires_at > now
            ).distinct()
        )
        return sorted(rows, reverse=True)

    async def keywords(
        self, location_ids: Collection[uuid.UUID], *, months: Collection[date], now: datetime
    ) -> list[GmbPerformanceKeyword]:
        if not location_ids or not months:
            return []
        return list(await self._session.scalars(
            select(GmbPerformanceKeyword).where(
                GmbPerformanceKeyword.gmb_location_id.in_(location_ids), GmbPerformanceKeyword.month.in_(months),
                GmbPerformanceKeyword.expires_at > now,
            )
        ))

    # ------------------------------------------------------------------------------------------------- deletion
    async def delete_expired(self, *, now: datetime) -> dict[str, int]:
        counts = {}
        for model in (GmbPerformanceDaily, GmbPerformanceKeyword):
            result = await self._session.execute(
                delete(model).where(model.expires_at <= now).execution_options(synchronize_session=False)
            )
            counts[model.__tablename__] = result.rowcount or 0
        return counts

    async def delete_for_locations(self, location_ids: Collection[uuid.UUID]) -> dict[str, int]:
        """Everything of these locations, the sync state included: a sync in flight then loses its claim and can't
        save. Used on disconnect, account deletion and a change of owner."""
        counts = {}
        for model in (GmbPerformanceDaily, GmbPerformanceKeyword, GmbPerformanceSync):
            result = await self._session.execute(
                delete(model).where(model.gmb_location_id.in_(list(location_ids)))
                .execution_options(synchronize_session=False)
            )
            counts[model.__tablename__] = result.rowcount or 0
        return counts

    async def delete_for_account(self, account_id: uuid.UUID) -> dict[str, int]:
        ids = await self._session.scalars(select(GmbLocation.id).where(GmbLocation.gmb_account_id == account_id))
        return await self.delete_for_locations(list(ids))
