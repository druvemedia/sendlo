"""Persistence for `AuditLog`. `record()` is called synchronously, in the
same transaction as the state change it's describing — see the plan's
audit_log deviation (#10) for why this can't just be "an event got
published"."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log import AuditLog


class AuditLogRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record(self, *, entity_type: str, entity_id: uuid.UUID, action: str, payload: dict) -> AuditLog:
        entry = AuditLog(
            entity_type=entity_type,
            entity_id=str(entity_id),
            action=action,
            payload=payload,
        )
        self._session.add(entry)
        await self._session.flush()
        return entry

    async def list_for_entity(self, *, entity_type: str, entity_id: uuid.UUID) -> list[AuditLog]:
        stmt = (
            select(AuditLog)
            .where(AuditLog.entity_type == entity_type, AuditLog.entity_id == str(entity_id))
            .order_by(AuditLog.created_at)
        )
        return list(await self._session.scalars(stmt))
