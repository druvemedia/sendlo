"""Persistence for `NotificationPreference`. Pure CRUD — a missing row for
a user is a normal, expected state (not yet visited any preference
screen), not an error; the rules engine's suppression check treats "no
row" as the same defaults the row would have if created
(`marketing_opt_in=False`, every `optional_channels` entry `True`) — see
`app/models/notification_preference.py`.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.notification_preference import NotificationPreference


class NotificationPreferenceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_for_user(self, user_id: uuid.UUID) -> NotificationPreference | None:
        stmt = select(NotificationPreference).where(NotificationPreference.user_id == user_id)
        return await self._session.scalar(stmt)
