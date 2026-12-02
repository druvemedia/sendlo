"""GMB-AUTOFIX-P2: an owner-approved change to ONE Google profile field — in P2, the business description only.

A fix belongs to an Action Center item (`gmb_audit_actions`) and goes: GENERATING (AI) -> PROPOSED -> APPROVED
(owner consent recorded for the exact value) -> EXECUTING (worker) -> APPLIED / ACCEPTED_PENDING_GOOGLE, or one of
the terminal or safety states below. Every transition appends a `gmb_audit_fix_events` row.

CONTENT vs METADATA (retention, owner decision D4):
  * Content tier — `before_value` (Google Business Profile Content, read from Google), `proposed_value` and
    `approved_value` (Sendlo/owner text that becomes Google Content when published). Cleared no later than
    `content_expires_at` (<= 30 days; for an applied fix the earlier of that and applied_at + 30 days). Reads
    hide them as soon as they expire, before the sweep runs.
  * Metadata tier — status, codes, hashes, timestamps, token counts. Kept until `metadata_expires_at`
    (12 months, subject to legal/privacy review), then the row and its events are deleted by the retention sweep.
    The hashes let the worker check preconditions and read-backs after the plaintext is gone.

ACCOUNT DELETION (account-deletion decision D6, 2026-11-06): rows are RETAINED (`admin_purge_service`); open fixes
are CANCELLED with `ACCOUNT_DELETED`. Ownership is re-checked through the location's account on every read, so a
deleted (detached) identity and any new identity both see nothing.
"""

import uuid
from datetime import datetime

from sqlalchemy import CHAR, CheckConstraint, DateTime, ForeignKey, Index, Integer, SmallInteger, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin

_SCHEMA = Base.metadata.schema

# --- status lifecycle -------------------------------------------------------------------------------
GENERATING = "GENERATING"
PROPOSED = "PROPOSED"
APPROVED = "APPROVED"
EXECUTING = "EXECUTING"
ACCEPTED_PENDING_GOOGLE = "ACCEPTED_PENDING_GOOGLE"
APPLIED = "APPLIED"
UNKNOWN = "UNKNOWN"
STALE = "STALE"
FAILED = "FAILED"
REJECTED = "REJECTED"
CANCELLED = "CANCELLED"
EXPIRED = "EXPIRED"
SUPERSEDED = "SUPERSEDED"
REVERTED_BY_GOOGLE = "REVERTED_BY_GOOGLE"

FIX_STATUSES = (GENERATING, PROPOSED, APPROVED, EXECUTING, ACCEPTED_PENDING_GOOGLE, APPLIED, UNKNOWN, STALE,
                FAILED, REJECTED, CANCELLED, EXPIRED, SUPERSEDED, REVERTED_BY_GOOGLE)
#: No further automatic or owner transition. (FAILED can still be retried by the owner when retryable.)
TERMINAL_STATUSES = (APPLIED, FAILED, REJECTED, CANCELLED, EXPIRED, SUPERSEDED, REVERTED_BY_GOOGLE)
#: Statuses that hold the one active slot per action (partial unique index below). STALE is included: it
#: needs the owner (regenerate / write new text / reject) before another fix can start.
ACTIVE_STATUSES = (GENERATING, PROPOSED, APPROVED, EXECUTING, ACCEPTED_PENDING_GOOGLE, UNKNOWN, STALE)

FIX_KIND_DESCRIPTION = "DESCRIPTION"
# GMB-AUTOFIX P3 (in development): services fixes. Proposals can be stored (P3.4); nothing executes them until the
# kind is registered in `app.services.fix.kinds.FIX_KINDS` (P3.6) — the executor fails any unregistered kind closed.
FIX_KIND_SERVICE_ITEMS = "SERVICE_ITEMS"
FIX_KINDS = (FIX_KIND_DESCRIPTION,)
SOURCE_AI = "AI"
SOURCE_OWNER = "OWNER"

ACTOR_OWNER = "OWNER"
ACTOR_WORKER = "WORKER"
ACTOR_SYSTEM = "SYSTEM"
ACTOR_ADMIN = "ADMIN"  # GMB-AUTOFIX M2.5: a two-person manual resolution (admin-service)

_ACTIVE_SQL = "status IN (" + ", ".join(f"'{s}'" for s in ACTIVE_STATUSES) + ")"

#: M2.2 CHECK constraints (identical to migration 4bb17dfc6184; a test asserts they match the migrated database).
MANUAL_RESOLUTIONS = ("applied", "not_applied")
_M2_CHECKS = (
    ("ck_gmb_audit_fixes_resource_key_format", "resource_key IS NULL OR resource_key ~ '^[0-9a-f]{64}$'"),
    ("ck_gmb_audit_fixes_resource_key_version_range",
     "resource_key_version IS NULL OR resource_key_version BETWEEN 1 AND 9999"),
    ("ck_gmb_audit_fixes_resource_key_pair", "(resource_key IS NULL) = (resource_key_version IS NULL)"),
    ("ck_gmb_audit_fixes_manual_resolution_value",
     "manual_resolution IS NULL OR manual_resolution IN ('applied', 'not_applied')"),
    ("ck_gmb_audit_fixes_manual_evidence_ref_format",
     "manual_evidence_ref IS NULL OR manual_evidence_ref ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,63}$'"),
    ("ck_gmb_audit_fixes_manual_reason_format",
     "manual_reason IS NULL OR manual_reason ~ '^[a-z][a-z0-9_]{2,47}$'"),
    ("ck_gmb_audit_fixes_manual_all_or_none",
     "(manual_resolution IS NULL AND manual_resolved_at IS NULL AND manual_requested_by IS NULL "
     "AND manual_approved_by IS NULL AND manual_evidence_ref IS NULL AND manual_observed_at IS NULL "
     "AND manual_reason IS NULL) OR "
     "(manual_resolution IS NOT NULL AND manual_resolved_at IS NOT NULL AND manual_requested_by IS NOT NULL "
     "AND manual_approved_by IS NOT NULL AND manual_evidence_ref IS NOT NULL AND manual_observed_at IS NOT NULL "
     "AND manual_reason IS NOT NULL)"),
    ("ck_gmb_audit_fixes_manual_two_people",
     "manual_requested_by IS NULL OR manual_approved_by IS NULL OR manual_requested_by <> manual_approved_by"),
    ("ck_gmb_audit_fixes_manual_observed_before_resolved",
     "manual_observed_at IS NULL OR manual_resolved_at IS NULL OR manual_observed_at <= manual_resolved_at"),
)


class GmbAuditFix(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "gmb_audit_fixes"

    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{_SCHEMA}.gmb_locations.id", ondelete="CASCADE"), nullable=False
    )
    action_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{_SCHEMA}.gmb_audit_actions.id", ondelete="SET NULL"), nullable=True
    )
    source_audit_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{_SCHEMA}.gmb_audits.id", ondelete="SET NULL"), nullable=True
    )
    check_id: Mapped[str] = mapped_column(String(32), nullable=False)
    fix_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))

    # --- proposal provenance ---
    proposal_source: Mapped[str] = mapped_column(String(8), nullable=False)  # AI | OWNER
    owner_edited: Mapped[bool] = mapped_column(nullable=False, server_default=text("false"))
    ai_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # quota clock
    ai_provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ai_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    validation_codes: Mapped[list | None] = mapped_column(JSONB, nullable=True)  # rule codes only, never text

    # --- the change (content tier: cleared at content_expires_at; hashes kept) ---
    update_mask: Mapped[str] = mapped_column(String(64), nullable=False)
    before_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    before_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    proposed_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    approved_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    approved_value_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # --- consent (owner decision D2: prior, specific, express approval of the exact value) ---
    approved_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consent_text_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # --- worker ---
    claim_token: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    google_request_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failure_code: Mapped[str | None] = mapped_column(String(48), nullable=True)
    failure_retryable: Mapped[bool] = mapped_column(nullable=False, server_default=text("false"))
    google_result_code: Mapped[str | None] = mapped_column(String(48), nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    readback_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pending_recheck_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reaudit_queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # --- lifetimes ---
    proposal_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    content_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    content_cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    metadata_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # --- GMB-AUTOFIX M2.2 (migration 4bb17dfc6184): cross-account coordination. M2.3 records the key, M2.4's claims
    # coordinate on it; the manual-resolution columns are not read or written yet (M2.5). Never in an API response.
    # NULL on every fix created before M2.3.
    # The keyed pseudonym of the Google location (HMAC-SHA256, `app.services.fix.resource_key`): exactly 64 lowercase
    # hex characters, never the raw identifier; version 1..9999 of the secret it was derived with. Both or neither.
    resource_key: Mapped[str | None] = mapped_column(CHAR(64), nullable=True)
    resource_key_version: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    # Two-person manual resolution of a write that may be on Google but can no longer be read (all NULL, or all
    # set): the outcome, when it was recorded, the requesting and approving administrators (distinct admin-service
    # user ids), an evidence REFERENCE (an identifier, never profile content), when the evidence was observed and a
    # reason code.
    manual_resolution: Mapped[str | None] = mapped_column(String(16), nullable=True)
    manual_resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    manual_requested_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    manual_approved_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    manual_evidence_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    manual_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    manual_reason: Mapped[str | None] = mapped_column(String(48), nullable=True)

    __table_args__ = (
        # One active fix per Action Center item.
        Index("uq_gmb_audit_fixes_active_action", "action_id", unique=True, postgresql_where=text(_ACTIVE_SQL)),
        # One Google write in flight per profile (also keeps edits per minute low). P3.7.2: the claim additionally
        # holds back fixes of a field whose last write is UNKNOWN / ACCEPTED_PENDING_GOOGLE (`FixExecutor.claim_due`).
        Index("uq_gmb_audit_fixes_executing_location", "gmb_location_id", unique=True,
              postgresql_where=text("status = 'EXECUTING'")),
        Index("uq_gmb_audit_fixes_idempotency", "user_id", "idempotency_key", unique=True,
              postgresql_where=text("idempotency_key IS NOT NULL")),
        Index("ix_gmb_audit_fixes_worker", "status", "next_attempt_at"),
        Index("ix_gmb_audit_fixes_quota", "gmb_location_id", "ai_requested_at"),
        Index("ix_gmb_audit_fixes_owner_location", "user_id", "gmb_location_id", "created_at"),
        Index("ix_gmb_audit_fixes_content_expires_at", "content_expires_at"),
        Index("ix_gmb_audit_fixes_metadata_expires_at", "metadata_expires_at"),
        # M2.2: one EXECUTING fix per stored resource key, across accounts and location rows (NULL keys exempt).
        Index("uq_gmb_audit_fixes_executing_resource", "resource_key", unique=True,
              postgresql_where=text("status = 'EXECUTING' AND resource_key IS NOT NULL")),
        Index("ix_gmb_audit_fixes_resource", "resource_key", "update_mask", "status"),
        *(CheckConstraint(condition, name=name) for name, condition in _M2_CHECKS),
    )


class GmbAuditFixEvent(Base, UUIDPrimaryKeyMixin):
    """Append-only transition log. No profile content, ever: statuses, actor and a value-free code."""

    __tablename__ = "gmb_audit_fix_events"

    fix_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{_SCHEMA}.gmb_audit_fixes.id", ondelete="CASCADE"), nullable=False
    )
    from_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    to_status: Mapped[str] = mapped_column(String(24), nullable=False)
    actor: Mapped[str] = mapped_column(String(8), nullable=False)
    code: Mapped[str | None] = mapped_column(String(48), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    #: M3 gate attribution (migration a7e2c9d4b3f1): on a `pending_gate_cleared` / `pending_gate_reopened` event of a
    #: resolved fix, the WAITING fix whose write attempt cleared / reopened that gate. NULL on every other event and on
    #: every event written before that migration (never inferred). Deliberately no foreign key: the waiting fix may
    #: later be deleted (retention, account purge), and a SET NULL would UPDATE append-only events.
    related_fix_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)

    __table_args__ = (
        Index("ix_gmb_audit_fix_events_fix", "fix_id", "created_at"),
        Index("ix_gmb_audit_fix_events_related", "related_fix_id", "fix_id",
              postgresql_where=text("related_fix_id IS NOT NULL")),
    )
