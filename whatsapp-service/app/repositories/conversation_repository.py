"""Persistence for `Conversation`. No RabbitMQ consumption, no message
persistence — those are service-layer/`ConversationMessageRepository`
concerns.
"""

import uuid
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Conversation


class ConversationRepository:
    """CRUD access to the `whatsapp.conversations` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_or_create(
        self,
        *,
        user_id: uuid.UUID,
        whatsapp_account_id: uuid.UUID,
        contact_wa_id: str,
        contact_name: str | None,
    ) -> Conversation:
        """Find the existing thread for `(whatsapp_account_id, contact_wa_id)`,
        or create one. `contact_name` is refreshed on every inbound message
        when Meta supplies one (best-effort display name, not a stable
        identifier — see the model docstring) but never overwritten with
        `None` if a caller doesn't have a name to offer.

        Race-safe: if two inbound messages from the same new contact are
        processed concurrently (two consumer instances, or a redelivery
        racing the original), the loser's `INSERT` hits the
        `uq_conversations_account_contact` unique constraint. The insert
        runs inside a SAVEPOINT (`begin_nested()`) so that failure rolls
        back only this insert, not the whole transaction — this method is
        called from `ConversationService.record_inbound_message` in the
        same transaction as the follow-up `ConversationMessage` insert, so
        a plain `session.rollback()` here would discard that too. Same
        SAVEPOINT-scoped-failure shape as `EventRepository.create_if_not_duplicate`.
        """
        conversation = await self._get_by_account_and_contact(whatsapp_account_id, contact_wa_id)
        if conversation is not None:
            if contact_name is not None and contact_name != conversation.contact_name:
                conversation.contact_name = contact_name
                await self._session.flush()
            return conversation

        try:
            async with self._session.begin_nested():
                conversation = Conversation(
                    user_id=user_id,
                    whatsapp_account_id=whatsapp_account_id,
                    contact_wa_id=contact_wa_id,
                    contact_name=contact_name,
                )
                self._session.add(conversation)
                await self._session.flush()
        except IntegrityError:
            existing = await self._get_by_account_and_contact(whatsapp_account_id, contact_wa_id)
            if existing is None:
                # Structurally shouldn't happen (the IntegrityError came
                # from this exact unique constraint), but never silently
                # swallow an unexplained conflict.
                raise
            return existing
        return conversation

    async def get_by_id(self, conversation_id: uuid.UUID) -> Conversation | None:
        return await self._session.get(Conversation, conversation_id)

    async def _get_by_account_and_contact(
        self, whatsapp_account_id: uuid.UUID, contact_wa_id: str
    ) -> Conversation | None:
        stmt = select(Conversation).where(
            Conversation.whatsapp_account_id == whatsapp_account_id,
            Conversation.contact_wa_id == contact_wa_id,
        )
        return await self._session.scalar(stmt)

    async def touch_last_message_at(self, conversation: Conversation, *, occurred_at: datetime) -> None:
        """Advances `last_message_at` only forward — a redelivered/out-of-order
        message must never rewind it back past a more recent one already recorded.
        """
        if conversation.last_message_at is None or occurred_at > conversation.last_message_at:
            conversation.last_message_at = occurred_at
            await self._session.flush()

    async def mark_read(self, conversation: Conversation, *, read_at: datetime) -> None:
        """Advances `last_read_at` only forward — same monotonic discipline
        as `touch_last_message_at`, so an out-of-order or concurrent
        mark-read call (e.g. two tabs for the same user) can never rewind
        it back past a more recent one already recorded.
        """
        if conversation.last_read_at is None or read_at > conversation.last_read_at:
            conversation.last_read_at = read_at
            await self._session.flush()

    async def list_for_user(
        self, user_id: uuid.UUID, *, offset: int = 0, limit: int = 20
    ) -> list[Conversation]:
        """Inbox listing (Phase 1C) — most recently active conversations
        first. `last_message_at IS NULL` (structurally shouldn't happen —
        a conversation is only ever created alongside its first message —
        but sorts last defensively rather than first if it ever did)."""
        stmt = (
            select(Conversation)
            .where(Conversation.user_id == user_id)
            .order_by(Conversation.last_message_at.desc().nulls_last())
            .offset(offset)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def count_for_user(self, user_id: uuid.UUID) -> int:
        stmt = select(func.count()).select_from(Conversation).where(Conversation.user_id == user_id)
        return await self._session.scalar(stmt) or 0

    async def delete_for_user(self, user_id: uuid.UUID) -> int:
        """Deletion saga step (Phase 1C). Must run AFTER
        `ConversationMessageRepository.delete_for_user` (FK) and BEFORE
        `WhatsAppAccountRepository.delete_for_user` (FK on
        `whatsapp_account_id`) — see `AdminPurgeService.purge_user`'s
        explicit ordering. Idempotent — a repeat call for a user with
        nothing left is a safe no-op.
        """
        stmt = delete(Conversation).where(Conversation.user_id == user_id)
        result = await self._session.execute(stmt)
        await self._session.flush()
        return result.rowcount or 0
