"""GAP-3: read-only queries backing the owner reviews / private-feedback
inbox.

Both `ReviewCollection` (GOOGLE / 4-5 star branch) and `PrivateFeedback`
(PRIVATE / 1-3 star branch) already carry denormalized `business_id`,
`campaign_id`, `location_id` and `rating` snapshots (see their model
docstrings), so a page can be filtered and ordered directly on the target
table without going through `review_sessions` first — no separate
"resolve campaign ids in scope" step is needed the way RC-6 analytics
needs one (analytics aggregates from `review_sessions`, which has no
`business_id` column at all).

Session-level context (state, generated review text, handoff status,
selected services) is joined in with a small, FIXED number of extra
queries per page — never per row — so a page of N rows costs O(1) queries,
not O(N).
"""

import uuid
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import SessionState
from app.models.private_feedback import PrivateFeedback
from app.models.review_collection import ReviewCollection
from app.models.review_session import ReviewSession


class ReviewInboxRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _list_page(
        self,
        model,
        *,
        business_id: uuid.UUID,
        campaign_id: uuid.UUID | None,
        location_id: uuid.UUID | None,
        rating: int | None,
        date_from: datetime | None,
        date_to: datetime | None,
        offset: int,
        limit: int,
    ) -> tuple[list[tuple], int]:
        conditions = [model.business_id == business_id]
        if campaign_id is not None:
            conditions.append(model.campaign_id == campaign_id)
        if location_id is not None:
            conditions.append(model.location_id == location_id)
        if rating is not None:
            conditions.append(model.rating == rating)
        if date_from is not None:
            conditions.append(model.submitted_at >= date_from)
        if date_to is not None:
            conditions.append(model.submitted_at < date_to)

        total = int(
            await self._session.scalar(select(func.count(model.id)).where(*conditions)) or 0
        )

        # Deterministic pagination: `submitted_at` can theoretically tie
        # under concurrent submissions, so `id` is a tie-break, never the
        # sole key.
        stmt = (
            select(model, ReviewSession.state)
            .join(ReviewSession, ReviewSession.id == model.session_id)
            .where(*conditions)
            .order_by(model.submitted_at.desc(), model.id.desc())
            .offset(offset)
            .limit(limit)
        )
        rows = (await self._session.execute(stmt)).all()
        return [(row[0], row[1]) for row in rows], total

    async def list_reviews(
        self,
        *,
        business_id: uuid.UUID,
        campaign_id: uuid.UUID | None = None,
        location_id: uuid.UUID | None = None,
        rating: int | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        offset: int,
        limit: int,
    ) -> tuple[list[tuple[ReviewCollection, SessionState]], int]:
        return await self._list_page(
            ReviewCollection,
            business_id=business_id,
            campaign_id=campaign_id,
            location_id=location_id,
            rating=rating,
            date_from=date_from,
            date_to=date_to,
            offset=offset,
            limit=limit,
        )

    async def list_feedback(
        self,
        *,
        business_id: uuid.UUID,
        campaign_id: uuid.UUID | None = None,
        location_id: uuid.UUID | None = None,
        rating: int | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        offset: int,
        limit: int,
    ) -> tuple[list[tuple[PrivateFeedback, SessionState]], int]:
        return await self._list_page(
            PrivateFeedback,
            business_id=business_id,
            campaign_id=campaign_id,
            location_id=location_id,
            rating=rating,
            date_from=date_from,
            date_to=date_to,
            offset=offset,
            limit=limit,
        )
