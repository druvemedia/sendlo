"""Short-lived server-side state addressed by a random token.

Links the steps of a flow that starts before anyone is signed in (account
recovery, admin enrolment): step one proves something and creates a session,
the last step consumes it. Only the token's SHA-256 is stored, and `consume`
is an atomic delete, so a flow can complete once only.
"""

import hashlib
import json
import secrets
from typing import Any

from sendlo_shared.exceptions import UnauthorizedException
from sendlo_shared.redis import RedisClient


class OneTimeSessionStore:
    def __init__(
        self, redis_client: RedisClient, *, namespace: str, ttl_seconds: int, error_code: str, error_message: str
    ) -> None:
        self._redis = redis_client
        self._namespace = namespace
        self._ttl_seconds = ttl_seconds
        self._error_code = error_code
        self._error_message = error_message

    def _key(self, token: str) -> str:
        return f"{self._namespace}:{hashlib.sha256(token.encode('utf-8')).hexdigest()}"

    def _invalid(self) -> UnauthorizedException:
        return UnauthorizedException(
            self._error_message, errors=[{"code": self._error_code, "message": self._error_message}]
        )

    async def create(self, data: dict[str, Any]) -> str:
        token = secrets.token_urlsafe(32)
        await self._redis.set_json(self._key(token), data, ttl_seconds=self._ttl_seconds)
        return token

    async def get(self, token: str) -> dict[str, Any]:
        data = await self._redis.get_json(self._key(token))
        if data is None:
            raise self._invalid()
        return data

    async def update(self, token: str, **fields: Any) -> None:
        data = {**await self.get(token), **fields}
        # `xx` + `keepttl`: never extends the session or revives a used one.
        if not await self._redis.client.set(self._key(token), json.dumps(data), xx=True, keepttl=True):
            raise self._invalid()

    async def consume(self, token: str) -> None:
        if not await self._redis.client.delete(self._key(token)):
            raise self._invalid()
