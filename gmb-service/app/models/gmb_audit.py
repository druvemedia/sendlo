"""GMB-AUDIT-1: the `gmb.gmb_audits` table — one Google Business Profile audit
run for one location, which is also its own work-queue row (the worker claims
QUEUED rows with a conditional UPDATE, same pattern as `gmb_post_schedules`).

--- RETENTION BOUNDARY (Google Business Profile API Content policy) ---
Business Profile API Content may be stored for no more than 30 days (see
`GmbLocation`'s module docstring). This row is split into two tiers:

EVIDENCE TIER — Google-derived, expires at `evidence_expires_at`
(earliest Google fetch of this run + GMB_AUDIT_EVIDENCE_RETENTION_DAYS,
max 30). The retention sweep sets these columns to NULL:
  - `evidence`     per-finding values read from Google (counts, dates,
                   field values, review excerpts, keywords) and the
                   human-readable detail line built from them;
  - `ai_analysis`  the AI (or template) narrative — it quotes those values.

RESULT TIER — Sendlo-generated, kept until `result_expires_at`
(completion + GMB_AUDIT_RESULT_RETENTION_DAYS, default 30), then the whole
row is deleted:
  - `findings`     per check: id, check_id, rule_version, outcome, severity,
                   domain, catalogue title/recommendation (fixed Sendlo text,
                   no Google values), confidence, source, sendlo_action;
  - scores, coverage, confidence, risk gate, source statuses, versions,
    lifecycle/claim bookkeeping.
Whether these Sendlo-computed outcomes/scores may be kept longer than the
Content window is a PENDING legal/product decision; the default keeps them
no longer than the evidence. Raising GMB_AUDIT_RESULT_RETENTION_DAYS is that
decision, not a tuning knob.

Findings are written once, at completion, and never edited afterwards; the
only later change to a completed row is the retention sweep clearing the
evidence tier (and eventually deleting the row).
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Float, ForeignKey, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class GmbAudit(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "gmb_audits"

    # auth-service's user id — no cross-schema FK (same convention as the
    # consent tables). Ownership is ALSO re-checked through the location's
    # account on every read.
    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.gmb_locations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Generic audit model: later phases add other types (WEBSITE, SOCIAL, ...)
    # in their own services; this table only ever holds GMB.
    audit_type: Mapped[str] = mapped_column(String(16), nullable=False, server_default="GMB")
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    engine_version: Mapped[str] = mapped_column(String(16), nullable=False)
    catalog_version: Mapped[str] = mapped_column(String(16), nullable=False)

    # --- queue / claim bookkeeping (Sendlo-owned) ---
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    claim_token: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # --- RESULT TIER (Sendlo-generated) ---
    overall_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    overall_band: Mapped[str | None] = mapped_column(String(24), nullable=True)
    risk_gate: Mapped[str | None] = mapped_column(String(16), nullable=True)
    coverage: Mapped[float | None] = mapped_column(Float, nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    domain_scores: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    source_status: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    findings: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    ai_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    ai_fallback_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ai_provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ai_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    result_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # --- EVIDENCE TIER (Google-derived; cleared at evidence_expires_at) ---
    evidence: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    ai_analysis: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    evidence_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    evidence_cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # --- GMB-AUDIT-5 (Sendlo-owned bookkeeping) ---
    # Set when a recurring schedule created this run: (schedule_id, scheduled_for) is the slot identity and is
    # UNIQUE, so a retried / duplicated scheduler pass can never create a second audit for the same slot.
    schedule_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        # use_alter: schedules also reference audits (last_audit_id) — breaks the FK cycle for SQLAlchemy.
        ForeignKey(f"{Base.metadata.schema}.gmb_audit_schedules.id", ondelete="SET NULL", use_alter=True,
                   name="fk_gmb_audits_schedule_id"),
        nullable=True,
    )
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When the post-completion follow-up (Action Center sync + schedule bookkeeping) ran for this terminal
    # audit. NULL = not yet; the worker claims it with a conditional UPDATE, so it runs exactly once.
    followup_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        # At most one running audit per location: duplicate POSTs and racing
        # workers can never start a second collection for the same location.
        Index(
            "uq_gmb_audits_active_per_location",
            "gmb_location_id",
            unique=True,
            postgresql_where=text("status IN ('QUEUED','COLLECTING','ANALYZING','AI_ANALYZING')"),
        ),
        Index("ix_gmb_audits_status_created", "status", "created_at"),
        Index("ix_gmb_audits_evidence_expires_at", "evidence_expires_at"),
        Index("ix_gmb_audits_result_expires_at", "result_expires_at"),
        Index(
            "uq_gmb_audits_schedule_slot",
            "schedule_id",
            "scheduled_for",
            unique=True,
            postgresql_where=text("schedule_id IS NOT NULL"),
        ),
        Index(
            "ix_gmb_audits_followup_pending",
            "completed_at",
            postgresql_where=text("followup_at IS NULL AND status IN ('COMPLETED','PARTIAL','FAILED')"),
        ),
    )
