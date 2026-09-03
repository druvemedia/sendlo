"""Business logic for WhatsApp conversations/messages: turning inbound
events into persisted rows (Phase 1B), applying delivery/read status
updates, sending outbound replies, and serving the authenticated inbox API
(Phase 1C). The RabbitMQ consumer and the API routes both call this; it has
no knowledge of RabbitMQ or HTTP itself.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Conversation
from app.models.conversation_message import ConversationMessage
from app.models.enums import MessageDirection, MessageStatus
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.services.realtime_publisher import publish_event
from app.services.whatsapp_client import WhatsAppClient
from sendlo_shared.event_bus import WhatsAppMessageReceivedEvent, WhatsAppMessageStatusEvent
from sendlo_shared.exceptions import ConflictException, NotFoundException
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient

logger = get_logger("whatsapp-service.conversation")

# How long a completed send's response is cached under its idempotency key
# — a retry within this window returns the original result instead of
# sending again; comfortably longer than any plausible client retry
# window, same order of magnitude as payment-service's checkout cache.
SEND_RESPONSE_CACHE_TTL_SECONDS = 24 * 60 * 60
SEND_LOCK_TTL_SECONDS = 30


class ConversationService:
    def __init__(
        self,
        *,
        session: AsyncSession,
        accounts_repo: WhatsAppAccountRepository,
        conversations_repo: ConversationRepository,
        messages_repo: ConversationMessageRepository,
        whatsapp_client: WhatsAppClient | None = None,
        redis_client: RedisClient | None = None,
    ) -> None:
        self._session = session
        self._accounts = accounts_repo
        self._conversations = conversations_repo
        self._messages = messages_repo
        self._whatsapp = whatsapp_client
        self._redis = redis_client

    async def _commit_before_publish(self) -> None:
        """Both callers of this service (a per-request `get_db` session and
        the RabbitMQ consumer's `session_scope()`) only commit *after* the
        method that used them returns — which would mean every `_publish`
        call below fires before its own write is actually durable. This
        forces the commit at the exact point it belongs: right after the
        write, strictly before the realtime notification is ever sent. The
        caller's own wrapping commit (still runs afterwards) then simply
        commits an empty follow-up transaction — a safe no-op.
        """
        await self._session.commit()

    async def _publish(self, *, user_id: uuid.UUID, event_type: str, data: dict) -> None:
        """No-ops when constructed without a `redis_client` (e.g. plenty of
        existing unit tests, and any future consumer-only construction) —
        realtime notification is additive, never a precondition for the
        database write it follows."""
        if self._redis is None:
            return
        await publish_event(self._redis, user_id=user_id, event_type=event_type, data=data)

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

        conversation = await self._conversations.get_or_create(
            user_id=account.user_id,
            whatsapp_account_id=account.id,
            contact_wa_id=event.contact_wa_id,
            contact_name=event.contact_name,
        )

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

        # Best-effort realtime notification — published only after the
        # transaction above has committed the message/conversation rows;
        # see `_commit_before_publish`'s and `realtime_publisher`'s own
        # docstrings for why a failure here is swallowed, not raised.
        await self._commit_before_publish()
        await self._publish(
            user_id=account.user_id,
            event_type="message.created",
            data={
                "conversation_id": str(conversation.id),
                "message_id": str(message.id),
                "direction": message.direction.value,
                "wa_message_id": message.wa_message_id,
                "message_type": message.message_type,
                "text_body": message.text_body,
                "occurred_at": message.occurred_at.isoformat(),
            },
        )
        unread_count = await self._messages.count_unread(conversation.id, since=conversation.last_read_at)
        await self._publish(
            user_id=account.user_id,
            event_type="conversation.unread_updated",
            data={"conversation_id": str(conversation.id), "unread_count": unread_count},
        )
        return message

    async def apply_status_update(
        self, event: WhatsAppMessageStatusEvent
    ) -> ConversationMessage | None:
        """Applies a delivery/read/failure status to the outbound message
        `event.wa_message_id` refers to. Returns `None` (safe, expected) if
        no such message exists yet, or if the status was rejected as
        stale/duplicate by `ConversationMessageRepository.apply_status_update`'s
        monotonic-progression rule — never an error either way.
        """
        try:
            status = MessageStatus(event.status.upper())
        except ValueError:
            # An unrecognized status value (Meta adds one we don't know
            # about yet) — logged and dropped, not a processing failure.
            logger.warning(
                "whatsapp_conversation.unrecognized_status",
                extra={"wa_message_id": event.wa_message_id, "status": event.status},
            )
            return None

        message = await self._messages.apply_status_update(
            wa_message_id=event.wa_message_id,
            status=status,
            status_timestamp=event.status_timestamp,
            failed_reason=event.failed_reason,
        )
        if message is None:
            logger.info(
                "whatsapp_conversation.status_update_skipped",
                extra={"wa_message_id": event.wa_message_id, "status": event.status},
            )
            return None

        logger.info(
            "whatsapp_conversation.status_applied",
            extra={"wa_message_id": event.wa_message_id, "status": event.status},
        )

        await self._commit_before_publish()
        conversation = await self._conversations.get_by_id(message.conversation_id)
        if conversation is not None:
            await self._publish(
                user_id=conversation.user_id,
                event_type="message.status_updated",
                data={
                    "conversation_id": str(conversation.id),
                    "message_id": str(message.id),
                    "wa_message_id": message.wa_message_id,
                    "status": message.status.value if message.status else None,
                    "sent_at": message.sent_at.isoformat() if message.sent_at else None,
                    "delivered_at": message.delivered_at.isoformat() if message.delivered_at else None,
                    "read_at": message.read_at.isoformat() if message.read_at else None,
                    "failed_reason": message.failed_reason,
                },
            )
        return message

    async def send_reply(
        self,
        *,
        user_id: uuid.UUID,
        conversation_id: uuid.UUID,
        text: str,
        idempotency_key: str,
    ) -> ConversationMessage:
        """Sends a free-form text reply into an existing conversation and
        persists it as an OUTBOUND message. Ownership is checked twice —
        once via the conversation's own `user_id`, once via the connected
        account's `user_id` — since a caller could in principle name a
        conversation id that exists but isn't theirs, or (structurally
        impossible today, but defended anyway) whose account changed
        ownership.

        Idempotency: a Redis lock + cached-response pair keyed by
        `(user_id, idempotency_key)`, same shape as payment-service's
        checkout idempotency — a retry with the same key returns the
        original send's result without calling Meta again. `self._redis`/
        `self._whatsapp` must be provided (see `__init__`) for this method
        to be usable; the RabbitMQ consumer never calls it and constructs
        `ConversationService` without them.
        """
        assert self._redis is not None and self._whatsapp is not None, (
            "send_reply requires whatsapp_client/redis_client — not wired for consumer-only use"
        )

        response_cache_key = f"whatsapp_send:response:{user_id}:{idempotency_key}"
        cached = await self._redis.get_json(response_cache_key)
        if cached is not None:
            cached_message = await self._messages.get_by_wa_message_id(cached["wa_message_id"])
            if cached_message is not None:
                return cached_message
            # Cached response but the row is gone (should not happen —
            # defensive only). Fall through and actually send rather than
            # silently returning nothing for a caller waiting on a reply.

        lock_key = f"whatsapp_send:lock:{user_id}:{idempotency_key}"
        acquired = await self._redis.acquire_idempotency_lock(lock_key, ttl_seconds=SEND_LOCK_TTL_SECONDS)
        if not acquired:
            raise ConflictException("A send with this idempotency key is already in progress")

        try:
            conversation = await self._conversations.get_by_id(conversation_id)
            if conversation is None or conversation.user_id != user_id:
                raise NotFoundException("Conversation not found")

            account = await self._accounts.get_by_id(conversation.whatsapp_account_id)
            if account is None or account.user_id != user_id or not account.connected:
                raise NotFoundException("Conversation not found")

            response = await self._whatsapp.send_text_message(
                access_token=account.access_token,
                phone_number_id=account.phone_number_id,
                to=conversation.contact_wa_id,
                body=text,
            )
            wa_message_id = response["messages"][0]["id"]
            now = datetime.now(timezone.utc)

            message = await self._messages.create_if_not_duplicate(
                conversation_id=conversation.id,
                direction=MessageDirection.OUTBOUND,
                wa_message_id=wa_message_id,
                message_type="text",
                text_body=text,
                payload=response,
                occurred_at=now,
                # A successful API response only means Meta accepted the
                # message for delivery — SENT, never DELIVERED. See
                # `ConversationMessage`'s module docstring.
                status=MessageStatus.SENT,
                sent_at=now,
            )
            if message is None:
                # Meta genuinely cannot return the same wa_message_id twice
                # for two different sends — this is defensive symmetry with
                # the inbound path, not an expected outcome here.
                message = await self._messages.get_by_wa_message_id(wa_message_id)

            await self._conversations.touch_last_message_at(conversation, occurred_at=now)
            await self._commit_before_publish()

            await self._redis.set_json(
                response_cache_key, {"wa_message_id": wa_message_id}, ttl_seconds=SEND_RESPONSE_CACHE_TTL_SECONDS
            )
            logger.info(
                "whatsapp_conversation.reply_sent",
                extra={"conversation_id": str(conversation.id), "wa_message_id": wa_message_id},
            )
            await self._publish(
                user_id=user_id,
                event_type="message.created",
                data={
                    "conversation_id": str(conversation.id),
                    "message_id": str(message.id),
                    "direction": message.direction.value,
                    "wa_message_id": message.wa_message_id,
                    "message_type": message.message_type,
                    "text_body": message.text_body,
                    "occurred_at": message.occurred_at.isoformat(),
                    "status": message.status.value if message.status else None,
                },
            )
            return message
        finally:
            await self._redis.release_idempotency_lock(lock_key)

    async def mark_read(self, *, user_id: uuid.UUID, conversation_id: uuid.UUID) -> int:
        """Marks a conversation read as of now and returns its resulting
        unread count (0, unless a new inbound message arrived in the same
        instant). Ownership-checked the same way as `list_messages`."""
        conversation = await self._conversations.get_by_id(conversation_id)
        if conversation is None or conversation.user_id != user_id:
            raise NotFoundException("Conversation not found")

        now = datetime.now(timezone.utc)
        await self._conversations.mark_read(conversation, read_at=now)
        await self._commit_before_publish()

        unread_count = await self._messages.count_unread(conversation.id, since=conversation.last_read_at)
        await self._publish(
            user_id=user_id,
            event_type="conversation.unread_updated",
            data={"conversation_id": str(conversation.id), "unread_count": unread_count},
        )
        return unread_count

    async def list_conversations(
        self, *, user_id: uuid.UUID, offset: int, limit: int
    ) -> tuple[list[Conversation], int]:
        items = await self._conversations.list_for_user(user_id, offset=offset, limit=limit)
        total = await self._conversations.count_for_user(user_id)
        return items, total

    async def list_messages(
        self, *, user_id: uuid.UUID, conversation_id: uuid.UUID, offset: int, limit: int
    ) -> tuple[list[ConversationMessage], int]:
        """Ownership-checked before any data is used, same posture as
        every resource-scoped route audited in the Phase 1 security review
        — `NotFoundException` (not `ForbiddenException`) so a caller can't
        distinguish "doesn't exist" from "isn't yours"."""
        conversation = await self._conversations.get_by_id(conversation_id)
        if conversation is None or conversation.user_id != user_id:
            raise NotFoundException("Conversation not found")

        items = await self._messages.list_for_conversation(conversation_id, offset=offset, limit=limit)
        total = await self._messages.count_for_conversation(conversation_id)
        return items, total
