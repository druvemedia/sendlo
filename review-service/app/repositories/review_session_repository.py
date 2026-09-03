"""Persistence for `ReviewSession`. The state machine itself lives in
`CollectorService` — this repo only reads/writes rows."""

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import ReviewRoute, SessionState
from app.models.review_session import ReviewSession


class ReviewSessionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        campaign_id: uuid.UUID,
        session_token: str,
        expires_at: datetime,
        device: str | None,
        referrer: str | None,
        ip_hash: str | None,
    ) -> ReviewSession:
        row = ReviewSession(
            campaign_id=campaign_id,
            session_token=session_token,
            expires_at=expires_at,
            device=device,
            referrer=referrer,
            ip_hash=ip_hash,
        )
        self._session.add(row)
        await self._session.flush()
        return row

    async def get_by_token(self, session_token: str) -> ReviewSession | None:
        stmt = select(ReviewSession).where(ReviewSession.session_token == session_token)
        return await self._session.scalar(stmt)

    async def apply_rating(
        self, session: ReviewSession, *, rating: int, route: ReviewRoute, rated_at: datetime
    ) -> ReviewSession:
        session.rating = rating
        session.route = route
        session.state = SessionState.RATED
        session.rated_at = rated_at
        await self._session.flush()
        return session
