"""Persistence for `WebhookEvent`. No signature verification, no business
logic — those are `RazorpayWebhookService`'s (ingestion) and
`payment_outbox_worker`'s (state transitions) concerns. This layer only
inserts the outbox row and lets the outbox worker query/update it — exact
mirror of webhook-service's `EventRepository`.
"""

from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import ProcessingStatus
from app.models.webhook_event import WebhookEvent


class WebhookEventRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_if_not_duplicate(
        self,
        *,
        event_type: str,
        payload: dict,
        payload_fingerprint: str,
        provider_event_id: str | None = None,
    ) -> WebhookEvent | None:
        """Insert a PENDING outbox row, or return `None` if it's a duplicate.

        `begin_nested()` opens a SAVEPOINT so an `IntegrityError` here rolls
        back just this insert, not the whole request's transaction.
        """
        try:
            async with self._session.begin_nested():
                event = WebhookEvent(
                    event_type=event_type,
                    payload=payload,
                    payload_fingerprint=payload_fingerprint,
                    provider_event_id=provider_event_id,
                )
                self._session.add(event)
                await self._session.flush()
        except IntegrityError:
            return None
        return event

    async def get_by_payload_fingerprint(self, payload_fingerprint: str) -> WebhookEvent | None:
        stmt = select(WebhookEvent).where(WebhookEvent.payload_fingerprint == payload_fingerprint)
        return await self._session.scalar(stmt)

    async def list_pending(self, *, limit: int = 100) -> list[WebhookEvent]:
        stmt = (
            select(WebhookEvent)
            .where(WebhookEvent.processing_status == ProcessingStatus.PENDING)
            .order_by(WebhookEvent.created_at)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def list_due(self, *, limit: int = 100) -> list[WebhookEvent]:
        """The outbox worker's polling query: PENDING rows whose retry backoff has elapsed."""
        now = datetime.now(timezone.utc)
        stmt = (
            select(WebhookEvent)
            .where(
                WebhookEvent.processing_status == ProcessingStatus.PENDING,
                (WebhookEvent.next_retry_at.is_(None)) | (WebhookEvent.next_retry_at <= now),
            )
            .order_by(WebhookEvent.created_at)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def mark_published(self, event: WebhookEvent) -> None:
        event.processing_status = ProcessingStatus.PUBLISHED
        event.processed_at = datetime.now(timezone.utc)
        await self._session.flush()

    async def mark_failed(self, event: WebhookEvent, *, error: str | None = None) -> None:
        """Permanently gives up on `event` (max retry attempts exhausted)."""
        event.processing_status = ProcessingStatus.FAILED
        event.publish_attempts += 1
        event.last_error = error
        await self._session.flush()

    async def schedule_retry(self, event: WebhookEvent, *, error: str, next_retry_at: datetime) -> None:
        """Records a failed attempt but leaves `event` PENDING for a later retry."""
        event.publish_attempts += 1
        event.last_error = error
        event.next_retry_at = next_retry_at
        await self._session.flush()

    async def get_oldest_pending(self) -> WebhookEvent | None:
        """`GET /billing/health`'s dead-man's-switch signal for `payment_outbox_worker`
        — how long the oldest unprocessed row has been waiting."""
        stmt = (
            select(WebhookEvent)
            .where(WebhookEvent.processing_status == ProcessingStatus.PENDING)
            .order_by(WebhookEvent.created_at)
            .limit(1)
        )
        return await self._session.scalar(stmt)

    async def count_failed(self) -> int:
        stmt = select(func.count()).select_from(WebhookEvent).where(WebhookEvent.processing_status == ProcessingStatus.FAILED)
        return await self._session.scalar(stmt) or 0
