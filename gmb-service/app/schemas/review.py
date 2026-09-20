"""Response schema for `/gmb/locations/{id}/reviews` and `/gmb/reviews/{id}`.

Deliberately excludes internal-only fields: `google_review_resource`
(internal Google API addressing detail, not user-facing) and
`google_policy_violation` (raw internal sub-object, inert until Phase 6).

GMB-9A adds `reviewer_profile_photo_url` and `media[]` (both Google-provided
Content, deleted with the review row at retention expiry — see
`GmbReview.review_media_items`). Neither exposes a raw Google response body
or any internal Google resource identifier.

No `content_purged_at`/expiry field: per the Google Business Profile API
content-retention compliance review, an expired review's ENTIRE row is
deleted (see `GmbReviewRepository.delete_expired_reviews`), not partially
nulled — so `GET /gmb/reviews/{id}` for an expired review simply 404s like
any other nonexistent review, rather than returning a still-existing but
emptied-out row.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AliasChoices, BaseModel, Field, model_validator


class GmbReviewMediaItem(BaseModel):
    """GMB-9A: one photo/video attached to a review by its author.

    Only what Google's v4 `reviewMediaItems[]` documents — no media id,
    format or attribution exists to expose. `type` is `VIDEO` iff Google
    supplied a `videoUrl`. `thumbnail_url` is the photo itself for an IMAGE,
    or the poster frame for a VIDEO. These are Google-hosted URLs of
    undocumented lifetime: clients must tolerate them failing to load.
    """

    type: Literal["IMAGE", "VIDEO"]
    thumbnail_url: str
    video_url: str | None = None
    label: str | None = None


class GmbReviewResponse(BaseModel):
    id: UUID
    gmb_location_id: UUID
    google_review_id: str
    reviewer_display_name: str | None
    # GMB-9A: null for anonymous reviewers (also enforced by the validator
    # below) and whenever Google supplied none.
    reviewer_profile_photo_url: str | None = None
    reviewer_anonymous: bool | None
    star_rating: int | None
    comment: str | None
    google_create_time: datetime
    google_update_time: datetime
    google_reply_comment: str | None
    google_reply_state: str | None
    google_review_reply_url: str | None
    # GMB-9A: read from `GmbReview.review_media_items`; always a list (`[]`
    # when the review has no media).
    media: list[GmbReviewMediaItem] = Field(
        default_factory=list, validation_alias=AliasChoices("media", "review_media_items")
    )
    reply_state: str
    last_synced_at: datetime

    model_config = {"from_attributes": True}

    @model_validator(mode="after")
    def _hide_anonymous_reviewer_photo(self) -> "GmbReviewResponse":
        if self.reviewer_anonymous is True:
            self.reviewer_profile_photo_url = None
        return self
