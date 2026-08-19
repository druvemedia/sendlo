"""Persistence for `NotificationPreference`. A missing row for a user is a
normal, expected state (not yet visited any preference screen), not an
error; the rules engine's suppression check treats "no row" as the same
defaults the row would have if created (`marketing_opt_in=False`, every
`optional_channels` entry `True`) — see `app/models/notification_
preference.py`.

`get_or_create_for_user` materializes that same default row on first
touch (Gate 4) — idempotent under concurrent first-reads via the existing
`uq_notification_preferences_user_id` unique constraint plus the codebase's
established nested-savepoint-and-refetch-on-conflict idiom, since two
concurrent requests for a brand-new user could otherwise both try to
insert the first row.
"""

import uuid

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.notification_preference import NotificationPreference


class NotificationPreferenceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_for_user(self, user_id: uuid.UUID) -> NotificationPreference | None:
        stmt = select(NotificationPreference).where(NotificationPreference.user_id == user_id)
        return await self._session.scalar(stmt)

    async def get_or_create_for_user(self, user_id: uuid.UUID) -> NotificationPreference:
        existing = await self.get_for_user(user_id)
        if existing is not None:
            return existing
        preference = NotificationPreference(user_id=user_id)
        try:
            async with self._session.begin_nested():
                self._session.add(preference)
                await self._session.flush()
        except IntegrityError:
            # Lost the race to a concurrent first-read for the same user —
            # the row now exists, fetch it rather than treat this as an error.
            existing = await self.get_for_user(user_id)
            assert existing is not None
            return existing
        await self._session.refresh(preference)
        return preference

    async def save(self, preference: NotificationPreference) -> NotificationPreference:
        await self._session.flush()
        await self._session.refresh(preference)
        return preference

    async def delete_for_user(self, user_id: uuid.UUID) -> int:
        """Gate 9 hard-delete saga step — same bulk-delete-by-user idiom as
        `InstagramAccountRepository.delete_for_user`. Idempotent: a user
        with no preference row (never visited any preference screen, or
        already purged) is a safe 0-row no-op."""
        result = await self._session.execute(delete(NotificationPreference).where(NotificationPreference.user_id == user_id))
        await self._session.flush()
        return result.rowcount or 0
