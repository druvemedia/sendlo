"""`notification.device_tokens` — push device-token registry (plan §12).
`credential` is a bare token string for iOS/Android, or a Web Push
subscription object (`{endpoint, keys: {p256dh, auth}}`) for Web — stored
as JSONB either way rather than adding a nullable-per-platform column pair.
Re-registering the same `(user_id, device_id)` upserts in place (token
rotation); an invalid/expired token is flagged `is_valid=false` on
provider rejection, never hard-deleted (retained for audit/debugging, same
"flag, don't erase" convention as `Payment.status` transitions).
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, String, UniqueConstraint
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

    __table_args__ = (
        UniqueConstraint("user_id", "device_id", name="uq_device_tokens_user_device"),
    )
