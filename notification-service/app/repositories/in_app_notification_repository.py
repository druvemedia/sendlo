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
from collections.abc import Collection, Iterable
from datetime import datetime, timezone

from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import Channel, TemplateCategory
from app.models.in_app_notification import InAppNotification
from app.models.notification_template import NotificationTemplate

# R1: a notification's category is its key's IN_APP template's. (notification_key, channel) is unique on
# templates, so joining on this never repeats a notification. A notification whose template is gone matches no
# category filter (inner join) and is counted under `None` by the unread breakdown (outer join).
_IN_APP_TEMPLATE = and_(
    NotificationTemplate.notification_key == InAppNotification.notification_key,
    NotificationTemplate.channel == Channel.IN_APP,
)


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
        self, *, user_id: uuid.UUID, offset: int, limit: int,
        template_categories: Collection[TemplateCategory] | None = None, unread_only: bool = False,
    ) -> tuple[list[InAppNotification], int]:
        """One page of the user's notifications, newest first, and the total matching the same filters.

        R1: `template_categories` (when given) keeps only notifications whose IN_APP template has one of them (a
        notification without a template matches no category); `unread_only` keeps unread ones. The order is
        `created_at` then `id`, both descending: `id` is unique, so rows created in the same instant (one
        transaction's `now()`) keep one fixed order and never move between pages."""

        def filtered(stmt):
            stmt = stmt.where(InAppNotification.user_id == user_id)
            if unread_only:
                stmt = stmt.where(InAppNotification.is_read.is_(False))
            if template_categories is not None:
                stmt = stmt.join(NotificationTemplate, _IN_APP_TEMPLATE).where(
                    NotificationTemplate.category.in_(list(template_categories))
                )
            return stmt

        total = int(await self._session.scalar(filtered(select(func.count()).select_from(InAppNotification))) or 0)
        stmt = (
            filtered(select(InAppNotification))
            .order_by(InAppNotification.created_at.desc(), InAppNotification.id.desc())
            .offset(offset)
            .limit(limit)
        )
        items = list(await self._session.scalars(stmt))
        return items, total

    async def template_categories_for_keys(self, notification_keys: Iterable[str]) -> dict[str, TemplateCategory]:
        """R1: the IN_APP template category of each key that has one (keys without a template are left out)."""
        keys = set(notification_keys)
        if not keys:
            return {}
        rows = await self._session.execute(
            select(NotificationTemplate.notification_key, NotificationTemplate.category).where(
                NotificationTemplate.notification_key.in_(keys), NotificationTemplate.channel == Channel.IN_APP
            )
        )
        return {key: category for key, category in rows}

    async def unread_count_by_template_category(self, user_id: uuid.UUID) -> dict[TemplateCategory | None, int]:
        """R1: the user's unread notifications counted per IN_APP template category, in one query. The `None`
        entry counts notifications without a template, so the values always add up to the unread total."""
        rows = await self._session.execute(
            select(NotificationTemplate.category, func.count())
            .select_from(InAppNotification)
            .outerjoin(NotificationTemplate, _IN_APP_TEMPLATE)
            .where(InAppNotification.user_id == user_id, InAppNotification.is_read.is_(False))
            .group_by(NotificationTemplate.category)
        )
        return {category: int(count) for category, count in rows}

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
