"""Creator-facing device-token registration/removal (plan §12, Gate 5).
Every method takes the authenticated `user_id` and threads it into the
repository's own `user_id`-scoped upsert key or query — the same
ownership discipline as `InAppNotificationService`/`NotificationPreference
Service`: there is no path/parameter through which one user could ever
register, list, or delete another user's device token.

Unified Notifications Phase 0:
- registering a token another row already holds invalidates that row first
  (one valid row per physical token, see `DeviceToken`);
- at most `NOTIFICATION_MAX_DEVICES_PER_USER` rows per user, the least
  recently seen removed first;
- `invalidate_all_for_user` runs when auth-service reports that every
  session of the user was revoked (`auth.security_event`).
Logs carry ids and counts only, never a token, its hash or the credential.

M-A Phase 1: registration runs under the user's device-token lock
(`DeviceTokenRepository.lock_user`, also taken by `invalidate_all_for_user`)
and calls `before_commit` (the route's second session check) after the row
is written and before the caller commits.
"""

import uuid
from collections.abc import Awaitable, Callable

from app.core.config import Settings
from app.core.device_token_hash import token_hash
from app.models.device_token import DeviceToken
from app.models.enums import Platform
from app.repositories.device_token_repository import DeviceTokenRepository
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.logging import get_logger

logger = get_logger("notification-service.device_token_service")


class DeviceTokenService:
    def __init__(self, *, device_token_repo: DeviceTokenRepository, settings: Settings | None = None) -> None:
        self._device_tokens = device_token_repo
        self._settings = settings

    async def register(
        self, *, user_id: uuid.UUID, platform: Platform, device_id: str, credential: dict,
        apns_environment: str | None = None, app_version: str | None = None,
        session_id: uuid.UUID | None = None,
        before_commit: Callable[[], Awaitable[None]] | None = None,
    ) -> DeviceToken:
        """Lock, write, then `before_commit`. If `before_commit` raises, the caller's transaction must roll
        back (the route's `get_db` does), so nothing written here survives."""
        await self._device_tokens.lock_user(user_id)
        token, invalidated_elsewhere = await self._device_tokens.register(
            user_id=user_id, platform=platform, device_id=device_id, credential=credential,
            token_hash=token_hash(platform, credential), apns_environment=apns_environment, app_version=app_version,
            session_id=session_id,
        )
        removed_over_cap = 0
        if self._settings is not None:
            removed_over_cap = await self._device_tokens.enforce_device_cap(
                user_id=user_id, max_devices=self._settings.notification_max_devices_per_user, keep_id=token.id
            )
        if before_commit is not None:
            await before_commit()
        if invalidated_elsewhere or removed_over_cap:
            logger.info(
                "device_token_service.registered",
                extra={
                    "device_token_id": str(token.id), "platform": platform.value,
                    "invalidated_elsewhere": invalidated_elsewhere, "removed_over_cap": removed_over_cap,
                },
            )
        return token

    async def unregister(self, *, user_id: uuid.UUID, device_token_id: uuid.UUID) -> None:
        deleted = await self._device_tokens.delete_for_user(device_token_id=device_token_id, user_id=user_id)
        if not deleted:
            raise NotFoundException("Device token not found")

    async def list_for_user(self, user_id: uuid.UUID) -> list[DeviceToken]:
        """Every token (valid or not) of this user: the creator's own
        `GET /notifications/device-tokens` and the Gate 8 admin support view.
        Responses never include `credential` (`DeviceTokenResponse`)."""
        return await self._device_tokens.list_all_for_user(user_id)

    async def invalidate_all_for_user(self, user_id: uuid.UUID) -> int:
        invalidated = await self._device_tokens.invalidate_all_for_user(user_id)
        logger.info("device_token_service.sessions_revoked", extra={"invalidated": invalidated, "scope": "all"})
        return invalidated

    async def invalidate_other_sessions(self, user_id: uuid.UUID, *, kept_session_id: uuid.UUID) -> int:
        invalidated = await self._device_tokens.invalidate_other_sessions(user_id, kept_session_id=kept_session_id)
        logger.info("device_token_service.sessions_revoked", extra={"invalidated": invalidated, "scope": "all_but_kept"})
        return invalidated

    async def invalidate_session(self, user_id: uuid.UUID, *, session_id: uuid.UUID) -> int:
        invalidated = await self._device_tokens.invalidate_session(user_id, session_id=session_id)
        logger.info("device_token_service.sessions_revoked", extra={"invalidated": invalidated, "scope": "session"})
        return invalidated
