"""Persistence for `AdminAuditLog`. `record()` is called synchronously, in
the same transaction as the action it's describing — same reasoning as
payment-service's own `payment.audit_log` (`AuditLogRepository.record`)."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.admin_audit_log import AdminAuditLog


class AuditLogRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record(
        self,
        *,
        admin_user_id: uuid.UUID | None,
        action: str,
        target_type: str | None = None,
        target_id: str | None = None,
        payload: dict | None = None,
    ) -> AdminAuditLog:
        entry = AdminAuditLog(
            admin_user_id=admin_user_id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            payload=payload or {},
        )
        self._session.add(entry)
        await self._session.flush()
        return entry

    async def list_page(self, *, offset: int, limit: int) -> tuple[list[AdminAuditLog], int]:
        from sqlalchemy import func

        total = int(await self._session.scalar(select(func.count()).select_from(AdminAuditLog)) or 0)
        stmt = select(AdminAuditLog).order_by(AdminAuditLog.created_at.desc()).offset(offset).limit(limit)
        items = list(await self._session.scalars(stmt))
        return items, total
