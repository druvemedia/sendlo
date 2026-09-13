"""The `review.review_collections` table: the HIGH-RATING (4-5 star /
GOOGLE route) completion record.

One row per session (`unique(session_id)`), created when the customer
completes the GOOGLE-route terminal step after finishing the RC-2
questionnaire. `customer_words` is OPTIONAL — the structured questionnaire
answers already ground the AI review — and when present is the customer's
original, customer-authored source content: stored verbatim (`.strip()`
only), never rewritten, summarised, embellished, keyword-stuffed, inferred,
or fabricated, and never placed on the event bus. `None` means the
customer supplied no free text, not an empty string.

The selected services and questionnaire answers are NOT duplicated here —
they are already immutably pinned on `session_selected_services` /
`session_answers` (RC-2, version-pinned). RC-4 will read
`customer_words` together with those pinned structures.

Deliberately carries NO `generated_text` / `edited_text` / provider /
model / token / Google-submission / AI-status columns — RC-4's generated
review text lands in a separate table.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, SmallInteger, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class ReviewCollection(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One collected customer review (their own words) for one 4-5 star
    session."""

    __tablename__ = "review_collections"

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
    # Snapshot of the server-decided rating (4-5 on this route).
    rating: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    # The customer's own words, verbatim (leading/trailing whitespace
    # stripped, nothing else touched). Optional — `None` if the customer
    # left this blank, never an empty string.
    customer_words: Mapped[str | None] = mapped_column(Text, nullable=True)
    customer_words_char_count: Mapped[int] = mapped_column(Integer, nullable=False)

    submitted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default="now()"
    )

    __table_args__ = (
        UniqueConstraint("session_id", name="uq_review_review_collections_session"),
        Index("ix_review_review_collections_business_id", "business_id"),
        Index("ix_review_review_collections_campaign_id", "campaign_id"),
        # RC-6 analytics group-by supporting index (migration b3e7d1a52c98).
        Index("ix_review_collections_campaign_submitted", "campaign_id", "submitted_at"),
    )
