"""Persistence for `Campaign`. `public_token` collisions are astronomically
unlikely (a `secrets.token_urlsafe` value), but `create` still retries a
few times against the unique constraint rather than trusting probability."""

import uuid
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.campaign import Campaign
from app.models.enums import CampaignType


class CampaignRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        location_id: uuid.UUID,
        name: str,
        campaign_type: CampaignType,
        google_review_url: str | None,
        token_factory: Callable[[], str],
        settings: dict | None = None,
        max_attempts: int = 5,
    ) -> Campaign:
        last_error: IntegrityError | None = None
        for _ in range(max_attempts):
            campaign = Campaign(
                location_id=location_id,
                name=name,
                campaign_type=campaign_type,
                google_review_url=google_review_url,
                public_token=token_factory(),
                settings=settings or {},
            )
            self._session.add(campaign)
            try:
                async with self._session.begin_nested():
                    await self._session.flush()
                return campaign
            except IntegrityError as exc:  # unique(public_token) — regenerate and retry
                last_error = exc
                await self._session.expunge(campaign)
        raise last_error  # type: ignore[misc]

    async def get_by_id(self, campaign_id: uuid.UUID) -> Campaign | None:
        return await self._session.get(Campaign, campaign_id)

    async def get_by_public_token(self, public_token: str) -> Campaign | None:
        stmt = select(Campaign).where(Campaign.public_token == public_token)
        return await self._session.scalar(stmt)

    async def list_for_location(self, location_id: uuid.UUID) -> list[Campaign]:
        stmt = (
            select(Campaign)
            .where(Campaign.location_id == location_id)
            .order_by(Campaign.created_at.desc())
        )
        return list(await self._session.scalars(stmt))

    async def delete(self, campaign: Campaign) -> None:
        await self._session.delete(campaign)
        await self._session.flush()
