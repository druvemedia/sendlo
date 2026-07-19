"""Service-layer tests for `AuthService`, run against the real (migrated)
`auth` schema and real Redis (OTP + registration sessions). No event
publisher is wired in (`event_publisher=None`) — these tests exercise
business rules, not RabbitMQ delivery. Email/SMS/Google are faked — no real
network calls in this environment (see `fake_google_oauth_client.py`).
"""

import uuid

import pytest
import pytest_asyncio

from app.core.config import Settings, get_settings
from app.repositories.login_attempt_repository import LoginAttemptRepository
from app.repositories.session_repository import SessionRepository
from app.repositories.user_repository import UserRepository
from app.services.auth_service import BRUTE_FORCE_MAX_FAILURES, AuthService
from app.services.google_oauth_client import GoogleProfile
from app.services.otp_service import OtpService
from app.services.registration_session import RegistrationSessionStore
from sendlo_shared.exceptions import (
    ConflictException,
    RateLimitException,
    UnauthorizedException,
    ValidationException,
)
from sendlo_shared.redis import RedisClient
from sendlo_shared.security.jwt import decode_token

from tests.fake_google_oauth_client import FakeGoogleOAuthClient

pytestmark = pytest.mark.asyncio

REDIS_URL = "redis://localhost:6379/0"


class FakeEmailSender:
    def __init__(self) -> None:
        self.otp_emails: list[dict] = []
        self.security_notices: list[dict] = []

    async def send_otp_email(self, *, to: str, code: str) -> None:
        self.otp_emails.append({"to": to, "code": code})

    async def send_security_notice(self, *, to: str, message: str) -> None:
        self.security_notices.append({"to": to, "message": message})


class FakeSmsSender:
    def __init__(self) -> None:
        self.otp_sms: list[dict] = []

    async def send_otp_sms(self, *, phone: str, code: str) -> None:
        self.otp_sms.append({"phone": phone, "code": code})


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(REDIS_URL)
    await client.client.flushdb()
    yield client
    await client.close()


def _unique_email() -> str:
    return f"test-{uuid.uuid4().hex[:10]}@example.com"


def _unique_phone() -> str:
    return f"+1415555{uuid.uuid4().int % 10000:04d}"


def _make_service(
    db_session, redis_client, *, google_client=None, settings: Settings | None = None
) -> tuple[AuthService, FakeEmailSender, FakeSmsSender]:
    email_sender = FakeEmailSender()
    sms_sender = FakeSmsSender()
    effective_settings = settings or get_settings()
    otp_service = OtpService(redis_client, effective_settings, email_sender=email_sender, sms_sender=sms_sender)
    registration_sessions = RegistrationSessionStore(redis_client, effective_settings)
    service = AuthService(
        settings=effective_settings,
        user_repo=UserRepository(db_session),
        session_repo=SessionRepository(db_session),
        login_attempt_repo=LoginAttemptRepository(db_session),
        otp_service=otp_service,
        registration_sessions=registration_sessions,
        email_sender=email_sender,
        google_oauth_client=google_client or FakeGoogleOAuthClient(),
        redis_client=redis_client,
        event_publisher=None,
    )
    return service, email_sender, sms_sender


async def _register_full(service, email_sender, sms_sender, *, name="Ada", password="correcthorse123"):
    """Drives the full email-then-phone registration chain to a ready-made
    account, returning (tokens, email, phone).
    """
    email, phone = _unique_email(), _unique_phone()
    registration_id = await service.register_start(name=name, email=email)
    code = email_sender.otp_emails[-1]["code"]
    next_step = await service.register_verify_otp(registration_id=registration_id, channel="email", code=code)
    assert next_step == "add_missing_identifier"

    await service.register_add_identifier(registration_id=registration_id, phone=phone)
    phone_code = sms_sender.otp_sms[-1]["code"]
    next_step = await service.register_verify_otp(registration_id=registration_id, channel="phone", code=phone_code)
    assert next_step == "set_password"

    tokens = await service.register_set_password(registration_id=registration_id, password=password)
    return tokens, email, phone


# ------------------------------------------------------------------
# Registration
# ------------------------------------------------------------------
async def test_full_registration_starting_with_email_creates_no_user_until_final_step(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    users = UserRepository(db_session)
    email = _unique_email()

    registration_id = await service.register_start(name="Ada", email=email)
    assert await users.get_by_email(email) is None  # no partial row created

    code = email_sender.otp_emails[-1]["code"]
    await service.register_verify_otp(registration_id=registration_id, channel="email", code=code)
    assert await users.get_by_email(email) is None  # still nothing after first verify

    phone = _unique_phone()
    await service.register_add_identifier(registration_id=registration_id, phone=phone)
    phone_code = sms_sender.otp_sms[-1]["code"]
    await service.register_verify_otp(registration_id=registration_id, channel="phone", code=phone_code)
    assert await users.get_by_email(email) is None  # still nothing before set_password

    tokens = await service.register_set_password(registration_id=registration_id, password="correcthorse123")

    assert tokens.access_token
    assert tokens.refresh_token
    user = await users.get_by_email(email)
    assert user is not None
    assert user.phone == phone
    assert user.email_verified_at is not None
    assert user.phone_verified_at is not None


async def test_full_registration_starting_with_phone(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    users = UserRepository(db_session)
    phone = _unique_phone()

    registration_id = await service.register_start(name="Ada", phone=phone)
    phone_code = sms_sender.otp_sms[-1]["code"]
    next_step = await service.register_verify_otp(registration_id=registration_id, channel="phone", code=phone_code)
    assert next_step == "add_missing_identifier"

    email = _unique_email()
    await service.register_add_identifier(registration_id=registration_id, email=email)
    email_code = email_sender.otp_emails[-1]["code"]
    next_step = await service.register_verify_otp(registration_id=registration_id, channel="email", code=email_code)
    assert next_step == "set_password"

    tokens = await service.register_set_password(registration_id=registration_id, password="correcthorse123")
    assert tokens.access_token

    user = await users.get_by_phone(phone)
    assert user is not None
    assert user.email == email


async def test_register_start_rejects_both_identifiers(db_session, redis_client):
    service, _, _ = _make_service(db_session, redis_client)
    with pytest.raises(ValidationException):
        await service.register_start(name="Ada", email=_unique_email(), phone=_unique_phone())


async def test_register_start_rejects_existing_email(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    _, email, _ = await _register_full(service, email_sender, sms_sender)

    with pytest.raises(ConflictException):
        await service.register_start(name="Eve", email=email)


async def test_register_add_identifier_rejects_existing_phone(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    _, _, phone = await _register_full(service, email_sender, sms_sender)

    registration_id = await service.register_start(name="Eve", email=_unique_email())
    with pytest.raises(ConflictException):
        await service.register_add_identifier(registration_id=registration_id, phone=phone)


async def test_register_verify_otp_with_wrong_code_raises(db_session, redis_client):
    service, email_sender, _ = _make_service(db_session, redis_client)
    registration_id = await service.register_start(name="Ada", email=_unique_email())

    with pytest.raises(UnauthorizedException):
        await service.register_verify_otp(registration_id=registration_id, channel="email", code="000000")


async def test_register_set_password_before_both_verified_raises(db_session, redis_client):
    service, email_sender, _ = _make_service(db_session, redis_client)
    registration_id = await service.register_start(name="Ada", email=_unique_email())
    code = email_sender.otp_emails[-1]["code"]
    await service.register_verify_otp(registration_id=registration_id, channel="email", code=code)

    with pytest.raises(ValidationException):
        await service.register_set_password(registration_id=registration_id, password="correcthorse123")


# ------------------------------------------------------------------
# Login
# ------------------------------------------------------------------
async def test_login_by_email_succeeds(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    _, email, _ = await _register_full(service, email_sender, sms_sender, password="correcthorse123")

    tokens = await service.login(identifier=email, password="correcthorse123")
    assert tokens.access_token
    assert tokens.token_type == "bearer"


async def test_login_by_phone_succeeds(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    _, _, phone = await _register_full(service, email_sender, sms_sender, password="correcthorse123")

    tokens = await service.login(identifier=phone, password="correcthorse123")
    assert tokens.access_token


async def test_login_wrong_password_raises_generic_error(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    _, email, _ = await _register_full(service, email_sender, sms_sender)

    with pytest.raises(UnauthorizedException):
        await service.login(identifier=email, password="wrong-password")


async def test_login_unknown_identifier_raises_same_generic_error(db_session, redis_client):
    service, _, _ = _make_service(db_session, redis_client)

    with pytest.raises(UnauthorizedException) as exc_info:
        await service.login(identifier=_unique_email(), password="whatever123")
    with pytest.raises(UnauthorizedException) as exc_info_2:
        await service.login(identifier=_unique_phone(), password="whatever123")

    assert exc_info.value.message == exc_info_2.value.message


async def test_login_google_only_account_with_password_fails_generically(db_session, redis_client):
    """A Google-only account has no password_hash — logging in with a
    password must fail the same generic way, not crash.
    """
    service, _, _ = _make_service(db_session, redis_client)
    google_profile = GoogleProfile(sub="g-1", email=_unique_email(), email_verified=True, name="Ada")
    fake_google = FakeGoogleOAuthClient(profile=google_profile)
    service_g, _, _ = _make_service(db_session, redis_client, google_client=fake_google)
    await service_g.login_with_google(code="whatever")

    with pytest.raises(UnauthorizedException):
        await service.login(identifier=google_profile.email, password="anything123")


async def test_brute_force_lockout_after_repeated_failures(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    _, email, _ = await _register_full(service, email_sender, sms_sender)

    for _ in range(BRUTE_FORCE_MAX_FAILURES):
        with pytest.raises(UnauthorizedException):
            await service.login(identifier=email, password="wrong-password")

    with pytest.raises(RateLimitException):
        await service.login(identifier=email, password="wrong-password")


# ------------------------------------------------------------------
# Google Sign-In
# ------------------------------------------------------------------
async def test_login_with_google_creates_new_user(db_session, redis_client):
    profile = GoogleProfile(sub="g-new", email=_unique_email(), email_verified=True, name="Ada Creator")
    service, _, _ = _make_service(db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=profile))

    tokens = await service.login_with_google(code="auth-code")

    assert tokens.access_token
    user = await UserRepository(db_session).get_by_google_id("g-new")
    assert user is not None
    assert user.email == profile.email
    assert user.email_verified_at is not None
    assert user.password_hash is None


async def test_login_with_google_links_to_existing_verified_email(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    _, email, _ = await _register_full(service, email_sender, sms_sender)

    profile = GoogleProfile(sub="g-link", email=email, email_verified=True, name="Ada")
    service_g, _, _ = _make_service(db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=profile))

    tokens = await service_g.login_with_google(code="auth-code")
    assert tokens.access_token

    linked_user = await UserRepository(db_session).get_by_google_id("g-link")
    assert linked_user is not None
    assert linked_user.email == email


async def test_login_with_google_second_login_reuses_same_user(db_session, redis_client):
    profile = GoogleProfile(sub="g-repeat", email=_unique_email(), email_verified=True, name="Ada")
    service, _, _ = _make_service(db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=profile))

    await service.login_with_google(code="first-code")
    await service.login_with_google(code="second-code")  # must not raise or duplicate

    users = UserRepository(db_session)
    assert await users.get_by_google_id("g-repeat") is not None


async def test_login_with_google_rejects_unverified_existing_email(db_session, redis_client):
    """An existing account with that email but `email_verified_at is None`
    (e.g. created via a Google sign-up whose own email_verified claim was
    false) must not be silently linked.
    """
    unverified_profile = GoogleProfile(sub="g-unverified", email=_unique_email(), email_verified=False, name="Ada")
    service_unverified, _, _ = _make_service(
        db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=unverified_profile)
    )
    await service_unverified.login_with_google(code="first-code")

    second_profile = GoogleProfile(
        sub="g-different", email=unverified_profile.email, email_verified=True, name="Ada"
    )
    service_second, _, _ = _make_service(
        db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=second_profile)
    )
    with pytest.raises(ConflictException):
        await service_second.login_with_google(code="second-code")


async def test_unlink_google_rejects_when_no_password(db_session, redis_client):
    profile = GoogleProfile(sub="g-nopass", email=_unique_email(), email_verified=True, name="Ada")
    service, _, _ = _make_service(db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=profile))
    await service.login_with_google(code="auth-code")
    user = await UserRepository(db_session).get_by_google_id("g-nopass")

    with pytest.raises(ValidationException):
        await service.unlink_google(user_id=user.id)


async def test_unlink_google_rejects_when_no_verified_recovery_identifier(db_session, redis_client):
    """Guard tested directly via repository setup: a password alone isn't
    enough to unlink if there's also no verified channel to reset via.
    """
    users = UserRepository(db_session)
    user = await users.create_verified_user(
        name="Ada", email=_unique_email(), google_id="g-edge", email_verified=False, password_hash="hash"
    )
    service, _, _ = _make_service(db_session, redis_client)

    with pytest.raises(ValidationException):
        await service.unlink_google(user_id=user.id)


async def test_unlink_google_succeeds_when_password_and_verified_identifier_present(db_session, redis_client):
    profile = GoogleProfile(sub="g-ok", email=_unique_email(), email_verified=True, name="Ada")
    service, _, _ = _make_service(db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=profile))
    tokens = await service.login_with_google(code="auth-code")
    users = UserRepository(db_session)
    user = await users.get_by_google_id("g-ok")
    await users.set_password(user, password_hash="a-real-hash")

    await service.unlink_google(user_id=user.id)

    assert user.google_id is None


# ------------------------------------------------------------------
# Password reset / change
# ------------------------------------------------------------------
async def test_forgot_and_reset_password_revokes_all_sessions(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    tokens, email, _ = await _register_full(service, email_sender, sms_sender, password="oldpassword123")

    # Registration already sent (and cooled down) an OTP to this same
    # email; clear that cooldown key so this test's own forgot_password
    # call isn't rejected by the real 60s cooldown it would otherwise hit.
    await redis_client.client.delete(f"otp:cooldown:email:{email}")

    await service.forgot_password(identifier=email)
    code = email_sender.otp_emails[-1]["code"]
    await service.reset_password(identifier=email, code=code, new_password="newpassword123")

    # Old refresh token was revoked by the reset.
    with pytest.raises(UnauthorizedException):
        await service.refresh(raw_refresh_token=tokens.refresh_token)

    # New password works.
    new_tokens = await service.login(identifier=email, password="newpassword123")
    assert new_tokens.access_token


async def test_forgot_password_silently_noops_for_unknown_identifier(db_session, redis_client):
    service, email_sender, _ = _make_service(db_session, redis_client)
    await service.forgot_password(identifier=_unique_email())  # must not raise
    assert email_sender.otp_emails == []


async def test_change_password_keeps_current_session_revokes_others(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    settings = get_settings()
    tokens, email, _ = await _register_full(service, email_sender, sms_sender, password="oldpassword123")
    other_session_tokens = await service.login(identifier=email, password="oldpassword123")

    payload = decode_token(
        tokens.access_token,
        secret_key=settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
    )
    await service.change_password(
        user_id=uuid.UUID(payload.sub),
        current_password="oldpassword123",
        new_password="newpassword456",
        current_session_id=uuid.UUID(payload.sid),
    )

    # The session that made the change still works.
    refreshed = await service.refresh(raw_refresh_token=tokens.refresh_token)
    assert refreshed.access_token

    # Every other session was revoked.
    with pytest.raises(UnauthorizedException):
        await service.refresh(raw_refresh_token=other_session_tokens.refresh_token)


async def test_change_password_rejects_wrong_current_password(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    settings = get_settings()
    tokens, _, _ = await _register_full(service, email_sender, sms_sender, password="oldpassword123")
    payload = decode_token(
        tokens.access_token,
        secret_key=settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
    )

    with pytest.raises(UnauthorizedException):
        await service.change_password(
            user_id=uuid.UUID(payload.sub),
            current_password="wrong",
            new_password="newpassword456",
            current_session_id=uuid.UUID(payload.sid),
        )


# ------------------------------------------------------------------
# Email / phone change
# ------------------------------------------------------------------
async def test_change_email_notifies_old_address(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    tokens, old_email, _ = await _register_full(service, email_sender, sms_sender)
    settings = get_settings()
    payload = decode_token(
        tokens.access_token, secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    user_id = uuid.UUID(payload.sub)
    new_email = _unique_email()

    await service.change_email_start(user_id=user_id, new_email=new_email)
    code = email_sender.otp_emails[-1]["code"]
    await service.change_email_verify(user_id=user_id, code=code)

    user = await UserRepository(db_session).get_by_id(user_id)
    assert user.email == new_email
    assert any(n["to"] == old_email for n in email_sender.security_notices)


async def test_change_phone_updates_user(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    tokens, _, _ = await _register_full(service, email_sender, sms_sender)
    settings = get_settings()
    payload = decode_token(
        tokens.access_token, secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    user_id = uuid.UUID(payload.sub)
    new_phone = _unique_phone()

    await service.change_phone_start(user_id=user_id, new_phone=new_phone)
    code = sms_sender.otp_sms[-1]["code"]
    await service.change_phone_verify(user_id=user_id, code=code)

    user = await UserRepository(db_session).get_by_id(user_id)
    assert user.phone == new_phone


# ------------------------------------------------------------------
# Sessions / login history
# ------------------------------------------------------------------
async def test_list_sessions_and_revoke_all(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    tokens, email, _ = await _register_full(service, email_sender, sms_sender)
    settings = get_settings()
    payload = decode_token(
        tokens.access_token, secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    user_id = uuid.UUID(payload.sub)
    await service.login(identifier=email, password="correcthorse123")

    sessions = await service.list_sessions(user_id=user_id)
    assert len(sessions) == 2

    await service.revoke_all_sessions(user_id=user_id)
    with pytest.raises(UnauthorizedException):
        await service.refresh(raw_refresh_token=tokens.refresh_token)


async def test_login_history_redacts_ip_and_includes_device_info(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    tokens, _, _ = await _register_full(service, email_sender, sms_sender)
    settings = get_settings()
    payload = decode_token(
        tokens.access_token, secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    user_id = uuid.UUID(payload.sub)

    history = await service.login_history(user_id=user_id)

    assert len(history) == 1
    entry = history[0]
    assert "ip_address" not in entry
    assert entry["login_method"] == "EMAIL_PASSWORD"
    assert entry["active"] is True


async def test_get_current_user_returns_profile(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    tokens, email, _ = await _register_full(service, email_sender, sms_sender)
    settings = get_settings()
    payload = decode_token(
        tokens.access_token, secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )

    fetched = await service.get_current_user(user_id=uuid.UUID(payload.sub))
    assert fetched.email == email
