"""The `whatsapp.conversations` table: one thread per (connected WhatsApp
phone number, customer phone number) pair.

Deliberately scoped to whatsapp-service, not a cross-channel `Contact`/
`Conversation` model — no such model exists anywhere in this codebase yet
(see docs/architecture/03-data-architecture.md for the documented, unbuilt
cross-channel design). Field names (`direction` on `ConversationMessage`,
`occurred_at`) intentionally match that documented shape so a future
migration into it is additive, not a rewrite — see that same doc's
`CONVERSATION`/`CONVERSATION_MESSAGE` tables.

See `app/models/whatsapp_account.py` for why `user_id` has no database
foreign key here (same reasoning as `WhatsAppAccount.user_id`).
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class Conversation(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A message thread with one WhatsApp contact, on one connected number."""

    __tablename__ = "conversations"

    # No database FK to auth.users — see app/models/whatsapp_account.py.
    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)

    whatsapp_account_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("whatsapp_accounts.id"), nullable=False, index=True
    )

    # The customer's WhatsApp phone number (Meta's `wa_id`) — the natural
    # key for "which contact is this thread with" on this connected number.
    contact_wa_id: Mapped[str] = mapped_column(String(32), nullable=False)
    # Best-effort, Meta-supplied (`contacts[].profile.name`); can change
    # between messages, never treated as a stable identifier.
    contact_name: Mapped[str | None] = mapped_column(String(255), nullable=True)

    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # When the owning agent last viewed this conversation (Phase 1D) — a
    # distinct concept from `ConversationMessage.read_at` (Meta's delivery
    # receipt for an OUTBOUND message, i.e. did the *customer* read our
    # reply). `NULL` means "never marked read", not "read at time zero".
    last_read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("whatsapp_account_id", "contact_wa_id", name="uq_conversations_account_contact"),
    )
