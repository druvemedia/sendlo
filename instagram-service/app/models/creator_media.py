"""The `instagram.creator_media` table: a synced copy of a creator's own
posts/reels/videos, kept locally so automations can reference a specific
post (Feature 3) without hitting Meta on every match, and so the dashboard
can list media without a live Graph call per page view.

Named `creator_media`, not `instagram_media` — `platform`/`platform_media_id`
are deliberately generic (not Instagram-specific column names) so a future
platform (TikTok, YouTube, ...) is an additive `platform` enum value, not a
schema change. Lives in instagram-service's schema because instagram-service
is the only service that talks to Meta today — see the architecture
audit's note on this for why a *second* platform's ownership of this table
is an open question to resolve later, not now.

No database FK to `instagram_accounts` — see `app/models/user.py` in
auth-service for why cross-entity references in this codebase are plain
UUID columns, not FKs.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import Platform
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class CreatorMedia(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One synced post/reel/video belonging to a connected account."""

    __tablename__ = "creator_media"

    platform: Mapped[Platform] = mapped_column(
        Enum(
            Platform,
            name="platform_enum",
            # Must match Base.metadata.schema — see the same note on
            # InstagramAccount.account_type.
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=Platform.INSTAGRAM,
        server_default=Platform.INSTAGRAM.value,
    )
    # The Sendlo user who owns this media — same identity every other table
    # in this codebase already keys off (see `InstagramAccount.user_id`).
    # Named `creator_id` here (not `user_id`) since this table is meant to
    # outlive any one platform-specific account model.
    creator_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    # Which connected account this media belongs to — a creator can connect
    # more than one Instagram account, so `creator_id` alone isn't enough to
    # scope "this account's posts."
    instagram_account_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), nullable=False, index=True
    )

    platform_media_id: Mapped[str] = mapped_column(String(255), nullable=False)

    caption: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Meta's raw `IMAGE`/`VIDEO`/`CAROUSEL_ALBUM` — Reels are NOT a distinct
    # `media_type`; they're identified via `media_product_type == "REELS"`
    # (confirmed against a live Meta response, not assumed — the Instagram
    # Media reference docs are ambiguous about this and easy to get wrong).
    media_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    media_product_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    media_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    thumbnail_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    permalink: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    like_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    comments_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # When media_url/thumbnail_url were last re-fetched from Meta — both are
    # temporary, expiring CDN URLs (confirmed via Meta's own docs; permalink
    # is not affected, it's a stable page link). NULL means "never
    # refreshed since sync" — see app/workers/media_url_refresh_worker.py,
    # which treats that as immediately due, so pre-existing stale rows are
    # picked up organically without a separate backfill script.
    media_url_refreshed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Meta's raw media object verbatim — same escape-hatch pattern as
    # `webhook.events.payload`: the handful of projected columns above
    # cover every current need, but future fields (e.g. `view_count`,
    # `shares_count`) shouldn't require a migration to start reading.
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")

    __table_args__ = (
        UniqueConstraint("platform", "platform_media_id", name="uq_creator_media_platform_media_id"),
        Index("ix_creator_media_account_posted_at", "instagram_account_id", "posted_at"),
    )
