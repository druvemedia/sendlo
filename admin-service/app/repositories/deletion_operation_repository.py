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

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.deletion_operation import DeletionOperation, DeletionOperationStep


class DeletionOperationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @property
    def session(self) -> AsyncSession:
        """Lets a sibling repository share this unit of work."""
        return self._session

    async def create_operation(
        self, *, type: str, target_id: str, initiated_by_admin_id: uuid.UUID, reason: str, action_id: str,
        started_at: datetime,
    ) -> DeletionOperation:
        operation = DeletionOperation(
            type=type,
            target_id=target_id,
            initiated_by_admin_id=initiated_by_admin_id,
            reason=reason,
            action_id=action_id,
            started_at=started_at,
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

    async def list_steps(self, operation_id: uuid.UUID) -> list[DeletionOperationStep]:
        stmt = (
            select(DeletionOperationStep)
            .where(DeletionOperationStep.operation_id == operation_id)
            .order_by(DeletionOperationStep.created_at)
        )
        return list(await self._session.scalars(stmt))

    async def get_step(self, operation_id: uuid.UUID, service: str) -> DeletionOperationStep | None:
        stmt = select(DeletionOperationStep).where(
            DeletionOperationStep.operation_id == operation_id, DeletionOperationStep.service == service
        )
        return await self._session.scalar(stmt)
