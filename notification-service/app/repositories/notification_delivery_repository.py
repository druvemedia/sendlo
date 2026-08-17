"""Persistence for `NotificationDelivery` — the delivery log AND the
durable dispatch outbox (see that model's docstring). `create_if_not_
duplicate` is this service's real idempotency guarantee (plan §13):
same `(event_id, notification_key, channel)`, no double-send, using the
exact nested-savepoint-plus-IntegrityError-catch idiom
`UsageLedgerRepository.record_if_not_duplicate` already established.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import Channel, DeliveryStatus
from app.models.notification_delivery import NotificationDelivery


class NotificationDeliveryRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, delivery_id: uuid.UUID) -> NotificationDelivery | None:
        return await self._session.get(NotificationDelivery, delivery_id)

    async def create_if_not_duplicate(self, delivery: NotificationDelivery) -> NotificationDelivery | None:
        """Returns `None` on a duplicate `(triggering_event_id,
        notification_key, channel, recipient_user_id)` or `(campaign_id,
        channel, recipient_user_id)` — a safe no-op, not a raised error,
        matching `UsageLedgerRepository.record_if_not_duplicate`'s exact
        redelivery-tolerance idiom (a nested savepoint means one duplicate
        insert doesn't roll back anything else in the same transaction)."""
        try:
            async with self._session.begin_nested():
                self._session.add(delivery)
                await self._session.flush()
        except IntegrityError:
            return None
        return delivery

    async def save(self, delivery: NotificationDelivery) -> None:
        await self._session.flush()
        # See `NotificationRuleRepository.save()`'s comment — same
        # `onupdate=func.now()` MissingGreenlet hazard on `updated_at`
        # after an UPDATE (e.g. the dispatch worker marking SENT/FAILED,
        # or `retry` resetting the row to PENDING).
        await self._session.refresh(delivery)

    async def list_dispatchable(self, *, channel: Channel, limit: int) -> list[NotificationDelivery]:
        """The dispatch worker's sweep query — PENDING rows whose backoff
        window (if any) has elapsed. `FAILED` is always terminal in this
        service's state machine (either a permanent-provider-failure or an
        exhausted-retries outcome) and is never picked up here; a human
        retry (`POST /deliveries/{id}/retry`) resets a `FAILED` row back to
        `PENDING` first, per plan §6a/§13."""
        now = datetime.now(timezone.utc)
        stmt = (
            select(NotificationDelivery)
            .where(
                NotificationDelivery.channel == channel,
                NotificationDelivery.status == DeliveryStatus.PENDING,
                or_(NotificationDelivery.next_retry_at.is_(None), NotificationDelivery.next_retry_at <= now),
            )
            .order_by(NotificationDelivery.created_at)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def list_page(
        self,
        *,
        offset: int,
        limit: int,
        status: DeliveryStatus | None = None,
        channel: Channel | None = None,
        notification_key: str | None = None,
        recipient_user_id: uuid.UUID | None = None,
    ) -> tuple[list[NotificationDelivery], int]:
        filters = []
        if status is not None:
            filters.append(NotificationDelivery.status == status)
        if channel is not None:
            filters.append(NotificationDelivery.channel == channel)
        if notification_key is not None:
            filters.append(NotificationDelivery.notification_key == notification_key)
        if recipient_user_id is not None:
            filters.append(NotificationDelivery.recipient_user_id == recipient_user_id)

        total = int(
            await self._session.scalar(select(func.count()).select_from(NotificationDelivery).where(*filters)) or 0
        )
        stmt = (
            select(NotificationDelivery).where(*filters).order_by(NotificationDelivery.created_at.desc())
            .offset(offset).limit(limit)
        )
        items = list(await self._session.scalars(stmt))
        return items, total
