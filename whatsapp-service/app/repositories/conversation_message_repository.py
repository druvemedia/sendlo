"""Persistence for `ConversationMessage`. No RabbitMQ consumption, no
conversation find-or-create logic — those are service-layer/
`ConversationRepository` concerns.
"""

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation_message import ConversationMessage
from app.models.enums import MessageDirection


class ConversationMessageRepository:
    """CRUD access to the `whatsapp.conversation_messages` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_if_not_duplicate(
        self,
        *,
        conversation_id: uuid.UUID,
        direction: MessageDirection,
        wa_message_id: str,
        message_type: str,
        text_body: str | None,
        payload: dict,
        occurred_at: datetime,
    ) -> ConversationMessage | None:
        """Insert a new message, or return `None` if `wa_message_id` already
        exists — the hard idempotency guarantee against a Meta webhook
        retry (redelivered through RabbitMQ under a possibly-different
        `event_id`, see the event's own docstring) creating a duplicate
        row. Runs inside a SAVEPOINT so this failure doesn't roll back the
        conversation row already flushed earlier in the same transaction
        (`ConversationService.record_inbound_message` calls
        `ConversationRepository.get_or_create` first) — same pattern as
        `EventRepository.create_if_not_duplicate`.
        """
        try:
            async with self._session.begin_nested():
                message = ConversationMessage(
                    conversation_id=conversation_id,
                    direction=direction,
                    wa_message_id=wa_message_id,
                    message_type=message_type,
                    text_body=text_body,
                    payload=payload,
                    occurred_at=occurred_at,
                )
                self._session.add(message)
                await self._session.flush()
        except IntegrityError:
            return None
        return message

    async def get_by_wa_message_id(self, wa_message_id: str) -> ConversationMessage | None:
        """Used for idempotency checks/tests: has this Meta message already
        been persisted?"""
        stmt = select(ConversationMessage).where(ConversationMessage.wa_message_id == wa_message_id)
        return await self._session.scalar(stmt)

    async def list_for_conversation(
        self, conversation_id: uuid.UUID, *, offset: int = 0, limit: int = 50
    ) -> list[ConversationMessage]:
        stmt = (
            select(ConversationMessage)
            .where(ConversationMessage.conversation_id == conversation_id)
            .order_by(ConversationMessage.occurred_at)
            .offset(offset)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))
