"""The `gmb.oauth_states` table: short-lived CSRF-protection tokens for the
Google OAuth authorization-code flow. Same shape and purpose as
instagram-service's `OAuthState` — see that model's docstring for the full
rationale (state minted at `/gmb/oauth/connect`, validated+burned at
`/gmb/oauth/callback`).
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, String
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class OAuthState(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One pending (or completed) Google OAuth authorization attempt."""

    __tablename__ = "oauth_states"

    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    state: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    platform: Mapped[str] = mapped_column(String(16), nullable=False, default="web")
