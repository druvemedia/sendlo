"""Business logic for WhatsApp conversations/messages: turning inbound
events into persisted rows (Phase 1B), applying delivery/read status
updates, sending outbound replies (`send_reply`, still the synchronous
path), durably queueing an outbound send for asynchronous delivery
(`queue_outbound_send`, H3-5-B — the new production entry point,
additive, not a replacement), serving the authenticated inbox API
(Phase 1C), and reconstructing a `ConversationMessage` from a durably-`SENT`
`WhatsAppOutboundSend` row (H3-4). The RabbitMQ consumer, the API routes,
and the H3-3 outbound worker all call this; it has no knowledge of
RabbitMQ, HTTP, or the Meta Cloud API itself — `reconstruct_outbound_message`
and `queue_outbound_send` in particular never call Meta (see their own
docstrings).
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Conversation
from app.models.conversation_message import ConversationMessage
from app.models.enums import MessageDirection, MessageStatus, OutboundSendStatus
from app.models.whatsapp_outbound_send import WhatsAppOutboundSend
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.repositories.whatsapp_outbound_send_repository import WhatsAppOutboundSendRepository
from app.services.realtime_publisher import publish_event
from app.services.send_limits import enforce_send_limits, load_send_limits
from app.services.whatsapp_client import WhatsAppClient
from sendlo_shared.event_bus import WhatsAppMessageReceivedEvent, WhatsAppMessageStatusEvent
from sendlo_shared.exceptions import ConflictException, NotFoundException
from sendlo_shared.logging import get_logger
from sendlo_shared.logging.privacy import message_ref
from sendlo_shared.redis import RedisClient

logger = get_logger("whatsapp-service.conversation")

# How long a completed send's response is cached under its idempotency key
# — a retry within this window returns the original result instead of
# sending again; comfortably longer than any plausible client retry
# window, same order of magnitude as payment-service's checkout cache.
SEND_RESPONSE_CACHE_TTL_SECONDS = 24 * 60 * 60
SEND_LOCK_TTL_SECONDS = 30

NO_PHONE_NUMBER_MESSAGE = "WhatsApp has not shared this customer's phone number, so a reply can't be sent yet"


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
        outbound_sends_repo: WhatsAppOutboundSendRepository | None = None,
    ) -> None:
        self._session = session
        self._accounts = accounts_repo
        self._conversations = conversations_repo
        self._messages = messages_repo
        self._whatsapp = whatsapp_client
        self._redis = redis_client
        # H3-4 — only `reconstruct_outbound_message` needs this; every other
        # existing method/caller (the RabbitMQ consumer, the API routes)
        # keeps working exactly as before by simply not passing it, same
        # optionality posture as `whatsapp_client`/`redis_client` above.
        self._outbound_sends = outbound_sends_repo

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
                extra={"whatsapp_account_id": event.whatsapp_account_id, "wa_message_ref": message_ref(event.wa_message_id)},
            )
            return None

        conversation = await self._conversations.get_or_create(
            user_id=account.user_id,
            whatsapp_account_id=account.id,
            contact_wa_id=event.contact_wa_id,
            contact_name=event.contact_name,
            contact_user_id=event.contact_user_id,
            contact_username=event.contact_username,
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
                extra={"wa_message_ref": message_ref(event.wa_message_id), "conversation_id": str(conversation.id)},
            )
            return None

        await self._conversations.touch_last_message_at(conversation, occurred_at=event.message_timestamp)
        logger.info(
            "whatsapp_conversation.message_persisted",
            extra={
                "conversation_id": str(conversation.id),
                "wa_message_ref": message_ref(event.wa_message_id),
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
                extra={"wa_message_ref": message_ref(event.wa_message_id), "status": event.status},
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
                extra={"wa_message_ref": message_ref(event.wa_message_id), "status": event.status},
            )
            return None

        logger.info(
            "whatsapp_conversation.status_applied",
            extra={"wa_message_ref": message_ref(event.wa_message_id), "status": event.status},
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
                    # Lets a client ignore an event older than what it already shows.
                    "updated_at": message.updated_at.isoformat(),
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
            if not conversation.contact_wa_id:
                raise ConflictException(NO_PHONE_NUMBER_MESSAGE)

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
                extra={"conversation_id": str(conversation.id), "wa_message_ref": message_ref(wa_message_id)},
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

    def _resolve_idempotent_outbound_send(
        self, existing: WhatsAppOutboundSend, *, conversation_id: uuid.UUID, text: str
    ) -> WhatsAppOutboundSend:
        """H3-5-B: same-key reuse semantics for `queue_outbound_send` (see
        its own docstring) — same conversation AND same text returns the
        existing durable row (whatever its current status: `QUEUED`,
        `SENDING`, `SENT`, `FAILED`, or `UNKNOWN` — never restarted,
        requeued, or mutated just because this is a retry); anything else
        is a genuine payload mismatch under a reused key, rejected outright
        rather than silently returning the wrong send's result.
        """
        if existing.conversation_id != conversation_id or existing.text_body != text:
            raise ConflictException(
                "This idempotency key was already used for a different conversation or message"
            )
        return existing

    async def queue_outbound_send(
        self,
        *,
        user_id: uuid.UUID,
        conversation_id: uuid.UUID,
        text: str,
        idempotency_key: str,
    ) -> WhatsAppOutboundSend:
        """H3-5-B: the new, asynchronous production entry point for an
        outbound send — durably records the intent and returns immediately,
        WITHOUT ever calling Meta. `send_reply` (above, completely
        unmodified, still fully functional and still tested) remains the
        old synchronous path; this is an additive sibling, not a
        replacement — nothing here deletes or rewrites it, and this method
        never touches `self._whatsapp` (Meta send) at all. Delivery happens
        later, out of this request entirely, via
        `app/workers/whatsapp_outbound_worker.py` (H3-3) and
        `reconstruct_outbound_message` (H3-4, above).

        Ownership checks are IDENTICAL to `send_reply`'s: the conversation
        must belong to `user_id`, and its account must be owned by
        `user_id` and currently `connected` — same `NotFoundException`
        posture (a caller can't distinguish "doesn't exist" from "isn't
        theirs"). This is a deliberate snapshot-in-time check: the account
        could still become disconnected between this check and whenever a
        worker eventually claims the row — a known, separately-tracked gap
        (see the H3-5-A audit's account-disconnect-race finding), not
        solved here.

        Idempotency is the durable `UNIQUE(user_id, idempotency_key)`
        constraint on `whatsapp_outbound_sends` — NOT Redis (`send_reply`'s
        `whatsapp_send:lock:*`/`whatsapp_send:response:*` keys are untouched
        and irrelevant to this method). A pre-check lookup handles the
        common case (a genuine retry of an already-durable key) without an
        unnecessary insert attempt; the actual race-safety guarantee is the
        real DB unique constraint via `WhatsAppOutboundSendRepository.create`
        deliberately letting `IntegrityError` propagate (see that method's
        own docstring for why) — two truly concurrent first-time requests
        for the same key both pass the pre-check, both attempt `create()`,
        exactly one succeeds, and the loser's `IntegrityError` is caught
        here and resolved the identical way a genuine retry would be. The
        SAVEPOINT `create()` wraps its own insert in means this session is
        never left in a failed-transaction state after that catch.
        """
        assert self._outbound_sends is not None, (
            "queue_outbound_send requires outbound_sends_repo — not wired for other call sites"
        )

        conversation = await self._conversations.get_by_id(conversation_id)
        if conversation is None or conversation.user_id != user_id:
            raise NotFoundException("Conversation not found")

        account = await self._accounts.get_by_id(conversation.whatsapp_account_id)
        if account is None or account.user_id != user_id or not account.connected:
            raise NotFoundException("Conversation not found")

        existing = await self._outbound_sends.get_by_idempotency_key(
            user_id=user_id, idempotency_key=idempotency_key
        )
        if existing is not None:
            return self._resolve_idempotent_outbound_send(existing, conversation_id=conversation_id, text=text)

        if not conversation.contact_wa_id:
            raise ConflictException(NO_PHONE_NUMBER_MESSAGE)

        # After the lookup above, so retrying a known key is never limited.
        if self._redis is not None:
            await enforce_send_limits(
                self._redis,
                limits=await load_send_limits(self._session),
                user_id=user_id,
                conversation_id=conversation_id,
                phone_number_id=account.phone_number_id,
            )

        try:
            outbound_send = await self._outbound_sends.create(
                conversation_id=conversation_id,
                user_id=user_id,
                idempotency_key=idempotency_key,
                text_body=text,
            )
        except IntegrityError:
            # Lost the create race to a concurrent request for the same
            # key — `create()`'s own SAVEPOINT already rolled back cleanly,
            # so this session is safe to keep using immediately.
            existing = await self._outbound_sends.get_by_idempotency_key(
                user_id=user_id, idempotency_key=idempotency_key
            )
            assert existing is not None, (
                "create() raised IntegrityError on (user_id, idempotency_key) but no row was found for it"
            )
            return self._resolve_idempotent_outbound_send(existing, conversation_id=conversation_id, text=text)

        # The durability guarantee the H3-5 design requires: this commit
        # must happen before the API route ever returns 201 — same
        # "commit at the exact point it belongs" discipline as
        # `_commit_before_publish`'s own docstring, reused here even though
        # nothing is published afterward (a QUEUED row has no realtime
        # event of its own — that happens only once H3-4 reconstruction
        # creates the real message).
        await self._commit_before_publish()
        logger.info(
            "whatsapp_conversation.outbound_send_queued",
            extra={"conversation_id": str(conversation_id), "outbound_send_id": str(outbound_send.id)},
        )
        return outbound_send

    async def reconstruct_outbound_message(self, outbound_send_id: uuid.UUID) -> ConversationMessage | None:
        """H3-4: turns a durably-`SENT` `WhatsAppOutboundSend` row (from the
        H3-3 worker — see `app/workers/whatsapp_outbound_worker.py`) into the
        same `ConversationMessage` + realtime `message.created` a manual
        `send_reply` would have produced for the same send, WITHOUT ever
        calling Meta again. `self._whatsapp` is never touched here — the
        Meta call already happened, durably, before this method could even
        run (`wa_message_id` is only ever set by `mark_sent`, after Meta's
        response was read); reconstruction is strictly DB state -> DB state
        (+ the existing realtime mechanism), never a resend.

        Requires `outbound_sends_repo` (see `__init__`) — the caller (the
        H3-3 worker, immediately after a successful `mark_sent`, or a later
        pass's `list_sent_pending_reconstruction` sweep for the crash-
        recovery case) must construct this service with it. Returns `None`,
        not an error, if `outbound_send_id` doesn't exist or isn't `SENT`
        yet — not this method's job to chase a row through the rest of its
        state machine.

        Idempotent and race-safe by construction, not by a fragile
        "if not exists: insert" check:

        - Already reconstructed (`conversation_message_id` already set) ->
          an immediate no-op read, no new row, no new realtime event.
        - Not yet reconstructed -> attempts
          `ConversationMessageRepository.create_if_not_duplicate`, the EXACT
          same method `send_reply`/the inbound consumer already use — its
          real DB unique constraint on `wa_message_id` (not an application-
          level check) is what makes two concurrent reconstruction attempts
          for the same row safe: exactly one of them creates the row, the
          other's call returns `None` and it fetches what the winner
          created instead (`get_by_wa_message_id`) — never a duplicate
          `ConversationMessage`, never an integrity error escaping this
          method.
        - `create_if_not_duplicate` ALREADY invokes H4's own reconciliation
          (`_reconcile_unmatched_statuses`) automatically for a newly-created
          OUTBOUND row — see that method's docstring. Nothing new is added
          here for H4 integration; reconstruction simply routes through the
          same call every other outbound-message creation path already
          uses, so a status webhook that arrived before reconstruction
          (Case 6) is applied automatically, and the realtime event below
          reports whatever status that reconciliation left the message at
          (possibly already DELIVERED/READ, not just SENT).
        - The realtime `message.created` event is published only by
          whichever call actually WON the creation race (or was first to
          reconstruct) — never twice for the same message.
        """
        assert self._outbound_sends is not None, (
            "reconstruct_outbound_message requires outbound_sends_repo — not wired for other call sites"
        )

        outbound_send = await self._outbound_sends.get_by_id(outbound_send_id)
        if (
            outbound_send is None
            or outbound_send.status != OutboundSendStatus.SENT
            or outbound_send.wa_message_id is None
        ):
            return None

        if outbound_send.conversation_message_id is not None:
            # Already fully reconstructed — idempotent no-op (Case 3: safe
            # to call twice). No new row, no new realtime event.
            return await self._messages.get_by_wa_message_id(outbound_send.wa_message_id)

        # `outbound_send.updated_at` at this point is exactly when
        # `mark_sent` durably checkpointed the wamid (nothing has touched
        # this row since — `link_conversation_message` below would bump it
        # again, which is why it's captured here, before that call), the
        # same "now, at persistence time" granularity `send_reply` already
        # uses for its own `occurred_at`/`sent_at` — Meta's response body
        # carries no send timestamp of its own to be more precise than this.
        sent_at = outbound_send.updated_at

        message = await self._messages.create_if_not_duplicate(
            conversation_id=outbound_send.conversation_id,
            direction=MessageDirection.OUTBOUND,
            wa_message_id=outbound_send.wa_message_id,
            message_type="text",
            text_body=outbound_send.text_body,
            payload={
                "reconstructed_from": "whatsapp_outbound_sends",
                "outbound_send_id": str(outbound_send.id),
            },
            occurred_at=sent_at,
            status=MessageStatus.SENT,
            sent_at=sent_at,
        )
        created_new = message is not None
        if message is None:
            # Lost the creation race to a concurrent reconstruction attempt
            # (Case 4) — the row that raised our IntegrityError must exist.
            message = await self._messages.get_by_wa_message_id(outbound_send.wa_message_id)
            assert message is not None, (
                "create_if_not_duplicate reported a duplicate wa_message_id "
                "but no row was found for it — should be structurally impossible"
            )

        # Idempotent either way (see `WhatsAppOutboundSendRepository
        # .link_conversation_message`'s own `WHERE ... IS NULL` guard) — the
        # loser of the race above links the SAME message.id the winner
        # already linked, a harmless no-op.
        await self._outbound_sends.link_conversation_message(outbound_send.id, conversation_message_id=message.id)

        conversation = None
        if created_new:
            conversation = await self._conversations.get_by_id(outbound_send.conversation_id)
            if conversation is not None:
                await self._conversations.touch_last_message_at(conversation, occurred_at=message.occurred_at)

        await self._commit_before_publish()

        if created_new and conversation is not None:
            await self._publish(
                user_id=conversation.user_id,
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

    async def get_unread_count(self, conversation: Conversation) -> int:
        """WA-1 (H8): the same count already computed inline by
        `record_inbound_message`/`mark_read` for the realtime
        `conversation.unread_updated` push, exposed as its own method so the
        REST list route (`GET /whatsapp/conversations`) can put it on
        `ConversationResponse` too — a client can now reconstruct unread
        state from REST alone, without ever having had the WebSocket open
        (see `app/api/v1/realtime.py`'s module docstring, corrected in WA-0
        to note this was previously missing).
        """
        return await self._messages.count_unread(conversation.id, since=conversation.last_read_at)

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

    async def get_unknown_outbound_send_for_investigation(self, outbound_send_id: uuid.UUID) -> WhatsAppOutboundSend:
        """H3-6-D — read-only operator/admin investigation lookup for an
        `UNKNOWN` outbound send. Deliberately admin-scoped, not user-JWT-
        scoped (see `app/api/v1/internal_whatsapp_outbound_send.py`'s own
        docstring for why): there is no `user_id` ownership check here the
        way `list_messages`/`queue_outbound_send` enforce one, because the
        caller reaching this method at all has already been authenticated
        as admin-service itself (`get_admin_service_caller`), the same
        trust boundary `AdminPurgeService.purge_user` already operates
        under for ANY user's data.

        Raises `NotFoundException` for both "doesn't exist" and "exists but
        isn't `UNKNOWN`" — see `WhatsAppOutboundSendRepository
        .get_unknown_for_investigation`'s own docstring for why those two
        cases are deliberately indistinguishable from this method's
        caller's point of view; `UNKNOWN` is the only status H3-6-D's
        tooling investigates. Never mutates anything — the repository
        method underneath is a plain `SELECT`, no lock, no write.
        """
        assert self._outbound_sends is not None, (
            "get_unknown_outbound_send_for_investigation requires outbound_sends_repo — not wired for other call sites"
        )
        outbound_send = await self._outbound_sends.get_unknown_for_investigation(outbound_send_id)
        if outbound_send is None:
            raise NotFoundException("Outbound send not found")
        return outbound_send

    async def get_outbound_send_status(
        self, *, user_id: uuid.UUID, conversation_id: uuid.UUID, outbound_send_id: uuid.UUID
    ) -> WhatsAppOutboundSend:
        """H3-6-E — customer-facing, read-only status lookup: the
        authenticated-user counterpart to H3-6-D's admin-only investigation
        lookup. Enforces BOTH ownership predicates (`user_id` AND
        `conversation_id`) inside the repository's own `WHERE` clause (see
        `WhatsAppOutboundSendRepository.get_for_user_and_conversation`'s own
        docstring) — never a bare id lookup followed by an application-side
        check. Returns the row regardless of its current status (`QUEUED`/
        `SENDING`/`SENT`/`FAILED`/`UNKNOWN` all pass through faithfully, as
        persisted — this method never maps one status onto another, never
        calls Meta, and never triggers H3-4 reconstruction).

        Raises `NotFoundException` uniformly for "doesn't exist", "belongs
        to another user", and "belongs to this user but a different
        conversation" — same can't-distinguish-missing-from-not-yours
        posture as `list_messages`, so a caller can never enumerate another
        user's outbound-send ids by observing a different error per case.
        """
        assert self._outbound_sends is not None, (
            "get_outbound_send_status requires outbound_sends_repo — not wired for other call sites"
        )
        outbound_send = await self._outbound_sends.get_for_user_and_conversation(
            outbound_send_id, user_id=user_id, conversation_id=conversation_id
        )
        if outbound_send is None:
            raise NotFoundException("Outbound send not found")
        return outbound_send
