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
from app.services.auth_service import AuthService
from app.services.google_oauth_client import GoogleProfile
from app.services.otp_service import OtpService
from app.services.registration_session import RegistrationSessionStore
from sendlo_shared.exceptions import (
    ConflictException,
    UnauthorizedException,
    ValidationException,
)
from sendlo_shared.redis import RedisClient
from sendlo_shared.security.jwt import decode_token

from tests.fake_avatar_service import FakeAvatarService
from tests.fake_google_oauth_client import FakeGoogleOAuthClient

pytestmark = pytest.mark.asyncio

# Same source as `test_auth_api.py`'s Redis fixture (`get_settings().redis_url`,
# from `.env`) rather than a hardcoded "localhost" — this file is normally
# run inside the auth-service container, where only the Docker-network
# hostname (`redis`, per `.env`) resolves, not `localhost`.
REDIS_URL = get_settings().redis_url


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
    # 10^8-wide, disjoint from fixed +1415555xxxx numbers: API tests commit
    # their users, so a 10k-wide range collided across tests (~9% per run).
    return f"+9198{uuid.uuid4().int % 10**8:08d}"


def _make_service(
    db_session,
    redis_client,
    *,
    google_client=None,
    avatar_service=None,
    settings: Settings | None = None,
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
        avatar_service=avatar_service or FakeAvatarService(),
        redis_client=redis_client,
        event_publisher=None,
    )
    return service, email_sender, sms_sender


async def _register_full(service, email_sender, sms_sender, *, name="Ada"):
    """Drives the full phone-then-email registration chain to a ready-made
    account, returning (tokens, email, phone).
    """
    email, phone = _unique_email(), _unique_phone()
    registration_id = await service.register_start(name=name, phone=phone)
    code = sms_sender.otp_sms[-1]["code"]
    next_step = await service.register_verify_otp(registration_id=registration_id, channel="phone", code=code)
    assert next_step == "add_missing_identifier"

    await service.register_add_identifier(registration_id=registration_id, email=email)
    email_code = email_sender.otp_emails[-1]["code"]
    next_step = await service.register_verify_otp(registration_id=registration_id, channel="email", code=email_code)
    assert next_step == "complete"

    tokens = await service.register_complete(registration_id=registration_id)
    return tokens, email, phone


async def _login(service, sms_sender, phone):
    """Request and verify a sign-in code, ignoring the resend cooldown."""
    await service._redis.delete(f"otp:cooldown:login_phone:{phone}")
    await service.login_request_otp(phone=phone)
    await service._otp.drain()
    return await service.login_verify_otp(phone=phone, code=sms_sender.otp_sms[-1]["code"])


def _claims(tokens):
    settings = get_settings()
    return decode_token(
        tokens.access_token, secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )


# ------------------------------------------------------------------
# Registration
# ------------------------------------------------------------------
async def test_full_registration_creates_no_user_until_final_step(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    users = UserRepository(db_session)
    email, phone = _unique_email(), _unique_phone()

    registration_id = await service.register_start(name="Ada", phone=phone)
    await service.register_verify_otp(
        registration_id=registration_id, channel="phone", code=sms_sender.otp_sms[-1]["code"]
    )
    await service.register_add_identifier(registration_id=registration_id, email=email)
    await service.register_verify_otp(
        registration_id=registration_id, channel="email", code=email_sender.otp_emails[-1]["code"]
    )
    assert await users.get_by_phone(phone) is None  # still nothing before the final step

    tokens = await service.register_complete(registration_id=registration_id)

    assert tokens.access_token and tokens.refresh_token
    user = await users.get_by_phone(phone)
    assert user.email == email
    assert user.password_hash is None
    assert user.email_verified_at is not None and user.phone_verified_at is not None


async def test_register_with_an_existing_phone_is_only_revealed_after_proving_it(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    _, _, phone = await _register_full(service, email_sender, sms_sender)
    await redis_client.delete(f"otp:cooldown:phone:{phone}")

    registration_id = await service.register_start(name="Eve", phone=phone)  # must not raise
    with pytest.raises(UnauthorizedException):
        await service.register_verify_otp(registration_id=registration_id, channel="phone", code="nope")
    with pytest.raises(ConflictException) as exc_info:
        await service.register_verify_otp(
            registration_id=registration_id, channel="phone", code=sms_sender.otp_sms[-1]["code"]
        )
    assert exc_info.value.errors[0]["code"] == "ACCOUNT_EXISTS"


async def test_register_with_an_existing_email_lets_the_user_choose_another(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    _, taken_email, _ = await _register_full(service, email_sender, sms_sender)
    await redis_client.delete(f"otp:cooldown:email:{taken_email}")

    registration_id = await service.register_start(name="Eve", phone=_unique_phone())
    await service.register_verify_otp(
        registration_id=registration_id, channel="phone", code=sms_sender.otp_sms[-1]["code"]
    )
    await service.register_add_identifier(registration_id=registration_id, email=taken_email)
    with pytest.raises(ConflictException):
        await service.register_verify_otp(
            registration_id=registration_id, channel="email", code=email_sender.otp_emails[-1]["code"]
        )
    with pytest.raises(ValidationException):
        await service.register_complete(registration_id=registration_id)

    await service.register_add_identifier(registration_id=registration_id, email=_unique_email())
    assert await service.register_verify_otp(
        registration_id=registration_id, channel="email", code=email_sender.otp_emails[-1]["code"]
    ) == "complete"


async def test_register_email_cannot_be_added_before_the_phone_is_verified(db_session, redis_client):
    service, email_sender, _ = _make_service(db_session, redis_client)
    registration_id = await service.register_start(name="Ada", phone=_unique_phone())

    with pytest.raises(ValidationException):
        await service.register_add_identifier(registration_id=registration_id, email=_unique_email())
    assert email_sender.otp_emails == []


async def test_register_complete_before_both_verified_raises(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    registration_id = await service.register_start(name="Ada", phone=_unique_phone())
    with pytest.raises(ValidationException):
        await service.register_complete(registration_id=registration_id)

    await service.register_verify_otp(
        registration_id=registration_id, channel="phone", code=sms_sender.otp_sms[-1]["code"]
    )
    await service.register_add_identifier(registration_id=registration_id, email=_unique_email())
    with pytest.raises(ValidationException):  # email entered but not verified
        await service.register_complete(registration_id=registration_id)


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


# ------------------------------------------------------------------
# Google account-linking security fix: auto-link by email requires
# Google's own verified-email claim.
# ------------------------------------------------------------------
async def test_google_unverified_email_never_links_to_an_existing_account(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    _, email, _ = await _register_full(service, email_sender, sms_sender)

    attacker = GoogleProfile(sub=f"g-attacker-{uuid.uuid4().hex[:8]}", email=email, email_verified=False, name="Eve")
    service_g, google_notices, _ = _make_service(
        db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=attacker)
    )

    with pytest.raises(UnauthorizedException) as exc_info:
        await service_g.login_with_google(code="auth-code")

    # Same generic message as every other credential failure.
    assert exc_info.value.message == "Invalid credentials"
    victim = await UserRepository(db_session).get_by_email(email)
    assert victim.google_id is None
    assert await UserRepository(db_session).get_by_google_id(attacker.sub) is None
    assert google_notices.security_notices == []


async def test_google_unverified_email_rejection_is_identical_for_suspended_accounts(db_session, redis_client):
    """No account-state signal: an unverified Google email matching a
    suspended account fails exactly like one matching an active account."""
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    _, email, _ = await _register_full(service, email_sender, sms_sender)
    user = await UserRepository(db_session).get_by_email(email)
    await _suspend(db_session, user.id)

    profile = GoogleProfile(sub=f"g-x-{uuid.uuid4().hex[:8]}", email=email, email_verified=False, name="Eve")
    service_g, _, _ = _make_service(db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=profile))

    with pytest.raises(UnauthorizedException) as exc_info:
        await service_g.login_with_google(code="auth-code")
    assert exc_info.value.message == "Invalid credentials"


async def test_google_verified_email_still_links_to_existing_account(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    _, email, _ = await _register_full(service, email_sender, sms_sender)

    profile = GoogleProfile(sub=f"g-ok-{uuid.uuid4().hex[:8]}", email=email, email_verified=True, name="Ada")
    service_g, notices, _ = _make_service(db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=profile))

    tokens = await service_g.login_with_google(code="auth-code")

    assert tokens.access_token
    linked = await UserRepository(db_session).get_by_email(email)
    assert linked.google_id == profile.sub
    assert notices.security_notices[-1]["message"] == "Your Google account was linked to your Sendlo account."


async def test_already_linked_google_subject_logs_in_regardless_of_email_verified(db_session, redis_client):
    """The fix only gates *linking by email*. An identity that is already
    linked is resolved by its Google subject and must keep working."""
    sub = f"g-linked-{uuid.uuid4().hex[:8]}"
    first = GoogleProfile(sub=sub, email=_unique_email(), email_verified=True, name="Ada")
    service, _, _ = _make_service(db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=first))
    await service.login_with_google(code="first")

    later = GoogleProfile(sub=sub, email=first.email, email_verified=False, name="Ada")
    service_later, _, _ = _make_service(db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=later))

    tokens = await service_later.login_with_google(code="second")
    assert tokens.access_token


async def test_google_new_registration_with_unverified_email_is_unchanged(db_session, redis_client):
    """Documented behavior preserved: no matching account -> a new account
    is created, with `email_verified` taken from Google (here: false)."""
    profile = GoogleProfile(sub=f"g-unv-{uuid.uuid4().hex[:8]}", email=_unique_email(), email_verified=False, name="Ada")
    service, _, _ = _make_service(db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=profile))

    tokens = await service.login_with_google(code="auth-code")

    assert tokens.access_token
    user = await UserRepository(db_session).get_by_google_id(profile.sub)
    assert user.email_verified_at is None


class _RacingUserRepository(UserRepository):
    """Simulates losing a first-login race: the first `get_by_google_id`
    misses (as it would for both concurrent requests), but by insert time
    the other request's row already exists."""

    def __init__(self, session) -> None:
        super().__init__(session)
        self._google_misses = 1
        self._email_misses = 0

    async def get_by_google_id(self, google_id, *, include_deleted=False):
        if self._google_misses:
            self._google_misses -= 1
            return None
        return await super().get_by_google_id(google_id, include_deleted=include_deleted)

    async def get_by_email(self, email, *, include_deleted=False):
        if self._email_misses:
            self._email_misses -= 1
            return None
        return await super().get_by_email(email, include_deleted=include_deleted)


async def test_concurrent_first_google_login_resolves_to_the_winner_not_a_500(db_session, redis_client):
    sub = f"g-race-{uuid.uuid4().hex[:8]}"
    email = _unique_email()
    winner = await UserRepository(db_session).create_verified_user(
        name="Ada", email=email, google_id=sub, email_verified=True
    )

    profile = GoogleProfile(sub=sub, email=_unique_email(), email_verified=True, name="Ada")
    service, _, _ = _make_service(db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=profile))
    service._users = _RacingUserRepository(db_session)

    tokens = await service.login_with_google(code="auth-code")

    payload = decode_token(
        tokens.access_token,
        secret_key=get_settings().jwt_secret_key,
        algorithm=get_settings().jwt_algorithm,
        issuer=get_settings().jwt_issuer,
        audience=get_settings().jwt_audience,
    )
    assert payload.sub == str(winner.id)
    # The outer transaction is still usable after the savepoint rollback.
    assert await UserRepository(db_session).get_by_google_id(sub) is not None


async def test_concurrent_first_google_login_email_collision_is_a_clean_conflict(db_session, redis_client):
    email = _unique_email()
    await UserRepository(db_session).create_verified_user(name="Other", email=email, email_verified=True)

    profile = GoogleProfile(sub=f"g-race2-{uuid.uuid4().hex[:8]}", email=email, email_verified=True, name="Ada")
    service, _, _ = _make_service(db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=profile))
    racing = _RacingUserRepository(db_session)
    racing._google_misses = 2
    racing._email_misses = 1
    service._users = racing

    with pytest.raises(ConflictException):
        await service.login_with_google(code="auth-code")


@pytest.mark.parametrize("redirect_uri", [None, "", "https://app.example/cb"], ids=["omitted", "empty", "explicit"])
async def test_login_with_google_passes_redirect_uri_through_unchanged(db_session, redis_client, redirect_uri):
    """The service must not normalise `""` to `None` (or vice versa): the
    distinction decides whether the OAuth client falls back to the
    configured web redirect URI."""
    profile = GoogleProfile(sub=f"g-ru-{uuid.uuid4().hex[:8]}", email=_unique_email(), email_verified=True, name="Ada")
    fake_google = FakeGoogleOAuthClient(profile=profile)
    service, _, _ = _make_service(db_session, redis_client, google_client=fake_google)

    await service.login_with_google(code="auth-code", redirect_uri=redirect_uri)

    assert fake_google.exchange_calls[-1]["redirect_uri"] == redirect_uri


async def test_login_with_google_forwards_code_verifier_for_pkce(db_session, redis_client):
    """Mobile PKCE: the service must pass code_verifier straight through
    to the OAuth client untouched, and not require it (web omits it)."""
    profile = GoogleProfile(sub="g-pkce", email=_unique_email(), email_verified=True, name="Ada")
    fake_google = FakeGoogleOAuthClient(profile=profile)
    service, _, _ = _make_service(db_session, redis_client, google_client=fake_google)

    await service.login_with_google(code="auth-code", code_verifier="pkce-verifier-xyz")

    assert fake_google.exchange_calls[-1]["code_verifier"] == "pkce-verifier-xyz"


async def test_login_with_google_omits_code_verifier_for_web(db_session, redis_client):
    profile = GoogleProfile(sub="g-web", email=_unique_email(), email_verified=True, name="Ada")
    fake_google = FakeGoogleOAuthClient(profile=profile)
    service, _, _ = _make_service(db_session, redis_client, google_client=fake_google)

    await service.login_with_google(code="auth-code")

    assert fake_google.exchange_calls[-1]["code_verifier"] is None


async def test_unlink_google_rejects_without_a_verified_phone(db_session, redis_client):
    """A leftover password is not a way to sign in, so it must not count."""
    profile = GoogleProfile(sub="g-nophone", email=_unique_email(), email_verified=True, name="Ada")
    service, _, _ = _make_service(db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=profile))
    await service.login_with_google(code="auth-code")
    user = await UserRepository(db_session).get_by_google_id("g-nophone")
    user.password_hash = "leftover"

    with pytest.raises(ValidationException):
        await service.unlink_google(user_id=user.id)


async def test_unlink_google_succeeds_with_a_verified_phone(db_session, redis_client):
    profile = GoogleProfile(sub="g-ok", email=_unique_email(), email_verified=True, name="Ada")
    service, _, _ = _make_service(db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=profile))
    await service.login_with_google(code="auth-code")
    users = UserRepository(db_session)
    user = await users.get_by_google_id("g-ok")
    await users.update_phone(user, new_phone=_unique_phone())

    await service.unlink_google(user_id=user.id)

    assert user.google_id is None


# ------------------------------------------------------------------
# Email / phone change
# ------------------------------------------------------------------
async def test_change_email_notifies_old_address(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    tokens, old_email, _ = await _register_full(service, email_sender, sms_sender)
    claims = _claims(tokens)
    user_id = uuid.UUID(claims.sub)
    new_email = _unique_email()

    await service.change_email_start(user_id=user_id, session_id=uuid.UUID(claims.sid), new_email=new_email)
    code = email_sender.otp_emails[-1]["code"]
    await service.change_email_verify(user_id=user_id, code=code)

    user = await UserRepository(db_session).get_by_id(user_id)
    assert user.email == new_email
    assert any(n["to"] == old_email for n in email_sender.security_notices)


async def test_change_phone_replaces_the_credential_and_signs_other_devices_out(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    tokens, _, old_phone = await _register_full(service, email_sender, sms_sender)
    other = await _login(service, sms_sender, old_phone)
    claims = _claims(tokens)
    user_id, session_id = uuid.UUID(claims.sub), uuid.UUID(claims.sid)
    new_phone = _unique_phone()

    await service.change_phone_start(user_id=user_id, session_id=session_id, new_phone=new_phone)
    await service.change_phone_verify(
        user_id=user_id, session_id=session_id, code=sms_sender.otp_sms[-1]["code"]
    )

    assert (await service.refresh(raw_refresh_token=tokens.refresh_token)).access_token
    with pytest.raises(UnauthorizedException):
        await service.refresh(raw_refresh_token=other.refresh_token)
    assert (await _login(service, sms_sender, new_phone)).access_token

    # The old number no longer gets a code.
    sent = len(sms_sender.otp_sms)
    await redis_client.delete(f"otp:cooldown:login_phone:{old_phone}")
    await service.login_request_otp(phone=old_phone)
    await service._otp.drain()
    assert len(sms_sender.otp_sms) == sent


async def test_change_to_a_taken_phone_is_only_revealed_after_proving_it(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    _, _, taken = await _register_full(service, email_sender, sms_sender)
    tokens, _, own = await _register_full(service, email_sender, sms_sender)
    claims = _claims(tokens)
    user_id, session_id = uuid.UUID(claims.sub), uuid.UUID(claims.sid)

    await service.change_phone_start(user_id=user_id, session_id=session_id, new_phone=taken)  # must not raise
    with pytest.raises(ConflictException) as exc_info:
        await service.change_phone_verify(
            user_id=user_id, session_id=session_id, code=sms_sender.otp_sms[-1]["code"]
        )
    assert exc_info.value.errors[0]["code"] == "IDENTIFIER_IN_USE"
    assert (await UserRepository(db_session).get_by_id(user_id)).phone == own


# ------------------------------------------------------------------
# Sessions / login history
# ------------------------------------------------------------------
async def test_list_sessions_and_revoke_all(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    tokens, _, phone = await _register_full(service, email_sender, sms_sender)
    user_id = uuid.UUID(_claims(tokens).sub)
    await _login(service, sms_sender, phone)

    sessions = await service.list_sessions(user_id=user_id)
    assert len(sessions) == 2

    await service.revoke_all_sessions(user_id=user_id)
    with pytest.raises(UnauthorizedException):
        await service.refresh(raw_refresh_token=tokens.refresh_token)


async def test_revoke_all_sessions_notification_failure_logs_user_id_not_email(db_session, redis_client, caplog):
    """Phase 0C Stage 3, item 1: `_notify_best_effort`'s failure log must
    carry the stable `user_id` (already available at every call site)
    instead of the recipient's email address."""
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    tokens, email, _ = await _register_full(service, email_sender, sms_sender)
    settings = get_settings()
    payload = decode_token(
        tokens.access_token, secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    user_id = uuid.UUID(payload.sub)

    async def _failing_send_security_notice(*, to, message):
        raise RuntimeError("simulated SMTP outage")

    email_sender.send_security_notice = _failing_send_security_notice

    with caplog.at_level("WARNING", logger="auth-service.auth"):
        await service.revoke_all_sessions(user_id=user_id)

    records = [r for r in caplog.records if r.getMessage() == "auth.security_notice_failed"]
    assert len(records) == 1
    record = records[0]
    assert email not in str(record.__dict__)
    assert record.notify_user_id == str(user_id)
    assert record.error_type == "RuntimeError"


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
    assert entry["login_method"] == "PHONE_OTP"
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


# ----------------------------------------------------------------------
# Profile Management (name + avatar)
# ----------------------------------------------------------------------


def _user_id(tokens) -> uuid.UUID:
    settings = get_settings()
    payload = decode_token(
        tokens.access_token, secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    return uuid.UUID(payload.sub)


async def test_update_profile_name_trims_and_persists(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    tokens, _, _ = await _register_full(service, email_sender, sms_sender)
    user_id = _user_id(tokens)

    updated = await service.update_profile_name(user_id=user_id, name="  Ada Updated  ")

    assert updated.name == "Ada Updated"
    fetched = await service.get_current_user(user_id=user_id)
    assert fetched.name == "Ada Updated"


async def test_update_profile_name_rejects_empty_after_trim(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    tokens, _, _ = await _register_full(service, email_sender, sms_sender)
    user_id = _user_id(tokens)

    with pytest.raises(ValidationException):
        await service.update_profile_name(user_id=user_id, name="   ")


async def test_upload_avatar_sets_source_uploaded(db_session, redis_client):
    avatar_service = FakeAvatarService()
    service, email_sender, sms_sender = _make_service(db_session, redis_client, avatar_service=avatar_service)
    tokens, _, _ = await _register_full(service, email_sender, sms_sender)
    user_id = _user_id(tokens)

    updated = await service.upload_avatar(user_id=user_id, raw_bytes=b"fake-bytes")

    assert updated.avatar_url is not None
    assert updated.avatar_source.value == "UPLOADED"
    assert len(avatar_service.store_calls) == 1
    assert avatar_service.store_calls[0]["raw_bytes"] == b"fake-bytes"


async def test_upload_avatar_deletes_previous_object(db_session, redis_client):
    avatar_service = FakeAvatarService()
    service, email_sender, sms_sender = _make_service(db_session, redis_client, avatar_service=avatar_service)
    tokens, _, _ = await _register_full(service, email_sender, sms_sender)
    user_id = _user_id(tokens)

    first = await service.upload_avatar(user_id=user_id, raw_bytes=b"first")
    # `first` and the second call's return value are the same mutated ORM
    # object (session identity map) — snapshot the URL as a plain string
    # before it gets overwritten in place.
    first_url = first.avatar_url
    await service.upload_avatar(user_id=user_id, raw_bytes=b"second")

    assert avatar_service.delete_calls[-1] == first_url


async def test_upload_avatar_propagates_validation_failure(db_session, redis_client):
    """A bad upload is a real, user-actionable error — unlike the Google
    sync path, this must raise, not be swallowed."""
    avatar_service = FakeAvatarService(fail_store=True)
    service, email_sender, sms_sender = _make_service(db_session, redis_client, avatar_service=avatar_service)
    tokens, _, _ = await _register_full(service, email_sender, sms_sender)
    user_id = _user_id(tokens)

    with pytest.raises(RuntimeError):
        await service.upload_avatar(user_id=user_id, raw_bytes=b"bad")


async def test_remove_avatar_clears_url_and_source(db_session, redis_client):
    avatar_service = FakeAvatarService()
    service, email_sender, sms_sender = _make_service(db_session, redis_client, avatar_service=avatar_service)
    tokens, _, _ = await _register_full(service, email_sender, sms_sender)
    user_id = _user_id(tokens)
    uploaded = await service.upload_avatar(user_id=user_id, raw_bytes=b"first")
    uploaded_url = uploaded.avatar_url  # snapshot before remove_avatar mutates the same object in place

    updated = await service.remove_avatar(user_id=user_id)

    assert updated.avatar_url is None
    assert updated.avatar_source is None
    assert avatar_service.delete_calls[-1] == uploaded_url


# ----------------------------------------------------------------------
# Google login avatar sync
# ----------------------------------------------------------------------


async def test_google_login_syncs_avatar_for_new_user(db_session, redis_client):
    avatar_service = FakeAvatarService()
    profile = GoogleProfile(
        sub=f"g-{uuid.uuid4().hex[:8]}", email=_unique_email(), email_verified=True,
        name="Ada", picture="https://lh3.googleusercontent.com/a/photo.jpg",
    )
    google_client = FakeGoogleOAuthClient(profile=profile)
    service, _, _ = _make_service(db_session, redis_client, google_client=google_client, avatar_service=avatar_service)

    tokens = await service.login_with_google(code="auth-code")
    user_id = _user_id(tokens)

    assert avatar_service.fetch_calls == [profile.picture]
    fetched = await service.get_current_user(user_id=user_id)
    assert fetched.avatar_url is not None
    assert fetched.avatar_source.value == "GOOGLE"


async def test_google_login_skips_sync_without_picture_claim(db_session, redis_client):
    avatar_service = FakeAvatarService()
    profile = GoogleProfile(
        sub=f"g-{uuid.uuid4().hex[:8]}", email=_unique_email(), email_verified=True, name="Ada", picture=None
    )
    google_client = FakeGoogleOAuthClient(profile=profile)
    service, _, _ = _make_service(db_session, redis_client, google_client=google_client, avatar_service=avatar_service)

    await service.login_with_google(code="auth-code")

    assert avatar_service.fetch_calls == []


async def test_google_login_never_overwrites_an_uploaded_avatar(db_session, redis_client):
    """The core safety guarantee: a creator's own uploaded picture is a
    one-way door a later Google login can never silently reopen."""
    avatar_service = FakeAvatarService()
    profile = GoogleProfile(
        sub=f"g-{uuid.uuid4().hex[:8]}", email=_unique_email(), email_verified=True,
        name="Ada", picture="https://lh3.googleusercontent.com/a/photo.jpg",
    )
    google_client = FakeGoogleOAuthClient(profile=profile)
    service, _, _ = _make_service(db_session, redis_client, google_client=google_client, avatar_service=avatar_service)

    tokens = await service.login_with_google(code="auth-code")
    user_id = _user_id(tokens)
    uploaded = await service.upload_avatar(user_id=user_id, raw_bytes=b"my-own-photo")
    uploaded_url = uploaded.avatar_url  # snapshot before the second login could (but shouldn't) mutate it
    avatar_service.fetch_calls.clear()

    await service.login_with_google(code="auth-code-again")

    assert avatar_service.fetch_calls == []  # never even attempted
    fetched = await service.get_current_user(user_id=user_id)
    assert fetched.avatar_url == uploaded_url
    assert fetched.avatar_source.value == "UPLOADED"


async def test_google_login_avatar_sync_failure_does_not_fail_login(db_session, redis_client):
    avatar_service = FakeAvatarService(fail_fetch=True)
    profile = GoogleProfile(
        sub=f"g-{uuid.uuid4().hex[:8]}", email=_unique_email(), email_verified=True,
        name="Ada", picture="https://lh3.googleusercontent.com/a/photo.jpg",
    )
    google_client = FakeGoogleOAuthClient(profile=profile)
    service, _, _ = _make_service(db_session, redis_client, google_client=google_client, avatar_service=avatar_service)

    tokens = await service.login_with_google(code="auth-code")  # must not raise

    user_id = _user_id(tokens)
    fetched = await service.get_current_user(user_id=user_id)
    assert fetched.avatar_url is None


# ------------------------------------------------------------------
# Admin Control Plane project: lifecycle-state regression coverage across
# every authentication path (§7 of the approved plan). `AdminUserService`
# itself is covered in `test_admin_user_service.py`; these tests verify
# that `AuthService`'s own entry points respect the state it sets.
# ------------------------------------------------------------------
async def _suspend(db_session, user_id) -> None:
    from app.services.admin_user_service import AdminUserService

    admin_service = AdminUserService(
        user_repo=UserRepository(db_session), session_repo=SessionRepository(db_session), event_publisher=None
    )
    await admin_service.set_active(user_id=user_id, is_active=False, reason="test")


async def _delete(db_session, user_id) -> None:
    from app.services.admin_user_service import AdminUserService

    admin_service = AdminUserService(
        user_repo=UserRepository(db_session), session_repo=SessionRepository(db_session), event_publisher=None
    )
    await admin_service.soft_delete(user_id=user_id, reason="test")


@pytest.mark.parametrize("block", ["suspend", "delete"])
async def test_phone_login_rejected_even_with_a_code_sent_before_the_block(db_session, redis_client, block):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    _, _, phone = await _register_full(service, email_sender, sms_sender)
    user = await UserRepository(db_session).get_by_phone(phone)
    await service.login_request_otp(phone=phone)
    await service._otp.drain()
    code = sms_sender.otp_sms[-1]["code"]

    await (_suspend if block == "suspend" else _delete)(db_session, user.id)

    with pytest.raises(UnauthorizedException) as exc_info:
        await service.login_verify_otp(phone=phone, code=code)
    assert exc_info.value.message == "Invalid credentials"


async def test_refresh_rejected_after_suspension_even_with_a_still_valid_token(db_session, redis_client):
    """The refresh token itself is cryptographically valid and unexpired —
    only the account's `is_active` flag changed. `AuthService.refresh`
    must still reject it (it already checked this before the Admin Control
    Plane project; this pins that suspending doesn't silently bypass it)."""
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    tokens, email, _ = await _register_full(service, email_sender, sms_sender)
    user = await UserRepository(db_session).get_by_email(email)

    await _suspend(db_session, user.id)

    with pytest.raises(UnauthorizedException):
        await service.refresh(raw_refresh_token=tokens.refresh_token)


async def test_refresh_rejected_after_soft_delete_even_with_a_still_valid_token(db_session, redis_client):
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    tokens, email, _ = await _register_full(service, email_sender, sms_sender)
    user = await UserRepository(db_session).get_by_email(email)

    await _delete(db_session, user.id)

    with pytest.raises(UnauthorizedException):
        await service.refresh(raw_refresh_token=tokens.refresh_token)


async def test_suspending_a_user_revokes_the_refresh_token_directly_too(db_session, redis_client):
    """Belt-and-suspenders on top of the `is_active` check above: the
    session itself is revoked at suspend time, so even a bug in the
    `is_active` check would still be caught by `revoked_at`."""
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    tokens, email, _ = await _register_full(service, email_sender, sms_sender)
    user = await UserRepository(db_session).get_by_email(email)

    await _suspend(db_session, user.id)

    active_sessions = await SessionRepository(db_session).list_active_for_user(user.id)
    assert active_sessions == []


async def test_google_login_rejected_for_suspended_linked_account(db_session, redis_client):
    profile = GoogleProfile(sub=f"g-susp-{uuid.uuid4().hex[:8]}", email=_unique_email(), email_verified=True, name="Ada")
    service, _, _ = _make_service(db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=profile))
    await service.login_with_google(code="first-code")
    user = await UserRepository(db_session).get_by_google_id(profile.sub)

    await _suspend(db_session, user.id)

    with pytest.raises(UnauthorizedException):
        await service.login_with_google(code="second-code")


async def test_google_login_rejected_for_deleted_linked_account(db_session, redis_client):
    profile = GoogleProfile(sub=f"g-del-{uuid.uuid4().hex[:8]}", email=_unique_email(), email_verified=True, name="Ada")
    service, _, _ = _make_service(db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=profile))
    await service.login_with_google(code="first-code")
    user = await UserRepository(db_session).get_by_google_id(profile.sub)

    await _delete(db_session, user.id)

    with pytest.raises(UnauthorizedException):
        await service.login_with_google(code="second-code")


async def test_google_login_rejected_when_the_matching_email_belongs_to_a_deleted_account(db_session, redis_client):
    """The bug this fix closes: without the `include_deleted=True` +
    status check, this would previously have fallen through to `else` and
    attempted `create_verified_user` with an email still held by the
    deleted row's unique index — an unhandled `IntegrityError`, not a
    clean 401. A brand-new Google identity (`profile.sub` never seen
    before) whose email matches a deleted account must be rejected, not
    silently create a duplicate or crash."""
    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    _, email, _ = await _register_full(service, email_sender, sms_sender)
    user = await UserRepository(db_session).get_by_email(email)
    await _delete(db_session, user.id)

    profile = GoogleProfile(sub=f"g-newsub-{uuid.uuid4().hex[:8]}", email=email, email_verified=True, name="Ada")
    service_g, _, _ = _make_service(db_session, redis_client, google_client=FakeGoogleOAuthClient(profile=profile))

    with pytest.raises(UnauthorizedException):
        await service_g.login_with_google(code="auth-code")


async def test_login_succeeds_again_after_restore(db_session, redis_client):
    from app.services.admin_user_service import AdminUserService

    service, email_sender, sms_sender = _make_service(db_session, redis_client)
    _, email, phone = await _register_full(service, email_sender, sms_sender)
    user = await UserRepository(db_session).get_by_email(email)
    await _suspend(db_session, user.id)

    admin_service = AdminUserService(
        user_repo=UserRepository(db_session), session_repo=SessionRepository(db_session), event_publisher=None
    )
    await admin_service.set_active(user_id=user.id, is_active=True)

    tokens = await _login(service, sms_sender, phone)
    assert tokens.access_token
