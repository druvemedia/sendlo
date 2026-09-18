"""The `gmb.gmb_post_generation_attempts` table (AI-COMMON-4): one row per
AI post-generation attempt for one `GmbLocation`.

Unlike `GmbReplyGenerationAttempt` (one-per-review, append-only attempts
behind an `is_current` pointer), a post has no pre-existing domain object
to attach attempts to — generation itself is what creates a post draft.
Each row here IS one independently generated draft; there is no
"current"/regenerate-in-place concept, no attempt cap keyed to a single
entity (a business may legitimately want many different posts over time).
See `gmb_post_generation_service.py`'s module docstring.

FK to `gmb_locations.id` uses the SAME plain (no `ondelete=`) convention
`GmbBusinessContext`/`GmbAutomationSettings` already use for their own
location FK — unlike `GmbReplyGenerationAttempt.gmb_review_id`, whose
CASCADE was driven specifically by `GmbReview`'s Google-content-retention
policy, which has no analogue for locations (locations are not purged on
a retention schedule).

`input_snapshot` is REDACTED — structure/counts only, never the verbatim
owner-supplied topic/details/offer/event text (same discipline as
`GmbReplyGenerationAttempt.input_snapshot`).
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import GmbPostGenerationStatus, GmbPostType
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class GmbPostGenerationAttempt(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One independently generated Google Business Profile post draft."""

    __tablename__ = "gmb_post_generation_attempts"

    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{Base.metadata.schema}.gmb_locations.id"), nullable=False, index=True
    )

    post_type: Mapped[GmbPostType] = mapped_column(
        Enum(
            GmbPostType,
            name="gmb_post_type_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
    )
    status: Mapped[GmbPostGenerationStatus] = mapped_column(
        Enum(
            GmbPostGenerationStatus,
            name="gmb_post_generation_status_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
    )
    # Plain string ops taxonomy (mirrors GmbReplyGenerationAttempt.error_kind).
    error_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)

    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    body_char_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cta_text: Mapped[str | None] = mapped_column(String(255), nullable=True)

    provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)

    input_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    input_snapshot: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    succeeded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index(
            "ix_gmb_gmb_post_generation_attempts_location_created",
            "gmb_location_id",
            "created_at",
        ),
    )
