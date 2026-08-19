"""Persistence for `DeviceToken` (plan §12, Gate 5). Re-registering the
same `(user_id, device_id)` upserts in place — a rotated token overwrites
`credential` and revalidates `is_valid=True` (a fresh registration
presumes whatever staleness existed before is now fixed). Idempotent under
a concurrent double-registration race for a brand-new `(user_id,
device_id)` via the existing `uq_device_tokens_user_device` constraint
plus this codebase's standard nested-savepoint-and-refetch-on-conflict
idiom (see `NotificationPreferenceRepository.get_or_create_for_user` for
the same shape).
"""

import uuid

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.device_token import DeviceToken
from app.models.enums import Platform


class DeviceTokenRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, device_token_id: uuid.UUID) -> DeviceToken | None:
        return await self._session.get(DeviceToken, device_token_id)

    async def get_by_id_for_user(self, *, device_token_id: uuid.UUID, user_id: uuid.UUID) -> DeviceToken | None:
        stmt = select(DeviceToken).where(DeviceToken.id == device_token_id, DeviceToken.user_id == user_id)
        return await self._session.scalar(stmt)

    async def get_by_user_and_device(self, *, user_id: uuid.UUID, device_id: str) -> DeviceToken | None:
        stmt = select(DeviceToken).where(DeviceToken.user_id == user_id, DeviceToken.device_id == device_id)
        return await self._session.scalar(stmt)

    async def upsert(
        self, *, user_id: uuid.UUID, platform: Platform, device_id: str, credential: dict
    ) -> DeviceToken:
        existing = await self.get_by_user_and_device(user_id=user_id, device_id=device_id)
        if existing is not None:
            existing.platform = platform
            existing.credential = credential
            existing.is_valid = True
            return await self.save(existing)

        token = DeviceToken(user_id=user_id, platform=platform, device_id=device_id, credential=credential)
        try:
            async with self._session.begin_nested():
                self._session.add(token)
                await self._session.flush()
        except IntegrityError:
            # Lost a concurrent-registration race for the same brand-new
            # (user_id, device_id) — the row now exists, update it instead
            # of erroring.
            existing = await self.get_by_user_and_device(user_id=user_id, device_id=device_id)
            assert existing is not None
            existing.platform = platform
            existing.credential = credential
            existing.is_valid = True
            return await self.save(existing)
        await self._session.refresh(token)
        return token

    async def list_valid_for_user(self, user_id: uuid.UUID) -> list[DeviceToken]:
        stmt = select(DeviceToken).where(DeviceToken.user_id == user_id, DeviceToken.is_valid.is_(True))
        return list(await self._session.scalars(stmt))

    async def list_all_for_user(self, user_id: uuid.UUID) -> list[DeviceToken]:
        """Gate 8 admin support view: EVERY device token for a user,
        valid or not — unlike `list_valid_for_user` (the dispatch
        pipeline's own fan-out query), an admin diagnosing "why isn't
        this user getting push" needs to see invalidated tokens too, not
        just currently-usable ones."""
        stmt = select(DeviceToken).where(DeviceToken.user_id == user_id).order_by(DeviceToken.created_at.desc())
        return list(await self._session.scalars(stmt))

    async def delete_for_user(self, *, device_token_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        token = await self.get_by_id_for_user(device_token_id=device_token_id, user_id=user_id)
        if token is None:
            return False
        await self._session.delete(token)
        await self._session.flush()
        return True

    async def delete_all_for_user(self, user_id: uuid.UUID) -> int:
        """Gate 9 hard-delete saga step — EVERY token for a user, unlike
        `delete_for_user` above (a single, creator-selected token via the
        creator-facing unregister endpoint). Must run AFTER `Notification
        DeliveryRepository.delete_for_user` clears any `device_token_id`
        FK references into this table."""
        result = await self._session.execute(delete(DeviceToken).where(DeviceToken.user_id == user_id))
        await self._session.flush()
        return result.rowcount or 0

    async def save(self, token: DeviceToken) -> DeviceToken:
        await self._session.flush()
        # See `NotificationRuleRepository.save()`'s comment (Gate 2) — same
        # `onupdate=func.now()` MissingGreenlet hazard on `updated_at`.
        await self._session.refresh(token)
        return token
