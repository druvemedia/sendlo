"""Persistence for `ConversationMessage`. No RabbitMQ consumption, no
conversation find-or-create logic — those are service-layer/
`ConversationRepository` concerns.
"""

import uuid
from datetime import datetime

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Conversation
from app.models.conversation_message import ConversationMessage
from app.models.enums import MESSAGE_STATUS_RANK, MessageDirection, MessageStatus
from app.models.whatsapp_unmatched_status import WhatsAppUnmatchedStatus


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
        if direction == MessageDirection.OUTBOUND:
            await self._lock_wa_message_id(wa_message_id)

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

        # WA-1 (H4): a status webhook for THIS wa_message_id may have
        # already arrived and been parked (see `apply_status_update` below)
        # before this row existed. Only OUTBOUND rows can ever have a
        # status of their own (see module docstring) — reconciling here,
        # right after the row that could possibly resolve one is created,
        # closes the race without any worker/retry mechanism.
        if direction == MessageDirection.OUTBOUND:
            await self._reconcile_unmatched_statuses(message)
        return message

    async def get_by_wa_message_id(self, wa_message_id: str) -> ConversationMessage | None:
        """Used for idempotency checks/tests: has this Meta message already
        been persisted?"""
        stmt = select(ConversationMessage).where(ConversationMessage.wa_message_id == wa_message_id)
        return await self._session.scalar(stmt)

    async def _lock_wa_message_id(self, wa_message_id: str) -> None:
        """One transaction at a time per Meta message id, until it ends.

        A row lock is not enough: a status can arrive before its message row
        exists. Without this, a status being parked and a message being
        created at the same moment miss each other, and the status stays
        parked for ever (WA-2, audit I-6). Must be taken before any SAVEPOINT:
        rolling one back would release it.
        """
        await self._session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(wa_message_id, 0))))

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

        - no message with this `wa_message_id` exists yet — WA-1 (H4): this
          used to be silently discarded forever (the status-webhook
          consumer acks the event either way, so nothing would ever retry
          it). It's now parked in `whatsapp_unmatched_statuses` and
          reconciled automatically the moment the message row is actually
          created (`create_if_not_duplicate`) — see that method and
          `_reconcile_unmatched_statuses` below, and
          `app/models/whatsapp_unmatched_status.py`'s module docstring for
          the full race/reconciliation story. A genuinely stale/foreign id
          (one that will never resolve to a real message) simply
          accumulates a harmless, small parked row rather than being lost
          silently — same trade-off, just now visible instead of invisible.
        - the message is currently `FAILED` (terminal — nothing overwrites
          it), or
        - `status`'s rank is not strictly greater than the current status's
          rank (an older/duplicate status arriving after a newer one —
          e.g. a redelivered "sent" webhook arriving after "read" was
          already recorded).

        `FAILED` is accepted regardless of rank (Meta reporting a failure is
        authoritative), with one exception: it never overwrites proof that
        the message arrived, i.e. a message already READ, or one DELIVERED
        later than the failure being reported. Once *applied*, no later
        status can change it.

        Concurrent updates of one message are serialised and always compared
        with the committed row, never a cached one (WA-2, audit I-5).
        """
        await self._lock_wa_message_id(wa_message_id)
        message = await self._session.scalar(
            select(ConversationMessage)
            .where(ConversationMessage.wa_message_id == wa_message_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if message is None:
            await self._park_unmatched_status(
                wa_message_id=wa_message_id,
                status=status,
                status_timestamp=status_timestamp,
                failed_reason=failed_reason,
            )
            return None
        if message.status == MessageStatus.FAILED:
            return None

        if status == MessageStatus.FAILED:
            if message.status == MessageStatus.READ:
                return None
            if message.delivered_at is not None and status_timestamp < message.delivered_at:
                return None
        else:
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
        await self._session.refresh(message, ["updated_at"])  # set by the database
        return message

    async def _park_unmatched_status(
        self,
        *,
        wa_message_id: str,
        status: MessageStatus,
        status_timestamp: datetime,
        failed_reason: str | None,
    ) -> None:
        """WA-1 (H4): records a status webhook whose message doesn't exist
        yet. Runs inside a SAVEPOINT, same "one bad/duplicate insert must
        never abort the whole transaction" reasoning as
        `create_if_not_duplicate` — a redelivered early status for the same
        `(wa_message_id, status)` hits `uq_whatsapp_unmatched_statuses_message_status`
        and is silently ignored (already parked, nothing to do).
        """
        try:
            async with self._session.begin_nested():
                self._session.add(
                    WhatsAppUnmatchedStatus(
                        wa_message_id=wa_message_id,
                        status=status,
                        status_timestamp=status_timestamp,
                        failed_reason=failed_reason,
                    )
                )
                await self._session.flush()
        except IntegrityError:
            pass

    async def _reconcile_unmatched_statuses(self, message: ConversationMessage) -> None:
        """WA-1 (H4): applies every status parked for `message.wa_message_id`
        (oldest first, so the existing monotonic-rank check in
        `apply_status_update` sees them in the same order Meta actually sent
        them — sent, then delivered, then read, or a failure at any point),
        then removes them regardless of whether each one was actually
        accepted by that rank check — once reconciled, a parked row's job is
        done either way; keeping a rejected one around would never be
        applied by anything else, since nothing else ever reads this table.

        Called only from `create_if_not_duplicate`, immediately after the
        message row it might resolve is created — see that method.
        """
        stmt = (
            select(WhatsAppUnmatchedStatus)
            .where(WhatsAppUnmatchedStatus.wa_message_id == message.wa_message_id)
            .order_by(WhatsAppUnmatchedStatus.status_timestamp)
        )
        unmatched = list(await self._session.scalars(stmt))
        if not unmatched:
            return

        for parked in unmatched:
            await self.apply_status_update(
                wa_message_id=parked.wa_message_id,
                status=parked.status,
                status_timestamp=parked.status_timestamp,
                failed_reason=parked.failed_reason,
            )

        await self._session.execute(
            delete(WhatsAppUnmatchedStatus).where(
                WhatsAppUnmatchedStatus.id.in_([parked.id for parked in unmatched])
            )
        )
        await self._session.flush()

    async def count_unread(self, conversation_id: uuid.UUID, *, since: datetime | None) -> int:
        """Count of INBOUND messages that occurred, or reached Sendlo, after `since` (the
        conversation's `last_read_at`, or `None` if it has never been
        marked read, in which case every inbound message counts). Only
        `direction=INBOUND` counts — an outbound message being
        SENT/DELIVERED/READ by the customer has nothing to do with the
        agent's own unread count.

        Arrival counts too because a message can be delivered long after it
        was written (retries, or held while the number was disconnected). By
        its own time alone it would look read although nobody saw it.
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
            stmt = stmt.where(or_(ConversationMessage.occurred_at > since, ConversationMessage.created_at > since))
        return await self._session.scalar(stmt) or 0

    async def last_inbound_at(self, whatsapp_account_id: uuid.UUID) -> datetime | None:
        """When the account's newest inbound message was written: the best proof that receiving works."""
        stmt = (
            select(func.max(ConversationMessage.occurred_at))
            .join(Conversation, Conversation.id == ConversationMessage.conversation_id)
            .where(
                Conversation.whatsapp_account_id == whatsapp_account_id,
                ConversationMessage.direction == MessageDirection.INBOUND,
            )
        )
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
