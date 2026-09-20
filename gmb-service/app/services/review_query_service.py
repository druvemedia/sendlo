"""Read-path business logic for synchronized reviews — ownership-checked
queries only. Never calls Google, never writes review content; that's
`review_sync_service.py`'s job. Also backs the manual sync trigger
(`POST /gmb/locations/{id}/sync`), which only marks a location due for the
review-sync-worker's next pass rather than performing any Google call
inline in the HTTP request — see `GmbLocationRepository.mark_due_now`.
"""

import uuid

from app.models.gmb_location import GmbLocation
from app.models.gmb_review import GmbReview
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_review_repository import GmbReviewRepository
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.utils import utcnow


class ReviewQueryService:
    def __init__(self, *, location_repo: GmbLocationRepository, review_repo: GmbReviewRepository) -> None:
        self._locations = location_repo
        self._reviews = review_repo

    async def list_for_location(
        self, *, user_id: uuid.UUID, location_id: uuid.UUID, offset: int, limit: int
    ) -> tuple[list[GmbReview], int]:
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id)
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        return await self._reviews.list_for_location(
            gmb_location_id=location_id, offset=offset, limit=limit, now=utcnow()
        )

    async def get(self, *, user_id: uuid.UUID, review_id: uuid.UUID) -> GmbReview:
        review = await self._reviews.get_owned_by_user(review_id=review_id, user_id=user_id, now=utcnow())
        if review is None:
            raise NotFoundException("Review not found")
        return review

    async def request_sync(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> GmbLocation:
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id)
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        await self._locations.mark_due_now(location)
        return location
