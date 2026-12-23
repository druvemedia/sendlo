"""Persistence for `Event`. No RabbitMQ publishing, no signature verification —
those are service-layer concerns (Milestone 5). This layer only inserts the
outbox row and lets the (Milestone 6) outbox worker query/update it.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import ProcessingStatus
from app.models.event import WHATSAPP_META_FIELDS, WHATSAPP_OWN_PAYLOAD_VERSION, Event
from app.services.whatsapp_routing import REASON_DISCONNECTED


class EventRepository:
    """CRUD access to the `webhook.events` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def commit(self) -> None:
        """WA-1 (C1): `MetaWebhookService.finalize()`'s explicit commit
        point, called once per webhook POST after every event in that POST
        has been inserted — strictly *before* any Redis fast-path marker is
        written for any of them. The per-request session (`get_db`) only
        commits implicitly at the very end of the FastAPI dependency's own
        lifecycle, which is *after* the route returns; without this, a
        Redis marker written any earlier would claim durability the DB
        transaction hadn't actually reached yet. See
        `app/services/webhook_service.py`'s module docstring for the full
        reasoning. The dependency's own later commit then simply commits an
        empty follow-up transaction — a safe no-op, same pattern already
        used by `whatsapp-service`'s `ConversationService._commit_before_publish`.
        """
        await self._session.commit()

    async def create_if_not_duplicate(
        self,
        *,
        meta_field: str,
        payload: dict,
        payload_fingerprint: str,
        event_version: int = 1,
        instagram_user_id: str | None = None,
        comment_id: str | None = None,
        media_id: str | None = None,
        commenter_instagram_id: str | None = None,
        comment_text: str | None = None,
        sender_instagram_id: str | None = None,
        message_text: str | None = None,
        meta_message_id: str | None = None,
        postback_mid: str | None = None,
        postback_title: str | None = None,
        postback_payload: str | None = None,
        whatsapp_phone_number_id: str | None = None,
        whatsapp_contact_wa_id: str | None = None,
        whatsapp_contact_name: str | None = None,
        whatsapp_message_id: str | None = None,
        whatsapp_message_type: str | None = None,
        whatsapp_message_text: str | None = None,
        whatsapp_message_timestamp: datetime | None = None,
        whatsapp_status: str | None = None,
        whatsapp_status_timestamp: datetime | None = None,
        whatsapp_failed_reason: str | None = None,
    ) -> Event | None:
        """Insert a PENDING outbox row, or return `None` if it's a duplicate.

        A single webhook POST can carry several comments; if one of them
        collides with an existing `payload_fingerprint`/`comment_id`, only
        that insert must fail — not the whole batch. `begin_nested()` opens
        a SAVEPOINT so an `IntegrityError` here rolls back just this insert,
        leaving any events already flushed earlier in the same request
        (and the request's own transaction) intact.
        """
        try:
            async with self._session.begin_nested():
                event = Event(
                    meta_field=meta_field,
                    payload=payload,
                    payload_fingerprint=payload_fingerprint,
                    event_version=event_version,
                    instagram_user_id=instagram_user_id,
                    comment_id=comment_id,
                    media_id=media_id,
                    commenter_instagram_id=commenter_instagram_id,
                    comment_text=comment_text,
                    sender_instagram_id=sender_instagram_id,
                    message_text=message_text,
                    meta_message_id=meta_message_id,
                    postback_mid=postback_mid,
                    postback_title=postback_title,
                    postback_payload=postback_payload,
                    whatsapp_phone_number_id=whatsapp_phone_number_id,
                    whatsapp_contact_wa_id=whatsapp_contact_wa_id,
                    whatsapp_contact_name=whatsapp_contact_name,
                    whatsapp_message_id=whatsapp_message_id,
                    whatsapp_message_type=whatsapp_message_type,
                    whatsapp_message_text=whatsapp_message_text,
                    whatsapp_message_timestamp=whatsapp_message_timestamp,
                    whatsapp_status=whatsapp_status,
                    whatsapp_status_timestamp=whatsapp_status_timestamp,
                    whatsapp_failed_reason=whatsapp_failed_reason,
                )
                self._session.add(event)
                await self._session.flush()
        except IntegrityError:
            return None
        return event

    async def get_by_comment_id(self, comment_id: str) -> Event | None:
        """Used for idempotency: has this comment's webhook already been recorded?"""
        stmt = select(Event).where(Event.comment_id == comment_id)
        return await self._session.scalar(stmt)

    async def get_by_payload_fingerprint(self, payload_fingerprint: str) -> Event | None:
        """Used for idempotency on event types without a natural id like `comment_id`."""
        stmt = select(Event).where(Event.payload_fingerprint == payload_fingerprint)
        return await self._session.scalar(stmt)

    async def list_pending(self, *, limit: int = 100) -> list[Event]:
        """All PENDING rows regardless of retry timing — used by tests/inspection."""
        stmt = (
            select(Event)
            .where(Event.processing_status == ProcessingStatus.PENDING)
            .order_by(Event.created_at)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def list_due(self, *, limit: int = 100, whatsapp_received_after: datetime | None = None) -> list[Event]:
        """The outbox worker's polling query: PENDING rows whose retry backoff has elapsed. WhatsApp rows received
        up to `whatsapp_received_after` are left to the retention clean-up."""
        now = datetime.now(timezone.utc)
        stmt = (
            select(Event)
            .where(
                Event.processing_status == ProcessingStatus.PENDING,
                (Event.next_retry_at.is_(None)) | (Event.next_retry_at <= now),
            )
            .order_by(Event.created_at)
            .limit(limit)
        )
        if whatsapp_received_after is not None:
            stmt = stmt.where(
                or_(Event.meta_field.not_in(WHATSAPP_META_FIELDS), Event.created_at > whatsapp_received_after)
            )
        return list(await self._session.scalars(stmt))

    async def mark_published(self, event: Event) -> None:
        event.processing_status = ProcessingStatus.PUBLISHED
        event.processed_at = datetime.now(timezone.utc)
        event.held_for_account_id = None
        await self._session.flush()

    async def mark_failed(self, event: Event, *, error: str | None = None) -> None:
        """Permanently gives up on `event` (max retry attempts exhausted)."""
        event.processing_status = ProcessingStatus.FAILED
        event.held_for_account_id = None
        event.publish_attempts += 1
        event.last_error = error
        await self._session.flush()

    async def schedule_retry(self, event: Event, *, error: str, next_retry_at: datetime) -> None:
        """Records a failed attempt but leaves `event` PENDING for a later retry."""
        event.publish_attempts += 1
        event.last_error = error
        event.next_retry_at = next_retry_at
        await self._session.flush()

    async def claim_whatsapp(self, event: Event, *, received_after: datetime) -> bool:
        """Lock a WhatsApp event read by `list_due` until the transaction ends. False if it may no longer be delivered:
        its time is over, or the clean-up, a purge or another worker got to it since it was read."""
        stmt = (
            select(Event.id)
            .where(
                Event.id == event.id,
                Event.processing_status == ProcessingStatus.PENDING,
                Event.created_at > received_after,
            )
            .with_for_update(skip_locked=True)
        )
        return await self._session.scalar(stmt) is not None

    # --- Held WhatsApp events (WA-3, see `ProcessingStatus.HELD`) ---

    async def hold(self, event: Event, *, account_id: uuid.UUID, reason: str) -> None:
        event.processing_status = ProcessingStatus.HELD
        event.held_for_account_id = account_id
        event.publish_attempts = 0
        event.next_retry_at = None
        event.last_error = reason
        await self._session.flush()

    async def has_held(self, account_id: uuid.UUID) -> bool:
        stmt = select(Event.id).where(
            Event.held_for_account_id == account_id, Event.processing_status == ProcessingStatus.HELD
        )
        return await self._session.scalar(stmt.limit(1)) is not None

    async def summarize_held(self) -> list[tuple[str, uuid.UUID, int, datetime]]:
        """Per number: `(phone_number_id, account_id, count, oldest arrival)`."""
        stmt = (
            select(Event.whatsapp_phone_number_id, Event.held_for_account_id, func.count(), func.min(Event.created_at))
            .where(Event.held_for_account_id.is_not(None), Event.processing_status == ProcessingStatus.HELD)
            .group_by(Event.whatsapp_phone_number_id, Event.held_for_account_id)
            .order_by(func.min(Event.created_at))
        )
        return [tuple(row) for row in (await self._session.execute(stmt)).all()]

    async def lock_held(self, account_id: uuid.UUID, *, received_after: datetime, limit: int) -> list[Event]:
        """The account's oldest held events that are still within the retention period, in the order things
        happened (Meta's own times; arrival breaks ties).
        Waits for another worker holding them instead of skipping ahead, which would break the order."""
        stmt = (
            select(Event)
            .where(
                Event.held_for_account_id == account_id,
                Event.processing_status == ProcessingStatus.HELD,
                Event.created_at > received_after,
            )
            .order_by(
                func.coalesce(Event.whatsapp_message_timestamp, Event.whatsapp_status_timestamp, Event.created_at),
                Event.created_at,
                Event.id,
            )
            .limit(limit)
            .with_for_update()
        )
        return list(await self._session.scalars(stmt))

    async def expire_held(self, *, received_until: datetime, limit: int) -> int:
        """Delete the content of WhatsApp events received up to then and never delivered; returns how many.

        Whatever kept them from being delivered: number disconnected, unknown or deleted, broker away, worker stopped.
        What stays: the event's own id, Sendlo's account id, the business's phone number id, type and times. Meta's
        message id goes too, because it encodes the customer's phone number. The fingerprint, a hash, still stops a
        late duplicate from Meta. Rows that are being delivered right now are skipped.
        """
        due = (
            select(Event.id)
            .where(
                Event.processing_status.in_((ProcessingStatus.HELD, ProcessingStatus.FAILED, ProcessingStatus.PENDING)),
                Event.meta_field.in_(WHATSAPP_META_FIELDS),
                Event.created_at <= received_until,
            )
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        # Not a subquery of the UPDATE: PostgreSQL may run that several times, each time locking another `limit` rows.
        due_ids = list(await self._session.scalars(due))
        if not due_ids:
            return 0
        result = await self._session.execute(
            update(Event)
            .where(Event.id.in_(due_ids))
            .values(
                processing_status=ProcessingStatus.EXPIRED,
                payload={},
                event_version=WHATSAPP_OWN_PAYLOAD_VERSION,
                whatsapp_contact_wa_id=None,
                whatsapp_contact_name=None,
                whatsapp_message_id=None,
                whatsapp_message_text=None,
                whatsapp_failed_reason=None,
                last_error="(expired undelivered, content deleted)",
                next_retry_at=None,
                processed_at=func.now(),
            )
            .execution_options(synchronize_session=False)
        )
        return result.rowcount

    async def lock_whole_webhook_payloads(self, *, limit: int) -> list[Event]:
        """WhatsApp rows, whatever their status, that still hold the whole POST they arrived in."""
        stmt = (
            select(Event)
            .where(Event.meta_field.in_(WHATSAPP_META_FIELDS), Event.event_version < WHATSAPP_OWN_PAYLOAD_VERSION)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list(await self._session.scalars(stmt))

    @staticmethod
    def _failed_whatsapp_conditions(
        *,
        phone_number_ids: list[str] | None,
        created_from: datetime | None,
        created_to: datetime | None,
        include_disconnected: bool,
        received_after: datetime,
    ) -> list:
        conditions = [
            Event.processing_status == ProcessingStatus.FAILED,
            Event.meta_field.in_(WHATSAPP_META_FIELDS),
            Event.whatsapp_phone_number_id.is_not(None),
            Event.created_at > received_after,
        ]
        if phone_number_ids is not None:
            conditions.append(Event.whatsapp_phone_number_id.in_(phone_number_ids))
        if created_from is not None:
            conditions.append(Event.created_at >= created_from)
        if created_to is not None:
            conditions.append(Event.created_at <= created_to)
        if not include_disconnected:
            conditions.append(or_(Event.last_error.is_(None), ~Event.last_error.endswith(REASON_DISCONNECTED)))
        return conditions

    async def count_failed_whatsapp_by_number(self, **filters) -> dict[str, int]:
        stmt = (
            select(Event.whatsapp_phone_number_id, func.count())
            .where(*self._failed_whatsapp_conditions(**filters))
            .group_by(Event.whatsapp_phone_number_id)
        )
        return {number: count for number, count in (await self._session.execute(stmt)).all()}

    async def lock_failed_whatsapp(self, *, limit: int, **filters) -> list[Event]:
        """The oldest matching FAILED WhatsApp events. Rows another requeue holds are skipped, not waited for."""
        stmt = (
            select(Event)
            .where(*self._failed_whatsapp_conditions(**filters))
            .order_by(Event.created_at, Event.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list(await self._session.scalars(stmt))

    async def requeue(self, events: list[Event]) -> None:
        """Back to PENDING with a full set of attempts. `last_error` stays, as the record of why it had failed."""
        for event in events:
            event.processing_status = ProcessingStatus.PENDING
            event.publish_attempts = 0
            event.next_retry_at = None
        await self._session.flush()
