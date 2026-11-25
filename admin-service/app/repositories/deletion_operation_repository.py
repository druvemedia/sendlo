"""Persistence for `DeletionOperation`/`DeletionOperationStep`. Pure CRUD —
the saga orchestration (which service to call, in what order, how to
interpret success/failure) lives in `UserDeletionService`, not here.

Writes commit immediately (not just flush), same reasoning as
`AuditLogRepository.record` — this table exists specifically so an
in-flight or partially-failed saga's true state is durably visible even if
a later step in the same request fails, not rolled back along with it.
"""

import uuid
from datetime import datetime

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.deletion_operation import OPERATION_IN_PROGRESS, DeletionOperation, DeletionOperationStep


class DeletionOperationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @property
    def session(self) -> AsyncSession:
        """Lets a sibling repository share this unit of work."""
        return self._session

    async def create_operation(
        self, *, type: str, target_id: str, initiated_by_admin_id: uuid.UUID, reason: str, action_id: str,
        started_at: datetime, claim_token: uuid.UUID | None = None, claimed_by: str | None = None,
    ) -> DeletionOperation:
        operation = DeletionOperation(
            type=type,
            target_id=target_id,
            initiated_by_admin_id=initiated_by_admin_id,
            reason=reason,
            action_id=action_id,
            started_at=started_at,
            # H1 / M-1: an operation is created already claimed by the request that will run it.
            claim_token=claim_token,
            claimed_at=func.now() if claim_token is not None else None,
            claimed_by=claimed_by,
        )
        self._session.add(operation)
        await self._session.commit()
        await self._session.refresh(operation)
        return operation

    async def create_step(self, *, operation_id: uuid.UUID, service: str) -> DeletionOperationStep:
        step = DeletionOperationStep(operation_id=operation_id, service=service)
        self._session.add(step)
        await self._session.commit()
        await self._session.refresh(step)
        return step

    async def save(self, obj: DeletionOperation | DeletionOperationStep) -> None:
        await self._session.commit()
        await self._session.refresh(obj)

    async def get_operation(self, operation_id: uuid.UUID) -> DeletionOperation | None:
        return await self._session.get(DeletionOperation, operation_id)

    async def list_steps(self, operation_id: uuid.UUID, *, fresh: bool = False) -> list[DeletionOperationStep]:
        """`fresh=True` re-reads every row from the database even if this session already holds it (the session
        does not expire objects on commit), so a decision — above all "may the identity be deleted?" — is never
        taken on a stale status."""
        stmt = (
            select(DeletionOperationStep)
            .where(DeletionOperationStep.operation_id == operation_id)
            .order_by(DeletionOperationStep.created_at)
        )
        if fresh:
            stmt = stmt.execution_options(populate_existing=True)
        return list(await self._session.scalars(stmt))

    # ------------------------------------------------------------------
    # H1 / M-1: per-operation claims (one runner at a time)
    # ------------------------------------------------------------------
    async def claim(self, *, operation_id: uuid.UUID, token: uuid.UUID, claimed_by: str, lease_seconds: int) -> bool:
        """Atomically take the operation if nobody holds a live claim (none, or older than the lease by the DB
        clock), marking it IN_PROGRESS. Commits. False = someone else is running it."""
        op = DeletionOperation
        taken = (await self._session.execute(
            update(op)
            .where(op.id == operation_id,
                   (op.claim_token.is_(None)) | (op.claimed_at < func.now() - text("make_interval(secs => :lease)")))
            .values(claim_token=token, claimed_at=func.now(), claimed_by=claimed_by, status=OPERATION_IN_PROGRESS,
                    updated_at=func.now())
            .returning(op.id)
            .execution_options(synchronize_session=False),
            {"lease": lease_seconds},
        )).scalar_one_or_none()
        await self._session.commit()
        return taken is not None

    async def renew_claim(self, *, operation_id: uuid.UUID, token: uuid.UUID) -> bool:
        """Extend our claim; False = we no longer hold it (it expired and was taken over). Commits."""
        op = DeletionOperation
        held = (await self._session.execute(
            update(op).where(op.id == operation_id, op.claim_token == token)
            .values(claimed_at=func.now()).returning(op.id).execution_options(synchronize_session=False)
        )).scalar_one_or_none()
        await self._session.commit()
        return held is not None

    async def release_claim(self, *, operation_id: uuid.UUID, token: uuid.UUID) -> None:
        op = DeletionOperation
        await self._session.execute(
            update(op).where(op.id == operation_id, op.claim_token == token)
            .values(claim_token=None).execution_options(synchronize_session=False)
        )
        await self._session.commit()

    async def get_live_claimed_for_target(
        self, *, type: str, target_id: str, lease_seconds: int, exclude_id: uuid.UUID | None = None
    ) -> DeletionOperation | None:
        """Another operation for the same target that is being run right now (live claim)."""
        op = DeletionOperation
        stmt = (
            select(op)
            .where(op.type == type, op.target_id == target_id, op.claim_token.is_not(None),
                   op.claimed_at >= func.now() - text("make_interval(secs => :lease)"))
            .limit(1)
        )
        if exclude_id is not None:
            stmt = stmt.where(op.id != exclude_id)
        return await self._session.scalar(stmt, {"lease": lease_seconds})

    async def lock_target(self, *, type: str, target_id: str) -> None:
        """H1: transaction-scoped advisory lock serialising operation creation
        for one target (released by the commit in `create_operation`), so two
        concurrent starts can't both pass the in-progress check."""
        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"deletion_operation:{type}:{target_id}"}
        )

    async def get_in_progress_for_target(
        self, *, type: str, target_id: str, started_after: datetime
    ) -> DeletionOperation | None:
        stmt = (
            select(DeletionOperation)
            .where(
                DeletionOperation.type == type,
                DeletionOperation.target_id == target_id,
                DeletionOperation.status == OPERATION_IN_PROGRESS,
                DeletionOperation.started_at > started_after,
            )
            .order_by(DeletionOperation.started_at.desc())
            .limit(1)
        )
        return await self._session.scalar(stmt)

    async def get_step(self, operation_id: uuid.UUID, service: str) -> DeletionOperationStep | None:
        stmt = select(DeletionOperationStep).where(
            DeletionOperationStep.operation_id == operation_id, DeletionOperationStep.service == service
        )
        return await self._session.scalar(stmt)
