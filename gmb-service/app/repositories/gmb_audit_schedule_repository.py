"""Persistence for `GmbAuditSchedule` (GMB-AUDIT-5 recurring audits).

Owner reads/writes go through the ownership chain (schedule.user_id == user AND the location still belongs to
one of the user's accounts). Owner state changes are CONDITIONAL updates (expected status / version). The
worker locks a due row with `FOR UPDATE SKIP LOCKED` and re-checks `status = ACTIVE AND next_run_at <= now()`
inside the lock, so a pause/cancel committed first always wins and two workers never take the same row.
Callers own the commit.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import GmbAuditScheduleStatus as SS
from app.models.gmb_account import GmbAccount
from app.models.gmb_audit_schedule import GmbAuditSchedule
from app.models.gmb_location import GmbLocation


class ScheduleExists(Exception):
    """The partial unique index rejected a second non-cancelled schedule for a location."""


class GmbAuditScheduleRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def _owned(self, user_id: uuid.UUID):
        return (
            select(GmbAuditSchedule)
            .join(GmbLocation, GmbLocation.id == GmbAuditSchedule.gmb_location_id)
            .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
            .where(GmbAuditSchedule.user_id == user_id, GmbAccount.user_id == user_id)
            .execution_options(populate_existing=True)
        )

    async def get_owned(self, *, schedule_id: uuid.UUID, user_id: uuid.UUID) -> GmbAuditSchedule | None:
        return await self._session.scalar(self._owned(user_id).where(GmbAuditSchedule.id == schedule_id))

    async def get_live_for_location(self, *, location_id: uuid.UUID, user_id: uuid.UUID) -> GmbAuditSchedule | None:
        return await self._session.scalar(self._owned(user_id).where(
            GmbAuditSchedule.gmb_location_id == location_id, GmbAuditSchedule.status != SS.CANCELLED.value))

    async def count_live_for_user(self, user_id: uuid.UUID) -> int:
        stmt = select(func.count()).select_from(GmbAuditSchedule).where(
            GmbAuditSchedule.user_id == user_id, GmbAuditSchedule.status != SS.CANCELLED.value)
        return int(await self._session.scalar(stmt) or 0)

    async def get(self, schedule_id: uuid.UUID) -> GmbAuditSchedule | None:
        stmt = select(GmbAuditSchedule).where(GmbAuditSchedule.id == schedule_id).execution_options(populate_existing=True)
        return await self._session.scalar(stmt)

    async def insert(self, values: dict) -> GmbAuditSchedule:
        row = GmbAuditSchedule(**values)
        try:
            async with self._session.begin_nested():
                self._session.add(row)
                await self._session.flush()
        except IntegrityError as exc:
            if "uq_gmb_audit_schedules_location_live" in str(exc.orig):
                raise ScheduleExists from exc
            raise
        return row

    async def update_if(self, *, schedule_id: uuid.UUID, user_id: uuid.UUID | None, statuses: tuple[str, ...],
                        version: int | None, values: dict) -> bool:
        """Conditional update; bumps `version`. `user_id=None` is the worker (no owner check)."""
        conds = [GmbAuditSchedule.id == schedule_id, GmbAuditSchedule.status.in_(statuses)]
        if user_id is not None:
            conds.append(GmbAuditSchedule.user_id == user_id)
        if version is not None:
            conds.append(GmbAuditSchedule.version == version)
        stmt = (
            update(GmbAuditSchedule)
            .where(*conds)
            .values(**values, version=GmbAuditSchedule.version + 1, updated_at=func.now())
            .returning(GmbAuditSchedule.id)
            .execution_options(synchronize_session=False)
        )
        return (await self._session.execute(stmt)).first() is not None

    # ------------------------------------------------------------- worker
    async def list_due(self, *, limit: int, exclude_location_ids: set[uuid.UUID] | None = None) -> list[uuid.UUID]:
        stmt = (
            select(GmbAuditSchedule.id)
            .where(GmbAuditSchedule.status == SS.ACTIVE.value, GmbAuditSchedule.next_run_at <= func.now())
            .order_by(GmbAuditSchedule.next_run_at)
            .limit(limit)
        )
        if exclude_location_ids:  # H1 / M-2: restricted owners' locations never take batch slots
            stmt = stmt.where(GmbAuditSchedule.gmb_location_id.notin_(list(exclude_location_ids)))
        return list(await self._session.scalars(stmt))

    async def lock_due(self, schedule_id: uuid.UUID) -> GmbAuditSchedule | None:
        stmt = (
            select(GmbAuditSchedule)
            .where(GmbAuditSchedule.id == schedule_id, GmbAuditSchedule.status == SS.ACTIVE.value,
                   GmbAuditSchedule.next_run_at <= func.now())
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        return await self._session.scalar(stmt)

    async def lock(self, schedule_id: uuid.UUID) -> GmbAuditSchedule | None:
        stmt = (select(GmbAuditSchedule).where(GmbAuditSchedule.id == schedule_id).with_for_update()
                .execution_options(populate_existing=True))
        return await self._session.scalar(stmt)
