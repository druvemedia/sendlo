"""The `review.business_context_versions` table: the AI-generation context
for one business, versioned, with an owner layer and a super-admin layer
that coexist independently.

GMB-independent by design — the manually-maintained / admin-authoritative
*pattern* is borrowed from `gmb-service`'s `gmb_business_context`, but none
of its Google coupling (OAuth, location resources) is. AI must never write
to this table; RC-4's generator reads it, it does not mutate it.

Versioning model:
  - One row per (business_id, source, version). `version` is monotonic per
    (business_id, source).
  - Exactly one row per (business_id, source) has `is_active = true` — the
    "current/active version pointer". Enforced by a partial unique index.
  - Editing = insert a new version + flip the active pointer. History is
    never mutated, so a bad edit is one `activate` call away from undo.
"""

import uuid

from sqlalchemy import ARRAY, Boolean, Enum, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import ContextSource
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class BusinessContextVersion(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One immutable version of one context layer for one business."""

    __tablename__ = "business_context_versions"

    business_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("businesses.id", ondelete="CASCADE"),
        nullable=False,
    )

    source: Mapped[ContextSource] = mapped_column(
        Enum(
            ContextSource,
            name="context_source_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    # --- Context content (all optional; the generator tolerates a sparse
    # context and simply has less to work with) ---
    brand_tone: Mapped[str | None] = mapped_column(String(255), nullable=True)
    language: Mapped[str] = mapped_column(String(16), nullable=False, default="en", server_default="en")
    preferred_terminology: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    services: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    products: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    areas_served: Mapped[list[str] | None] = mapped_column(ARRAY(String(255)), nullable=True)
    emphasize: Mapped[list[str] | None] = mapped_column(ARRAY(String(255)), nullable=True)
    avoid: Mapped[list[str] | None] = mapped_column(ARRAY(String(255)), nullable=True)
    seo_keywords: Mapped[list[str] | None] = mapped_column(ARRAY(String(255)), nullable=True)
    review_writing_preferences: Mapped[str | None] = mapped_column(Text, nullable=True)
    additional_instructions: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Provenance. No DB FK — `created_by_user_id` is an `auth.users` id,
    # `created_by_admin_id` is an admin-service admin id (not necessarily a
    # UUID), same FK-free cross-schema convention as everywhere else.
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    created_by_admin_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "business_id", "source", "version", name="uq_bcv_business_source_version"
        ),
        Index(
            "uq_bcv_active_per_source",
            "business_id",
            "source",
            unique=True,
            postgresql_where=is_active,
        ),
        Index("ix_review_bcv_business_id", "business_id"),
    )
