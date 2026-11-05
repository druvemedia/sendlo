"""Short-lived, OTP-proven session for the public account-deletion flow.

After a deletion request is submitted every login session is revoked, so
the status / cancel steps cannot depend on a JWT. Instead, proving control
of the account's email or phone with an OTP yields a `deletion_token` that
is accepted ONLY by the `/auth/public/deletion-request*` routes.

Same construction as `RegistrationSessionStore`: the token handed out is
`"{uuid}.{hmac}"` and every use re-verifies the signature before touching
Redis. The HMAC is domain-separated (`account-deletion:` prefix) so a
registration id can never verify as a deletion token or vice versa, even
though both are keyed by `registration_session_secret`. A bad signature
and an unknown/expired token are indistinguishable (both 401).
"""

import hashlib
import hmac
import uuid

from app.core.config import Settings
from sendlo_shared.exceptions import UnauthorizedException
from sendlo_shared.redis import RedisClient

_DOMAIN = "account-deletion:"
_INVALID = "Deletion session expired or invalid"


class DeletionSessionStore:
    def __init__(self, redis_client: RedisClient, settings: Settings) -> None:
        self._redis = redis_client
        self._settings = settings

    def _signature(self, raw_id: str) -> str:
        return hmac.new(
            self._settings.registration_session_secret.encode("utf-8"),
            f"{_DOMAIN}{raw_id}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    @staticmethod
    def _key(raw_id: str) -> str:
        return f"account_deletion_session:{raw_id}"

    async def create(self, *, user_id: uuid.UUID) -> str:
        raw_id = str(uuid.uuid4())
        await self._redis.set_json(
            self._key(raw_id),
            {"user_id": str(user_id)},
            ttl_seconds=self._settings.account_deletion_session_ttl_seconds,
        )
        return f"{raw_id}.{self._signature(raw_id)}"

    async def resolve(self, token: str | None) -> uuid.UUID:
        raw_id, _, signature = (token or "").partition(".")
        if not raw_id or not signature or not hmac.compare_digest(self._signature(raw_id), signature):
            raise UnauthorizedException(_INVALID)
        data = await self._redis.get_json(self._key(raw_id))
        if data is None:
            raise UnauthorizedException(_INVALID)
        return uuid.UUID(data["user_id"])
