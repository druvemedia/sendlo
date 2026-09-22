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

GMB-9H adds `reply` — a summary of the review's CURRENT reply attempt,
attached to BOTH `GET /gmb/locations/{id}/reviews` (batched — see
`ReviewQueryService.list_for_location` / `GmbReplyGenerationAttemptRepository
.get_current_by_review_ids`, never one query per row) and
`GET /gmb/reviews/{id}` (a single unbatched lookup, since there is only
ever one review). Both read the exact same `is_current` attempt
`GET /gmb/reviews/{id}/reply` (`GmbReplyStatusResponse.reply`) already
exposes in full — `reply` here is a SUMMARY of that same row (a subset of
`GmbReplyResponse`'s own fields), never a second, competing computation
of "what is the current reply state." `null` means no attempt has ever
been generated for this review yet, mirroring that endpoint's own
`status: "none"` case.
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


class GmbReviewReplySummary(BaseModel):
    """GMB-9H: a summary of the review's CURRENT reply attempt — the exact
    same `is_current` row and the exact same field semantics as
    `GmbReplyResponse` (see that schema's own docstring for each field's
    full meaning); this is a narrower SUBSET of it, not a redefinition.
    Deliberately excludes `reply_text`/`approved_text` (attempt content,
    not workflow state — keeps every list response bounded regardless of
    how many rows it returns) and `attempt`/`provider`/`model`/
    `created_at`/`edited_at`/`approved_at` (available in full via
    `GET /gmb/reviews/{id}/reply` for a review the owner actually opens).
    """

    workflow_status: str | None
    origin: str | None
    approved_by: str | None
    published_text: str | None
    published_at: datetime | None
    publish_error: str | None
    hold_reason: str | None

    model_config = {"from_attributes": True}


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
    # GMB-9H: see this module's own docstring. NOT populated by a bare
    # `GmbReviewResponse.model_validate(review)` (a `GmbReview` ORM object
    # has no `reply` attribute) — always set explicitly by the router
    # after validation, same convention `AutomationSettingsResponse
    # .automation_consent` already established for an analogous
    # "assembled from a second query, not a relationship" field.
    reply: GmbReviewReplySummary | None = None

    model_config = {"from_attributes": True}

    @model_validator(mode="after")
    def _hide_anonymous_reviewer_photo(self) -> "GmbReviewResponse":
        if self.reviewer_anonymous is True:
            self.reviewer_profile_photo_url = None
        return self
