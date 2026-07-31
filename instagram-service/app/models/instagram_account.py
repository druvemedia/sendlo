"""The `instagram.instagram_accounts` table: a creator's connected Instagram
professional account, plus everything needed to call the Graph API on their
behalf (access token) and to look the account up when a webhook event
arrives (`instagram_user_id` — the account's own Meta-assigned id, used
directly under Instagram Login; see `app/services/oauth_service.py`).

`facebook_page_id`/`business_account_id` (below, commented out) were
Facebook-Login-era columns: there is no Facebook Page in the Instagram
Login flow, so nothing populates them anymore. Dropped via migration
(no real users/production data to preserve — see the migration's
docstring) rather than kept as permanently-null dead columns.

See `app/models/user.py` in auth-service for why `user_id` has no database
foreign key here.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, Index, String
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.config import get_settings
from app.models.base import Base
from app.models.enums import AccountType
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin
from sendlo_shared.security import EncryptedString


class InstagramAccount(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A Sendlo user's connected Instagram professional account."""

    __tablename__ = "instagram_accounts"

    # No database FK to auth.users — see app/models/user.py in auth-service.
    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)

    # The account's own Instagram-scoped id (Meta's `user_id` from the
    # OAuth code exchange / `/me`). Under Instagram Login this IS the
    # account — no separate Page-level or "business account" id exists.
    instagram_user_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)

    # --- LEGACY: Facebook Login for Business (commented out, not deleted) ---
    # facebook_page_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    # business_account_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Encrypted at rest (see `EncryptedString`) — a database dump alone isn't
    # enough to call the Graph API on a creator's behalf. The underlying
    # column is still plain `TEXT`; only the Python-side bind/result
    # processing differs, so this required no migration.
    access_token: Mapped[str] = mapped_column(
        EncryptedString(get_settings().token_encryption_key), nullable=False
    )
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set each time the page access token is (re-)obtained, whether from the
    # initial OAuth exchange or a later refresh. Lets a future scheduled
    # worker (Milestone 9) query "accounts not refreshed in N days" without
    # a dedicated status column that would just track the same fact.
    last_refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # --- Profile enrichment (Foundation Sprint, Feature 1) ---
    # Fetched via the same `/me` call as username/account_type (see
    # `graph_client.get_instagram_account_details`) — one Graph round trip
    # covers both connect-time storage and later refreshes. All nullable:
    # populated best-effort from whatever Meta returns, never required for
    # the account to function (an account with a null bio is still a
    # perfectly connected account).
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    profile_picture_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    followers_count: Mapped[int | None] = mapped_column(nullable=True)
    media_count: Mapped[int | None] = mapped_column(nullable=True)
    biography: Mapped[str | None] = mapped_column(String(500), nullable=True)
    website: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    # Distinct from `last_refreshed_at` (token refresh) — profile data is
    # refreshed on its own cadence (see `profile_refresh_worker.py`),
    # independent of token expiry.
    profile_refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    account_type: Mapped[AccountType | None] = mapped_column(
        Enum(
            AccountType,
            name="account_type_enum",
            # Without an explicit schema, SQLAlchemy creates native Postgres
            # enum types in `public` regardless of the table's own schema —
            # silently breaking this service's schema isolation. Must match
            # `Base.metadata.schema`.
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=True,
    )
    connected: Mapped[bool] = mapped_column(default=True, server_default="true")

    __table_args__ = (
        Index("ix_instagram_accounts_user_id_connected", "user_id", "connected"),
    )
