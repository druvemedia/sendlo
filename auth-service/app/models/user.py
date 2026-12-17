"""The `auth.users` table: Sendlo creator accounts.

Cross-service note: other services (instagram-service, automation-service)
store a plain `user_id` column referencing a user, but there is deliberately
no database foreign key across schemas — see `docs/architecture.md`. Each
service migrates independently; a hard FK would couple migration order
across services and break independent deployability. `user_id` is trusted
because it comes from a verified JWT `sub` claim, not from an unauthenticated
client input.
"""

from datetime import datetime

from sqlalchemy import DateTime, Enum, Index, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import AvatarSource
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class User(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A registered Sendlo user (Instagram creator).

    Milestone 9: a row is only ever created once fully formed (see
    `UserRepository.create_verified_user` / `AuthService.register_complete`)
    — there is no "partially registered" user; in-progress registration lives
    entirely in Redis (`RegistrationSessionStore`), never as a row here. That
    is why `email` stays required while `phone` is nullable:
    the classic OTP flow always has both identifiers verified before a row
    exists, and Google always supplies a verified email, but only Google
    accounts can legitimately have no phone yet.
    """

    __tablename__ = "users"

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    phone: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # Unused since OTP-only sign-in: nothing reads or writes it. Dropping the
    # column needs its own reviewed migration (docs/auth/OTP_ONLY_AUTH_MIGRATION.md §4).
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    google_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    phone_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Always a Sendlo-controlled MinIO URL, never a third-party (Google) URL
    # directly — see `AvatarService`. `avatar_source` records provenance only
    # (so a later Google login knows whether it's safe to auto-refresh this),
    # not where the bytes are actually hosted; both values host from MinIO.
    avatar_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    avatar_source: Mapped[AvatarSource | None] = mapped_column(
        Enum(
            AvatarSource,
            name="avatar_source_enum",
            # Must match Base.metadata.schema — see the same note on other
            # native-enum columns in this codebase (e.g. automation-service's
            # MessageTemplateType).
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=True,
    )

    is_active: Mapped[bool] = mapped_column(default=True, server_default="true")

    # Soft delete: a NULL `deleted_at` means the account is active. Preferred
    # over a second `is_deleted` boolean so there is exactly one source of
    # truth (no risk of `is_deleted=False` while `deleted_at` is set).
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Sendlo V1.1 account deletion: set (to the request's DB-clock
    # `requested_at`) while the user has an open `account_deletion_requests`
    # row, cleared when that request is cancelled or rejected. A mirror of
    # the request table, which stays the source of truth — kept here only
    # so login/refresh can reject without a join. Deliberately a separate
    # axis from `is_active` (admin suspend/activate) and `deleted_at` (admin
    # soft delete): neither an admin "activate" nor a "restore" can lift a
    # deletion restriction.
    deletion_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        # Case-insensitive uniqueness: "a@b.com" and "A@B.com" are the same
        # account. Enforced in the repository layer too (defense in depth),
        # but this index is the actual source of truth under concurrent writes.
        Index("ix_users_email_lower", func.lower(email), unique=True),
        Index("ix_users_phone", "phone", unique=True),
        Index("ix_users_google_id", "google_id", unique=True),
    )
