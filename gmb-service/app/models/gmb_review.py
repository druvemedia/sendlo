"""The `gmb.gmb_reviews` table: a synchronized Google Business Profile
review (Phase 2 — read-only synchronization; no AI generation, no reply
publishing yet, see `app/services/review_sync_service.py`).

While the row exists, it's anchored by `UNIQUE(gmb_location_id,
google_review_id)` — the duplicate-prevention mechanism this phase relies
on; a review is never inserted twice, only ever upserted (see
`app/repositories/gmb_review_repository.py`).

--- Google Business Profile API content-retention policy ---
Google's Business Profile APIs policy (developers.google.com/my-business/
content/policies) defines "Content" as "any content provided through the
Business Profile APIs," caps storage at "no more than 30 calendar days,"
and states it "cannot be manipulated or aggregated in any way." Neither
that page, the Terms of Service page, nor the FAQ carves out ANY
exemption for identifiers, ratings, timestamps, or status fields — the
definition is deliberately broad and unqualified.

A compliance review (see docs/GMB_REVIEW_AUTOMATION_ARCHITECTURE.md's
Phase 2 addendum) concluded the earlier design was too permissive: it had
treated `google_review_id`, `star_rating`, and the various Google
timestamp/status fields as indefinitely-retainable "operational
metadata." That reasoning does not survive a literal reading of the
policy — every one of those values is verbatim (or lightly parsed)
"content provided through" the API, so every one of them IS Content.

Every column below EXCEPT `id`, `gmb_location_id`, `reply_state`,
`last_synced_at`, `content_retention_expires_at`, `created_at`, and
`updated_at` (values this codebase generates itself — never returned by
Google) is therefore Content, and the ENTIRE ROW is deleted once
`content_retention_expires_at` passes (see
`GmbReviewRepository.delete_expired_reviews`) — not a partial field-null,
because purging only the review text while keeping Google's own
review/location identifiers indefinitely would still violate the policy.

Consequence, stated plainly: a location that goes unsynced for more than
the retention window (disabled, disconnected, or otherwise stale) loses
its local review history entirely. The next sync treats every review
Google still returns as newly discovered again (`is_new=True`,
`gmb.review.discovered` republished) — a deliberate, policy-driven
trade-off, not a bug. This has no adverse effect in Phase 2 (there is no
reply/business state yet to lose); it becomes a real design question for
Phase 5/6 once `reply_state` can mean something more than "DISCOVERED"
(e.g. "already replied") — flagged for that phase's planning, not solved
here.
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, SmallInteger, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class GmbReview(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A Google review synchronized for one `GmbLocation`."""

    __tablename__ = "gmb_reviews"

    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{Base.metadata.schema}.gmb_locations.id"), nullable=False, index=True
    )

    # --- Content (Google-provided; the ENTIRE row is deleted at
    # `content_retention_expires_at`, not field-by-field — see module
    # docstring for why). Google's short `reviewId` and the full `name`
    # resource ("accounts/*/locations/*/reviews/*") — see
    # `GoogleBusinessProfileClient.list_reviews_page`.
    google_review_id: Mapped[str] = mapped_column(String(255), nullable=False)
    google_review_resource: Mapped[str] = mapped_column(String(512), nullable=False)

    reviewer_display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reviewer_profile_photo_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    reviewer_anonymous: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 1-5, parsed from Google's ONE..FIVE `starRating` enum (STAR_RATING_UNSPECIFIED -> None).
    star_rating: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    google_create_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # THE field new/changed detection is anchored on — see review_sync_service.py.
    # Still Content per the policy's plain text; while it's used for
    # duplicate/update detection during the retention window, nothing
    # exempts it from deletion once that window passes.
    google_update_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    google_reply_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    google_reply_update_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Plain string, not a native Postgres enum: this is GOOGLE's enum
    # (REVIEW_REPLY_STATE_UNSPECIFIED/PENDING/REJECTED/APPROVED per the
    # 2026-04-01 API update), which can gain new values on Google's own
    # schedule — a native enum here would need a migration every time
    # Google adds one. Contrast with `GmbLocation.review_sync_status`,
    # which IS a native enum because Sendlo fully controls that set.
    google_reply_state: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Raw sub-object as Google returns it (only populated when
    # google_reply_state == "REJECTED") — stored opaquely rather than
    # modeled field-by-field since this project has not verified Google's
    # exact PolicyViolation enum values, and Phase 2 does no reply
    # publishing so this is inert until Phase 6.
    google_policy_violation: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    google_review_reply_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    # GMB-9A: the review's media (photos/videos) as Google's v4
    # `reviewMediaItems[]` reports them, already normalized by
    # `google_client.parse_review_media_items` into
    # `{"type": "IMAGE"|"VIDEO", "thumbnail_url", "video_url", "label"}`
    # dicts (see that function for the mapping and the defensive bounds).
    # This is Google-provided Content like every other column above: it
    # lives on the review row itself, so it is deleted with the row at
    # `content_retention_expires_at` — there is deliberately no second
    # retention clock and no child table that could outlive the review.
    # Every sync overwrites it (Google returns none -> `[]`), so media a
    # reviewer removes disappears on the next sync. Only URLs are kept,
    # never media bytes; Google documents no URL lifetime.
    review_media_items: Mapped[list[dict]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )

    # --- Not Content — generated by this codebase, never returned by Google ---
    # Sendlo's own lifecycle — plain string (not a native enum) because,
    # per the approved architecture, this set grows substantially across
    # Phases 3-6 (GENERATING, VALIDATING, PUBLISHED, FLAGGED_OWNER, ...);
    # a native Postgres enum would need an `ALTER TYPE ... ADD VALUE`
    # migration for every future phase that adds a state. Phase 2 only
    # ever writes "DISCOVERED". Lost when the row is deleted at content
    # expiry — see module docstring's Phase 5/6 note.
    reply_state: Mapped[str] = mapped_column(String(32), default="DISCOVERED", server_default="DISCOVERED")

    last_synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Set to `last_synced_at + GMB_REVIEW_CONTENT_RETENTION_DAYS` on every
    # sync (the clock restarts each time fresh content is re-fetched from
    # Google) — drives `delete_expired_reviews`'s sweep query.
    content_retention_expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )

    __table_args__ = (
        Index(
            "ix_gmb_reviews_location_google_id",
            "gmb_location_id",
            "google_review_id",
            unique=True,
        ),
    )
