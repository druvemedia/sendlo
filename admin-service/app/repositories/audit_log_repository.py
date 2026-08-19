"""Persistence for `AdminAuditLog`. `record()` commits immediately rather
than just flushing — Admin Panel Phase 1.1 hardening, Phase 1 found the
bug this avoids: `Database.get_session()` rolls back the whole request's
session on any exception, so a route that records a FAILURE audit entry
and then re-raises the same exception (see `PlanAdminService`) would
otherwise have that very entry silently rolled back along with everything
else — the audit record disappearing is exactly the scenario it exists to
capture. Every current call site already treats `record()` as its last
meaningful write, so committing early here never truncates a write that
needed to happen after it. Same reasoning as `SessionRepository.revoke()`
(auth-service) and `AdminSessionRepository.revoke()`."""

import uuid

from sqlalchemy import func, select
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
        await self._session.commit()
        return entry

    async def list_page(
        self,
        *,
        offset: int,
        limit: int,
        action: str | None = None,
        target_types: list[str] | None = None,
        target_id: str | None = None,
    ) -> tuple[list[AdminAuditLog], int]:
        """`action`/`target_types`/`target_id` (Gate 8) are additive —
        every existing caller (the generic `/admin/audit-logs` route)
        passes none of them and sees unchanged, unfiltered behavior.
        `target_types` is a list (`IN` clause) so the new notification-
        scoped audit route can pre-filter to its four `target_type`
        strings in one query rather than one call per type."""
        filters = []
        if action is not None:
            filters.append(AdminAuditLog.action == action)
        if target_types is not None:
            filters.append(AdminAuditLog.target_type.in_(target_types))
        if target_id is not None:
            filters.append(AdminAuditLog.target_id == target_id)

        total = int(
            await self._session.scalar(select(func.count()).select_from(AdminAuditLog).where(*filters)) or 0
        )
        stmt = (
            select(AdminAuditLog).where(*filters).order_by(AdminAuditLog.created_at.desc())
            .offset(offset).limit(limit)
        )
        items = list(await self._session.scalars(stmt))
        return items, total
