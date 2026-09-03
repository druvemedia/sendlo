"""Persistence for `ConversationMessage`. No RabbitMQ consumption, no
conversation find-or-create logic — those are service-layer/
`ConversationRepository` concerns.
"""

import uuid
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Conversation
from app.models.conversation_message import ConversationMessage
from app.models.enums import MESSAGE_STATUS_RANK, MessageDirection, MessageStatus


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
        status: MessageStatus | None = None,
        sent_at: datetime | None = None,
    ) -> ConversationMessage | None:
        """Insert a new message, or return `None` if `wa_message_id` already
        exists — the hard idempotency guarantee against a Meta webhook
        retry (redelivered through RabbitMQ under a possibly-different
        `event_id`, see the event's own docstring) creating a duplicate
        row, and (Phase 1C) against a duplicate outbound send retry too.
        Runs inside a SAVEPOINT so this failure doesn't roll back the
        conversation row already flushed earlier in the same transaction
        (`ConversationService.record_inbound_message`/`send_reply` call
        `ConversationRepository.get_or_create` first) — same pattern as
        `EventRepository.create_if_not_duplicate`.

        `status`/`sent_at` are only ever passed for `direction=OUTBOUND`
        (a successful send is `status=SENT`, never `DELIVERED` — see
        `ConversationService.send_reply`); inbound messages leave both
        `None`, since an inbound message has no delivery status of its own.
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
                    status=status,
                    sent_at=sent_at,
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

    async def apply_status_update(
        self,
        *,
        wa_message_id: str,
        status: MessageStatus,
        status_timestamp: datetime,
        failed_reason: str | None = None,
    ) -> ConversationMessage | None:
        """Applies a delivery/read/failure status to the outbound message
        identified by `wa_message_id`. Returns `None` (a safe, expected
        outcome, never an error) if:

        - no message with this `wa_message_id` exists yet (a status for a
          message we haven't recorded — e.g. sent from a code path that
          hasn't reached persistence yet, or a stale/foreign id), or
        - the message is currently `FAILED` (terminal — nothing overwrites
          it), or
        - `status`'s rank is not strictly greater than the current status's
          rank (an older/duplicate status arriving after a newer one —
          e.g. a redelivered "sent" webhook arriving after "read" was
          already recorded).

        `FAILED` itself is always accepted regardless of current rank
        (Meta reporting a failure is authoritative — a message already
        marked SENT/DELIVERED can still fail e.g. on eventual expiry), but
        once *applied*, no later status can change it.
        """
        message = await self.get_by_wa_message_id(wa_message_id)
        if message is None:
            return None
        if message.status == MessageStatus.FAILED:
            return None

        if status != MessageStatus.FAILED:
            new_rank = MESSAGE_STATUS_RANK[status]
            current_rank = MESSAGE_STATUS_RANK.get(message.status, 0) if message.status else 0
            if new_rank <= current_rank:
                return None

        message.status = status
        if status == MessageStatus.SENT:
            message.sent_at = status_timestamp
        elif status == MessageStatus.DELIVERED:
            message.delivered_at = status_timestamp
        elif status == MessageStatus.READ:
            message.read_at = status_timestamp
        elif status == MessageStatus.FAILED:
            message.failed_reason = failed_reason

        await self._session.flush()
        return message

    async def count_unread(self, conversation_id: uuid.UUID, *, since: datetime | None) -> int:
        """Count of INBOUND messages that occurred after `since` (the
        conversation's `last_read_at`, or `None` if it has never been
        marked read, in which case every inbound message counts). Only
        `direction=INBOUND` counts — an outbound message being
        SENT/DELIVERED/READ by the customer has nothing to do with the
        agent's own unread count.
        """
        stmt = (
            select(func.count())
            .select_from(ConversationMessage)
            .where(
                ConversationMessage.conversation_id == conversation_id,
                ConversationMessage.direction == MessageDirection.INBOUND,
            )
        )
        if since is not None:
            stmt = stmt.where(ConversationMessage.occurred_at > since)
        return await self._session.scalar(stmt) or 0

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

    async def count_for_conversation(self, conversation_id: uuid.UUID) -> int:
        stmt = select(func.count()).select_from(ConversationMessage).where(
            ConversationMessage.conversation_id == conversation_id
        )
        return await self._session.scalar(stmt) or 0

    async def delete_for_user(self, user_id: uuid.UUID) -> int:
        """Deletion saga step (Phase 1C) — deletes every message in every
        conversation owned by `user_id`. Must run before
        `ConversationRepository.delete_for_user` (FK: `conversation_id` has
        no `ondelete=CASCADE`), same ordering discipline as instagram-
        service's `AdminPurgeService` (workflow steps before executions).
        Idempotent — a repeat call for a user with nothing left is a safe
        no-op (returns 0), required for saga step retry.
        """
        conversation_ids = select(Conversation.id).where(Conversation.user_id == user_id)
        stmt = delete(ConversationMessage).where(ConversationMessage.conversation_id.in_(conversation_ids))
        result = await self._session.execute(stmt)
        await self._session.flush()
        return result.rowcount or 0
