"""The `review.generated_reviews` table: one row per AI-review generation
*attempt* for a GOOGLE / 4-5 star session (RC-4).

Append-only and immutable. A regeneration is a NEW row, never an update of
a prior one. `is_current` (partial-unique per session) points at the
latest `SUCCEEDED` attempt — the review RC-5 will offer for copy.

Three distinct text fields, never collapsed:
  - `review_collections.customer_words` — the RC-3 source, read-only here.
  - `generated_reviews.generated_text` — AI output, verbatim, immutable.
  - `generated_reviews.edited_text` — the customer's explicit edit of
    *this* attempt (nullable until edited).

NO generated-vs-customer conflation, NO Google-submission columns, NO
provider SDK types. `input_snapshot` is deliberately REDACTED — structure,
counts, hashes and version ids only, never the verbatim customer words or
answer text (those already live, immutably, in `review_collections` /
`session_answers`).

A `FAILED` row records `error_kind` and no text; it never becomes
`is_current` and never touches the session or the RC-3 record.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import GeneratedReviewStatus
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class GeneratedReview(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One AI-review generation attempt for one review session."""

    __tablename__ = "generated_reviews"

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

    # 1, 2, 3 … monotonic per session; counts SUCCEEDED and FAILED alike.
    attempt: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[GeneratedReviewStatus] = mapped_column(
        Enum(
            GeneratedReviewStatus,
            name="generated_review_status_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
    )
    # Set only when status == FAILED. Plain string (ops taxonomy, no enum).
    error_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Exactly one true row per session (partial-unique). Only SUCCEEDED rows
    # are ever current.
    is_current: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )

    # AI output — verbatim (`.strip()` only), immutable. NULL when FAILED.
    generated_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    generated_text_char_count: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # The customer's explicit edit of THIS attempt. NULL until edited.
    edited_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    edited_text_char_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Provenance / reproducibility (all NULL for a row that never reached
    # the provider, e.g. a pre-flight failure — but RC-4 only writes rows
    # for real attempts, so provider/model are set on both SUCCEEDED and
    # provider-side FAILED rows where available).
    provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    input_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # REDACTED — see module docstring. No verbatim customer words / answers.
    input_snapshot: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    # Server-derived audit trail of what fed the generation.
    question_set_version_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(PG_UUID(as_uuid=True)), nullable=False
    )
    service_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(PG_UUID(as_uuid=True)), nullable=False
    )

    succeeded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("session_id", "attempt", name="uq_review_generated_reviews_session_attempt"),
        Index(
            "uq_review_generated_reviews_current",
            "session_id",
            unique=True,
            postgresql_where=is_current,
        ),
        Index("ix_review_generated_reviews_session_id", "session_id"),
        Index("ix_review_generated_reviews_review_collection_id", "review_collection_id"),
        Index("ix_review_generated_reviews_business_id", "business_id"),
        # RC-6 analytics group-by supporting index (migration b3e7d1a52c98).
        Index("ix_review_generated_reviews_campaign_created", "campaign_id", "created_at"),
    )
