"""`notification.device_tokens` — push device-token registry (plan §12).
`credential` is a bare token string for iOS/Android, or a Web Push
subscription object (`{endpoint, keys: {p256dh, auth}}`) for Web — stored
as JSONB either way rather than adding a nullable-per-platform column pair.
Re-registering the same `(user_id, device_id)` upserts in place (token
rotation); an invalid/expired token is flagged `is_valid=false` on
provider rejection, never hard-deleted (retained for audit/debugging, same
"flag, don't erase" convention as `Payment.status` transitions).

Unified Notifications Phase 0:
- `token_hash` = sha256 (hex) of the provider token (APNs device token, FCM
  registration token, Web Push endpoint). A partial unique index allows ONE
  valid row per physical token, across all users: when another user (or
  another device id) registers the same token, the older row is invalidated
  first, so a shared phone never receives the previous account's pushes.
- `apns_environment` (IOS): "sandbox" or "production", which APNs host the
  token belongs to. NULL → `APNS_USE_SANDBOX` decides.
- `last_seen_at` is set on every registration; `last_used_at` on every
  successful push.
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, Index, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import Platform
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class DeviceToken(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "device_tokens"

    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    platform: Mapped[Platform] = mapped_column(
        Enum(
            Platform, name="notification_platform_enum", schema=Base.metadata.schema,
            native_enum=True, values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
    )
    device_id: Mapped[str] = mapped_column(String(255), nullable=False)
    credential: Mapped[dict] = mapped_column(JSONB, nullable=False)
    is_valid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    apns_environment: Mapped[str | None] = mapped_column(String(16), nullable=True)
    app_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # M-A Phase 2: the sign-in session (`sid` of the access token) that last registered this row. NULL for
    # rows registered before Phase 2 ("session unknown"; switched off by any revocation of the user).
    # Never returned by the API.
    session_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("user_id", "device_id", name="uq_device_tokens_user_device"),
        Index(
            "ux_device_tokens_valid_token_hash",
            "platform", "token_hash",
            unique=True,
            postgresql_where=text("is_valid AND token_hash IS NOT NULL"),
        ),
        Index("ix_device_tokens_user_session", "user_id", "session_id"),
    )
