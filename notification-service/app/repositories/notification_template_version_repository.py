"""Persistence for `NotificationTemplateVersion`. Publish/rollback
orchestration (archive-then-publish, copy-then-publish) lives in
`NotificationTemplateService` — this repository only does the individual
row operations that logic composes."""

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import TemplateVersionStatus
from app.models.notification_template_version import NotificationTemplateVersion


class NotificationTemplateVersionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, version_id: uuid.UUID) -> NotificationTemplateVersion | None:
        return await self._session.get(NotificationTemplateVersion, version_id)

    async def create(self, version: NotificationTemplateVersion) -> NotificationTemplateVersion:
        self._session.add(version)
        await self._session.flush()
        return version

    async def list_for_template(self, template_id: uuid.UUID) -> list[NotificationTemplateVersion]:
        stmt = (
            select(NotificationTemplateVersion)
            .where(NotificationTemplateVersion.template_id == template_id)
            .order_by(NotificationTemplateVersion.version_number.desc())
        )
        return list(await self._session.scalars(stmt))

    async def get_published_for_template(self, template_id: uuid.UUID) -> NotificationTemplateVersion | None:
        stmt = select(NotificationTemplateVersion).where(
            NotificationTemplateVersion.template_id == template_id,
            NotificationTemplateVersion.status == TemplateVersionStatus.PUBLISHED,
        )
        return await self._session.scalar(stmt)

    async def next_version_number(self, template_id: uuid.UUID) -> int:
        stmt = select(func.coalesce(func.max(NotificationTemplateVersion.version_number), 0)).where(
            NotificationTemplateVersion.template_id == template_id
        )
        highest = await self._session.scalar(stmt) or 0
        return highest + 1

    async def save(self, version: NotificationTemplateVersion) -> None:
        await self._session.flush()
        # See `NotificationRuleRepository.save()`'s comment — same
        # `onupdate=func.now()` MissingGreenlet hazard on `updated_at`
        # after an UPDATE (e.g. `publish_version`'s archive-then-publish).
        await self._session.refresh(version)
