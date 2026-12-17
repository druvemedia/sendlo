"""The `gmb.gmb_accounts` table: a Sendlo user's connected Google identity,
plus everything needed to call the Business Profile APIs on their behalf
(access/refresh token).

Unlike Instagram Login (where the authorizing account IS the thing being
acted on), a single Google identity can see multiple Business Profile
"accounts" (each with their own locations) — see `GmbLocation` for that
next level down. This row only represents the OAuth grant itself.

See `app/models/user.py` in auth-service for why `user_id` has no database
foreign key here.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.config import get_settings
from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin
from sendlo_shared.security import EncryptedString


class GmbAccount(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A Sendlo user's connected Google Business Profile OAuth grant."""

    __tablename__ = "gmb_accounts"

    # No database FK to auth.users — see app/models/user.py in auth-service.
    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)

    # The Google identity's own subject id (`sub` from the OpenID Connect
    # userinfo endpoint, fetched right after token exchange — see
    # `GoogleBusinessProfileClient.get_userinfo`). Used the same way
    # `instagram_user_id` is: the natural key for "is this Google identity
    # already connected to someone else."
    google_user_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Encrypted at rest (see `EncryptedString`) — a database dump alone
    # isn't enough to call the Business Profile APIs on a user's behalf.
    access_token: Mapped[str] = mapped_column(
        EncryptedString(get_settings().token_encryption_key), nullable=False
    )
    # Only present if Google actually returned one on this exchange (it
    # omits it on a repeat consent without `prompt=consent`) — see
    # `GmbOAuthService.handle_callback` for why a missing refresh_token on
    # an *update* keeps the previously stored one instead of overwriting it
    # with NULL.
    refresh_token: Mapped[str | None] = mapped_column(
        EncryptedString(get_settings().token_encryption_key), nullable=True
    )
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    scope: Mapped[str | None] = mapped_column(String(512), nullable=True)
    last_refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    connected: Mapped[bool] = mapped_column(default=True, server_default="true")

    # Audit XS-03: set while the owner's disconnect still has tokens to revoke at Google. The tokens stay stored
    # (encrypted, unused: `connected` is false) until Google confirms, then all three are cleared with them. A
    # reconnect clears them too, so a retry never revokes the new grant.
    revocation_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revocation_next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revocation_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # Task 9B: +1 on every connect or reconnect. A revocation records the generation it is for
    # (`revocation_generation`) and never acts once the row holds a newer one. `revocation_last_call_at` (kept after
    # the revocation finishes) is when Sendlo last asked Google to revoke; a reconnect that began before it confirms
    # its new grant with Google first, because Google may end the whole grant, also tokens issued meanwhile.
    credential_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    revocation_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    revocation_last_call_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_gmb_accounts_user_id_connected", "user_id", "connected"),
        Index(
            "ix_gmb_accounts_revocation_due", "revocation_next_attempt_at",
            postgresql_where=text("revocation_next_attempt_at IS NOT NULL"),
        ),
    )
