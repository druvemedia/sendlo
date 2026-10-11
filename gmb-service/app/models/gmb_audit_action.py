"""GMB-AUDIT-5: an Action Center item — one actionable audit finding the owner can work through.

WHY A TABLE: audit findings are written once and never edited (`GmbAudit`), and the whole audit row is deleted
at `result_expires_at`. Owner state (status, completion, dismissal) and cross-audit tracking cannot live there.

IDENTITY / MATCHING: an action is one "episode" of a CHECK failing for a location: (user_id, gmb_location_id,
check_id). `check_id` is the catalogue's stable identifier (e.g. `PRF_003`); display text and `finding_id`
(`F-001`, a position in one run's catalogue) are never used for matching. At most one live episode exists per
(user, location, check) — the partial unique index below — so re-opening a history page or re-reading an audit
can never create duplicates (actions are created only by the worker's post-completion follow-up, once per
audit). After a later audit verifies the issue fixed the episode is closed; if the check fails again later, a
NEW action is raised (a regression is a new piece of work, with its own history).

OWNER STATUS vs VERIFICATION (deliberately separate):
  * `status` (OPEN / IN_PROGRESS / COMPLETED / DISMISSED) is only ever changed by the owner;
  * `verification` (PENDING / STILL_DETECTED / VERIFIED_FIXED) is only ever changed by a later audit.
  "Completed" therefore means "the owner says it's done"; "Verified fixed" means an audit re-checked it.

RETENTION: only Sendlo-generated, value-free catalogue data is stored here (check id, severity, area, the fixed
title / recommendation text, the Sendlo feature hint) plus the owner's status and audit references — never
evidence (Google values) or AI text. An action still derives from audit results, whose long-term retention is a
pending legal/product decision, so it lives no longer than the latest audit that saw it: `expires_at` is that
audit's `result_expires_at`, refreshed by every later audit that still sees the issue (or verifies it), and the
audit worker's retention sweep deletes expired actions. Deleting the location cascades. Audit references are
`ON DELETE SET NULL`: once the source audit itself has expired the action stays traceable by its check and
dates, and the UI says the source audit is no longer available.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin

_SCHEMA = Base.metadata.schema


class GmbAuditAction(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "gmb_audit_actions"

    # auth-service user id (no cross-schema FK). Ownership is ALSO re-checked through the location's account.
    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{_SCHEMA}.gmb_locations.id", ondelete="CASCADE"), nullable=False
    )
    check_id: Mapped[str] = mapped_column(String(32), nullable=False)

    # --- catalogue snapshot (Sendlo text; refreshed from the latest audit that saw the issue) ---
    rule_version: Mapped[str] = mapped_column(String(16), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    impact_area: Mapped[str] = mapped_column(String(24), nullable=False)
    area: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    recommendation: Mapped[str] = mapped_column(String(2000), nullable=False)
    sendlo_action: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    last_outcome: Mapped[str] = mapped_column(String(16), nullable=False)  # FAIL | PARTIAL when last detected

    # --- traceability (audit rows expire; references then become NULL) ---
    first_audit_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{_SCHEMA}.gmb_audits.id", ondelete="SET NULL"), nullable=True
    )
    first_finding_id: Mapped[str] = mapped_column(String(16), nullable=False)
    first_detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_audit_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{_SCHEMA}.gmb_audits.id", ondelete="SET NULL"), nullable=True
    )
    last_finding_id: Mapped[str] = mapped_column(String(16), nullable=False)
    last_detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # completed_at of the newest audit applied to this action (detected OR verified) — ordering guard.
    last_checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    times_detected: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))

    # --- owner lifecycle ---
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="OPEN")
    status_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dismiss_reason: Mapped[str | None] = mapped_column(String(24), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))

    # --- audit verification ---
    verification: Mapped[str] = mapped_column(String(16), nullable=False, server_default="PENDING")
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    verified_by_audit_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{_SCHEMA}.gmb_audits.id", ondelete="SET NULL"), nullable=True
    )

    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        # One live episode per check per location per owner (closed episodes = VERIFIED_FIXED).
        Index(
            "uq_gmb_audit_actions_live_check",
            "user_id",
            "gmb_location_id",
            "check_id",
            unique=True,
            postgresql_where=text("verification <> 'VERIFIED_FIXED'"),
        ),
        Index("ix_gmb_audit_actions_owner_location_status", "user_id", "gmb_location_id", "status"),
        Index("ix_gmb_audit_actions_expires_at", "expires_at"),
        Index("ix_gmb_audit_actions_location", "gmb_location_id"),
    )
