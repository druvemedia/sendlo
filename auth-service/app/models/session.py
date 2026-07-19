"""The `auth.sessions` table: one row per logged-in device.

Consolidates what would otherwise be two near-identical tables (a
"refresh_tokens" table and a "sessions" table) into one — a session *is* a
device's current refresh token plus the metadata needed to list/revoke it.
Refresh token rotation updates `refresh_token_hash`/`expires_at` in place on
the same row (same `id`, so the same `sid` JWT claim stays valid across
rotations); it does not create a new row per rotation.

Unlike `user_id` on other services' tables, this FK is legitimate: both
tables live in the *same* schema, owned by the *same* service, so there's no
cross-service coupling risk — see `app/models/user.py`'s docstring for the
cross-schema case where a real FK is deliberately avoided.
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class Session(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A single device's login session and its current (rotatable) refresh token."""

    __tablename__ = "sessions"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(f"{Base.metadata.schema}.users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    # SHA-256 hex digest of the raw refresh token — never store it plaintext,
    # it's a bearer credential just like a password.
    refresh_token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)

    device_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    device_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # "Most recently seen from," not "created from" — updated on every rotation.
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Parsed once from user_agent at creation (Milestone 9), so listing
    # devices doesn't need to re-parse the raw UA string every time.
    browser: Mapped[str | None] = mapped_column(String(100), nullable=True)
    os: Mapped[str | None] = mapped_column(String(100), nullable=True)

    # The credential this session was actually issued from — Milestone 9.
    login_method: Mapped[str] = mapped_column(String(20), nullable=False)

    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    refresh_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Reserved for a future "remember this device" feature (Milestone 10+) —
    # added now so it doesn't need its own migration later; no endpoint sets
    # it to True yet.
    device_trusted: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    __table_args__ = (
        # The logout-all-devices / "logged in devices" query.
        Index("ix_sessions_user_id_revoked_at", "user_id", "revoked_at"),
    )
