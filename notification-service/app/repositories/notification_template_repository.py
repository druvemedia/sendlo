"""Persistence for `NotificationTemplate`. Pure CRUD — validation and
version orchestration live in `NotificationTemplateService`."""

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import Channel, TemplateCategory
from app.models.notification_template import NotificationTemplate


class NotificationTemplateRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, template_id: uuid.UUID) -> NotificationTemplate | None:
        return await self._session.get(NotificationTemplate, template_id)

    async def get_by_key_channel(self, *, notification_key: str, channel: Channel) -> NotificationTemplate | None:
        stmt = select(NotificationTemplate).where(
            NotificationTemplate.notification_key == notification_key, NotificationTemplate.channel == channel
        )
        return await self._session.scalar(stmt)

    async def create(self, template: NotificationTemplate) -> NotificationTemplate:
        self._session.add(template)
        await self._session.flush()
        return template

    async def list_page(
        self, *, offset: int, limit: int, category: TemplateCategory | None = None, channel: Channel | None = None
    ) -> tuple[list[NotificationTemplate], int]:
        filters = []
        if category is not None:
            filters.append(NotificationTemplate.category == category)
        if channel is not None:
            filters.append(NotificationTemplate.channel == channel)
        total = int(
            await self._session.scalar(select(func.count()).select_from(NotificationTemplate).where(*filters)) or 0
        )
        stmt = (
            select(NotificationTemplate).where(*filters).order_by(NotificationTemplate.created_at.desc())
            .offset(offset).limit(limit)
        )
        items = list(await self._session.scalars(stmt))
        return items, total
