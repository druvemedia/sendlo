"""Persistence for `ReviewHandoff` (RC-5). The guards, effective-text
resolution and events live in `HandoffService` — this repo only reads /
upserts rows.

`record_copy` / `record_redirect` use a single atomic
`INSERT … ON CONFLICT (session_id) DO UPDATE` with SQL-side counter
arithmetic (`copy_count = review_handoffs.copy_count + 1`) so concurrent
calls never lose an increment, and `COALESCE(existing, :now)` so the first
timestamp / the URL snapshot are set once and never overwritten. The row
is then re-selected with `populate_existing` to return fresh values even
if it was already in the identity map.
"""

import uuid
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.review_handoff import ReviewHandoff


class ReviewHandoffRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_session_id(self, session_id: uuid.UUID) -> ReviewHandoff | None:
        return await self._session.scalar(
            select(ReviewHandoff).where(ReviewHandoff.session_id == session_id)
        )

    async def list_for_sessions(self, session_ids: list[uuid.UUID]) -> list[ReviewHandoff]:
        """GAP-3: one batched query for a whole inbox page instead of one
        `get_by_session_id` per row."""
        if not session_ids:
            return []
        stmt = select(ReviewHandoff).where(ReviewHandoff.session_id.in_(session_ids))
        return list(await self._session.scalars(stmt))

    async def _reload(self, session_id: uuid.UUID) -> ReviewHandoff:
        row = await self._session.scalar(
            select(ReviewHandoff)
            .where(ReviewHandoff.session_id == session_id)
            .execution_options(populate_existing=True)
        )
        assert row is not None  # just upserted
        return row

    async def record_copy(
        self,
        *,
        session_id: uuid.UUID,
        review_collection_id: uuid.UUID,
        campaign_id: uuid.UUID,
        location_id: uuid.UUID,
        business_id: uuid.UUID,
        rating: int,
        generated_review_id: uuid.UUID,
        at: datetime,
    ) -> ReviewHandoff:
        stmt = (
            pg_insert(ReviewHandoff)
            .values(
                session_id=session_id,
                review_collection_id=review_collection_id,
                campaign_id=campaign_id,
                location_id=location_id,
                business_id=business_id,
                rating=rating,
                copied_at=at,
                last_copied_at=at,
                copy_count=1,
                copied_generated_review_id=generated_review_id,
            )
            .on_conflict_do_update(
                index_elements=["session_id"],
                set_={
                    "copy_count": ReviewHandoff.copy_count + 1,
                    "last_copied_at": at,
                    "copied_at": func.coalesce(ReviewHandoff.copied_at, at),
                    "copied_generated_review_id": generated_review_id,
                    "updated_at": func.now(),
                },
            )
        )
        await self._session.execute(stmt)
        return await self._reload(session_id)

    async def record_redirect(
        self,
        *,
        session_id: uuid.UUID,
        review_collection_id: uuid.UUID,
        campaign_id: uuid.UUID,
        location_id: uuid.UUID,
        business_id: uuid.UUID,
        rating: int,
        generated_review_id: uuid.UUID,
        google_review_url: str,
        at: datetime,
    ) -> ReviewHandoff:
        stmt = (
            pg_insert(ReviewHandoff)
            .values(
                session_id=session_id,
                review_collection_id=review_collection_id,
                campaign_id=campaign_id,
                location_id=location_id,
                business_id=business_id,
                rating=rating,
                redirected_at=at,
                last_redirected_at=at,
                redirect_count=1,
                redirected_generated_review_id=generated_review_id,
                google_review_url=google_review_url,
            )
            .on_conflict_do_update(
                index_elements=["session_id"],
                set_={
                    "redirect_count": ReviewHandoff.redirect_count + 1,
                    "last_redirected_at": at,
                    "redirected_at": func.coalesce(ReviewHandoff.redirected_at, at),
                    "redirected_generated_review_id": generated_review_id,
                    # First redirect wins; never overwritten.
                    "google_review_url": func.coalesce(
                        ReviewHandoff.google_review_url, google_review_url
                    ),
                    "updated_at": func.now(),
                },
            )
        )
        await self._session.execute(stmt)
        return await self._reload(session_id)
