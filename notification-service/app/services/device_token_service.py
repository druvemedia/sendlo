"""Creator-facing device-token registration/removal (plan §12, Gate 5).
Every method takes the authenticated `user_id` and threads it into the
repository's own `user_id`-scoped upsert key or query — the same
ownership discipline as `InAppNotificationService`/`NotificationPreference
Service`: there is no path/parameter through which one user could ever
register, list, or delete another user's device token.
"""

import uuid

from app.models.device_token import DeviceToken
from app.models.enums import Platform
from app.repositories.device_token_repository import DeviceTokenRepository
from sendlo_shared.exceptions import NotFoundException


class DeviceTokenService:
    def __init__(self, *, device_token_repo: DeviceTokenRepository) -> None:
        self._device_tokens = device_token_repo

    async def register(
        self, *, user_id: uuid.UUID, platform: Platform, device_id: str, credential: dict
    ) -> DeviceToken:
        return await self._device_tokens.upsert(
            user_id=user_id, platform=platform, device_id=device_id, credential=credential
        )

    async def unregister(self, *, user_id: uuid.UUID, device_token_id: uuid.UUID) -> None:
        deleted = await self._device_tokens.delete_for_user(device_token_id=device_token_id, user_id=user_id)
        if not deleted:
            raise NotFoundException("Device token not found")

    async def list_for_user(self, user_id: uuid.UUID) -> list[DeviceToken]:
        """Gate 8 admin support view — every token (valid or not), unlike
        the dispatch pipeline's own `list_valid_for_user` fan-out query.
        See `DeviceTokenRepository.list_all_for_user`'s docstring."""
        return await self._device_tokens.list_all_for_user(user_id)
