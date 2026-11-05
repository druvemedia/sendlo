"""`auth.account_deletion_requests` and its append-only transition log
`auth.account_deletion_request_events` — Sendlo V1.1 account deletion
(docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md §4, §5.2).

The request row is the **source of truth** for whether an account is
restricted pending deletion: a user is restricted iff they have a row in
an open status (PENDING / APPROVED / DELETING). `users.deletion_requested_at`
mirrors that fact on the user row, purely so the login/refresh hot path can
reject without a second query.

Deadlines are computed ONCE, by the database clock, at insert
(`requested_at = now()`, `cancel_until = now() + 7 days`,
`deadline_at = now() + 14 days`) and never recomputed. The CHECK
constraints below make "exactly 7 / exactly 14 days" a database invariant
rather than an application convention. Every lifecycle transition is a
single conditional UPDATE evaluated against `now()` (see
`AccountDeletionRequestRepository`) — never the app or worker host clock.

`user_id` is `ON DELETE SET NULL`, not CASCADE: when the final saga step
removes the user row, the request (now a PII-free deletion receipt) and its
event log survive. The only contact data on the row (`notify_email`,
`notify_phone`) is Fernet-encrypted and exists solely so the completion
notice can be sent after the user row is gone; it is nulled afterwards.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.config import get_settings
from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin
from sendlo_shared.security.encryption import EncryptedString

_STATUSES = "'PENDING','APPROVED','DELETING','COMPLETED','CANCELLED','REJECTED'"
_OPEN_STATUSES = "'PENDING','APPROVED','DELETING'"


class AccountDeletionRequest(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "account_deletion_requests"

    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(f"{Base.metadata.schema}.users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    channel: Mapped[str] = mapped_column(String(10), nullable=False)

    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    cancel_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deletion_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Admin identity as forwarded by admin-service (`X-Admin-User-ID`), never
    # a creator id. NULL with `decided_by_system=True` for auto-approval.
    decided_by_admin_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decided_by_system: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    rejection_reason_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # Internal-only, admin-entered; documented as "no PII". Never returned
    # on creator/public views.
    rejection_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Optional free-text reason the user gave. Never returned on public views.
    user_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    notify_email: Mapped[str | None] = mapped_column(
        EncryptedString(get_settings().token_encryption_key), nullable=True
    )
    notify_phone: Mapped[str | None] = mapped_column(
        EncryptedString(get_settings().token_encryption_key), nullable=True
    )

    # Sendlo V1.1.4: PII-free per-category cleanup summary pushed by the
    # deletion worker ({"categories": [{"code", "state"}...]}); NULL until
    # deletion starts. Rendered for users by `deletion_copy`.
    progress: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    progress_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(f"status IN ({_STATUSES})", name="ck_account_deletion_requests_status"),
        CheckConstraint("channel IN ('APP','WEB')", name="ck_account_deletion_requests_channel"),
        CheckConstraint(
            "cancel_until = requested_at + interval '7 days'", name="ck_account_deletion_requests_cancel_window"
        ),
        CheckConstraint(
            "deadline_at = requested_at + interval '14 days'", name="ck_account_deletion_requests_review_deadline"
        ),
        # At most one open request per user — the source of truth for
        # duplicate-request handling under concurrent submissions.
        Index(
            "uq_account_deletion_requests_open_per_user",
            "user_id",
            unique=True,
            postgresql_where=text(f"status IN ({_OPEN_STATUSES})"),
        ),
        Index("ix_account_deletion_requests_status_deadline_at", "status", "deadline_at"),
        Index("ix_account_deletion_requests_status_cancel_until", "status", "cancel_until"),
    )


class AccountDeletionRequestEvent(Base, UUIDPrimaryKeyMixin):
    """Append-only transition log: one row per lifecycle transition,
    written in the same transaction as the transition itself. Deliberately
    PII-free: the actor is a type plus (for admins) the forwarded admin id;
    the user is identified only through the parent request."""

    __tablename__ = "account_deletion_request_events"

    # Insertion order. Several transitions can share one transaction (and
    # therefore one `now()`), so `created_at` alone cannot order them.
    sequence: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False, unique=True)
    request_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.account_deletion_requests.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    from_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    to_status: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(10), nullable=False)
    actor_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reason_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


#: Lifecycle events that notify the user (one email each, at most once).
NOTIFICATION_EVENTS = ("SUBMITTED", "APPROVED", "REJECTED", "CANCELLED", "DELETING", "COMPLETED")


class AccountDeletionNotification(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Sendlo V1.1.4 durable notification outbox — see migration
    e3a9c5b1d7f2. Holds delivery STATE only; the message is rendered at
    send time from the request row and never stored, logged or returned."""

    __tablename__ = "account_deletion_notifications"

    request_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.account_deletion_requests.id", ondelete="CASCADE"),
        nullable=False,
    )
    event: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="PENDING", server_default="PENDING")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    claim_token: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(50), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "event IN ('SUBMITTED','APPROVED','REJECTED','CANCELLED','DELETING','COMPLETED')",
            name="ck_account_deletion_notifications_event",
        ),
        CheckConstraint(
            "status IN ('PENDING','SENT','FAILED','DEAD','SKIPPED')", name="ck_account_deletion_notifications_status"
        ),
        UniqueConstraint("request_id", "event", name="uq_account_deletion_notifications_request_event"),
        Index("ix_account_deletion_notifications_status_next_attempt_at", "status", "next_attempt_at"),
    )
