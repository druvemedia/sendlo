"""AI-1: `review.questionnaire_generation_attempts` — append-only history
of every real-provider questionnaire draft generation, success or failure.

RC-2-AI persisted a DRAFT `question_set_versions` row ONLY on success, and
that table is immutable/versioned — it can never become an attempt log.
Once a real LLM is wired, questionnaire generation can genuinely fail, and
that has to be diagnosable. This table records each attempt without
touching `question_set_versions` semantics.

Successful attempts still populate `question_set_versions.generation_*` as
before AND get a row here linking to the created version. Failed attempts
get a row here and NOTHING else. Never stores API keys, raw provider
payloads, full prompts, or customer PII — only counts / ids / hashes /
classifications.
"""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class QuestionnaireGenerationAttempt(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One questionnaire draft generation attempt (append-only).

    RC-8 adds `niche_id` alongside `service_id`, exactly one of which is
    set per row (`ck_review_qga_exactly_one_scope`) — the same scope split
    `QuestionSet` itself uses for the legacy per-service vs. RC-8 combined
    (niche-level) questionnaire generation paths.
    """

    __tablename__ = "questionnaire_generation_attempts"

    # NULL business_id = the GLOBAL catalog template generation (admin scope).
    business_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("businesses.id", ondelete="CASCADE"),
        nullable=True,
    )
    # Legacy per-service scope. Nullable since RC-8: a niche-scoped
    # (combined questionnaire) attempt leaves this NULL instead.
    service_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("services.id", ondelete="CASCADE"), nullable=True
    )
    # RC-8 combined-questionnaire scope.
    niche_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("niches.id", ondelete="CASCADE"), nullable=True
    )
    # Set only on SUCCESS — the DRAFT version this attempt produced.
    question_set_version_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("question_set_versions.id", ondelete="SET NULL"),
        nullable=True,
    )

    # "SUCCEEDED" | "FAILED" — plain string, same rationale as `error_kind`.
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    # The winning provider/model on success; the last-tried on failure;
    # NULL if it failed before any provider call (e.g. NO_PROVIDER).
    provider: Mapped[str | None] = mapped_column(String(16), nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # A normalized `AIErrorKind` value on failure; NULL on success.
    error_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # How many providers the router tried.
    provider_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    input_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Who triggered it — FK-free, same cross-schema convention as everywhere.
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    actor_admin_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    finished_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default="now()"
    )

    __table_args__ = (
        CheckConstraint(
            "(service_id IS NOT NULL AND niche_id IS NULL) OR "
            "(service_id IS NULL AND niche_id IS NOT NULL)",
            name="ck_review_qga_exactly_one_scope",
        ),
        Index("ix_review_qga_service_id", "service_id"),
        Index("ix_review_qga_niche_id", "niche_id"),
        Index("ix_review_qga_business_id", "business_id"),
        Index("ix_review_qga_status_created", "status", "created_at"),
    )
