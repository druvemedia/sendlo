"""The `whatsapp.whatsapp_accounts` table: a Sendlo user's connected WhatsApp
Business phone number, plus everything needed to call the WhatsApp Cloud API
on their behalf (a System User access token).

Phase 1A connects via manual entry (WABA id + phone_number_id + System User
access token, obtained directly from Meta Business Manager) — there is no
OAuth grant to represent, unlike `GmbAccount`/`InstagramAccount`. The row
models one connected **phone number**, not one WABA: a WABA can hold
multiple phone numbers, and sending/receiving happens per phone number, so
`phone_number_id` (not `waba_id`) is the natural key and the unique
constraint. `waba_id` is kept as a plain indexed grouping column for the
(likely, later) case of listing every number under one WABA.

See `app/models/user.py` in auth-service for why `user_id` has no database
foreign key here.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.config import get_settings
from app.models.base import Base
from app.models.enums import AccountAuthStatus, AccountHealth, SubscriptionStatus
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin
from sendlo_shared.security import EncryptedString


class WhatsAppAccount(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A Sendlo user's connected WhatsApp Business phone number."""

    __tablename__ = "whatsapp_accounts"

    # No database FK to auth.users — see app/models/user.py in auth-service.
    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)

    waba_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    # The natural key — see module docstring for why this, not `waba_id`,
    # is unique.
    phone_number_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)

    # Populated from the WhatsApp Cloud API at connect time (see
    # `WhatsAppClient.get_phone_number_details`) — both are Meta's own
    # values, not user-entered, so a successful connect proves the token
    # actually has access to this phone number.
    display_phone_number: Mapped[str | None] = mapped_column(String(64), nullable=True)
    verified_name: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Encrypted at rest (see `EncryptedString`) — a database dump alone
    # isn't enough to call the Cloud API on a user's behalf. No
    # refresh_token/token_expires_at columns: a manually-entered System User
    # token has no Sendlo-held refresh mechanism — see
    # `WhatsAppAccountService.disconnect`'s docstring.
    access_token: Mapped[str] = mapped_column(
        EncryptedString(get_settings().token_encryption_key), nullable=False
    )

    connected: Mapped[bool] = mapped_column(default=True, server_default="true")

    # --- Connection health (WA-3, `app/services/account_health.py`) ---
    # Plain strings holding the enums' values, so a later value needs no ALTER TYPE.
    auth_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=AccountAuthStatus.UNKNOWN.value, server_default="UNKNOWN"
    )
    subscription_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=SubscriptionStatus.UNKNOWN.value, server_default="UNKNOWN"
    )
    # Meta's numeric error code from the last check. Never its text, which can quote the token.
    health_error_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    health_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    health_next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    health_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # When the current credentials were entered. A check started before that must not overwrite newer results.
    connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_whatsapp_accounts_user_id_connected", "user_id", "connected"),
    )

    @property
    def health(self) -> AccountHealth:
        if not self.connected:
            return AccountHealth.DISCONNECTED
        if self.auth_status not in (AccountAuthStatus.UNKNOWN, AccountAuthStatus.OK):
            return AccountHealth.ACTION_REQUIRED
        if self.subscription_status == SubscriptionStatus.FAILED:
            return AccountHealth.ACTION_REQUIRED
        if self.subscription_status == SubscriptionStatus.PENDING:
            return AccountHealth.PENDING
        if self.auth_status == AccountAuthStatus.OK and self.subscription_status == SubscriptionStatus.SUBSCRIBED:
            return AccountHealth.HEALTHY
        return AccountHealth.UNKNOWN
