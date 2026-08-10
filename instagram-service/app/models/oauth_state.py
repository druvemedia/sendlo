"""The `instagram.oauth_states` table: short-lived CSRF-protection tokens for
the OAuth authorization-code flow.

Flow:
`POST /oauth/connect` generates a random `state`, stores a row, and returns
Meta's authorization URL with that `state`. Meta redirects the user's
browser back to `GET /oauth/callback?code=...&state=...`; the callback only
proceeds if `state` matches an unexpired, not-yet-used row — this is what
stops an attacker from tricking a victim into completing an OAuth flow the
attacker initiated (or replaying a captured callback URL).
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, String
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class OAuthState(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One pending (or completed) OAuth authorization attempt."""

    __tablename__ = "oauth_states"

    # No FK — see app/models/user.py in auth-service for why user_id is a
    # plain cross-service reference, never a database foreign key.
    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)

    state: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Which client started this connect attempt ("web" | "ios" | "android")
    # — read back at callback time to pick the right post-OAuth redirect
    # destination. Not a security boundary itself (state validation is);
    # this only ever selects among a small set of backend-configured URLs,
    # never an arbitrary client-supplied one.
    platform: Mapped[str] = mapped_column(String(16), nullable=False, default="web")
