"""Unified Notifications Phase 0: retention queries for `in_app_notifications`
and `notification_deliveries`. Counts for the dry run, bounded batched
deletes for the real run. Every delete selects its batch with
`FOR UPDATE SKIP LOCKED`, so two sweeps (or a sweep and a user's own
mark-read) never block each other, and a crash loses at most one
uncommitted batch, which the next sweep selects again. The batch ids are
selected (and locked) first and then deleted by id: a `DELETE … WHERE id IN
(SELECT … LIMIT n FOR UPDATE SKIP LOCKED)` lets Postgres re-run the subquery
and delete more than `n` rows.

Ages are measured from `created_at`. Delivery records are deleted only in a
terminal status: a row still PENDING or SENDING is never removed, whatever
its age. `in_app_notifications.delivery_id` is `ON DELETE SET NULL`
(revision b5e2c8f1a9d3), so deleting a delivery record keeps the user's
notification.
"""

from datetime import datetime

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import DeliveryStatus
from app.models.in_app_notification import InAppNotification
from app.models.notification_delivery import NotificationDelivery

TERMINAL_DELIVERY_STATUSES = (
    DeliveryStatus.SENT, DeliveryStatus.DELIVERED, DeliveryStatus.FAILED,
    DeliveryStatus.BOUNCED, DeliveryStatus.SUPPRESSED,
)


def _in_app_filter(*, read_cutoff: datetime, unread_cutoff: datetime):
    return or_(
        and_(InAppNotification.is_read.is_(True), InAppNotification.created_at < read_cutoff),
        and_(InAppNotification.is_read.is_(False), InAppNotification.created_at < unread_cutoff),
    )


def _delivery_filter(*, cutoff: datetime):
    return and_(
        NotificationDelivery.created_at < cutoff,
        NotificationDelivery.status.in_(TERMINAL_DELIVERY_STATUSES),
    )


class NotificationRetentionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def count_in_app(self, *, read_cutoff: datetime, unread_cutoff: datetime) -> dict[str, int]:
        read = await self._session.scalar(
            select(func.count()).select_from(InAppNotification).where(
                InAppNotification.is_read.is_(True), InAppNotification.created_at < read_cutoff
            )
        )
        unread = await self._session.scalar(
            select(func.count()).select_from(InAppNotification).where(
                InAppNotification.is_read.is_(False), InAppNotification.created_at < unread_cutoff
            )
        )
        return {"read": int(read or 0), "unread": int(unread or 0)}

    async def count_deliveries(self, *, cutoff: datetime) -> int:
        return int(
            await self._session.scalar(
                select(func.count()).select_from(NotificationDelivery).where(_delivery_filter(cutoff=cutoff))
            ) or 0
        )

    async def delete_in_app_batch(self, *, read_cutoff: datetime, unread_cutoff: datetime, limit: int) -> int:
        ids = list(
            await self._session.scalars(
                select(InAppNotification.id)
                .where(_in_app_filter(read_cutoff=read_cutoff, unread_cutoff=unread_cutoff))
                .order_by(InAppNotification.created_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        if not ids:
            return 0
        result = await self._session.execute(
            delete(InAppNotification).where(InAppNotification.id.in_(ids)).execution_options(synchronize_session=False)
        )
        return result.rowcount or 0

    async def delete_delivery_batch(self, *, cutoff: datetime, limit: int) -> int:
        ids = list(
            await self._session.scalars(
                select(NotificationDelivery.id)
                .where(_delivery_filter(cutoff=cutoff))
                .order_by(NotificationDelivery.created_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        if not ids:
            return 0
        result = await self._session.execute(
            delete(NotificationDelivery).where(NotificationDelivery.id.in_(ids)).execution_options(synchronize_session=False)
        )
        return result.rowcount or 0
