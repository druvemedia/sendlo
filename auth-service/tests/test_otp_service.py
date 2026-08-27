"""Tests for `OtpService` against real Redis — atomic request/verify
mechanics, HMAC hashing, cooldown-as-mutex, daily abuse caps, and the
concurrency guarantee the cooldown SET NX EX provides.
"""

import asyncio
import uuid

import pytest
import pytest_asyncio

from app.core.config import Settings
from app.services.otp_service import OtpService
from sendlo_shared.exceptions import RateLimitException, UnauthorizedException
from sendlo_shared.redis import RedisClient

from tests.redis_test_utils import isolated_redis_url

REDIS_URL = isolated_redis_url()


class FakeEmailSender:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_otp_email(self, *, to: str, code: str) -> None:
        self.sent.append({"to": to, "code": code})


class FakeSmsSender:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_otp_sms(self, *, phone: str, code: str) -> None:
        self.sent.append({"phone": phone, "code": code})


def _settings(**overrides) -> Settings:
    defaults = dict(
        OTP_LENGTH=6,
        OTP_EXPIRE_SECONDS=300,
        OTP_RESEND_COOLDOWN_SECONDS=60,
        OTP_MAX_ATTEMPTS=5,
        OTP_HMAC_SECRET="test-hmac-secret",
        OTP_MAX_PER_DAY_PER_IDENTIFIER=5,
        OTP_MAX_PER_DAY_PER_IP=20,
    )
    defaults.update(overrides)
    return Settings(**defaults)


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(REDIS_URL)
    await client.client.flushdb()
    yield client
    await client.close()


def _service(redis_client, **settings_overrides) -> tuple[OtpService, FakeEmailSender, FakeSmsSender]:
    email_sender = FakeEmailSender()
    sms_sender = FakeSmsSender()
    service = OtpService(
        redis_client, _settings(**settings_overrides), email_sender=email_sender, sms_sender=sms_sender
    )
    return service, email_sender, sms_sender


@pytest.mark.asyncio
async def test_request_then_verify_happy_path(redis_client):
    service, email_sender, _ = _service(redis_client)
    identifier = f"user-{uuid.uuid4().hex[:8]}@example.com"

    await service.request(channel="email", identifier=identifier)
    assert len(email_sender.sent) == 1
    code = email_sender.sent[0]["code"]

    await service.verify(channel="email", identifier=identifier, code=code)  # must not raise


@pytest.mark.asyncio
async def test_verify_with_wrong_code_raises_and_increments_attempts(redis_client):
    service, email_sender, _ = _service(redis_client)
    identifier = f"user-{uuid.uuid4().hex[:8]}@example.com"
    await service.request(channel="email", identifier=identifier)

    with pytest.raises(UnauthorizedException):
        await service.verify(channel="email", identifier=identifier, code="000000")

    # The real code (not the wrong guess) still verifies afterward.
    code = email_sender.sent[0]["code"]
    await service.verify(channel="email", identifier=identifier, code=code)


@pytest.mark.asyncio
async def test_verify_locks_out_after_max_attempts(redis_client):
    service, email_sender, _ = _service(redis_client, OTP_MAX_ATTEMPTS=2)
    identifier = f"user-{uuid.uuid4().hex[:8]}@example.com"
    await service.request(channel="email", identifier=identifier)
    code = email_sender.sent[0]["code"]

    with pytest.raises(UnauthorizedException):
        await service.verify(channel="email", identifier=identifier, code="000000")
    with pytest.raises(UnauthorizedException):
        await service.verify(channel="email", identifier=identifier, code="111111")

    # Third attempt: entry deleted after hitting the cap, even with the right code.
    with pytest.raises(RateLimitException):
        await service.verify(channel="email", identifier=identifier, code=code)


@pytest.mark.asyncio
async def test_verify_unknown_identifier_raises_unauthorized(redis_client):
    service, _, _ = _service(redis_client)
    with pytest.raises(UnauthorizedException):
        await service.verify(channel="email", identifier="never-requested@example.com", code="123456")


@pytest.mark.asyncio
async def test_verify_is_one_time_use(redis_client):
    service, email_sender, _ = _service(redis_client)
    identifier = f"user-{uuid.uuid4().hex[:8]}@example.com"
    await service.request(channel="email", identifier=identifier)
    code = email_sender.sent[0]["code"]

    await service.verify(channel="email", identifier=identifier, code=code)
    with pytest.raises(UnauthorizedException):
        await service.verify(channel="email", identifier=identifier, code=code)


@pytest.mark.asyncio
async def test_resend_within_cooldown_is_rate_limited(redis_client):
    service, _, _ = _service(redis_client, OTP_RESEND_COOLDOWN_SECONDS=60)
    identifier = f"user-{uuid.uuid4().hex[:8]}@example.com"
    await service.request(channel="email", identifier=identifier)

    with pytest.raises(RateLimitException):
        await service.request(channel="email", identifier=identifier)


@pytest.mark.asyncio
async def test_daily_cap_per_identifier_enforced(redis_client):
    """A real cooldown always blocks a second request to the *same*
    identifier before the daily cap would ever matter — so this seeds the
    daily counter directly (matching `OtpService`'s own key format) to
    isolate the daily-cap check itself, rather than firing repeated real
    requests that would just hit the cooldown wall instead.
    """
    service, _, _ = _service(redis_client, OTP_MAX_PER_DAY_PER_IDENTIFIER=2)
    identifier = f"user-{uuid.uuid4().hex[:8]}@example.com"

    for _ in range(2):
        await redis_client.is_rate_limited(
            f"otp:daily:email:{identifier}", limit=2, window_seconds=86400
        )

    with pytest.raises(RateLimitException):
        await service.request(channel="email", identifier=identifier)


@pytest.mark.asyncio
async def test_daily_cap_per_ip_enforced(redis_client):
    service, _, _ = _service(redis_client, OTP_MAX_PER_DAY_PER_IP=2)
    ip = f"10.0.0.{uuid.uuid4().int % 250}"

    for _ in range(2):
        await redis_client.is_rate_limited(f"otp:daily:ip:{ip}", limit=2, window_seconds=86400)

    with pytest.raises(RateLimitException):
        await service.request(channel="email", identifier="c@example.com", ip_address=ip)


@pytest.mark.asyncio
async def test_phone_channel_uses_sms_sender(redis_client):
    service, _, sms_sender = _service(redis_client)
    phone = "+919876543210"

    await service.request(channel="phone", identifier=phone)

    assert len(sms_sender.sent) == 1
    assert sms_sender.sent[0]["phone"] == phone


@pytest.mark.asyncio
async def test_concurrent_requests_for_same_identifier_only_one_succeeds(redis_client):
    """Proves the SET NX EX mutex, not just that cooldown eventually applies:
    of N simultaneous request() calls for the same identifier, exactly one
    must win.
    """
    service, email_sender, _ = _service(redis_client, OTP_RESEND_COOLDOWN_SECONDS=60)
    identifier = f"user-{uuid.uuid4().hex[:8]}@example.com"

    results = await asyncio.gather(
        *(service.request(channel="email", identifier=identifier) for _ in range(10)),
        return_exceptions=True,
    )

    successes = [r for r in results if r is None]
    failures = [r for r in results if isinstance(r, RateLimitException)]
    assert len(successes) == 1
    assert len(failures) == 9
    assert len(email_sender.sent) == 1
