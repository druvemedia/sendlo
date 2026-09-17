"""`review.question_sets` + `review.question_set_versions`.

`QuestionSet` is the *identity* of a questionnaire, scoped to exactly one
of two levels (enforced by `ck_review_qs_exactly_one_scope`):

  - `service_id` set, `niche_id` NULL — the RC-2 per-service set. Every
    selected service used to pin its own version of one of these, which is
    how the questionnaire used to multiply with the number of selected
    services.
  - `niche_id` set, `service_id` NULL — the RC-8 **combined** questionnaire
    for an entire niche. One version of this is pinned once per session
    regardless of how many services were selected; the selections
    themselves still flow to AI as context (see `QuestionnaireService`).

Both levels share the same `business_id` override convention:

  - `business_id IS NULL` — the global catalog template (admin/bulk-upsert
    authored). Every business in the niche falls back to this.
  - `business_id = X` — a per-business override, typically AI-generated
    from that business's context. Resolved ahead of the global one for
    that business's sessions.

`QuestionSetVersion` is an immutable snapshot: editing a published
questionnaire means creating a new version and publishing it, never
mutating rows a live session may already be pinned to. Exactly one
`PUBLISHED` version exists per set (partial-unique index). RC-2 AI adds
`generated_by` + generation metadata so an AI-authored version is
auditable and reproducible.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    and_,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import QuestionSetGeneratedBy, QuestionSetVersionStatus
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class QuestionSet(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """The questionnaire identity for one `Service` (legacy, RC-2) or one
    `Niche` (combined, RC-8) — global (`business_id` NULL) or a
    per-business override."""

    __tablename__ = "question_sets"

    # Legacy per-service scope. Nullable since RC-8: a niche-scoped set
    # leaves this NULL instead.
    service_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("services.id", ondelete="CASCADE"), nullable=True
    )
    # RC-8 combined-questionnaire scope. Exactly one of service_id/niche_id
    # is set on any row (ck_review_qs_exactly_one_scope).
    niche_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("niches.id", ondelete="CASCADE"), nullable=True
    )
    # NULL = global template; set = a per-business override (RC-2 AI).
    business_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("businesses.id", ondelete="CASCADE"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        CheckConstraint(
            "(service_id IS NOT NULL AND niche_id IS NULL) OR "
            "(service_id IS NULL AND niche_id IS NOT NULL)",
            name="ck_review_qs_exactly_one_scope",
        ),
        # One global set per service, and one override per (service, business).
        Index(
            "uq_review_qs_global_per_service",
            "service_id",
            unique=True,
            postgresql_where=business_id.is_(None),
        ),
        Index(
            "uq_review_qs_business_per_service",
            "service_id",
            "business_id",
            unique=True,
            postgresql_where=business_id.isnot(None),
        ),
        # Same pair, one level up: one global combined set per niche, and
        # one per-business combined override per niche.
        Index(
            "uq_review_qs_global_per_niche",
            "niche_id",
            unique=True,
            postgresql_where=and_(business_id.is_(None), niche_id.isnot(None)),
        ),
        Index(
            "uq_review_qs_business_per_niche",
            "niche_id",
            "business_id",
            unique=True,
            postgresql_where=and_(niche_id.isnot(None), business_id.isnot(None)),
        ),
        Index("ix_review_qs_business_id", "business_id"),
        Index("ix_review_qs_niche_id", "niche_id"),
    )


class QuestionSetVersion(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One immutable version of a `QuestionSet`."""

    __tablename__ = "question_set_versions"

    question_set_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("question_sets.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[QuestionSetVersionStatus] = mapped_column(
        Enum(
            QuestionSetVersionStatus,
            name="question_set_version_status_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=QuestionSetVersionStatus.DRAFT,
        server_default=QuestionSetVersionStatus.DRAFT.value,
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # --- RC-2 AI: authoring provenance / reproducibility (all NULL for
    # MANUAL versions except `generated_by`, which server-defaults MANUAL) ---
    generated_by: Mapped[QuestionSetGeneratedBy] = mapped_column(
        Enum(
            QuestionSetGeneratedBy,
            name="question_set_generated_by_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=QuestionSetGeneratedBy.MANUAL,
        server_default=QuestionSetGeneratedBy.MANUAL.value,
    )
    generation_provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    generation_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    generation_input_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    generation_input_snapshot: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    generation_prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    generation_completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # No FK — `auth.users` id / admin-service admin id, same FK-free
    # cross-schema convention as every other actor id in this schema.
    generated_by_user_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    generated_by_admin_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The version this draft was generated against (for diffing). Plain
    # UUID, no self-FK — it may point at an ARCHIVED row that later hard-
    # deletes with its question set.
    source_version_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("question_set_id", "version", name="uq_review_qsv_set_version"),
        Index(
            "uq_review_qsv_one_published_per_set",
            "question_set_id",
            unique=True,
            postgresql_where=(status == QuestionSetVersionStatus.PUBLISHED.value),
        ),
        Index("ix_review_qsv_question_set_id", "question_set_id"),
    )
