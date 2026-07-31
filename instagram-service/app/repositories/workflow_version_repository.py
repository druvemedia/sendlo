"""Persistence for `WorkflowVersion` — instagram-service's durable,
materialized replica of automation-service's published workflow
definitions. Insert-only by design (see `create_if_not_duplicate`): a
`workflow_id` that already exists is never updated, only compared against.
"""

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.workflow_version import WorkflowVersion


class WorkflowVersionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_if_not_duplicate(
        self,
        *,
        workflow_id: uuid.UUID,
        automation_id: uuid.UUID,
        version: int,
        steps: list[dict],
        content_hash: str,
        published_at: datetime,
    ) -> WorkflowVersion | None:
        """Insert a new replica row, or return `None` if `workflow_id` was
        already recorded — same `begin_nested()`/`IntegrityError` shape as
        `MessageDeliveryRepository.create_if_not_duplicate`. Never updates
        an existing row: a published workflow version is immutable, so the
        only two valid outcomes of receiving one again are "already have it,
        identical" (a safe duplicate delivery) or "already have it, but
        different" (a real anomaly — the caller decides what to do with
        that; this layer just reports `None` either way and leaves the
        stored row untouched).
        """
        try:
            async with self._session.begin_nested():
                row = WorkflowVersion(
                    workflow_id=workflow_id,
                    automation_id=automation_id,
                    version=version,
                    steps=steps,
                    content_hash=content_hash,
                    published_at=published_at,
                )
                self._session.add(row)
                await self._session.flush()
        except IntegrityError:
            return None
        return row

    async def get_by_workflow_id(self, workflow_id: uuid.UUID) -> WorkflowVersion | None:
        stmt = select(WorkflowVersion).where(WorkflowVersion.workflow_id == workflow_id)
        return await self._session.scalar(stmt)

    async def list_for_automation(self, automation_id: uuid.UUID) -> list[WorkflowVersion]:
        stmt = (
            select(WorkflowVersion)
            .where(WorkflowVersion.automation_id == automation_id)
            .order_by(WorkflowVersion.version.desc())
        )
        return list(await self._session.scalars(stmt))
