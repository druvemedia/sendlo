"""The `review.private_feedback` table: the LOW-RATING (1-3 star / PRIVATE
route) completion record.

One row per session (`unique(session_id)`), created when the customer
submits their private feedback. `feedback_text` is the customer's own
words, stored verbatim (`.strip()` only) — never rewritten, summarised, or
placed on the event bus. No customer PII beyond the volunteered free text;
the session already holds `ip_hash` only.

`rating` / `campaign_id` / `location_id` / `business_id` are immutable
snapshots taken from the session at submit time (the session stays
authoritative) so the RC-6 owner dashboard can group without a join back
through `review_sessions`.

The console feedback inbox (`viewed_at`, internal status/notes) is RC-6 —
RC-3 ships the capture half only.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, SmallInteger, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class PrivateFeedback(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One private-feedback submission for one 1-3 star review session."""

    __tablename__ = "private_feedback"

    session_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("review_sessions.id", ondelete="CASCADE"),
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
    # Snapshot of the server-decided rating (1-3 on this route).
    rating: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    # The customer's own words, verbatim (leading/trailing whitespace
    # stripped, nothing else touched).
    feedback_text: Mapped[str] = mapped_column(Text, nullable=False)
    feedback_char_count: Mapped[int] = mapped_column(Integer, nullable=False)

    submitted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default="now()"
    )

    __table_args__ = (
        UniqueConstraint("session_id", name="uq_review_private_feedback_session"),
        Index("ix_review_private_feedback_business_id", "business_id"),
        Index("ix_review_private_feedback_campaign_id", "campaign_id"),
        # RC-6 analytics group-by supporting index (migration b3e7d1a52c98).
        Index("ix_review_private_feedback_campaign_submitted", "campaign_id", "submitted_at"),
    )
