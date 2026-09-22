"""Read-path business logic for synchronized reviews — ownership-checked
queries only. Never calls Google, never writes review content; that's
`review_sync_service.py`'s job. Also backs the manual sync trigger
(`POST /gmb/locations/{id}/sync`), which only marks a location due for the
review-sync-worker's next pass rather than performing any Google call
inline in the HTTP request — see `GmbLocationRepository.mark_queued`.

GMB-9H: `list_for_location`/`get` also return each review's CURRENT reply
attempt (or `None`) alongside the review itself — the exact same
`is_current` row `GmbReplyGenerationService.get_status` already exposes in
full via `GET /gmb/reviews/{id}/reply`; this service computes no new
definition of "current," it only ATTACHES the existing one. `list_for_location`
uses `GmbReplyGenerationAttemptRepository.get_current_by_review_ids` — ONE
batched query for the whole page, never one query per review (see that
method's own docstring). `get` uses the existing single-review `get_current`
(there is only one review, so no batching question arises).
"""

import uuid

from app.models.gmb_location import GmbLocation
from app.models.gmb_reply_generation_attempt import GmbReplyGenerationAttempt
from app.models.gmb_review import GmbReview
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_reply_generation_attempt_repository import (
    GmbReplyGenerationAttemptRepository,
)
from app.repositories.gmb_review_repository import GmbReviewRepository
from sendlo_shared.exceptions import ConflictException, NotFoundException
from sendlo_shared.utils import utcnow


class ReviewQueryService:
    def __init__(
        self,
        *,
        location_repo: GmbLocationRepository,
        review_repo: GmbReviewRepository,
        account_repo: GmbAccountRepository,
        attempt_repo: GmbReplyGenerationAttemptRepository,
    ) -> None:
        self._locations = location_repo
        self._reviews = review_repo
        self._accounts = account_repo
        self._attempts = attempt_repo

    async def list_for_location(
        self, *, user_id: uuid.UUID, location_id: uuid.UUID, offset: int, limit: int
    ) -> tuple[list[GmbReview], int, dict[uuid.UUID, GmbReplyGenerationAttempt]]:
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id)
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        reviews, total = await self._reviews.list_for_location(
            gmb_location_id=location_id, offset=offset, limit=limit, now=utcnow()
        )
        # GMB-9H: ONE batched query for the whole page — never one
        # `get_current` call per review (see the repository method's own
        # N+1 note). An empty page short-circuits to `{}` inside the
        # repository method itself without issuing a query at all.
        current_attempts = await self._attempts.get_current_by_review_ids([r.id for r in reviews])
        return reviews, total, current_attempts

    async def get(
        self, *, user_id: uuid.UUID, review_id: uuid.UUID
    ) -> tuple[GmbReview, GmbReplyGenerationAttempt | None]:
        review = await self._reviews.get_owned_by_user(review_id=review_id, user_id=user_id, now=utcnow())
        if review is None:
            raise NotFoundException("Review not found")
        current_attempt = await self._attempts.get_current(review.id)
        return review, current_attempt

    async def request_sync(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> GmbLocation:
        """GMB-HARDEN-I1 Phase 2: before queueing, the location must actually be runnable by the
        review-sync-worker — the SAME three gates `GmbLocationRepository.get_due_for_review_sync`
        already selects on (see that method's own docstring: enabled + a connected account +
        `google_location_resource` present; deliberately NOT `is_verified` — reading reviews has
        never required verification, and this phase does not add that gate). A location that fails
        any of them is refused outright with a 409, never silently queued into a `PENDING` that the
        worker would then never pick up and could never leave.

        `now=` on the location lookup (not present before this phase): applies the same
        opportunistic Content-expiry every other GMB-2 read path applies, so the
        `google_location_resource is not None` check below reflects the CURRENT truth even for a
        location whose Content just expired but hasn't been swept yet — without it, this check could
        pass on a resource identifier that is about to be cleared, exactly the stale-read gap
        `get_due_for_review_sync`'s own belt-and-suspenders filter exists to close on the worker side.
        """
        now = utcnow()
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id, now=now)
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        if not location.enabled:
            raise ConflictException("This location can't be synced right now")
        account = await self._accounts.get_by_id(location.gmb_account_id)
        if account is None or not account.connected:
            raise ConflictException("This location can't be synced right now")
        if location.google_location_resource is None:
            raise ConflictException("This location can't be synced right now")
        await self._locations.mark_queued(location)
        return location
