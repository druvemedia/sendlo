"""Persistence for `GmbAudit` (GMB-AUDIT-1).

Same concurrency discipline as `GmbPostScheduleRepository`: every state change
is a CONDITIONAL UPDATE (`... WHERE status = X AND claim_token = T RETURNING`),
so of any set of racing workers exactly one wins; time comparisons use the
database clock. The partial unique index `uq_gmb_audits_active_per_location`
guarantees at most one running audit per location. Callers own the commit.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import ACTIVE_AUDIT_STATUSES, GmbAuditStatus as S
from app.models.gmb_account import GmbAccount
from app.models.gmb_audit import GmbAudit
from app.models.gmb_location import GmbLocation

_RUNNING = (S.COLLECTING.value, S.ANALYZING.value, S.AI_ANALYZING.value)


class ActiveAuditExists(Exception):
    """The partial unique index rejected a second running audit for a location."""


class ScheduleSlotTaken(Exception):
    """GMB-AUDIT-5: an audit already exists for this (schedule_id, scheduled_for) slot."""


class GmbAuditRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def db_now(self) -> datetime:
        return await self._session.scalar(select(func.now()))

    # ------------------------------------------------------------- reads
    async def get(self, audit_id: uuid.UUID) -> GmbAudit | None:
        stmt = select(GmbAudit).where(GmbAudit.id == audit_id).execution_options(populate_existing=True)
        return await self._session.scalar(stmt)

    async def get_owned(self, *, audit_id: uuid.UUID, user_id: uuid.UUID) -> GmbAudit | None:
        """Owned = created by this user AND its location still belongs to one
        of this user's Google accounts (same ownership chain as every GMB
        route). Anything else is indistinguishable from "not found"."""
        stmt = (
            select(GmbAudit)
            .join(GmbLocation, GmbLocation.id == GmbAudit.gmb_location_id)
            .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
            .where(GmbAudit.id == audit_id, GmbAudit.user_id == user_id, GmbAccount.user_id == user_id)
            .execution_options(populate_existing=True)
        )
        return await self._session.scalar(stmt)

    async def list_owned(
        self,
        *,
        user_id: uuid.UUID,
        location_id: uuid.UUID | None = None,
        statuses: tuple[str, ...] | None = None,
        offset: int = 0,
        limit: int = 20,
    ) -> tuple[list[tuple[GmbAudit, GmbLocation]], int]:
        """GMB-AUDIT-4 history: the caller's audits, newest first, through the SAME ownership chain as
        `get_owned` (created by this user AND the location still belongs to one of this user's accounts) —
        so an audit of a location that moved to another account, or of another user, never appears. Rows
        past their result retention are already deleted by the sweep; the `result_expires_at` guard hides any
        the sweep has not reached yet. Returns `(rows, total)`; each row carries its location for naming."""
        conditions = [GmbAudit.user_id == user_id, GmbAccount.user_id == user_id]
        if location_id is not None:
            conditions.append(GmbAudit.gmb_location_id == location_id)
        if statuses:
            conditions.append(GmbAudit.status.in_(statuses))
        conditions.append((GmbAudit.result_expires_at.is_(None)) | (GmbAudit.result_expires_at > func.now()))
        base = (
            select(GmbAudit, GmbLocation)
            .join(GmbLocation, GmbLocation.id == GmbAudit.gmb_location_id)
            .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
            .where(*conditions)
        )
        total = await self._session.scalar(select(func.count()).select_from(base.subquery()))
        rows = (await self._session.execute(
            base.order_by(GmbAudit.created_at.desc(), GmbAudit.id.desc()).offset(offset).limit(limit)
        )).all()
        return [(a, loc) for a, loc in rows], int(total or 0)

    async def get_active_for_location(self, location_id: uuid.UUID) -> GmbAudit | None:
        stmt = select(GmbAudit).where(
            GmbAudit.gmb_location_id == location_id, GmbAudit.status.in_(ACTIVE_AUDIT_STATUSES)
        )
        return await self._session.scalar(stmt)

    async def list_queued(self, *, limit: int, exclude_location_ids: set[uuid.UUID] | None = None) -> list[uuid.UUID]:
        stmt = select(GmbAudit.id).where(GmbAudit.status == S.QUEUED.value).order_by(GmbAudit.created_at).limit(limit)
        if exclude_location_ids:  # H1 / M-2: restricted owners' locations never take batch slots
            stmt = stmt.where(GmbAudit.gmb_location_id.notin_(list(exclude_location_ids)))
        return list(await self._session.scalars(stmt))

    async def list_stale(self, *, ttl: timedelta, limit: int) -> list[tuple[uuid.UUID, uuid.UUID | None]]:
        stmt = (
            select(GmbAudit.id, GmbAudit.claim_token)
            .where(GmbAudit.status.in_(_RUNNING), GmbAudit.claimed_at < func.now() - ttl)
            .order_by(GmbAudit.claimed_at)
            .limit(limit)
        )
        return [(r[0], r[1]) for r in (await self._session.execute(stmt)).all()]

    # ------------------------------------------------------------ writes
    async def insert(self, *, user_id: uuid.UUID, location_id: uuid.UUID, engine_version: str, catalog_version: str,
                     schedule_id: uuid.UUID | None = None, scheduled_for: datetime | None = None) -> GmbAudit:
        row = GmbAudit(
            user_id=user_id,
            gmb_location_id=location_id,
            audit_type="GMB",
            status=S.QUEUED.value,
            engine_version=engine_version,
            catalog_version=catalog_version,
            attempt_count=0,
            schedule_id=schedule_id,
            scheduled_for=scheduled_for,
        )
        try:
            async with self._session.begin_nested():
                self._session.add(row)
                await self._session.flush()
        except IntegrityError as exc:
            if "uq_gmb_audits_active_per_location" in str(exc.orig):
                raise ActiveAuditExists from exc
            if "uq_gmb_audits_schedule_slot" in str(exc.orig):
                raise ScheduleSlotTaken from exc
            raise
        return row

    async def claim(self, audit_id: uuid.UUID) -> uuid.UUID | None:
        """QUEUED -> COLLECTING under a fresh token. Exactly one caller wins."""
        token = uuid.uuid4()
        stmt = (
            update(GmbAudit)
            .where(GmbAudit.id == audit_id, GmbAudit.status == S.QUEUED.value)
            .values(
                status=S.COLLECTING.value,
                claim_token=token,
                claimed_at=func.now(),
                started_at=func.coalesce(GmbAudit.started_at, func.now()),
                attempt_count=GmbAudit.attempt_count + 1,
                updated_at=func.now(),
            )
            .returning(GmbAudit.id)
            .execution_options(synchronize_session=False)
        )
        return token if (await self._session.execute(stmt)).first() is not None else None

    async def advance(self, audit_id: uuid.UUID, *, token: uuid.UUID, to_status: S) -> bool:
        """Move a running audit to its next running stage — only under the
        current claim (a taken-over run can no longer move the row)."""
        stmt = (
            update(GmbAudit)
            .where(GmbAudit.id == audit_id, GmbAudit.claim_token == token, GmbAudit.status.in_(_RUNNING))
            .values(status=to_status.value, claimed_at=func.now(), updated_at=func.now())
            .returning(GmbAudit.id)
            .execution_options(synchronize_session=False)
        )
        return (await self._session.execute(stmt)).first() is not None

    async def finalize(self, audit_id: uuid.UUID, *, token: uuid.UUID, status: S, values: dict) -> bool:
        stmt = (
            update(GmbAudit)
            .where(GmbAudit.id == audit_id, GmbAudit.claim_token == token, GmbAudit.status.in_(_RUNNING))
            .values(status=status.value, claim_token=None, completed_at=func.now(), updated_at=func.now(), **values)
            .returning(GmbAudit.id)
            .execution_options(synchronize_session=False)
        )
        return (await self._session.execute(stmt)).first() is not None

    async def fail(self, audit_id: uuid.UUID, *, token: uuid.UUID | None, reason: str, result_expires_at: datetime) -> bool:
        conds = [GmbAudit.id == audit_id, GmbAudit.status.in_((S.QUEUED.value, *_RUNNING))]
        if token is not None:
            conds.append(GmbAudit.claim_token == token)
        stmt = (
            update(GmbAudit)
            .where(*conds)
            .values(status=S.FAILED.value, claim_token=None, failure_reason=reason[:64], completed_at=func.now(),
                    result_expires_at=result_expires_at, updated_at=func.now())
            .returning(GmbAudit.id)
            .execution_options(synchronize_session=False)
        )
        return (await self._session.execute(stmt)).first() is not None

    async def takeover_stale(self, audit_id: uuid.UUID, *, old_token: uuid.UUID | None, ttl: timedelta,
                             max_attempts: int, result_expires_at: datetime) -> str:
        """A run abandoned by a dead worker: re-queue it (it restarts from
        collection — every step is read-only and idempotent) or, once its
        attempts are used up, fail it. Conditional on the old token, so only
        one taker acts."""
        base = [
            GmbAudit.id == audit_id,
            GmbAudit.status.in_(_RUNNING),
            GmbAudit.claim_token.is_not_distinct_from(old_token),
            GmbAudit.claimed_at < func.now() - ttl,
        ]
        failed = (
            update(GmbAudit)
            .where(*base, GmbAudit.attempt_count >= max_attempts)
            .values(status=S.FAILED.value, claim_token=None, failure_reason="max_attempts_exceeded",
                    completed_at=func.now(), result_expires_at=result_expires_at, updated_at=func.now())
            .returning(GmbAudit.id)
            .execution_options(synchronize_session=False)
        )
        if (await self._session.execute(failed)).first() is not None:
            return "failed"
        requeue = (
            update(GmbAudit)
            .where(*base)
            .values(status=S.QUEUED.value, claim_token=None, updated_at=func.now())
            .returning(GmbAudit.id)
            .execution_options(synchronize_session=False)
        )
        return "requeued" if (await self._session.execute(requeue)).first() is not None else "lost"

    # ------------------------------------------------- GMB-AUDIT-5 follow-up
    async def list_followup_pending(
        self, *, limit: int, exclude_location_ids: set[uuid.UUID] | None = None
    ) -> list[uuid.UUID]:
        """Terminal audits whose post-completion follow-up has not run, oldest completion first (so Action
        Center state is applied in the order the audits finished)."""
        stmt = (
            select(GmbAudit.id)
            .where(GmbAudit.followup_at.is_(None),
                   GmbAudit.status.in_((S.COMPLETED.value, S.PARTIAL.value, S.FAILED.value)))
            .order_by(GmbAudit.completed_at, GmbAudit.id)
            .limit(limit)
        )
        if exclude_location_ids:  # H1 / M-2: restricted owners' locations never take batch slots
            stmt = stmt.where(GmbAudit.gmb_location_id.notin_(list(exclude_location_ids)))
        return list(await self._session.scalars(stmt))

    async def claim_followup(self, audit_id: uuid.UUID) -> GmbAudit | None:
        """Mark the follow-up done and return the audit — in the caller's transaction, together with the work
        it does. A racing worker blocks on the row and then matches nothing, so the follow-up runs once."""
        stmt = (
            update(GmbAudit)
            .where(GmbAudit.id == audit_id, GmbAudit.followup_at.is_(None),
                   GmbAudit.status.in_((S.COMPLETED.value, S.PARTIAL.value, S.FAILED.value)))
            .values(followup_at=func.now())
            .returning(GmbAudit.id)
            .execution_options(synchronize_session=False)
        )
        if (await self._session.execute(stmt)).first() is None:
            return None
        return await self.get(audit_id)

    async def withdraw_queued_for_schedule(self, schedule_id: uuid.UUID) -> int:
        """Pause/cancel: remove a scheduled run that has not started (QUEUED rows hold no data). A run the
        worker already claimed (COLLECTING...) is not touched and finishes normally — the row lock makes this
        and the worker's QUEUED -> COLLECTING claim mutually exclusive."""
        stmt = (
            delete(GmbAudit)
            .where(GmbAudit.schedule_id == schedule_id, GmbAudit.status == S.QUEUED.value)
            .returning(GmbAudit.id)
        )
        return len((await self._session.execute(stmt)).all())

    # --------------------------------------------------------- retention
    async def clear_expired_evidence(self, *, limit: int = 500) -> int:
        """Evidence tier -> NULL once its Content window has passed."""
        ids = select(GmbAudit.id).where(
            GmbAudit.evidence_expires_at <= func.now(), GmbAudit.evidence_cleared_at.is_(None)
        ).limit(limit).scalar_subquery()
        stmt = (
            update(GmbAudit)
            .where(GmbAudit.id.in_(ids))
            .values(evidence=None, ai_analysis=None, evidence_cleared_at=func.now(), updated_at=func.now())
            .returning(GmbAudit.id)
            .execution_options(synchronize_session=False)
        )
        return len((await self._session.execute(stmt)).all())

    async def delete_expired_results(self, *, limit: int = 500) -> int:
        """Whole row deleted once the result-retention window has passed."""
        ids = select(GmbAudit.id).where(GmbAudit.result_expires_at <= func.now()).limit(limit).scalar_subquery()
        stmt = delete(GmbAudit).where(GmbAudit.id.in_(ids)).returning(GmbAudit.id)
        return len((await self._session.execute(stmt)).all())
