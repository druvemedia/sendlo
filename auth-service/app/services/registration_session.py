"""Holds an in-progress registration entirely in Redis — no `users` row
exists until `AuthService.register_set_password` creates one in a single
shot. Abandoning a registration just lets the Redis key expire; there's
nothing to clean up and no half-created account to ever leak.

`registration_id` values handed to clients are signed
(`"{uuid}.{hmac_hex}"`), not a bare UUID: even though guessing a UUIDv4 is
already cryptographically implausible, every endpoint re-verifies the
signature before touching Redis at all, so a leaked/guessed id alone still
isn't enough to act on someone else's in-progress registration. A bad
signature and an unknown/expired id are indistinguishable to the caller —
both raise `NotFoundException`.
"""

import hashlib
import hmac
import uuid
from typing import Any

from app.core.config import Settings
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.redis import RedisClient


class RegistrationSessionStore:
    def __init__(self, redis_client: RedisClient, settings: Settings) -> None:
        self._redis = redis_client
        self._settings = settings

    def _sign(self, raw_id: str) -> str:
        signature = hmac.new(
            self._settings.registration_session_secret.encode("utf-8"),
            raw_id.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"{raw_id}.{signature}"

    def _unsign(self, signed_id: str) -> str:
        raw_id, _, signature = signed_id.partition(".")
        if not raw_id or not signature:
            raise NotFoundException("Registration session expired or not found")
        expected = hmac.new(
            self._settings.registration_session_secret.encode("utf-8"),
            raw_id.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise NotFoundException("Registration session expired or not found")
        return raw_id

    def _key(self, raw_id: str) -> str:
        return f"registration:{raw_id}"

    async def create(
        self,
        *,
        name: str,
        primary_channel: str,
        email: str | None = None,
        phone: str | None = None,
    ) -> str:
        raw_id = str(uuid.uuid4())
        await self._redis.set_json(
            self._key(raw_id),
            {
                "name": name,
                "primary_channel": primary_channel,
                "email": email,
                "phone": phone,
                "email_verified": False,
                "phone_verified": False,
            },
            ttl_seconds=self._settings.registration_session_ttl_seconds,
        )
        return self._sign(raw_id)

    async def get(self, signed_id: str) -> dict[str, Any]:
        raw_id = self._unsign(signed_id)
        data = await self._redis.get_json(self._key(raw_id))
        if data is None:
            raise NotFoundException("Registration session expired or not found")
        return data

    async def update(self, signed_id: str, **fields: Any) -> dict[str, Any]:
        raw_id = self._unsign(signed_id)
        data = await self._redis.get_json(self._key(raw_id))
        if data is None:
            raise NotFoundException("Registration session expired or not found")
        data.update(fields)
        await self._redis.set_json(
            self._key(raw_id), data, ttl_seconds=self._settings.registration_session_ttl_seconds
        )
        return data

    async def delete(self, signed_id: str) -> None:
        raw_id = self._unsign(signed_id)
        await self._redis.delete(self._key(raw_id))
