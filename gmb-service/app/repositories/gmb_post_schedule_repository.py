"""Persistence for `GmbPostSchedule` (GMB-10F).

Every state change here is a CONDITIONAL UPDATE — `UPDATE ... WHERE status = X
[AND version = N] [AND claim_token = T] RETURNING` — never read-modify-write,
so of any set of racing writers exactly one wins and the rest observe zero
affected rows. That (not Redis, which fails open) is the correctness mechanism
for claim vs cancel / reschedule / edit / publish-now. Time comparisons use the
DATABASE clock (`now()`), never the Python host's.

Callers own the commit (the API service commits; the worker's `session_scope`
commits), so a conditional update made inside a caller's transaction is
atomic with the rest of that unit of work.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy import and_, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import GmbPostScheduleStatus as S
from app.models.gmb_post_schedule import GmbPostSchedule

SCHEDULED, PUBLISHING = S.SCHEDULED.value, S.PUBLISHING.value


class ActiveScheduleExists(Exception):
    """The partial unique index rejected a second active schedule for a post."""


class GmbPostScheduleRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ------------------------------------------------------------- reads
    async def db_now(self) -> datetime:
        """The canonical clock: the database's `now()` (timezone-aware)."""
        return await self._session.scalar(select(func.now()))

    async def get_by_id(self, schedule_id: uuid.UUID) -> GmbPostSchedule | None:
        stmt = select(GmbPostSchedule).where(GmbPostSchedule.id == schedule_id).execution_options(populate_existing=True)
        return await self._session.scalar(stmt)

    async def get_active_for_post(self, post_id: uuid.UUID) -> GmbPostSchedule | None:
        stmt = (
            select(GmbPostSchedule)
            .where(GmbPostSchedule.post_id == post_id, GmbPostSchedule.status.in_((SCHEDULED, PUBLISHING)))
            .execution_options(populate_existing=True)
        )
        return await self._session.scalar(stmt)

    async def get_latest_for_post(self, post_id: uuid.UUID) -> GmbPostSchedule | None:
        stmt = (
            select(GmbPostSchedule)
            .where(GmbPostSchedule.post_id == post_id)
            .order_by(GmbPostSchedule.created_at.desc(), GmbPostSchedule.id.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
        return await self._session.scalar(stmt)

    async def latest_for_posts(self, post_ids: list[uuid.UUID]) -> dict[uuid.UUID, GmbPostSchedule]:
        """One bounded query: the most recent schedule of each given post."""
        if not post_ids:
            return {}
        stmt = (
            select(GmbPostSchedule)
            .where(GmbPostSchedule.post_id.in_(post_ids))
            .distinct(GmbPostSchedule.post_id)
            .order_by(GmbPostSchedule.post_id, GmbPostSchedule.created_at.desc(), GmbPostSchedule.id.desc())
            .execution_options(populate_existing=True)
        )
        return {row.post_id: row for row in await self._session.scalars(stmt)}

    # ------------------------------------------------------------ create
    async def insert(self, **fields) -> GmbPostSchedule:
        """Inserts a SCHEDULED row; a second ACTIVE schedule for the post is
        rejected by the partial unique index -> `ActiveScheduleExists` (the
        savepoint keeps the caller's transaction usable)."""
        row = GmbPostSchedule(status=SCHEDULED, version=1, attempt_count=0, **fields)
        try:
            async with self._session.begin_nested():
                self._session.add(row)
                await self._session.flush()
        except IntegrityError as exc:
            if "uq_gmb_post_schedules_active_per_post" in str(exc.orig):
                raise ActiveScheduleExists from exc
            raise
        return row

    # ------------------------------------------------- owner-side CAS
    async def cas_reschedule(
        self,
        *,
        schedule_id: uuid.UUID,
        expected_version: int,
        scheduled_for: datetime,
        time_zone: str,
        scheduled_for_local: str,
        expects_image: bool,
        image_object_key: str | None,
    ) -> bool:
        stmt = (
            update(GmbPostSchedule)
            .where(
                GmbPostSchedule.id == schedule_id,
                GmbPostSchedule.status == SCHEDULED,
                GmbPostSchedule.version == expected_version,
            )
            .values(
                scheduled_for=scheduled_for,
                time_zone=time_zone,
                scheduled_for_local=scheduled_for_local,
                expects_image=expects_image,
                image_object_key=image_object_key,
                attempt_count=0,
                version=GmbPostSchedule.version + 1,
                updated_at=func.now(),
            )
            .returning(GmbPostSchedule.id)
            .execution_options(synchronize_session=False)
        )
        return (await self._session.execute(stmt)).first() is not None

    async def cancel_scheduled_for_post(self, post_id: uuid.UUID, *, reason: str, message: str | None = None) -> str:
        """SCHEDULED -> CANCELLED for the post's active schedule.
        Returns `"cancelled"`, `"none"` (no active schedule) or `"publishing"`
        (the worker won the claim — nothing was changed)."""
        stmt = (
            update(GmbPostSchedule)
            .where(GmbPostSchedule.post_id == post_id, GmbPostSchedule.status == SCHEDULED)
            .values(
                status=S.CANCELLED.value,
                cancelled_at=func.now(),
                failure_reason=reason,
                failure_message=message,
                version=GmbPostSchedule.version + 1,
                updated_at=func.now(),
            )
            .returning(GmbPostSchedule.id)
            .execution_options(synchronize_session=False)
        )
        if (await self._session.execute(stmt)).first() is not None:
            return "cancelled"
        publishing = await self._session.scalar(
            select(GmbPostSchedule.id).where(GmbPostSchedule.post_id == post_id, GmbPostSchedule.status == PUBLISHING)
        )
        return "publishing" if publishing is not None else "none"

    # ------------------------------------------------- worker-side CAS
    async def claim(self, schedule_id: uuid.UUID, *, grace: timedelta) -> GmbPostSchedule | None:
        """THE atomic claim. Exactly one caller gets the row back; everyone
        else (a second worker, a concurrent cancel/reschedule/edit/publish-now
        that already changed the status) gets `None` and must do nothing.
        Also refuses a row that is not yet due or that is already past the
        overdue grace window (the missed-sweep owns those)."""
        token = uuid.uuid4()
        stmt = (
            update(GmbPostSchedule)
            .where(
                GmbPostSchedule.id == schedule_id,
                GmbPostSchedule.status == SCHEDULED,
                GmbPostSchedule.scheduled_for <= func.now(),
                GmbPostSchedule.scheduled_for >= func.now() - grace,
            )
            .values(
                status=PUBLISHING,
                claimed_at=func.now(),
                claim_token=token,
                attempt_count=GmbPostSchedule.attempt_count + 1,
                version=GmbPostSchedule.version + 1,
                updated_at=func.now(),
            )
            .returning(GmbPostSchedule.id)
            .execution_options(synchronize_session=False)
        )
        if (await self._session.execute(stmt)).first() is None:
            return None
        return await self.get_by_id(schedule_id)

    async def takeover_stale(self, schedule_id: uuid.UUID, *, old_token: uuid.UUID | None, ttl: timedelta):
        """Re-claims an abandoned PUBLISHING row under a NEW token so only one
        recovering worker proceeds (the old token becomes invalid)."""
        stmt = (
            update(GmbPostSchedule)
            .where(
                GmbPostSchedule.id == schedule_id,
                GmbPostSchedule.status == PUBLISHING,
                GmbPostSchedule.claim_token.is_not_distinct_from(old_token),
                GmbPostSchedule.claimed_at < func.now() - ttl,
            )
            .values(
                claim_token=uuid.uuid4(),
                claimed_at=func.now(),
                version=GmbPostSchedule.version + 1,
                updated_at=func.now(),
            )
            .returning(GmbPostSchedule.id)
            .execution_options(synchronize_session=False)
        )
        if (await self._session.execute(stmt)).first() is None:
            return None
        return await self.get_by_id(schedule_id)

    async def finalize(
        self,
        row: GmbPostSchedule,
        *,
        status: str,
        reason: str | None = None,
        message: str | None = None,
        published_at: datetime | None = None,
    ) -> bool:
        """PUBLISHING -> terminal, valid only while `row`'s claim token AND
        version are still current — never an unconditional UPDATE."""
        stmt = (
            update(GmbPostSchedule)
            .where(
                GmbPostSchedule.id == row.id,
                GmbPostSchedule.status == PUBLISHING,
                GmbPostSchedule.claim_token == row.claim_token,
                GmbPostSchedule.version == row.version,
            )
            .values(
                status=status,
                failure_reason=reason,
                failure_message=message[:1000] if message else None,
                published_at=published_at,
                claim_token=None,
                version=GmbPostSchedule.version + 1,
                updated_at=func.now(),
            )
            .returning(GmbPostSchedule.id)
            .execution_options(synchronize_session=False)
        )
        return (await self._session.execute(stmt)).first() is not None

    async def requeue(self, row: GmbPostSchedule) -> bool:
        """PUBLISHING -> SCHEDULED, only under the current claim token/version
        (used solely when publishing provably never began)."""
        stmt = (
            update(GmbPostSchedule)
            .where(
                GmbPostSchedule.id == row.id,
                GmbPostSchedule.status == PUBLISHING,
                GmbPostSchedule.claim_token == row.claim_token,
                GmbPostSchedule.version == row.version,
            )
            .values(status=SCHEDULED, claim_token=None, version=GmbPostSchedule.version + 1, updated_at=func.now())
            .returning(GmbPostSchedule.id)
            .execution_options(synchronize_session=False)
        )
        return (await self._session.execute(stmt)).first() is not None

    async def mark_overdue(self, *, grace: timedelta, message: str) -> int:
        """SCHEDULED rows more than `grace` past their due time -> MISSED."""
        return len(await self.mark_overdue_returning(grace=grace, message=message))

    async def mark_overdue_returning(self, *, grace: timedelta, message: str) -> list:
        """`mark_overdue`, returning `(id, post_id, gmb_location_id, created_by_user_id)` rows for the
        schedules it marked (Unified Notifications Phase 1: each MISSED schedule is announced in the
        same transaction)."""
        stmt = (
            update(GmbPostSchedule)
            .where(GmbPostSchedule.status == SCHEDULED, GmbPostSchedule.scheduled_for < func.now() - grace)
            .values(
                status=S.MISSED.value,
                failure_reason="OVERDUE",
                failure_message=message,
                version=GmbPostSchedule.version + 1,
                updated_at=func.now(),
            )
            .returning(GmbPostSchedule.id, GmbPostSchedule.post_id, GmbPostSchedule.gmb_location_id,
                       GmbPostSchedule.created_by_user_id)
            .execution_options(synchronize_session=False)
        )
        return list((await self._session.execute(stmt)).all())

    # ----------------------------------------------------- worker scans
    async def list_due(
        self, *, batch_size: int, per_location_max: int, exclude_location_ids: set[uuid.UUID] | None = None
    ) -> list[tuple[uuid.UUID, uuid.UUID]]:
        """`(schedule_id, location_id)` of due SCHEDULED rows, oldest first,
        bounded by `batch_size` AND by `per_location_max` per location (one
        location's backlog cannot starve the others). Uses DB time.
        `exclude_location_ids` (Sendlo V1.1 §5.7: locations of restricted
        owners) are filtered IN the query, so they never take batch slots."""
        rn = (
            func.row_number()
            .over(partition_by=GmbPostSchedule.gmb_location_id, order_by=(GmbPostSchedule.scheduled_for, GmbPostSchedule.id))
            .label("rn")
        )
        inner = (
            select(GmbPostSchedule.id, GmbPostSchedule.gmb_location_id, GmbPostSchedule.scheduled_for, rn)
            .where(GmbPostSchedule.status == SCHEDULED, GmbPostSchedule.scheduled_for <= func.now())
            .where(GmbPostSchedule.gmb_location_id.not_in(exclude_location_ids) if exclude_location_ids else True)
            .subquery()
        )
        stmt = (
            select(inner.c.id, inner.c.gmb_location_id)
            .where(inner.c.rn <= per_location_max)
            .order_by(inner.c.scheduled_for, inner.c.id)
            .limit(batch_size)
        )
        return [(r[0], r[1]) for r in (await self._session.execute(stmt)).all()]

    async def list_stale_publishing(
        self, *, ttl: timedelta, limit: int, exclude_location_ids: set[uuid.UUID] | None = None
    ) -> list[tuple[uuid.UUID, uuid.UUID | None]]:
        stmt = (
            select(GmbPostSchedule.id, GmbPostSchedule.claim_token)
            .where(GmbPostSchedule.status == PUBLISHING, GmbPostSchedule.claimed_at < func.now() - ttl)
        )
        if exclude_location_ids:  # H1 / M2-A: restricted owners' stale rows never take recovery slots
            stmt = stmt.where(GmbPostSchedule.gmb_location_id.not_in(list(exclude_location_ids)))
        stmt = stmt.order_by(GmbPostSchedule.claimed_at).limit(limit)
        return [(r[0], r[1]) for r in (await self._session.execute(stmt)).all()]
