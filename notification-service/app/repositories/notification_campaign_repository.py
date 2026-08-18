"""Persistence for `NotificationCampaign` (plan §5/H2, Gate 7)."""

import uuid
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import CampaignStatus
from app.models.notification_campaign import NotificationCampaign


class NotificationCampaignRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, campaign_id: uuid.UUID) -> NotificationCampaign | None:
        return await self._session.get(NotificationCampaign, campaign_id)

    async def get_by_idempotency_key(self, idempotency_key: str) -> NotificationCampaign | None:
        stmt = select(NotificationCampaign).where(NotificationCampaign.idempotency_key == idempotency_key)
        return await self._session.scalar(stmt)

    async def create(self, campaign: NotificationCampaign) -> NotificationCampaign:
        self._session.add(campaign)
        await self._session.flush()
        return campaign

    async def save(self, campaign: NotificationCampaign) -> NotificationCampaign:
        await self._session.flush()
        # Same `onupdate=func.now()` MissingGreenlet hazard as every other
        # repository's `save()` in this codebase — see
        # `NotificationRuleRepository.save()`'s comment.
        await self._session.refresh(campaign)
        return campaign

    async def list_page(
        self, *, offset: int, limit: int, status: CampaignStatus | None = None
    ) -> tuple[list[NotificationCampaign], int]:
        filters = [NotificationCampaign.status == status] if status is not None else []
        total = int(
            await self._session.scalar(select(func.count()).select_from(NotificationCampaign).where(*filters)) or 0
        )
        stmt = (
            select(NotificationCampaign).where(*filters).order_by(NotificationCampaign.created_at.desc())
            .offset(offset).limit(limit)
        )
        items = list(await self._session.scalars(stmt))
        return items, total

    async def list_due_scheduled(self, *, now: datetime, limit: int = 100) -> list[NotificationCampaign]:
        """SCHEDULED campaigns whose `scheduled_for` has arrived — the
        worker's own cutoff query, mirrors `InstagramAccountRepository.
        get_by_token_expiring_before`'s shape."""
        stmt = (
            select(NotificationCampaign)
            .where(
                NotificationCampaign.status == CampaignStatus.SCHEDULED,
                NotificationCampaign.scheduled_for.is_not(None),
                NotificationCampaign.scheduled_for <= now,
            )
            .order_by(NotificationCampaign.scheduled_for)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def list_sending(self, *, limit: int = 100) -> list[NotificationCampaign]:
        stmt = (
            select(NotificationCampaign).where(NotificationCampaign.status == CampaignStatus.SENDING)
            .order_by(NotificationCampaign.created_at).limit(limit)
        )
        return list(await self._session.scalars(stmt))
