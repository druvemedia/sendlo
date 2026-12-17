"""Tests for `OtpService` against real Redis — atomic request/verify
mechanics, HMAC hashing, cooldown-as-mutex, daily abuse caps, decoys, and
the concurrency guarantees of both `request` and `verify`.
"""

import asyncio
import uuid

import pytest
import pytest_asyncio

from app.core.config import Settings
from app.services.otp_service import OtpService
from sendlo_shared.exceptions import ExternalServiceException, RateLimitException, UnauthorizedException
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

    # Third attempt: refused after hitting the cap, even with the right code.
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


# ------------------------------------------------------------------
# SEC-05: one code, a fixed number of guesses, one use — under concurrency
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_parallel_wrong_guesses_cannot_exceed_the_attempt_limit(redis_client):
    """The old GET-compare-SET lost updates: N parallel guesses could all be
    compared while only one attempt was counted."""
    service, email_sender, _ = _service(redis_client, OTP_MAX_ATTEMPTS=5)
    identifier = f"user-{uuid.uuid4().hex[:8]}@example.com"
    await service.request(channel="email", identifier=identifier)

    results = await asyncio.gather(
        *(service.verify(channel="email", identifier=identifier, code=f"w{i}") for i in range(50)),
        return_exceptions=True,
    )
    compared = [r for r in results if isinstance(r, UnauthorizedException)]
    refused = [r for r in results if isinstance(r, RateLimitException)]
    assert (len(compared), len(refused)) == (5, 45)

    with pytest.raises(RateLimitException):  # the right code no longer helps
        await service.verify(channel="email", identifier=identifier, code=email_sender.sent[0]["code"])


@pytest.mark.asyncio
async def test_parallel_use_of_the_right_code_succeeds_once(redis_client):
    service, email_sender, _ = _service(redis_client, OTP_MAX_ATTEMPTS=100)
    identifier = f"user-{uuid.uuid4().hex[:8]}@example.com"
    await service.request(channel="email", identifier=identifier)
    code = email_sender.sent[0]["code"]

    results = await asyncio.gather(
        *(service.verify(channel="email", identifier=identifier, code=code) for _ in range(20)),
        return_exceptions=True,
    )
    assert results.count(None) == 1
    assert all(isinstance(r, UnauthorizedException) for r in results if r is not None)


@pytest.mark.asyncio
async def test_wrong_guess_does_not_extend_the_codes_lifetime(redis_client):
    service, _, _ = _service(redis_client)
    identifier = f"user-{uuid.uuid4().hex[:8]}@example.com"
    await service.request(channel="email", identifier=identifier)
    key = f"otp:v2:email:{identifier}"
    await redis_client.client.expire(key, 30)

    with pytest.raises(UnauthorizedException):
        await service.verify(channel="email", identifier=identifier, code="nope")
    assert 0 < await redis_client.client.ttl(key) <= 30


@pytest.mark.asyncio
async def test_code_is_stored_only_as_a_hash_bound_to_channel_and_identifier(redis_client):
    service, email_sender, _ = _service(redis_client)
    first, second = (f"user-{uuid.uuid4().hex[:8]}@example.com" for _ in range(2))
    await service.request(channel="email", identifier=first)
    code = email_sender.sent[0]["code"]
    stored = await redis_client.client.hgetall(f"otp:v2:email:{first}")
    assert code not in stored["hash"]

    # Even a hash copied to another identifier or channel is worthless there.
    for channel, identifier in (("email", second), ("deletion_email", first)):
        await redis_client.client.hset(f"otp:v2:{channel}:{identifier}", mapping=stored)
        with pytest.raises(UnauthorizedException):
            await service.verify(channel=channel, identifier=identifier, code=code)


@pytest.mark.asyncio
async def test_resend_replaces_the_code_and_its_attempts(redis_client):
    service, email_sender, _ = _service(redis_client, OTP_MAX_ATTEMPTS=1)
    identifier = f"user-{uuid.uuid4().hex[:8]}@example.com"
    await service.request(channel="email", identifier=identifier)
    with pytest.raises(UnauthorizedException):
        await service.verify(channel="email", identifier=identifier, code="nope")
    await redis_client.delete(f"otp:cooldown:email:{identifier}")
    await service.request(channel="email", identifier=identifier)
    old, new = (m["code"] for m in email_sender.sent)
    if old != new:
        await service.verify(channel="email", identifier=identifier, code=new)


# ------------------------------------------------------------------
# Limits and delivery
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_blocked_ip_cannot_burn_someone_elses_cooldown(redis_client):
    service, email_sender, _ = _service(redis_client, OTP_MAX_PER_DAY_PER_IP=1)
    victim = f"user-{uuid.uuid4().hex[:8]}@example.com"
    await service.request(channel="email", identifier="first@example.com", ip_address="198.51.100.1")
    with pytest.raises(RateLimitException):
        await service.request(channel="email", identifier=victim, ip_address="198.51.100.1")

    await service.request(channel="email", identifier=victim, ip_address="198.51.100.2")  # must not raise
    assert email_sender.sent[-1]["to"] == victim


@pytest.mark.asyncio
async def test_daily_cap_spans_purposes_for_one_number(redis_client):
    service, _, sms_sender = _service(redis_client, OTP_MAX_PER_DAY_PER_DESTINATION=2)
    phone = "+919876543210"
    await service.request(channel="phone", identifier=phone)
    await service.request(channel="login_phone", identifier=phone)
    with pytest.raises(RateLimitException):
        await service.request(channel="deletion_phone", identifier=phone)
    assert len(sms_sender.sent) == 2


@pytest.mark.asyncio
async def test_decoy_behaves_the_same_but_sends_nothing(redis_client):
    service, _, sms_sender = _service(redis_client, OTP_MAX_ATTEMPTS=2)
    phone = "+919876543211"
    await service.request(channel="login_phone", identifier=phone, deliver=False, background=True)
    await service.drain()
    assert sms_sender.sent == []
    with pytest.raises(RateLimitException):
        await service.request(channel="login_phone", identifier=phone, deliver=False)
    for expected in (UnauthorizedException, UnauthorizedException, RateLimitException):
        with pytest.raises(expected):
            await service.verify(channel="login_phone", identifier=phone, code="nope")


@pytest.mark.asyncio
async def test_failed_delivery_lets_the_user_retry(redis_client):
    service, _, sms_sender = _service(redis_client)
    phone = "+919876543212"
    working = sms_sender.send_otp_sms

    async def broken(*, phone, code):
        raise ExternalServiceException("provider down")

    sms_sender.send_otp_sms = broken
    with pytest.raises(ExternalServiceException):
        await service.request(channel="login_phone", identifier=phone)
    assert not await redis_client.client.exists(f"otp:v2:login_phone:{phone}")

    sms_sender.send_otp_sms = working
    await service.request(channel="login_phone", identifier=phone)  # no cooldown left behind
    assert len(sms_sender.sent) == 1


@pytest.mark.asyncio
async def test_failed_background_delivery_looks_like_a_decoy(redis_client):
    service, _, sms_sender = _service(redis_client)

    async def broken(*, phone, code):
        raise ExternalServiceException("provider down")

    sms_sender.send_otp_sms = broken
    outcomes = []
    for phone, deliver in (("+919876543213", True), ("+919876543214", False)):
        await service.request(channel="login_phone", identifier=phone, deliver=deliver, background=True)
        await service.drain()
        with pytest.raises(RateLimitException) as cooldown:
            await service.request(channel="login_phone", identifier=phone, deliver=deliver, background=True)
        with pytest.raises(UnauthorizedException) as rejected:
            await service.verify(channel="login_phone", identifier=phone, code="nope")
        outcomes.append((cooldown.value.errors, rejected.value.errors))
    assert outcomes[0] == outcomes[1]
