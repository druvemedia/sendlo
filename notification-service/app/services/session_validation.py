"""M-A Phase 1: a device may register its push token only while the sign-in
session behind its access token is still active.

Access tokens are stateless and live up to 15 minutes, so a token keeps
verifying after its session was ended (logout, "sign out everywhere", phone
change, phone recovery, refresh-token reuse). Without this check a device
whose session had just been ended could register its token again, or make an
invalidated row valid again, and keep receiving pushes for the account.

`RegistrationSessionGuard.require_active` asks auth-service
(`POST /internal/sessions/status`). `POST /notifications/device-tokens` calls
it twice: before anything is written, and again after the row is written
(under the per-user lock, see `DeviceTokenRepository.lock_user`) but before
the transaction commits. A session ended between the two checks is refused
and the write is rolled back. Fail closed: when auth-service cannot answer,
the registration is refused with 503 and nothing is stored.

Switched by `DEVICE_REGISTRATION_SESSION_CHECK_ENABLED` (off by default).
Only registration is checked: GET and DELETE `/device-tokens` are how a
signing-out device removes its own row, and must keep working while
auth-service is down. Logs carry no ids, tokens or credentials.
"""

import uuid

from app.clients.auth_service_client import AuthServiceClient, SessionStatusUnavailable
from sendlo_shared.exceptions import AppException, UnauthorizedException
from sendlo_shared.logging import get_logger

logger = get_logger("notification-service.session_validation")


class SessionInactiveException(UnauthorizedException):
    """The access token's session was ended. 401, so the client tries its refresh token, which fails for an
    ended session, and signs out."""

    error_code = "SESSION_INACTIVE"

    def __init__(self, message: str = "This sign-in session has ended. Please sign in again.", **kwargs) -> None:
        super().__init__(message, **kwargs)


class SessionStatusUnavailableException(AppException):
    """auth-service could not confirm the session. 503, retry later; never a silent allow."""

    status_code = 503
    error_code = "TEMPORARILY_UNAVAILABLE"

    def __init__(
        self, message: str = "Device registration is temporarily unavailable. Please try again shortly.", **kwargs
    ) -> None:
        super().__init__(message, **kwargs)


class RegistrationSessionGuard:
    def __init__(
        self, *, client: AuthServiceClient | None, session_id: uuid.UUID | None, user_id: uuid.UUID
    ) -> None:
        """`client=None` means the check is switched off: `require_active` does nothing (`session_id` is still
        the token's, for binding the row)."""
        self._client = client
        self._session_id = session_id
        self._user_id = user_id

    @property
    def enabled(self) -> bool:
        return self._client is not None

    @property
    def session_id(self) -> uuid.UUID | None:
        """M-A Phase 2: the access token's session, stored on the registered row (None: the token has no `sid`,
        which only a token not issued by auth-service can lack; the check refuses those)."""
        return self._session_id

    async def require_active(self, *, stage: str = "before_write") -> None:
        if self._client is None:
            return
        if self._session_id is None:
            # Every access token auth-service issues carries `sid`; one without it cannot be checked.
            logger.info("session_validation.refused", extra={"stage": stage, "reason": "no_session_id"})
            raise SessionInactiveException()
        try:
            active = await self._client.is_session_active(session_id=self._session_id, user_id=self._user_id)
        except SessionStatusUnavailable as exc:
            logger.warning("session_validation.unavailable", extra={"stage": stage})
            raise SessionStatusUnavailableException() from exc
        if not active:
            logger.info("session_validation.refused", extra={"stage": stage, "reason": "session_inactive"})
            raise SessionInactiveException()
