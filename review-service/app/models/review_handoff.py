"""The `review.review_handoffs` table: one row per session recording that
the customer copied their finished review and/or was handed the business's
Google review link (RC-5).

**Sendlo never submits the review to Google.** This table only tracks that
a copy / redirect *happened* — it holds counts, first/last timestamps, the
`generated_reviews.id` that was current at the time, and a snapshot of the
URL the customer was actually sent to. It holds **no review text** (that
lives immutably on `generated_reviews`).

Exactly one row per session (`unique(session_id)`), created lazily on the
first copy or first redirect and updated by an atomic
`INSERT … ON CONFLICT (session_id) DO UPDATE` so concurrent calls never
lose a counter increment. `copied_at` / `redirected_at` / `google_review_url`
are set once and never overwritten.

No new `SessionState`; RC-5 never writes `review_sessions`.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class ReviewHandoff(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One copy/redirect handoff record for one review session."""

    __tablename__ = "review_handoffs"

    session_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("review_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    review_collection_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("review_collections.id", ondelete="CASCADE"),
        nullable=False,
    )
    # Same-schema snapshots for cheap drill-down (RC-6). Not cross-schema.
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("locations.id", ondelete="CASCADE"), nullable=False
    )
    business_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False
    )
    rating: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    # --- copy ---
    copied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_copied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    copy_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # The generated_reviews.id that was `is_current` at the most recent copy.
    # Plain UUID, no FK — the attempt row may later hard-delete with its
    # session.
    copied_generated_review_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )

    # --- redirect ---
    redirected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_redirected_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    redirect_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    redirected_generated_review_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )
    # Snapshot of the URL the customer was actually sent to (first redirect
    # wins; immutable thereafter). Business config, not PII.
    google_review_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)

    __table_args__ = (
        UniqueConstraint("session_id", name="uq_review_review_handoffs_session"),
        Index("ix_review_review_handoffs_business_id", "business_id"),
        Index("ix_review_review_handoffs_campaign_id", "campaign_id"),
        # RC-6 analytics group-by supporting index (migration b3e7d1a52c98).
        Index("ix_review_handoffs_campaign_created", "campaign_id", "created_at"),
    )
