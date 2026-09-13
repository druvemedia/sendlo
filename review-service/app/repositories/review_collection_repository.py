"""Persistence for `ReviewCollection`. The RC-3 state machine and all
validation live in `CompletionService` — this repo only reads/writes rows.

`get_by_session_id` backs the idempotent-replay path; the
`unique(session_id)` constraint is the DB backstop against a duplicate.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.review_collection import ReviewCollection


class ReviewCollectionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_session_id(self, session_id: uuid.UUID) -> ReviewCollection | None:
        return await self._session.scalar(
            select(ReviewCollection).where(ReviewCollection.session_id == session_id)
        )

    async def create(
        self,
        *,
        session_id: uuid.UUID,
        campaign_id: uuid.UUID,
        location_id: uuid.UUID,
        business_id: uuid.UUID,
        rating: int,
        customer_words: str | None,
    ) -> ReviewCollection:
        row = ReviewCollection(
            session_id=session_id,
            campaign_id=campaign_id,
            location_id=location_id,
            business_id=business_id,
            rating=rating,
            customer_words=customer_words,
            customer_words_char_count=len(customer_words) if customer_words else 0,
        )
        self._session.add(row)
        await self._session.flush()
        return row
