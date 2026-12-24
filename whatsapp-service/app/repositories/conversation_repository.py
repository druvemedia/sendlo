"""Persistence for `Conversation`. No RabbitMQ consumption, no message
persistence — those are service-layer/`ConversationMessageRepository`
concerns.
"""

import uuid
from datetime import datetime

from sqlalchemy import Select, delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Conversation


class MissingContactIdentityError(Exception):
    """Without a user id or phone number nobody can tell whose message it is. Not transient: goes to the DLQ."""


class ConversationRepository:
    """CRUD access to the `whatsapp.conversations` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_or_create(
        self,
        *,
        user_id: uuid.UUID,
        whatsapp_account_id: uuid.UUID,
        contact_wa_id: str | None,
        contact_name: str | None,
        contact_user_id: str | None = None,
        contact_username: str | None = None,
    ) -> Conversation:
        """Find the customer's conversation on this account, or create one (WA5-1a).

        - The user id decides whenever there is one. If it is new, but the phone number has a conversation without a
          user id, that conversation gets it, unless the number is already known to belong to another user id: numbers
          pass from one person to the next, so then nobody can tell whose messages those are.
        - A conversation of another user id is never taken over.
        - With only a phone number, that number decides.
        - Names and usernames are stored for display and never compared.

        Name, username and phone number are refreshed when given, never cleared.

        Race-safe: whoever has to create or link, or gives a conversation another number, takes a lock per account
        until its transaction ends and looks again. So no number can get an owner unseen while a user id is linked.
        The unique indexes guard against writers that don't take the lock. The write runs in a SAVEPOINT, so a
        conflict there doesn't discard the caller's transaction.
        """
        contact_user_id, contact_wa_id = contact_user_id or None, contact_wa_id or None
        if contact_user_id is None and contact_wa_id is None:
            raise MissingContactIdentityError("the message has neither a user id nor a phone number")

        conversation = await self._find(whatsapp_account_id, contact_user_id, contact_wa_id)
        if conversation is None or (contact_wa_id is not None and contact_wa_id != conversation.contact_wa_id):
            await self._session.execute(
                select(func.pg_advisory_xact_lock(func.hashtext(f"whatsapp-contact:{whatsapp_account_id}")))
            )
            conversation = await self._find(whatsapp_account_id, contact_user_id, contact_wa_id)
        if conversation is None:
            try:
                async with self._session.begin_nested():
                    if (
                        contact_user_id is not None
                        and contact_wa_id is not None
                        and not await self._with_known_owner(whatsapp_account_id, contact_wa_id)
                    ):
                        conversation = await self._session.scalar(
                            self._phone_only(whatsapp_account_id, contact_wa_id)
                            .with_for_update()
                            .execution_options(populate_existing=True)
                        )
                    if conversation is None:
                        conversation = Conversation(user_id=user_id, whatsapp_account_id=whatsapp_account_id)
                        self._session.add(conversation)
                    conversation.contact_user_id = contact_user_id
                    conversation.contact_wa_id = contact_wa_id
                    await self._session.flush()
            except IntegrityError:
                conversation = await self._find(whatsapp_account_id, contact_user_id, contact_wa_id)
                if conversation is None:
                    raise

        for field, value in (
            ("contact_wa_id", contact_wa_id),
            ("contact_name", contact_name),
            ("contact_username", contact_username),
        ):
            if value and value != getattr(conversation, field):
                setattr(conversation, field, value)
        await self._session.flush()
        return conversation

    @staticmethod
    def _phone_only(whatsapp_account_id: uuid.UUID, contact_wa_id: str) -> Select[tuple[Conversation]]:
        return select(Conversation).where(
            Conversation.whatsapp_account_id == whatsapp_account_id,
            Conversation.contact_wa_id == contact_wa_id,
            Conversation.contact_user_id.is_(None),
        )

    async def _find(
        self, whatsapp_account_id: uuid.UUID, contact_user_id: str | None, contact_wa_id: str | None
    ) -> Conversation | None:
        if contact_user_id is not None:
            return await self._session.scalar(
                select(Conversation).where(
                    Conversation.whatsapp_account_id == whatsapp_account_id,
                    Conversation.contact_user_id == contact_user_id,
                )
            )
        conversation = await self._session.scalar(self._phone_only(whatsapp_account_id, contact_wa_id))
        if conversation is not None:
            return conversation
        # An event from before user ids, whose conversation has one by now. If two people had the number, it is not
        # known whose message this is.
        owned = await self._with_known_owner(whatsapp_account_id, contact_wa_id)
        return owned[0] if len(owned) == 1 else None

    async def _with_known_owner(self, whatsapp_account_id: uuid.UUID, contact_wa_id: str) -> list[Conversation]:
        """Conversations of customers with a user id who have this number. At most two: more makes no difference."""
        return list(
            await self._session.scalars(
                select(Conversation)
                .where(
                    Conversation.whatsapp_account_id == whatsapp_account_id,
                    Conversation.contact_wa_id == contact_wa_id,
                    Conversation.contact_user_id.is_not(None),
                )
                .limit(2)
            )
        )

    async def get_by_id(self, conversation_id: uuid.UUID) -> Conversation | None:
        return await self._session.get(Conversation, conversation_id)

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
