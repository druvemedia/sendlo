"""Milestone 10: `AuthService` publishes `CapabilityChangedEvent` whenever
any of the three facts it represents changes. These tests wire a real
`FakeEventPublisher` (unlike `test_auth_service.py`'s `event_publisher=None`)
to assert the event's contents at every one of the 8 call sites, against
the real (migrated) `auth` schema and real Redis (OTP + registration
sessions). Email/SMS/Google are faked — no real network calls.
"""

import uuid

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.repositories.login_attempt_repository import LoginAttemptRepository
from app.repositories.session_repository import SessionRepository
from app.repositories.user_repository import UserRepository
from app.services.auth_service import AuthService
from app.services.google_oauth_client import GoogleProfile
from app.services.otp_service import OtpService
from app.services.registration_session import RegistrationSessionStore
from sendlo_shared.event_bus import BaseEvent, CapabilityChangedEvent
from sendlo_shared.redis import RedisClient
from sendlo_shared.security.jwt import decode_token

from tests.fake_avatar_service import FakeAvatarService
from tests.fake_google_oauth_client import FakeGoogleOAuthClient
from tests.redis_test_utils import isolated_redis_url

pytestmark = pytest.mark.asyncio

REDIS_URL = isolated_redis_url()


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


class FakeEventPublisher:
    def __init__(self) -> None:
        self.published: list[BaseEvent] = []

    async def publish(self, event: BaseEvent) -> None:
        self.published.append(event)

    def capability_events(self) -> list[CapabilityChangedEvent]:
        return [e for e in self.published if isinstance(e, CapabilityChangedEvent)]

    def last_capability_event(self) -> CapabilityChangedEvent:
        events = self.capability_events()
        assert events, "no CapabilityChangedEvent was published"
        return events[-1]


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(REDIS_URL)
    await client.client.flushdb()
    yield client
    await client.close()


def _unique_email() -> str:
    return f"test-{uuid.uuid4().hex[:10]}@example.com"


def _unique_phone() -> str:
    # 10^8-wide, disjoint from fixed +1415555xxxx numbers: API tests commit
    # their users, so a 10k-wide range collided across tests (~9% per run).
    return f"+9198{uuid.uuid4().int % 10**8:08d}"


def _make_service(db_session, redis_client, *, google_client=None):
    email_sender = FakeEmailSender()
    sms_sender = FakeSmsSender()
    events = FakeEventPublisher()
    settings = get_settings()
    otp_service = OtpService(redis_client, settings, email_sender=email_sender, sms_sender=sms_sender)
    registration_sessions = RegistrationSessionStore(redis_client, settings)
    service = AuthService(
        settings=settings,
        user_repo=UserRepository(db_session),
        session_repo=SessionRepository(db_session),
        login_attempt_repo=LoginAttemptRepository(db_session),
        otp_service=otp_service,
        registration_sessions=registration_sessions,
        email_sender=email_sender,
        google_oauth_client=google_client or FakeGoogleOAuthClient(),
        avatar_service=FakeAvatarService(),
        redis_client=redis_client,
        event_publisher=events,
    )
    return service, email_sender, sms_sender, events


async def _register_full(service, email_sender, sms_sender, *, password="correcthorse123"):
    email, phone = _unique_email(), _unique_phone()
    registration_id = await service.register_start(name="Ada", email=email)
    code = email_sender.otp_emails[-1]["code"]
    await service.register_verify_otp(registration_id=registration_id, channel="email", code=code)

    await service.register_add_identifier(registration_id=registration_id, phone=phone)
    phone_code = sms_sender.otp_sms[-1]["code"]
    await service.register_verify_otp(registration_id=registration_id, channel="phone", code=phone_code)

    tokens = await service.register_set_password(registration_id=registration_id, password=password)
    return tokens, email, phone


def _user_id_from_token(tokens) -> uuid.UUID:
    settings = get_settings()
    payload = decode_token(
        tokens.access_token,
        secret_key=settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
    )
    return uuid.UUID(payload.sub)


async def test_register_set_password_publishes_fully_satisfied_event(db_session, redis_client):
    service, email_sender, sms_sender, events = _make_service(db_session, redis_client)

    tokens, _, _ = await _register_full(service, email_sender, sms_sender)

    event = events.last_capability_event()
    assert event.user_id == str(_user_id_from_token(tokens))
    assert event.email_verified is True
    assert event.phone_verified is True
    assert event.has_credential is True


async def test_login_republishes_capability_event(db_session, redis_client):
    service, email_sender, sms_sender, events = _make_service(db_session, redis_client)
    _, email, _ = await _register_full(service, email_sender, sms_sender)
    events.published.clear()

    await service.login(identifier=email, password="correcthorse123")

    assert len(events.capability_events()) == 1


async def test_google_only_account_has_phone_unverified_but_has_credential_via_google(db_session, redis_client):
    """`has_credential` is `password_hash is not None OR google_id is not
    None` — a freshly-created Google account has no password, but is
    already credentialed via `google_id`. `phone_verified` is the one that
    stays `False` (Google never supplies a phone).
    """
    profile = GoogleProfile(sub=f"g-{uuid.uuid4().hex[:8]}", email=_unique_email(), email_verified=True, name="Ada")
    service, _, _, events = _make_service(db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=profile))

    await service.login_with_google(code="auth-code")

    event = events.last_capability_event()
    assert event.email_verified is True
    assert event.phone_verified is False
    assert event.has_credential is True


async def test_google_only_account_verifying_phone_flips_event(db_session, redis_client):
    """This is the mechanism by which a Google user satisfies
    `PHONE_NOT_VERIFIED` per Milestone 10's ruling.
    """
    profile = GoogleProfile(sub=f"g-{uuid.uuid4().hex[:8]}", email=_unique_email(), email_verified=True, name="Ada")
    service, _, sms_sender, events = _make_service(
        db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=profile)
    )
    tokens = await service.login_with_google(code="auth-code")
    user_id = _user_id_from_token(tokens)
    events.published.clear()

    new_phone = _unique_phone()
    await service.change_phone_start(user_id=user_id, new_phone=new_phone)
    code = sms_sender.otp_sms[-1]["code"]
    await service.change_phone_verify(user_id=user_id, code=code)

    event = events.last_capability_event()
    assert event.phone_verified is True


async def test_reset_password_on_google_only_account_publishes_event_with_credential_true(db_session, redis_client):
    """`reset_password` sets `password_hash` unconditionally, even if it was
    `None` before (the only path by which a Google-only account could ever
    get a password) — `has_credential` was already `True` via `google_id`
    either way, so this confirms the event still publishes correctly
    through that path, not a `False->True` flip (no reachable account state
    has `has_credential=False`: every account is created with either a
    password or a `google_id`, never neither).
    """
    profile = GoogleProfile(sub=f"g-{uuid.uuid4().hex[:8]}", email=_unique_email(), email_verified=True, name="Ada")
    service, email_sender, _, events = _make_service(
        db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=profile)
    )
    await service.login_with_google(code="auth-code")
    events.published.clear()

    await service.forgot_password(identifier=profile.email)
    code = email_sender.otp_emails[-1]["code"]
    await service.reset_password(identifier=profile.email, code=code, new_password="brandnewpassword123")

    event = events.last_capability_event()
    assert event.has_credential is True


async def test_unlink_google_publishes_capability_event(db_session, redis_client):
    profile = GoogleProfile(sub=f"g-{uuid.uuid4().hex[:8]}", email=_unique_email(), email_verified=True, name="Ada")
    service, _, _, events = _make_service(db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=profile))
    tokens = await service.login_with_google(code="auth-code")
    user_id = _user_id_from_token(tokens)
    await UserRepository(db_session).set_password(await service.get_current_user(user_id=user_id), password_hash="hash")
    events.published.clear()

    await service.unlink_google(user_id=user_id)

    assert len(events.capability_events()) == 1


async def test_change_password_publishes_capability_event(db_session, redis_client):
    service, email_sender, sms_sender, events = _make_service(db_session, redis_client)
    tokens, _, _ = await _register_full(service, email_sender, sms_sender, password="oldpassword123")
    user_id = _user_id_from_token(tokens)
    settings = get_settings()
    payload = decode_token(
        tokens.access_token, secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    events.published.clear()

    await service.change_password(
        user_id=user_id, current_password="oldpassword123", new_password="newpassword456",
        current_session_id=uuid.UUID(payload.sid),
    )

    assert len(events.capability_events()) == 1


async def test_change_email_verify_publishes_capability_event(db_session, redis_client):
    service, email_sender, sms_sender, events = _make_service(db_session, redis_client)
    tokens, _, _ = await _register_full(service, email_sender, sms_sender)
    user_id = _user_id_from_token(tokens)
    events.published.clear()

    new_email = _unique_email()
    await service.change_email_start(user_id=user_id, new_email=new_email)
    code = email_sender.otp_emails[-1]["code"]
    await service.change_email_verify(user_id=user_id, code=code)

    event = events.last_capability_event()
    assert event.email_verified is True
