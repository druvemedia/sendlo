"""The `auth.login_attempts` table: an append-only audit log of login attempts,
successful or not. Backs brute-force detection and security investigations.

No FK to `users` — a failed attempt for a nonexistent identifier must still
be recorded, and this table needs to survive independently of whether the
account exists.

Milestone 9: widened from `email` to a generic `identifier` (+
`identifier_type`) since login now accepts either an email or a phone
number.
"""

from sqlalchemy import Boolean, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class LoginAttempt(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One login attempt, recorded regardless of outcome."""

    __tablename__ = "login_attempts"

    identifier: Mapped[str] = mapped_column(String(255), nullable=False)
    identifier_type: Mapped[str] = mapped_column(String(10), nullable=False)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(100), nullable=True)

    __table_args__ = (
        # The brute-force-detection query: "how many failed attempts for this
        # identifier/IP recently?"
        Index("ix_login_attempts_identifier_created_at", "identifier", "created_at"),
        Index("ix_login_attempts_ip_created_at", "ip_address", "created_at"),
    )
