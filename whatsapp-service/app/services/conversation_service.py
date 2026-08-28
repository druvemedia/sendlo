"""Business logic for turning an inbound `WhatsAppMessageReceivedEvent` into
persisted `Conversation`/`ConversationMessage` rows. The RabbitMQ consumer
calls this; it has no knowledge of RabbitMQ itself.
"""

import uuid

from app.models.conversation import Conversation
from app.models.conversation_message import ConversationMessage
from app.models.enums import MessageDirection
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from sendlo_shared.event_bus import WhatsAppMessageReceivedEvent
from sendlo_shared.logging import get_logger

logger = get_logger("whatsapp-service.conversation")


class ConversationService:
    def __init__(
        self,
        *,
        accounts_repo: WhatsAppAccountRepository,
        conversations_repo: ConversationRepository,
        messages_repo: ConversationMessageRepository,
    ) -> None:
        self._accounts = accounts_repo
        self._conversations = conversations_repo
        self._messages = messages_repo

    async def record_inbound_message(
        self, event: WhatsAppMessageReceivedEvent
    ) -> ConversationMessage | None:
        """Find-or-create the conversation, then persist the message.
        Returns `None` (a safe, expected outcome, not an error) if
        `wa_message_id` was already recorded — a redelivered event must
        never create a duplicate row.

        Deliberately trusts `event.whatsapp_account_id` (resolved once by
        webhook-service's outbox worker via the Redis account-resolution
        cache) rather than re-resolving anything from raw webhook data —
        by the time this runs, "which Sendlo account does this belong to"
        has already been decided upstream.
        """
        account = await self._accounts.get_by_id(uuid.UUID(event.whatsapp_account_id))
        if account is None:
            # Structurally shouldn't happen (the outbox worker only
            # resolves and publishes for an account it found in its own
            # cache), but a consumer must never assume a producer's
            # invariant holds forever — log loudly and drop, don't crash
            # the consumer loop over one bad event.
            logger.error(
                "whatsapp_conversation.account_not_found",
                extra={"whatsapp_account_id": event.whatsapp_account_id, "wa_message_id": event.wa_message_id},
            )
            return None

        conversation = await self._get_or_create_conversation(account_user_id=account.user_id, account_id=account.id, event=event)

        message = await self._messages.create_if_not_duplicate(
            conversation_id=conversation.id,
            direction=MessageDirection.INBOUND,
            wa_message_id=event.wa_message_id,
            message_type=event.message_type,
            text_body=event.text_body,
            payload=event.model_dump(mode="json"),
            occurred_at=event.message_timestamp,
        )
        if message is None:
            logger.info(
                "whatsapp_conversation.duplicate_message_skipped",
                extra={"wa_message_id": event.wa_message_id, "conversation_id": str(conversation.id)},
            )
            return None

        await self._conversations.touch_last_message_at(conversation, occurred_at=event.message_timestamp)
        logger.info(
            "whatsapp_conversation.message_persisted",
            extra={
                "conversation_id": str(conversation.id),
                "wa_message_id": event.wa_message_id,
                "message_type": event.message_type,
            },
        )
        return message

    async def _get_or_create_conversation(
        self, *, account_user_id: uuid.UUID, account_id: uuid.UUID, event: WhatsAppMessageReceivedEvent
    ) -> Conversation:
        return await self._conversations.get_or_create(
            user_id=account_user_id,
            whatsapp_account_id=account_id,
            contact_wa_id=event.contact_wa_id,
            contact_name=event.contact_name,
        )
