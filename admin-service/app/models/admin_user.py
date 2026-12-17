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


# What `password_hash` holds for admins created since passwords were removed.
# The column is NOT NULL; this is not a valid hash of anything.
UNUSABLE_PASSWORD_HASH = "!"


class AdminUser(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "admin_users"

    email: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    # The sign-in number, verified by SMS code. NULL until enrolled.
    phone: Mapped[str | None] = mapped_column(String(20), nullable=True, unique=True, index=True)
    phone_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Unused since OTP-only sign-in: nothing reads it. Dropping it (and
    # `password_reset_required` below) needs its own reviewed migration
    # (docs/auth/OTP_ONLY_AUTH_MIGRATION.md §4).
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False, default=UNUSABLE_PASSWORD_HASH)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    password_reset_required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
