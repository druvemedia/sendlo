"""Task 16: read-only counts for the QR part of the Analytics screens. Counts and dates only, no customer content.

Owner scoping is in every query's starting point: campaigns are reached through `businesses.user_id`.
"""

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.business import Business
from app.models.campaign import Campaign
from app.models.enums import GeneratedReviewStatus
from app.models.generated_review import GeneratedReview
from app.models.location import Location
from app.models.review_handoff import ReviewHandoff
from app.models.review_session import ReviewSession


@dataclass(frozen=True)
class CampaignRow:
    id: uuid.UUID
    name: str
    campaign_type: str
    is_active: bool
    created_at: datetime
    location_id: uuid.UUID
    location_name: str
    gmb_location_id: uuid.UUID | None
    business_id: uuid.UUID
    business_name: str


@dataclass(frozen=True)
class SessionCount:
    campaign_id: uuid.UUID
    source: str | None
    day: date
    opens: int
    rated: int


class QrSummaryRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def campaigns(self, *, user_id: uuid.UUID, gmb_location_id: uuid.UUID | None = None) -> list[CampaignRow]:
        stmt = (
            select(Campaign.id, Campaign.name, Campaign.campaign_type, Campaign.is_active, Campaign.created_at,
                   Location.id, Location.name, Location.gmb_location_id, Business.id, Business.name)
            .join(Location, Campaign.location_id == Location.id)
            .join(Business, Location.business_id == Business.id)
            .where(Business.user_id == user_id)
            .order_by(Campaign.created_at, Campaign.id)
        )
        if gmb_location_id is not None:
            stmt = stmt.where(Location.gmb_location_id == gmb_location_id)
        return [CampaignRow(row[0], row[1], row[2].value, *row[3:]) for row in (await self._session.execute(stmt)).all()]

    async def sessions(
        self, campaign_ids: Collection[uuid.UUID], start: datetime, end: datetime, *, time_zone: str
    ) -> list[SessionCount]:
        """Sessions started in [start, end), per campaign, source and local day."""
        if not campaign_ids:
            return []
        rs = ReviewSession
        day = func.date(func.timezone(time_zone, rs.started_at))
        rows = await self._session.execute(
            select(rs.campaign_id, rs.source, day, func.count(), func.count(rs.rated_at))
            .where(rs.campaign_id.in_(campaign_ids), rs.started_at >= start, rs.started_at < end)
            .group_by(rs.campaign_id, rs.source, day)
        )
        return [SessionCount(*row) for row in rows]

    async def generated(self, campaign_ids: Collection[uuid.UUID], start: datetime, end: datetime) -> dict[uuid.UUID, int]:
        """Sessions with at least one finished AI review text, by the day the session started."""
        gr = GeneratedReview
        done = select(gr.session_id).where(gr.status == GeneratedReviewStatus.SUCCEEDED)
        return await self._sessions_where(campaign_ids, start, end, ReviewSession.id.in_(done))

    async def continued_to_google(
        self, campaign_ids: Collection[uuid.UUID], start: datetime, end: datetime
    ) -> dict[uuid.UUID, int]:
        """Sessions that went on to Google, by the day the session started, so the rate can't pass 100%."""
        went = select(ReviewHandoff.session_id).where(ReviewHandoff.redirected_at.is_not(None))
        return await self._sessions_where(campaign_ids, start, end, ReviewSession.id.in_(went))

    async def _sessions_where(self, campaign_ids, start, end, condition) -> dict[uuid.UUID, int]:
        if not campaign_ids:
            return {}
        rs = ReviewSession
        rows = await self._session.execute(
            select(rs.campaign_id, func.count())
            .where(rs.campaign_id.in_(campaign_ids), rs.started_at >= start, rs.started_at < end, condition)
            .group_by(rs.campaign_id)
        )
        return {campaign_id: int(count) for campaign_id, count in rows}
