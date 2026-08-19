"""Persistence for `InAppNotification` — the creator-facing notification
center's data. `create_if_not_duplicate` is this channel's idempotency
guarantee (plan §13's pattern, extended per Gate 3's audit finding — see
that model's docstring): same nested-savepoint-plus-IntegrityError-catch
idiom `NotificationDeliveryRepository`/`UsageLedgerRepository` already use.

Every read/write here that touches a specific row is scoped by `user_id`
as well as `id` — never `id` alone — so one user can never reach another
user's notification by guessing/enumerating ids (plan's Gate 3 "User A
cannot access User B's notifications" requirement is enforced here, at the
query level, not just in the service layer above it).
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.in_app_notification import InAppNotification


class InAppNotificationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_if_not_duplicate(self, notification: InAppNotification) -> InAppNotification | None:
        """Returns `None` on a duplicate `delivery_id` — a safe no-op, not
        a raised error (matches `NotificationDeliveryRepository.create_if_
        not_duplicate`'s exact redelivery-tolerance idiom). A `None`
        `delivery_id` never conflicts (partial index, `WHERE delivery_id IS
        NOT NULL`) — only relevant for real dispatch-created rows, not any
        future ad-hoc/manual in-app notification path."""
        try:
            async with self._session.begin_nested():
                self._session.add(notification)
                await self._session.flush()
        except IntegrityError:
            return None
        return notification

    async def get_by_id_for_user(self, *, notification_id: uuid.UUID, user_id: uuid.UUID) -> InAppNotification | None:
        stmt = select(InAppNotification).where(
            InAppNotification.id == notification_id, InAppNotification.user_id == user_id
        )
        return await self._session.scalar(stmt)

    async def list_page_for_user(
        self, *, user_id: uuid.UUID, offset: int, limit: int
    ) -> tuple[list[InAppNotification], int]:
        total = int(
            await self._session.scalar(
                select(func.count()).select_from(InAppNotification).where(InAppNotification.user_id == user_id)
            )
            or 0
        )
        stmt = (
            select(InAppNotification)
            .where(InAppNotification.user_id == user_id)
            .order_by(InAppNotification.created_at.desc())
            .offset(offset)
            .limit(limit)
        )
        items = list(await self._session.scalars(stmt))
        return items, total

    async def unread_count_for_user(self, user_id: uuid.UUID) -> int:
        stmt = select(func.count()).select_from(InAppNotification).where(
            InAppNotification.user_id == user_id, InAppNotification.is_read.is_(False)
        )
        return int(await self._session.scalar(stmt) or 0)

    async def mark_read(self, notification: InAppNotification) -> None:
        notification.is_read = True
        notification.read_at = datetime.now(timezone.utc)
        await self._session.flush()
        # See `NotificationRuleRepository.save()`'s comment (Gate 2) — same
        # `onupdate=func.now()` MissingGreenlet hazard on `updated_at` after
        # an UPDATE.
        await self._session.refresh(notification)

    async def mark_all_read_for_user(self, user_id: uuid.UUID) -> int:
        """Bulk UPDATE, not a fetch-then-loop-and-save — correct and cheap
        regardless of how many unread notifications a user has. Returns the
        number of rows actually changed (0 if there was nothing unread)."""
        stmt = (
            update(InAppNotification)
            .where(InAppNotification.user_id == user_id, InAppNotification.is_read.is_(False))
            .values(is_read=True, read_at=datetime.now(timezone.utc))
        )
        result = await self._session.execute(stmt)
        await self._session.flush()
        return result.rowcount or 0

    async def delete_for_user(self, user_id: uuid.UUID) -> int:
        """Gate 9 hard-delete saga step. Must run BEFORE `NotificationDelivery
        Repository.delete_for_user` in the same purge — `delivery_id` is a
        FK with no `ondelete`, so a still-referencing in-app row would block
        deleting the delivery row it points to."""
        result = await self._session.execute(delete(InAppNotification).where(InAppNotification.user_id == user_id))
        await self._session.flush()
        return result.rowcount or 0
