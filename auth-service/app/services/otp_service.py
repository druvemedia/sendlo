"""OTP generation, dispatch, and verification — the one place both the
email and phone channels share identical rate-limiting/hashing/verification
logic, regardless of which external provider actually delivers the code.

Storage is Redis, not Postgres: an OTP is inherently short-lived, so a TTL'd
key needs no cleanup job the way a table would. Codes are hashed with
HMAC-SHA256 keyed by a dedicated `otp_hmac_secret` (not the JWT secret) —
belt-and-suspenders if Redis itself were ever compromised.

Race-free by construction: `request()` does not GET-then-SET anything. The
first operation is an atomic `SET ... NX EX` on the per-identifier cooldown
key, which doubles as a mutex — of N simultaneous requests for the same
identifier, only one can ever acquire it; every other caller is rejected
before a code is even generated, let alone sent twice.
"""

import hashlib
import hmac
import secrets
from typing import Literal

from app.core.config import Settings
from app.services.email_sender import EmailSender
from app.services.sms_sender import SmsSender
from sendlo_shared.exceptions import RateLimitException, UnauthorizedException
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient

logger = get_logger("auth-service.otp_service")

# `deletion_email`/`deletion_phone` (Sendlo V1.1 account deletion) are
# distinct Redis-key namespaces from `email`/`phone`, so a password-reset or
# registration code can never be replayed to request/cancel an account
# deletion, and vice versa. They dispatch through the same senders.
Channel = Literal["email", "phone", "admin_email", "deletion_email", "deletion_phone"]

_EMAIL_CHANNELS = ("email", "admin_email", "deletion_email")

_DAILY_WINDOW_SECONDS = 86400


class OtpService:
    def __init__(
        self,
        redis_client: RedisClient,
        settings: Settings,
        *,
        email_sender: EmailSender,
        sms_sender: SmsSender,
    ) -> None:
        self._redis = redis_client
        self._settings = settings
        self._email_sender = email_sender
        self._sms_sender = sms_sender

    def _hash(self, code: str) -> str:
        return hmac.new(
            self._settings.otp_hmac_secret.encode("utf-8"), code.encode("utf-8"), hashlib.sha256
        ).hexdigest()

    async def request(self, *, channel: Channel, identifier: str, ip_address: str | None = None) -> None:
        cooldown_key = f"otp:cooldown:{channel}:{identifier}"
        acquired = await self._redis.client.set(
            cooldown_key, "1", nx=True, ex=self._settings.otp_resend_cooldown_seconds
        )
        if not acquired:
            raise RateLimitException("Please wait before requesting another code")

        if await self._redis.is_rate_limited(
            f"otp:daily:{channel}:{identifier}",
            limit=self._settings.otp_max_per_day_per_identifier,
            window_seconds=_DAILY_WINDOW_SECONDS,
        ):
            raise RateLimitException("Daily verification code limit reached for this identifier")

        if ip_address is not None and await self._redis.is_rate_limited(
            f"otp:daily:ip:{ip_address}",
            limit=self._settings.otp_max_per_day_per_ip,
            window_seconds=_DAILY_WINDOW_SECONDS,
        ):
            raise RateLimitException("Daily verification code limit reached for this IP address")

        code = "".join(secrets.choice("0123456789") for _ in range(self._settings.otp_length))
        await self._redis.set_json(
            f"otp:{channel}:{identifier}",
            {"hash": self._hash(code), "attempts": 0},
            ttl_seconds=self._settings.otp_expire_seconds,
        )

        # `admin_email` (Admin Panel Phase 1.1 hardening, Phase 4) is a
        # distinct Redis-key namespace from `email` — so an admin and a
        # creator resetting with the same address never collide on
        # `otp:{channel}:{identifier}` — but dispatches through the same
        # email sender; it was never a phone channel.
        if channel in _EMAIL_CHANNELS:
            await self._email_sender.send_otp_email(to=identifier, code=code)
        else:
            await self._sms_sender.send_otp_sms(phone=identifier, code=code)

        logger.info("otp.requested", extra={"channel": channel})

    async def verify(self, *, channel: Channel, identifier: str, code: str) -> None:
        key = f"otp:{channel}:{identifier}"
        entry = await self._redis.get_json(key)
        if entry is None:
            raise UnauthorizedException("Code expired or not found")

        if entry["attempts"] >= self._settings.otp_max_attempts:
            await self._redis.delete(key)
            raise RateLimitException("Too many incorrect attempts; request a new code")

        if not hmac.compare_digest(entry["hash"], self._hash(code)):
            entry["attempts"] += 1
            await self._redis.set_json(key, entry, ttl_seconds=self._settings.otp_expire_seconds)
            raise UnauthorizedException("Incorrect code")

        await self._redis.delete(key)
        logger.info("otp.verified", extra={"channel": channel})
