"""Persistence for `MessageDelivery`. No Meta API calls, no eligibility/rate-limit
logic — those are service-layer concerns (`EligibilityChecker`, `RateLimiter`,
`DeliveryManager`). Mirrors `EventRepository`'s outbox pattern deliberately —
same proven shape (PENDING -> terminal, backoff via `next_retry_at`).
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import DeliveryStatus
from app.models.message_delivery import MessageDelivery


class MessageDeliveryRepository:
    """CRUD access to the `instagram.message_deliveries` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_if_not_duplicate(
        self,
        *,
        event_id: str,
        automation_id: uuid.UUID,
        user_id: uuid.UUID,
        instagram_account_id: uuid.UUID,
        recipient_id: str,
        comment_id: str,
        matched_keyword: str,
        message: str,
        comment_created_at: datetime,
        link: str | None = None,
    ) -> MessageDelivery | None:
        """Insert a PENDING row, or return `None` if `event_id` was already recorded.

        `begin_nested()` (SAVEPOINT) so a duplicate here can't roll back
        anything else the caller's transaction already did — same reasoning
        as `EventRepository.create_if_not_duplicate` in webhook-service.
        """
        try:
            async with self._session.begin_nested():
                delivery = MessageDelivery(
                    event_id=event_id,
                    automation_id=automation_id,
                    user_id=user_id,
                    instagram_account_id=instagram_account_id,
                    recipient_id=recipient_id,
                    comment_id=comment_id,
                    matched_keyword=matched_keyword,
                    message=message,
                    link=link,
                    comment_created_at=comment_created_at,
                )
                self._session.add(delivery)
                await self._session.flush()
        except IntegrityError:
            return None
        return delivery

    async def get_by_event_id(self, event_id: str) -> MessageDelivery | None:
        stmt = select(MessageDelivery).where(MessageDelivery.event_id == event_id)
        return await self._session.scalar(stmt)

    async def list_due(self, *, limit: int = 100) -> list[MessageDelivery]:
        """The delivery worker's polling query: PENDING rows whose retry backoff has elapsed."""
        now = datetime.now(timezone.utc)
        stmt = (
            select(MessageDelivery)
            .where(
                MessageDelivery.status == DeliveryStatus.PENDING,
                (MessageDelivery.next_retry_at.is_(None)) | (MessageDelivery.next_retry_at <= now),
            )
            .order_by(MessageDelivery.created_at)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def mark_sent(self, delivery: MessageDelivery, *, meta_message_id: str | None) -> None:
        delivery.status = DeliveryStatus.SENT
        delivery.sent_at = datetime.now(timezone.utc)
        delivery.meta_message_id = meta_message_id
        await self._session.flush()

    async def mark_failed(self, delivery: MessageDelivery, *, error: str) -> None:
        """Permanently gives up (max attempts exhausted, or ineligible to ever succeed)."""
        delivery.status = DeliveryStatus.FAILED
        delivery.attempts += 1
        delivery.last_error = error
        await self._session.flush()

    async def schedule_retry(self, delivery: MessageDelivery, *, error: str, next_retry_at: datetime) -> None:
        """Records a failed/deferred attempt but leaves `delivery` PENDING for a later retry."""
        delivery.attempts += 1
        delivery.last_error = error
        delivery.next_retry_at = next_retry_at
        await self._session.flush()

    # ------------------------------------------------------------------
    # User hard-delete saga (Super Admin Control Plane project, Part
    # C1/H5) — used only by `AdminPurgeService.purge_user`. No ordering
    # dependency on the workflow-execution purge steps (independent table).
    # ------------------------------------------------------------------
    async def delete_for_user(self, user_id: uuid.UUID) -> int:
        result = await self._session.execute(delete(MessageDelivery).where(MessageDelivery.user_id == user_id))
        await self._session.flush()
        return result.rowcount or 0
