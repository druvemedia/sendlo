"""Persistence for `GmbPostSeries` / `GmbPostSeriesOccurrence` (GMB-10G).

Every state change is a CONDITIONAL UPDATE (`WHERE status = ... [AND
generation_lock_token = ...] [AND <series is ACTIVE>]`) that reports whether it
won — never read-modify-write — so of any set of racing writers (two series-worker
replicas, pause / cancel / skip / edit, the approval hook and its backstop) exactly
one wins. Slot creation is `INSERT ... ON CONFLICT DO NOTHING` on the unique
`(series_id, occurrence_date)` identity. All time comparisons use the DATABASE
clock (`now()`). Callers own the commit.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta

from sqlalchemy import and_, case, delete, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import (
    OPEN_OCCURRENCE_STATUSES,
    GmbPostSeriesOccurrenceStatus as O,
    GmbPostSeriesStatus as S,
)
from app.models.gmb_location import GmbLocation
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_schedule import GmbPostSchedule
from app.models.gmb_post_series import GmbPostSeries, GmbPostSeriesCreateKey, GmbPostSeriesOccurrence

Occ = GmbPostSeriesOccurrence
ACTIVE = S.ACTIVE.value


def _series_active(series_id_col):
    return exists().where(GmbPostSeries.id == series_id_col, GmbPostSeries.status == ACTIVE)


class GmbPostSeriesRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def db_now(self) -> datetime:
        return await self._session.scalar(select(func.now()))

    # ================================================================ series
    async def get_series(self, series_id: uuid.UUID, *, for_update: bool = False) -> GmbPostSeries | None:
        stmt = select(GmbPostSeries).where(GmbPostSeries.id == series_id).execution_options(populate_existing=True)
        if for_update:
            stmt = stmt.with_for_update()
        return await self._session.scalar(stmt)

    async def lock_location(self, location_id: uuid.UUID) -> None:
        """Row-locks the location so concurrent create / resume for ONE location
        serialise around the active-series cap (the count below is only safe
        under this lock)."""
        await self._session.scalar(select(GmbLocation.id).where(GmbLocation.id == location_id).with_for_update())

    async def count_active_for_location(self, location_id: uuid.UUID) -> int:
        return int(
            await self._session.scalar(
                select(func.count()).select_from(GmbPostSeries).where(
                    GmbPostSeries.gmb_location_id == location_id, GmbPostSeries.status == ACTIVE
                )
            )
            or 0
        )

    async def insert_series(self, **fields) -> GmbPostSeries:
        defaults = dict(status=ACTIVE, version=1, pattern_version=1, consecutive_failures=0, consecutive_unapproved=0)
        defaults.update(fields)
        row = GmbPostSeries(**defaults)
        self._session.add(row)
        await self._session.flush()
        return row

    # ======================================================= create idempotency
    async def get_create_key(self, *, user_id: uuid.UUID, location_id: uuid.UUID, key_hash: str) -> GmbPostSeriesCreateKey | None:
        """The committed record for this key in this scope, if any. `populate_existing` so a
        row committed by a concurrent request since this session last looked is read fresh."""
        return await self._session.scalar(
            select(GmbPostSeriesCreateKey)
            .where(
                GmbPostSeriesCreateKey.user_id == user_id,
                GmbPostSeriesCreateKey.gmb_location_id == location_id,
                GmbPostSeriesCreateKey.key_hash == key_hash,
            )
            .execution_options(populate_existing=True)
        )

    async def insert_create_key(self, **fields) -> GmbPostSeriesCreateKey:
        """Flushed at once, so the unique scope index is checked INSIDE the caller's
        transaction (an `IntegrityError` here means a concurrent request won the key)."""
        row = GmbPostSeriesCreateKey(**fields)
        self._session.add(row)
        await self._session.flush()
        return row

    async def list_for_location(self, location_id: uuid.UUID, *, offset: int, limit: int):
        base = GmbPostSeries.gmb_location_id == location_id
        total = int(await self._session.scalar(select(func.count()).select_from(GmbPostSeries).where(base)) or 0)
        stmt = (
            select(GmbPostSeries).where(base)
            .order_by(GmbPostSeries.created_at.desc(), GmbPostSeries.id.desc()).offset(offset).limit(limit)
            .execution_options(populate_existing=True)
        )
        return list(await self._session.scalars(stmt)), total

    async def cas_edit_series(self, series_id: uuid.UUID, *, expected_version: int, values: dict, bump_pattern: bool) -> bool:
        vals = dict(values)
        vals["version"] = GmbPostSeries.version + 1
        vals["updated_at"] = func.now()
        vals["next_materialize_at"] = None  # re-examine for slots immediately
        if bump_pattern:
            vals["pattern_version"] = GmbPostSeries.pattern_version + 1
        stmt = (
            update(GmbPostSeries)
            .where(GmbPostSeries.id == series_id, GmbPostSeries.version == expected_version, GmbPostSeries.status == ACTIVE)
            .values(**vals).returning(GmbPostSeries.id).execution_options(synchronize_session=False)
        )
        return (await self._session.execute(stmt)).first() is not None

    async def cas_series_status(self, series_id: uuid.UUID, *, from_statuses: tuple[str, ...], values: dict) -> bool:
        vals = dict(values)
        vals["version"] = GmbPostSeries.version + 1
        vals["updated_at"] = func.now()
        stmt = (
            update(GmbPostSeries)
            .where(GmbPostSeries.id == series_id, GmbPostSeries.status.in_(from_statuses))
            .values(**vals).returning(GmbPostSeries.id).execution_options(synchronize_session=False)
        )
        return (await self._session.execute(stmt)).first() is not None

    async def bump_counters(self, series_id: uuid.UUID, *, failures: int | None = None, unapproved: int | None = None,
                            reset_failures: bool = False, reset_unapproved: bool = False):
        """Atomic counter maintenance. Returns `(status, consecutive_failures,
        consecutive_unapproved)` after the update."""
        vals: dict = {"updated_at": func.now()}
        if reset_failures:
            vals["consecutive_failures"] = 0
        elif failures:
            vals["consecutive_failures"] = GmbPostSeries.consecutive_failures + failures
        if reset_unapproved:
            vals["consecutive_unapproved"] = 0
        elif unapproved:
            vals["consecutive_unapproved"] = GmbPostSeries.consecutive_unapproved + unapproved
        stmt = (
            update(GmbPostSeries).where(GmbPostSeries.id == series_id).values(**vals)
            .returning(GmbPostSeries.status, GmbPostSeries.consecutive_failures, GmbPostSeries.consecutive_unapproved)
            .execution_options(synchronize_session=False)
        )
        row = (await self._session.execute(stmt)).first()
        return tuple(row) if row else None

    async def list_active_for_materialize(
        self, *, limit: int, exclude_location_ids: set[uuid.UUID] | None = None
    ) -> list[uuid.UUID]:
        stmt = (
            select(GmbPostSeries.id)
            .where(GmbPostSeries.status == ACTIVE, or_(GmbPostSeries.next_materialize_at.is_(None), GmbPostSeries.next_materialize_at <= func.now()))
            .order_by(GmbPostSeries.next_materialize_at.asc().nulls_first(), GmbPostSeries.id).limit(limit)
        )
        if exclude_location_ids:  # H1 / M-2: restricted owners' locations never take batch slots
            stmt = stmt.where(GmbPostSeries.gmb_location_id.notin_(list(exclude_location_ids)))
        return list((await self._session.scalars(stmt)).all())

    async def touch_materialized(self, series_id: uuid.UUID, *, through: date | None, rescan: timedelta) -> None:
        vals = {"next_materialize_at": func.now() + rescan}
        if through is not None:
            vals["materialized_through_date"] = through
        await self._session.execute(update(GmbPostSeries).where(GmbPostSeries.id == series_id).values(**vals).execution_options(synchronize_session=False))

    async def list_active_with_end_condition(self, *, limit: int) -> list[uuid.UUID]:
        stmt = (
            select(GmbPostSeries.id)
            .where(GmbPostSeries.status == ACTIVE, or_(GmbPostSeries.end_date.is_not(None), GmbPostSeries.max_occurrences.is_not(None)))
            .order_by(GmbPostSeries.id).limit(limit)
        )
        return list((await self._session.scalars(stmt)).all())

    # ========================================================== occurrences: reads
    async def get_occurrence(self, occ_id: uuid.UUID) -> GmbPostSeriesOccurrence | None:
        return await self._session.scalar(select(Occ).where(Occ.id == occ_id).execution_options(populate_existing=True))

    async def get_by_post_id(self, post_id: uuid.UUID) -> GmbPostSeriesOccurrence | None:
        return await self._session.scalar(select(Occ).where(Occ.post_id == post_id).execution_options(populate_existing=True))

    async def occurrences_for_posts(self, post_ids: list[uuid.UUID]) -> dict[uuid.UUID, GmbPostSeriesOccurrence]:
        """One query for a whole page of posts (no N+1). Includes a draft whose
        occurrence link was set by generation (`series_occurrence_id`) OR by
        `post_id`."""
        return {post_id: occ for post_id, (occ, _status) in (await self.occurrence_refs_for_posts(post_ids)).items()}

    async def occurrence_refs_for_posts(
        self, post_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, tuple[GmbPostSeriesOccurrence, str]]:
        """GMB-C2-2/C2-3: `post_id -> (occurrence, parent series status)` in ONE query.

        A post is matched to its slot by EITHER link: the slot's `post_id` (set when
        the worker links the draft) OR the post's own `series_occurrence_id` (written
        in the same commit as the draft, so it exists before the link — closing the
        window in which a just-written draft looked like an ordinary post). Both point
        at the same slot by construction (only one SUCCEEDED draft per occurrence;
        the worker only ever links that draft); if they ever disagreed, the slot's
        own `post_id` link wins."""
        if not post_ids:
            return {}
        A = GmbPostGenerationAttempt
        stmt = (
            select(A.id, Occ, GmbPostSeries.status)
            .join(Occ, or_(Occ.post_id == A.id, Occ.id == A.series_occurrence_id))
            .join(GmbPostSeries, GmbPostSeries.id == Occ.series_id)
            .where(A.id.in_(post_ids))
            .execution_options(populate_existing=True)
        )
        refs: dict[uuid.UUID, tuple[GmbPostSeriesOccurrence, str]] = {}
        for post_id, occ, series_status in (await self._session.execute(stmt)).all():
            if post_id not in refs or occ.post_id == post_id:
                refs[post_id] = (occ, series_status)
        return refs

    async def list_for_series(self, series_id: uuid.UUID, *, offset: int, limit: int, status: str | None = None):
        cond = [Occ.series_id == series_id] + ([Occ.status == status] if status else [])
        total = int(await self._session.scalar(select(func.count()).select_from(Occ).where(*cond)) or 0)
        stmt = (
            select(Occ).where(*cond).order_by(Occ.occurrence_date.desc()).offset(offset).limit(limit)
            .execution_options(populate_existing=True)
        )
        return list(await self._session.scalars(stmt)), total

    async def list_open_for_series(self, series_id: uuid.UUID, *, lock: bool = False) -> list[GmbPostSeriesOccurrence]:
        """`lock=True` row-locks the returned occurrences (`FOR NO KEY UPDATE`, the lock an
        UPDATE takes) until the transaction ends, so a caller that then transitions them
        by status-CAS cannot miss a concurrent `claim_generation`: a claim already
        in flight is waited for and its GENERATING row is returned; a later claim waits
        and then re-checks its WHERE against the committed result. NO KEY: foreign-key
        checks (e.g. a generation attempt row referencing the slot) are not blocked."""
        stmt = select(Occ).where(Occ.series_id == series_id, Occ.status.in_(OPEN_OCCURRENCE_STATUSES)).order_by(Occ.occurrence_date).execution_options(populate_existing=True)
        if lock:
            stmt = stmt.with_for_update(key_share=True)
        return list(await self._session.scalars(stmt))

    async def open_count(self, series_id: uuid.UUID) -> int:
        return int(await self._session.scalar(select(func.count()).select_from(Occ).where(Occ.series_id == series_id, Occ.status.in_(OPEN_OCCURRENCE_STATUSES))) or 0)

    async def count_status(self, series_id: uuid.UUID, statuses: tuple[str, ...]) -> int:
        return int(await self._session.scalar(select(func.count()).select_from(Occ).where(Occ.series_id == series_id, Occ.status.in_(statuses))) or 0)

    async def existing_dates(self, series_id: uuid.UUID, *, from_date: date) -> set[date]:
        stmt = select(Occ.occurrence_date).where(Occ.series_id == series_id, Occ.occurrence_date >= from_date)
        return set((await self._session.scalars(stmt)).all())

    # =========================================================== occurrence writes
    async def insert_slots(self, rows: list[dict]) -> int:
        """`INSERT ... ON CONFLICT (series_id, occurrence_date) DO NOTHING`.
        Returns how many rows were actually created (concurrent duplicates are
        silently absorbed)."""
        if not rows:
            return 0
        stmt = (
            pg_insert(Occ).values(rows)
            .on_conflict_do_nothing(index_elements=["series_id", "occurrence_date"]).returning(Occ.id)
        )
        return len((await self._session.execute(stmt)).all())

    async def cas_occurrence(self, occ_id: uuid.UUID, *, from_statuses: tuple[str, ...], values: dict, series_active: bool = False,
                             token: uuid.UUID | None = None, where_schedule_null: bool = False) -> bool:
        vals = dict(values)
        vals["updated_at"] = func.now()
        conds = [Occ.id == occ_id, Occ.status.in_(from_statuses)]
        if series_active:
            conds.append(_series_active(Occ.series_id))
        if token is not None:
            conds.append(Occ.generation_lock_token == token)
        if where_schedule_null:
            conds.append(Occ.schedule_id.is_(None))
        stmt = update(Occ).where(*conds).values(**vals).returning(Occ.id).execution_options(synchronize_session=False)
        return (await self._session.execute(stmt)).first() is not None

    async def delete_slot_without_content(self, occ_id: uuid.UUID) -> bool:
        stmt = delete(Occ).where(Occ.id == occ_id, Occ.status == O.PENDING_GENERATION.value, Occ.post_id.is_(None)).returning(Occ.id)
        return (await self._session.execute(stmt)).first() is not None

    async def revive_paused(self, series_id: uuid.UUID, *, pattern_version: int, min_lead: timedelta) -> int:
        """Resume: occurrences cancelled by a PAUSE whose slot is still safely in
        the future come back (their draft, if any, is kept). Strictly future —
        never a backfill.

        B1: a slot whose draft the owner DISCARDED while the series was paused stays
        cancelled. Discarding a series draft gives up its slot (`on_post_discarded`
        skips an active one); a paused slot is already ended, so it is simply never
        revived — otherwise it would come back pointing at a discarded post (or, with
        no `post_id` yet, regenerate into it through `draft_for_occurrence`, since the
        one-SUCCEEDED-draft-per-occurrence index keeps that draft as the slot's only
        draft) and then expire, counting toward the NO_APPROVALS breaker. Both links
        are checked: the slot's `post_id` and the draft's own `series_occurrence_id`.

        The check is made HERE, at resume time: a draft the owner RESTORED before
        resuming is no longer discarded, so its slot is revived like any other (the
        date comes back; a never-linked slot is then linked to that same draft by
        `draft_for_occurrence`). Restored after resume, the slot stays cancelled."""
        A = GmbPostGenerationAttempt
        has_discarded_draft = exists().where(
            or_(A.id == Occ.post_id, A.series_occurrence_id == Occ.id),
            A.status == "SUCCEEDED",
            A.workflow_status == "DISCARDED",
        )
        stmt = (
            update(Occ)
            .where(Occ.series_id == series_id, Occ.status == O.CANCELLED.value, Occ.failure_reason == "SERIES_PAUSED",
                   Occ.scheduled_for > func.now() + min_lead, ~has_discarded_draft)
            .values(
                status=case((Occ.post_id.is_(None), O.PENDING_GENERATION.value), else_=O.AWAITING_APPROVAL.value),
                schedule_id=None, failure_reason=None, failure_message=None, generation_lock_token=None,
                next_generation_at=None, pattern_version=pattern_version, updated_at=func.now(),
            )
            .returning(Occ.id).execution_options(synchronize_session=False)
        )
        return len((await self._session.execute(stmt)).all())

    # ------------------------------------------------------------- generation
    async def list_generation_candidates(
        self, *, batch: int, per_location: int, min_lead: timedelta, exclude_location_ids: set[uuid.UUID] | None = None
    ):
        rn = func.row_number().over(partition_by=Occ.gmb_location_id, order_by=(Occ.scheduled_for, Occ.id)).label("rn")
        inner = (
            select(Occ.id, Occ.series_id, Occ.gmb_location_id, Occ.scheduled_for, rn)
            .where(Occ.status == O.PENDING_GENERATION.value, or_(Occ.next_generation_at.is_(None), Occ.next_generation_at <= func.now()),
                   Occ.scheduled_for > func.now() + min_lead, _series_active(Occ.series_id),
                   # H1 / M-2: restricted owners' locations never take batch slots
                   *([Occ.gmb_location_id.notin_(list(exclude_location_ids))] if exclude_location_ids else []))
            .subquery()
        )
        stmt = select(inner.c.id, inner.c.series_id).where(inner.c.rn <= per_location).order_by(inner.c.scheduled_for, inner.c.id).limit(batch)
        return [(r[0], r[1]) for r in (await self._session.execute(stmt)).all()]

    async def claim_generation(self, occ_id: uuid.UUID, *, min_lead: timedelta) -> GmbPostSeriesOccurrence | None:
        token = uuid.uuid4()
        stmt = (
            update(Occ)
            .where(Occ.id == occ_id, Occ.status == O.PENDING_GENERATION.value, Occ.scheduled_for > func.now() + min_lead, _series_active(Occ.series_id))
            .values(status=O.GENERATING.value, generation_lock_token=token, generation_claimed_at=func.now(),
                    generation_attempts=Occ.generation_attempts + 1, updated_at=func.now())
            .returning(Occ.id).execution_options(synchronize_session=False)
        )
        if (await self._session.execute(stmt)).first() is None:
            return None
        return await self.get_occurrence(occ_id)

    async def list_stale_generating(self, *, ttl: timedelta, limit: int):
        stmt = (
            select(Occ.id, Occ.generation_lock_token)
            .where(Occ.status == O.GENERATING.value, Occ.generation_claimed_at < func.now() - ttl)
            .order_by(Occ.generation_claimed_at).limit(limit)
        )
        return [(r[0], r[1]) for r in (await self._session.execute(stmt)).all()]

    async def takeover_stale_generation(self, occ_id: uuid.UUID, *, old_token: uuid.UUID | None, ttl: timedelta):
        stmt = (
            update(Occ)
            .where(Occ.id == occ_id, Occ.status == O.GENERATING.value, Occ.generation_lock_token.is_not_distinct_from(old_token),
                   Occ.generation_claimed_at < func.now() - ttl)
            .values(generation_lock_token=uuid.uuid4(), generation_claimed_at=func.now(), updated_at=func.now())
            .returning(Occ.id).execution_options(synchronize_session=False)
        )
        if (await self._session.execute(stmt)).first() is None:
            return None
        return await self.get_occurrence(occ_id)

    async def draft_for_occurrence(self, occ_id: uuid.UUID) -> uuid.UUID | None:
        """The already-created SUCCEEDED draft of an occurrence (crash recovery:
        link it instead of generating a second one)."""
        stmt = select(GmbPostGenerationAttempt.id).where(
            GmbPostGenerationAttempt.series_occurrence_id == occ_id, GmbPostGenerationAttempt.status == "SUCCEEDED"
        )
        return await self._session.scalar(stmt)

    # -------------------------------------------------------- worker: mirror etc.
    async def list_schedule_mismatches(self, *, limit: int):
        """Occurrences whose 10F schedule moved on: SCHEDULED/PUBLISHING rows
        whose schedule status differs, in ONE joined query."""
        stmt = (
            select(Occ.id, Occ.series_id, Occ.status, Occ.post_id, GmbPostSchedule.status, GmbPostSchedule.failure_reason,
                   GmbPostSchedule.failure_message, GmbPostSchedule.published_at, GmbPostGenerationAttempt.workflow_status,
                   GmbPostGenerationAttempt.published_at)
            .join(GmbPostSchedule, GmbPostSchedule.id == Occ.schedule_id)
            .join(GmbPostGenerationAttempt, GmbPostGenerationAttempt.id == Occ.post_id)
            .where(or_(and_(Occ.status == O.SCHEDULED.value, GmbPostSchedule.status != "SCHEDULED"),
                       and_(Occ.status == O.PUBLISHING.value, GmbPostSchedule.status != "PUBLISHING")))
            .order_by(Occ.scheduled_for).limit(limit)
        )
        return [tuple(r) for r in (await self._session.execute(stmt)).all()]

    async def list_manually_published(self, *, limit: int):
        """AWAITING_APPROVAL drafts whose post was published directly (publish-now)."""
        stmt = (
            select(Occ.id, Occ.series_id, GmbPostGenerationAttempt.published_at)
            .join(GmbPostGenerationAttempt, GmbPostGenerationAttempt.id == Occ.post_id)
            .where(Occ.status == O.AWAITING_APPROVAL.value, GmbPostGenerationAttempt.workflow_status == "PUBLISHED").limit(limit)
        )
        return [tuple(r) for r in (await self._session.execute(stmt)).all()]

    async def list_approved_unscheduled(self, *, limit: int, exclude_location_ids: set[uuid.UUID] | None = None):
        stmt = (
            select(Occ.id).join(GmbPostGenerationAttempt, GmbPostGenerationAttempt.id == Occ.post_id)
            .where(Occ.status == O.AWAITING_APPROVAL.value, Occ.schedule_id.is_(None), GmbPostGenerationAttempt.workflow_status == "APPROVED",
                   _series_active(Occ.series_id))
            .order_by(Occ.scheduled_for).limit(limit)
        )
        if exclude_location_ids:  # H1 / M-2: restricted owners' locations never take batch slots
            stmt = stmt.where(Occ.gmb_location_id.notin_(list(exclude_location_ids)))
        return list((await self._session.scalars(stmt)).all())

    async def expire_unapproved(self, *, min_lead: timedelta, message: str) -> list[uuid.UUID]:
        """AWAITING_APPROVAL slots that can no longer be scheduled (closer to due
        than the 10F minimum lead) -> EXPIRED. Returns each affected series id."""
        stmt = (
            update(Occ)
            .where(Occ.status == O.AWAITING_APPROVAL.value, Occ.schedule_id.is_(None), Occ.scheduled_for < func.now() + min_lead)
            .values(status=O.EXPIRED.value, failure_reason="NOT_APPROVED", failure_message=message, updated_at=func.now())
            .returning(Occ.series_id).execution_options(synchronize_session=False)
        )
        return [r[0] for r in (await self._session.execute(stmt)).all()]

    async def expire_generation_window(self, *, min_lead: timedelta, message: str) -> int:
        stmt = (
            update(Occ)
            .where(Occ.status == O.PENDING_GENERATION.value, Occ.scheduled_for < func.now() + min_lead)
            .values(status=O.EXPIRED.value, failure_reason="GENERATION_WINDOW_MISSED", failure_message=message, updated_at=func.now())
            .returning(Occ.id).execution_options(synchronize_session=False)
        )
        return len((await self._session.execute(stmt)).all())
