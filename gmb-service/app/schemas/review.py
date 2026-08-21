"""Response schema for `/gmb/locations/{id}/reviews` and `/gmb/reviews/{id}`.

Deliberately excludes internal-only fields: `google_review_resource`
(internal Google API addressing detail, not user-facing) and
`google_policy_violation` (raw internal sub-object, inert until Phase 6).

No `content_purged_at`/expiry field: per the Google Business Profile API
content-retention compliance review, an expired review's ENTIRE row is
deleted (see `GmbReviewRepository.delete_expired_reviews`), not partially
nulled — so `GET /gmb/reviews/{id}` for an expired review simply 404s like
any other nonexistent review, rather than returning a still-existing but
emptied-out row.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel


class GmbReviewResponse(BaseModel):
    id: UUID
    gmb_location_id: UUID
    google_review_id: str
    reviewer_display_name: str | None
    reviewer_anonymous: bool | None
    star_rating: int | None
    comment: str | None
    google_create_time: datetime
    google_update_time: datetime
    google_reply_comment: str | None
    google_reply_state: str | None
    google_review_reply_url: str | None
    reply_state: str
    last_synced_at: datetime

    model_config = {"from_attributes": True}
