"""Creator-facing in-app notification reads/mutations (plan §6b, Gate 3).

Every method takes the authenticated `user_id` and threads it through to
the repository's own `user_id`-scoped queries — `get_notification`
specifically raises the same `NotFoundException` whether the id doesn't
exist at all or belongs to a different user, never leaking which case it
was (an attacker probing ids can't distinguish "not found" from
"not yours" — no enumeration signal)."""

import uuid
from collections.abc import Collection, Iterable

from app.core.notification_categories import NotificationGroup, group_of, template_categories_in
from app.models.in_app_notification import InAppNotification
from app.repositories.in_app_notification_repository import InAppNotificationRepository
from sendlo_shared.exceptions import NotFoundException


class InAppNotificationService:
    def __init__(self, *, in_app_repo: InAppNotificationRepository) -> None:
        self._in_app = in_app_repo

    async def list_notifications(
        self, *, user_id: uuid.UUID, offset: int, limit: int,
        groups: Collection[NotificationGroup] | None = None, unread_only: bool = False,
    ) -> tuple[list[InAppNotification], int]:
        """R1: `groups` (when given) keeps notifications in any of those website groups; `unread_only` keeps
        unread ones. The total counts what matches the same filters."""
        return await self._in_app.list_page_for_user(
            user_id=user_id, offset=offset, limit=limit, unread_only=unread_only,
            template_categories=None if groups is None else template_categories_in(groups),
        )

    async def groups_of(self, notifications: Iterable[InAppNotification]) -> dict[uuid.UUID, NotificationGroup | None]:
        """R1: each notification's website group, by id (`None` when its template is gone)."""
        notifications = list(notifications)
        categories = await self._in_app.template_categories_for_keys(n.notification_key for n in notifications)
        return {n.id: group_of(categories.get(n.notification_key)) for n in notifications}

    async def unread_summary(self, user_id: uuid.UUID) -> tuple[int, dict[NotificationGroup, int]]:
        """R1: the unread total and the unread count of every website group (zeros included). A notification
        without a template counts in the total only."""
        by_category = await self._in_app.unread_count_by_template_category(user_id)
        by_group = dict.fromkeys(NotificationGroup, 0)
        for category, count in by_category.items():
            group = group_of(category)
            if group is not None:
                by_group[group] += count
        return sum(by_category.values()), by_group

    async def get_notification(self, *, user_id: uuid.UUID, notification_id: uuid.UUID) -> InAppNotification:
        notification = await self._in_app.get_by_id_for_user(notification_id=notification_id, user_id=user_id)
        if notification is None:
            raise NotFoundException("Notification not found")
        return notification

    async def unread_count(self, user_id: uuid.UUID) -> int:
        return await self._in_app.unread_count_for_user(user_id)

    async def mark_read(self, *, user_id: uuid.UUID, notification_id: uuid.UUID) -> InAppNotification:
        notification = await self.get_notification(user_id=user_id, notification_id=notification_id)
        if not notification.is_read:
            await self._in_app.mark_read(notification)
        return notification

    async def mark_all_read(self, user_id: uuid.UUID) -> int:
        return await self._in_app.mark_all_read_for_user(user_id)
