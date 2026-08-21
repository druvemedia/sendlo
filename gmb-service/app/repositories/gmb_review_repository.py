"""Persistence for `GmbReview`. No Google API calls, no event publishing —
those are `review_sync_service.py`'s job. This repository's only
responsibilities are the race-safe upsert (the idempotency source of
truth), ownership-scoped reads, and the content-retention deletion sweep.
"""

import uuid
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.gmb_review import GmbReview


class GmbReviewRepository:
    """CRUD access to the `gmb.gmb_reviews` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_location_and_google_id(
        self, gmb_location_id: uuid.UUID, google_review_id: str
    ) -> GmbReview | None:
        stmt = select(GmbReview).where(
            GmbReview.gmb_location_id == gmb_location_id,
            GmbReview.google_review_id == google_review_id,
        )
        return await self._session.scalar(stmt)

    async def _get_locked(self, gmb_location_id: uuid.UUID, google_review_id: str) -> GmbReview | None:
        stmt = (
            select(GmbReview)
            .where(
                GmbReview.gmb_location_id == gmb_location_id,
                GmbReview.google_review_id == google_review_id,
            )
            .with_for_update()
        )
        return await self._session.scalar(stmt)

    def _set_fields(self, review: GmbReview, **fields) -> None:
        for key, value in fields.items():
            setattr(review, key, value)

    async def upsert_from_google(
        self,
        *,
        gmb_location_id: uuid.UUID,
        google_review_id: str,
        google_update_time: datetime,
        **fields,
    ) -> tuple[GmbReview, bool, bool]:
        """Insert-or-update one review. Returns `(review, is_new, changed)`.

        `changed` means "Google's `updateTime` differs from what we had
        stored" — the sole signal `review_sync_service.py` uses to decide
        whether to publish `gmb.review.discovered`. `is_new` is always
        `changed=True` too (a brand-new review is definitionally a change).

        Race safety: the whole upsert runs inside a SAVEPOINT
        (`begin_nested`), not the outer transaction — a location sync
        processes many reviews in one DB session/transaction, so a
        unique-constraint collision on THIS review (e.g. a concurrent
        manual + scheduled sync racing for the same location) must only
        undo this one row, not every review already upserted earlier in
        the same pass. On collision, the SAVEPOINT rolls back
        automatically and we retry as a plain update against the row the
        other transaction just committed — mirrors
        `GmbAccountRepository.upsert_by_google_user_id`'s race handling,
        adapted for the per-row (not per-batch) granularity this needs.
        """
        try:
            async with self._session.begin_nested():
                existing = await self._get_locked(gmb_location_id, google_review_id)
                is_new = existing is None
                review = existing or GmbReview(
                    gmb_location_id=gmb_location_id, google_review_id=google_review_id
                )
                if is_new:
                    self._session.add(review)
                changed = is_new or review.google_update_time != google_update_time
                self._set_fields(review, google_update_time=google_update_time, **fields)
                await self._session.flush()
        except IntegrityError:
            existing = await self.get_by_location_and_google_id(gmb_location_id, google_review_id)
            if existing is None:
                raise
            review = existing
            is_new = False
            changed = review.google_update_time != google_update_time
            self._set_fields(review, google_update_time=google_update_time, **fields)
            await self._session.flush()

        return review, is_new, changed

    async def get_owned_by_user(self, *, review_id: uuid.UUID, user_id: uuid.UUID) -> GmbReview | None:
        stmt = (
            select(GmbReview)
            .join(GmbLocation, GmbLocation.id == GmbReview.gmb_location_id)
            .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
            .where(GmbReview.id == review_id, GmbAccount.user_id == user_id)
        )
        return await self._session.scalar(stmt)

    async def list_for_location(
        self, *, gmb_location_id: uuid.UUID, offset: int, limit: int
    ) -> tuple[list[GmbReview], int]:
        filters = [GmbReview.gmb_location_id == gmb_location_id]
        total = int(
            await self._session.scalar(select(func.count()).select_from(GmbReview).where(*filters)) or 0
        )
        stmt = (
            select(GmbReview)
            .where(*filters)
            .order_by(GmbReview.google_update_time.desc())
            .offset(offset)
            .limit(limit)
        )
        items = list(await self._session.scalars(stmt))
        return items, total

    async def delete_expired_reviews(self, *, now: datetime, limit: int = 500) -> int:
        """Deletes every row past its `content_retention_expires_at` —
        the WHOLE row, not individual fields. Google's Business Profile
        API content policy defines "Content" as any data provided through
        the API with no stated exemption for identifiers, ratings, or
        status fields (see `GmbReview`'s module docstring); since nearly
        every column here is Google-provided, a partial field-null would
        leave Content in place under a different name. Called once per
        review-sync-worker pass — cheap, indexed query; `limit` caps how
        many rows one pass touches so a large backlog (e.g. after the
        worker was down for a while) doesn't turn into one giant
        transaction.

        Consequence: a review deleted this way is indistinguishable from
        one never synced at all. If Google still returns it on a later
        sync, `upsert_from_google` correctly (if perhaps surprisingly)
        reports it as `is_new=True` again — see the module docstring's
        Phase 5/6 note.
        """
        ids_stmt = (
            select(GmbReview.id)
            .where(GmbReview.content_retention_expires_at <= now)
            .limit(limit)
        )
        expired_ids = list(await self._session.scalars(ids_stmt))
        if not expired_ids:
            return 0
        await self._session.execute(delete(GmbReview).where(GmbReview.id.in_(expired_ids)))
        await self._session.flush()
        return len(expired_ids)
