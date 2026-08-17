"""Persistence for `MessageTemplate`. No variable-extraction/validation
logic — that's `MessageTemplateService`'s concern; this layer only
persists whatever it's given (same split as `AutomationRepository`).
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import MessageTemplateType
from app.models.message_template import MessageTemplate


class MessageTemplateRepository:
    """CRUD access to the `automation.message_templates` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        user_id: uuid.UUID,
        name: str,
        content: str,
        variables: list[str],
        type: MessageTemplateType = MessageTemplateType.GENERIC,
    ) -> MessageTemplate:
        template = MessageTemplate(
            user_id=user_id, name=name, type=type, content=content, variables=variables
        )
        self._session.add(template)
        await self._session.flush()
        return template

    async def get_by_id(
        self, template_id: uuid.UUID, *, include_deleted: bool = False
    ) -> MessageTemplate | None:
        stmt = select(MessageTemplate).where(MessageTemplate.id == template_id)
        if not include_deleted:
            stmt = stmt.where(MessageTemplate.deleted_at.is_(None))
        return await self._session.scalar(stmt)

    async def list_for_user(self, user_id: uuid.UUID) -> list[MessageTemplate]:
        stmt = (
            select(MessageTemplate)
            .where(MessageTemplate.user_id == user_id, MessageTemplate.deleted_at.is_(None))
            .order_by(MessageTemplate.created_at.desc())
        )
        return list(await self._session.scalars(stmt))

    async def count_for_user(self, user_id: uuid.UUID) -> int:
        """Usage & Limits Tracking, Phase 5: the `message_templates`
        resource-count limit."""
        stmt = select(func.count()).select_from(MessageTemplate).where(
            MessageTemplate.user_id == user_id, MessageTemplate.deleted_at.is_(None)
        )
        return int(await self._session.scalar(stmt) or 0)

    async def save(self, template: MessageTemplate) -> None:
        """Persist in-place mutations (e.g. a PATCH's partial field
        updates) — same reasoning as `AutomationRepository.save`.
        """
        await self._session.flush()
        await self._session.refresh(template)

    async def soft_delete(self, template: MessageTemplate) -> None:
        template.deleted_at = datetime.now(timezone.utc)
        await self._session.flush()

    # ------------------------------------------------------------------
    # User hard-delete saga (Super Admin Control Plane project, Part
    # C1/H5) — used only by `AdminPurgeService.purge_user`. Message
    # templates are standalone (not FK-linked to `Automation`/`Workflow`,
    # per this table's own docstring), so no ordering dependency on the
    # automation/workflow purge steps.
    # ------------------------------------------------------------------
    async def delete_for_user(self, user_id: uuid.UUID) -> int:
        result = await self._session.execute(delete(MessageTemplate).where(MessageTemplate.user_id == user_id))
        await self._session.flush()
        return result.rowcount or 0
