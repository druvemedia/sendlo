"""The `review.review_sessions` table: one customer's pass through a
campaign's review flow.

Anonymous — there is no customer account. The session is addressed by an
unguessable `session_token`. No customer PII is stored: `ip_hash` is
`sha256(f"{salt}:{ip}")`, never the raw IP, and RC-1 collects nothing else
(free-text feedback lands here in RC-3).

The state machine is server-owned (see `SessionState`). RC-1 drives it only
as far as `RATED`.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, ForeignKey, Index, SmallInteger, String, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import ReviewRoute, SessionState
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class ReviewSession(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One anonymous review session for one campaign."""

    __tablename__ = "review_sessions"

    campaign_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("campaigns.id", ondelete="CASCADE"),
        nullable=False,
    )

    session_token: Mapped[str] = mapped_column(String(64), nullable=False)

    state: Mapped[SessionState] = mapped_column(
        Enum(
            SessionState,
            name="session_state_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=SessionState.STARTED,
        server_default=SessionState.STARTED.value,
    )

    rating: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    route: Mapped[ReviewRoute | None] = mapped_column(
        Enum(
            ReviewRoute,
            name="review_route_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=True,
    )

    # Task 16: how the customer got here (`SessionSource`: QR or LINK), as marked in the address they opened. NULL means
    # not recorded: a QR printed before the marker existed, or a collector website that doesn't pass it on. Never
    # guessed from anything else.
    source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    device: Mapped[str | None] = mapped_column(String(32), nullable=True)
    referrer: Mapped[str | None] = mapped_column(String(512), nullable=True)
    ip_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default="now()"
    )
    rated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # RC-2: set when the customer finishes the service-specific
    # questionnaire. Kept distinct from `completed_at` (which RC-3/RC-5 will
    # use for "session fully done" — private feedback submitted / review
    # copied).
    questionnaire_completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # App-set (`utcnow() + session_ttl_hours`), not a server default — the
    # rating endpoint rejects a session past this (410).
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # RC-7: set by `review-retention-worker` once this session's customer
    # free-text and weak identifiers have been redacted. The single
    # idempotency marker — `redacted_at IS NOT NULL` means cleanup is done.
    # Redaction also blanks `session_token` to '', so its uniqueness is
    # enforced by a partial index restricted to `redacted_at IS NULL`.
    redacted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index(
            "uq_review_sessions_session_token",
            "session_token",
            unique=True,
            postgresql_where=text("redacted_at IS NULL"),
        ),
        Index("ix_review_sessions_campaign_id", "campaign_id"),
        Index("ix_review_sessions_campaign_state", "campaign_id", "state"),
        # RC-6 analytics group-by supporting indexes (migration b3e7d1a52c98).
        Index("ix_review_sessions_campaign_created", "campaign_id", "started_at"),
        Index("ix_review_sessions_campaign_rated", "campaign_id", "rated_at"),
        Index(
            "ix_review_sessions_redact_candidates",
            "started_at",
            postgresql_where=text("redacted_at IS NULL"),
        ),
    )
