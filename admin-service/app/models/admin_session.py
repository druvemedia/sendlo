"""The `admin.admin_sessions` table: one row per logged-in admin session.

Deliberately modeled on `auth.sessions` (Admin Panel Phase 1.1 hardening,
Phase 2 — the audit recommended reusing that exact proven shape rather
than inventing a new one), but trimmed to the minimum the audit judged
justified: no device_id/name/ip_address/user_agent/browser/os/
login_method/device_trusted — no stated requirement (a device-list UI,
geo-alerting) justifies carrying that for admin sessions yet. Easy to add
later without breaking anything built now.

`refresh_token_hash` is a SHA-256 hex digest, never plaintext — same
reasoning as `auth.sessions`'s own field (a fast, deterministic hash is
correct for a high-entropy token, unlike Argon2 for a low-entropy human
password).
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class AdminSession(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "admin_sessions"

    admin_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(f"{Base.metadata.schema}.admin_users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    refresh_token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)

    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    refresh_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    __table_args__ = (
        Index("ix_admin_sessions_admin_user_id_revoked_at", "admin_user_id", "revoked_at"),
    )
