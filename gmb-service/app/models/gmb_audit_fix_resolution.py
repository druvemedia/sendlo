"""GMB-AUTOFIX M2.5: the APPEND-ONLY, two-person manual-resolution history of W5 fixes (migration d8a3f5c2e917).

A W5 fix's write may be on Google but can no longer be reconciled by reading (see `app.services.fix.executor`). Two
distinct administrators — each authenticated by admin-service, in separate requests — can record what an operator
verified about it:

  * `requested` — the outcome (`applied` | `not_applied`), the evidence METHOD, an evidence REFERENCE (an identifier
    such as a ticket id; never profile content), when the evidence was observed and a reason code;
  * `approved` — a DIFFERENT administrator confirms that exact request (same outcome); the fix's M2.2 `manual_*`
    columns are written in the same transaction, equal to it field by field;
  * `rejected` — any administrator closes an open request without resolving the fix (a reason code).

Ordinary SQL is held to the same rules by triggers (migration d8a3f5c2e917): rows are never updated or deleted, a
request is closed at most once, a fix is approved at most once and only under an administrator id different from its
requester's, the fix summary exists exactly when its approval does, and neither the history nor a resolved fix can
be deleted. Limits (see the migration): the ids are the values admin-service's credential presented — not separately
authenticated here — and a superuser / table owner (today the application role itself) can bypass triggers. Never
exposed to location owners; admin-service reads it through the internal API only.
"""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

_SCHEMA = Base.metadata.schema

REQUESTED, APPROVED, REJECTED = "requested", "approved", "rejected"
RESOLUTION_ACTIONS = (REQUESTED, APPROVED, REJECTED)
OUTCOME_APPLIED, OUTCOME_NOT_APPLIED = "applied", "not_applied"
EVIDENCE_METHODS = ("owner_confirmed_google_ui", "google_support_case", "runbook_read_only_check")
EVIDENCE_REF_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,63}$"  # = the M2.2 `manual_evidence_ref` CHECK
REASON_PATTERN = r"^[a-z][a-z0-9_]{2,47}$"  # = the M2.2 `manual_reason` CHECK
ACTION_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$"

#: Identical to migration d8a3f5c2e917's `CHECKS` (a test asserts they match the migrated database).
RESOLUTION_CHECKS = (
    ("ck_gmb_audit_fix_resolutions_action", "action IN ('requested', 'approved', 'rejected')"),
    ("ck_gmb_audit_fix_resolutions_outcome", "outcome IS NULL OR outcome IN ('applied', 'not_applied')"),
    ("ck_gmb_audit_fix_resolutions_method",
     "evidence_method IS NULL OR evidence_method IN "
     "('owner_confirmed_google_ui', 'google_support_case', 'runbook_read_only_check')"),
    ("ck_gmb_audit_fix_resolutions_evidence_ref_format",
     "evidence_ref IS NULL OR evidence_ref ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,63}$'"),
    ("ck_gmb_audit_fix_resolutions_reason_format", "reason IS NULL OR reason ~ '^[a-z][a-z0-9_]{2,47}$'"),
    ("ck_gmb_audit_fix_resolutions_action_id_format",
     "admin_action_id IS NULL OR admin_action_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$'"),
    ("ck_gmb_audit_fix_resolutions_observed_not_after_record",
     "observed_at IS NULL OR observed_at <= created_at"),
    ("ck_gmb_audit_fix_resolutions_shape",
     "(action = 'requested' AND request_id = id AND outcome IS NOT NULL AND evidence_method IS NOT NULL "
     "AND evidence_ref IS NOT NULL AND observed_at IS NOT NULL AND reason IS NOT NULL) OR "
     "(action = 'approved' AND request_id <> id AND outcome IS NOT NULL AND evidence_method IS NULL "
     "AND evidence_ref IS NULL AND observed_at IS NULL AND reason IS NULL) OR "
     "(action = 'rejected' AND request_id <> id AND reason IS NOT NULL AND outcome IS NULL "
     "AND evidence_method IS NULL AND evidence_ref IS NULL AND observed_at IS NULL)"),
)


class GmbAuditFixResolution(Base):
    __tablename__ = "gmb_audit_fix_resolutions"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # RESTRICT, not CASCADE: a fix with resolution history can never be deleted (retention, location cascade).
    fix_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{_SCHEMA}.gmb_audit_fixes.id", ondelete="RESTRICT"), nullable=False
    )
    request_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)  # its own id on a request
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    admin_user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)  # admin-service user
    admin_action_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    outcome: Mapped[str | None] = mapped_column(String(16), nullable=True)
    evidence_method: Mapped[str | None] = mapped_column(String(32), nullable=True)
    evidence_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(48), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))

    __table_args__ = (
        UniqueConstraint("id", "fix_id", name="uq_gmb_audit_fix_resolutions_id_fix"),
        ForeignKeyConstraint(["request_id", "fix_id"],
                             [f"{_SCHEMA}.gmb_audit_fix_resolutions.id", f"{_SCHEMA}.gmb_audit_fix_resolutions.fix_id"],
                             name="fk_gmb_audit_fix_resolutions_request", ondelete="RESTRICT"),
        Index("uq_gmb_audit_fix_resolutions_one_approval", "fix_id", unique=True,
              postgresql_where=text("action = 'approved'")),
        Index("uq_gmb_audit_fix_resolutions_closed_once", "request_id", unique=True,
              postgresql_where=text("action <> 'requested'")),
        Index("ix_gmb_audit_fix_resolutions_fix", "fix_id", "created_at"),
        *(CheckConstraint(condition, name=name) for name, condition in RESOLUTION_CHECKS),
    )
