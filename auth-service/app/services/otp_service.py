"""OTP generation, dispatch and verification — the one place every channel
shares identical rate-limiting/hashing/verification logic, regardless of
which external provider actually delivers the code.

Storage is Redis, not Postgres: an OTP is short-lived, so a key with a TTL
needs no cleanup job. A code is stored only as an HMAC-SHA256 keyed by a
dedicated `otp_hmac_secret` and bound to its channel and identifier, so a
stored value is useless for any other purpose or person.

Since passwords were removed an OTP is the whole sign-in credential, so
nothing here may be read-modify-write:

- `request()`: the cooldown key is claimed with SET NX, so of N parallel
  requests exactly one sends a code.
- `verify()`: the attempt is counted inside Redis *before* the code is
  compared (`_RESERVE_ATTEMPT_LUA`). N parallel guesses therefore cost N
  attempts, and a wrong guess never extends the code's lifetime.
- A correct code is consumed with compare-and-delete (`_CONSUME_LUA`): two
  parallel requests with the right code cannot both succeed, and a code
  replaced by a resend meanwhile is not accepted.
"""

import asyncio
import hashlib
import hmac
import secrets
from typing import Literal

from app.core.config import Settings
from app.services.email_sender import EmailSender
from app.services.sms_sender import SmsSender
from sendlo_shared.exceptions import RateLimitException, UnauthorizedException
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient, rate_limit_ip_key

logger = get_logger("auth-service.otp_service")

# Every purpose has its own channel, i.e. its own Redis namespace: a code
# issued for one purpose can never be used for another.
Channel = Literal[
    # registration
    "email", "phone",
    "login_phone",
    "recovery_email", "recovery_phone",
    # confirming a sensitive action while signed in
    "stepup_email", "stepup_phone",
    # proving control of a new identifier while signed in
    "change_email", "change_phone",
    "deletion_email", "deletion_phone",
    # admin-service, through /internal/otp/*
    "admin_email", "admin_phone",
]

_DAILY_WINDOW_SECONDS = 86400

# Stable codes in `errors[0].code`. The messages are matched by released
# mobile clients: do not reword them.
OTP_COOLDOWN = "OTP_COOLDOWN"
OTP_DAILY_LIMIT = "OTP_DAILY_LIMIT"
OTP_EXPIRED = "OTP_EXPIRED"
OTP_INVALID = "OTP_INVALID"
OTP_ATTEMPTS_EXCEEDED = "OTP_ATTEMPTS_EXCEEDED"

_RESERVE_ATTEMPT_LUA = """
local hash = redis.call('HGET', KEYS[1], 'hash')
if not hash then return {'missing'} end
if redis.call('HINCRBY', KEYS[1], 'attempts', 1) > tonumber(ARGV[1]) then return {'locked'} end
return {'ok', hash}
"""

_CONSUME_LUA = """
if redis.call('HGET', KEYS[1], 'hash') == ARGV[1] then return redis.call('DEL', KEYS[1]) end
return 0
"""


def _limited(code: str, message: str) -> RateLimitException:
    return RateLimitException(message, errors=[{"code": code, "message": message}])


def _rejected(code: str, message: str) -> UnauthorizedException:
    return UnauthorizedException(message, errors=[{"code": code, "message": message}])


def mask_destination(value: str) -> str:
    """"j***@example.com" / "+91********10" — enough to recognise one's own."""
    local, at, domain = value.partition("@")
    if at:
        return f"{local[:1]}***@{domain}"
    return f"{value[:3]}{'*' * max(len(value) - 5, 3)}{value[-2:]}"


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
        self._deliveries: set[asyncio.Task] = set()

    @staticmethod
    def _code_key(channel: Channel, identifier: str) -> str:
        return f"otp:v2:{channel}:{identifier}"

    @staticmethod
    def _cooldown_key(channel: Channel, identifier: str) -> str:
        return f"otp:cooldown:{channel}:{identifier}"

    def _hash(self, *, channel: Channel, identifier: str, code: str) -> str:
        message = "\0".join((channel, identifier, code)).encode("utf-8")
        return hmac.new(self._settings.otp_hmac_secret.encode("utf-8"), message, hashlib.sha256).hexdigest()

    async def request(
        self,
        *,
        channel: Channel,
        identifier: str,
        ip_address: str | None = None,
        deliver: bool = True,
        background: bool = False,
        preset_code: str | None = None,
    ) -> None:
        """Create a code and send it.

        `deliver=False` is the decoy used when the identifier has no eligible
        account: every step, limit and stored key is the same, but nothing is
        sent, so neither this response nor any later `verify()` error tells
        the caller whether an account exists.

        `background=True` returns before the provider answers. Flows that can
        be decoys must use it, otherwise the provider's latency alone tells a
        real send from a decoy.

        `preset_code` is only for the store review account
        (`app/services/store_review.py`): the code stored is that one instead
        of a random one. It is accepted on the sign-in channel only and is
        never delivered; every limit above still applies.
        """
        if preset_code is not None and (channel != "login_phone" or deliver):
            raise ValueError("A preset code is only for an undelivered sign-in code")
        # The requester's own limit comes first, so a blocked IP cannot use
        # up someone else's cooldown or daily allowance.
        if ip_address is not None and await self._redis.is_rate_limited(
            f"otp:daily:ip:{rate_limit_ip_key(ip_address)}",
            limit=self._settings.otp_max_per_day_per_ip,
            window_seconds=_DAILY_WINDOW_SECONDS,
        ):
            raise _limited(OTP_DAILY_LIMIT, "Daily verification code limit reached for this IP address")

        cooldown_key = self._cooldown_key(channel, identifier)
        if not await self._redis.client.set(
            cooldown_key, "1", nx=True, ex=self._settings.otp_resend_cooldown_seconds
        ):
            raise _limited(OTP_COOLDOWN, "Please wait before requesting another code")

        for key, limit in (
            (f"otp:daily:{channel}:{identifier}", self._settings.otp_max_per_day_per_identifier),
            # Across all purposes, so that switching endpoints cannot be used
            # to keep sending messages to one number.
            (f"otp:daily:destination:{identifier}", self._settings.otp_max_per_day_per_destination),
        ):
            if await self._redis.is_rate_limited(key, limit=limit, window_seconds=_DAILY_WINDOW_SECONDS):
                raise _limited(OTP_DAILY_LIMIT, "Daily verification code limit reached for this identifier")

        code = preset_code or "".join(secrets.choice("0123456789") for _ in range(self._settings.otp_length))
        code_key = self._code_key(channel, identifier)
        code_hash = self._hash(channel=channel, identifier=identifier, code=code)
        async with self._redis.client.pipeline(transaction=True) as pipe:
            pipe.delete(code_key)
            pipe.hset(code_key, mapping={"hash": code_hash, "attempts": 0})
            pipe.expire(code_key, self._settings.otp_expire_seconds)
            await pipe.execute()

        logger.info("otp.requested", extra={"channel": channel})
        if not deliver:
            return
        if not background:
            await self._deliver(channel=channel, identifier=identifier, code=code, code_hash=code_hash)
            return
        task = asyncio.create_task(
            self._deliver_quietly(channel=channel, identifier=identifier, code=code)
        )
        self._deliveries.add(task)
        task.add_done_callback(self._deliveries.discard)

    async def _send(self, *, channel: Channel, identifier: str, code: str) -> None:
        if channel.endswith("email"):
            await self._email_sender.send_otp_email(to=identifier, code=code)
        else:
            await self._sms_sender.send_otp_sms(phone=identifier, code=code)

    async def _deliver(self, *, channel: Channel, identifier: str, code: str, code_hash: str) -> None:
        try:
            await self._send(channel=channel, identifier=identifier, code=code)
        except Exception:
            # Nothing arrived, so let the user retry straight away. The daily
            # limits stay counted: a failing provider must not be hammered.
            await self._redis.client.eval(_CONSUME_LUA, 1, self._code_key(channel, identifier), code_hash)
            await self._redis.delete(self._cooldown_key(channel, identifier))
            raise

    async def _deliver_quietly(self, *, channel: Channel, identifier: str, code: str) -> None:
        """Unlike `_deliver`, leaves the cooldown and the stored code alone
        when sending fails. A decoy keeps both, so clearing them here would
        tell anyone who asks twice that the account exists."""
        try:
            await self._send(channel=channel, identifier=identifier, code=code)
        except Exception as exc:  # noqa: BLE001 - the HTTP response has already been sent
            logger.error("otp.delivery_failed", extra={"channel": channel, "error_type": type(exc).__name__})

    async def drain(self) -> None:
        """Wait for background deliveries (service shutdown, tests)."""
        while self._deliveries:
            await asyncio.gather(*self._deliveries, return_exceptions=True)

    async def verify(self, *, channel: Channel, identifier: str, code: str) -> None:
        """Raises unless `code` is the current, unused code for this channel
        and identifier. Succeeds at most once per issued code."""
        key = self._code_key(channel, identifier)
        status, *rest = await self._redis.client.eval(
            _RESERVE_ATTEMPT_LUA, 1, key, self._settings.otp_max_attempts
        )
        if status == "missing":
            raise _rejected(OTP_EXPIRED, "Code expired or not found")
        if status == "locked":
            logger.warning("otp.attempts_exceeded", extra={"channel": channel})
            raise _limited(OTP_ATTEMPTS_EXCEEDED, "Too many incorrect attempts; request a new code")

        presented = self._hash(channel=channel, identifier=identifier, code=code.strip())
        if not hmac.compare_digest(rest[0], presented):
            raise _rejected(OTP_INVALID, "Incorrect code")
        if not await self._redis.client.eval(_CONSUME_LUA, 1, key, presented):
            # Used, expired or replaced between the two steps.
            raise _rejected(OTP_EXPIRED, "Code expired or not found")
        logger.info("otp.verified", extra={"channel": channel})
