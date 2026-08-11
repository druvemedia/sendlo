"""The `admin.admin_users` table: platform administrator identities.

Deliberately NOT `auth.users` — creator accounts carry self-serve signup,
Google OAuth linking, and (eventually) self-serve deletion, none of which
should ever be able to intersect with admin privilege. Admin identity is a
fully separate table, in a separate schema, owned only by admin-service
(Admin Panel Phase 0 audit, Section M).
"""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class AdminUser(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "admin_users"

    email: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Set by a Super Admin (`admins.manage`-gated force-reset) to require
    # this admin to complete the password-reset flow before their next
    # login succeeds normally — Admin Panel Phase 1.1 hardening, Phase 4.
    # Cleared automatically once the reset flow completes (self-service or
    # forced), never set by the admin themselves.
    password_reset_required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
