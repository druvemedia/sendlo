"""Service-layer tests for Sign in with Apple: `AuthService.login_with_apple`
/ `link_apple` / `unlink_apple`, `AdminUserService.hard_delete`'s Apple
token revocation, and the shared credential capability.

Real (migrated) `auth` schema and real Redis (replay protection), as in
`test_auth_service.py`. The `AppleIdentityClient` is the real one; only
Apple's HTTP endpoints are `respx`-mocked, with locally generated keys (see
`apple_test_utils.py`) — so nonce/replay/claim checks run for real here too.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
import respx
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.models.enums import IdentityProvider
from app.models.user import User
from app.repositories.login_attempt_repository import LoginAttemptRepository
from app.repositories.session_repository import SessionRepository
from app.repositories.user_identity_repository import UserIdentityRepository
from app.repositories.user_repository import UserRepository
from app.services.admin_user_service import AdminUserService
from app.services.apple_identity_client import (
    AppleIdentityClient,
    AppleProviderUnavailable,
    InvalidAppleCredential,
)
from app.services.auth_service import PLACEHOLDER_NAME, AuthService
from app.services.credentials import compute_has_credential, has_usable_credential
from app.services.otp_service import OtpService
from app.services.registration_session import RegistrationSessionStore
from sendlo_shared.exceptions import (
    ConflictException,
    ForbiddenException,
    NotFoundException,
    UnauthorizedException,
    ValidationException,
)
from sendlo_shared.redis import RedisClient
from sendlo_shared.security.jwt import TokenType, decode_token

from tests.apple_test_utils import (
    REVOKE_URL,
    TOKEN_URL,
    apple_settings,
    mock_apple,
    new_nonce,
    sign_identity_token,
    unique_sub,
)
from tests.fake_avatar_service import FakeAvatarService
from tests.fake_google_oauth_client import FakeGoogleOAuthClient
from tests.redis_test_utils import isolated_redis_url
from tests.test_auth_service import FakeEmailSender, FakeSmsSender

pytestmark = pytest.mark.asyncio


class RecordingPublisher:
    def __init__(self) -> None:
        self.published: list = []

    async def publish(self, event) -> None:
        self.published.append(event)

    def last_capability(self):
        return [e for e in self.published if e.event_name == "capability.changed"][-1]

    def names(self) -> list[str]:
        return [e.event_name for e in self.published]


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(isolated_redis_url())
    await client.client.flushdb()
    yield client
    await client.close()


def _unique_email() -> str:
    return f"apple-test-{uuid.uuid4().hex[:10]}@example.com"


def _make(db_session, redis_client, *, settings=None, apple_client=None):
    settings = settings or apple_settings()
    email_sender, sms_sender, events = FakeEmailSender(), FakeSmsSender(), RecordingPublisher()
    apple = apple_client or AppleIdentityClient(settings)
    service = AuthService(
        settings=settings,
        user_repo=UserRepository(db_session),
        session_repo=SessionRepository(db_session),
        login_attempt_repo=LoginAttemptRepository(db_session),
        otp_service=OtpService(redis_client, settings, email_sender=email_sender, sms_sender=sms_sender),
        registration_sessions=RegistrationSessionStore(redis_client, settings),
        email_sender=email_sender,
        google_oauth_client=FakeGoogleOAuthClient(),
        avatar_service=FakeAvatarService(),
        redis_client=redis_client,
        event_publisher=events,
        identity_repo=UserIdentityRepository(db_session),
        apple_client=apple,
    )
    return service, email_sender, events


def _decode(token: str):
    s = get_settings()
    return decode_token(token, secret_key=s.jwt_secret_key, algorithm=s.jwt_algorithm,
                        issuer=s.jwt_issuer, audience=s.jwt_audience)


async def _apple_login(service, *, sub, email="__unique__", full_name=None, **token_claims):
    nonce = new_nonce()
    if email == "__unique__":
        email = _unique_email()
    token = sign_identity_token(sub=sub, raw_nonce=nonce, email=email, **token_claims)
    given, family = full_name or (None, None)
    return await service.login_with_apple(
        identity_token=token, authorization_code="auth-code", raw_nonce=nonce,
        given_name=given, family_name=family,
    )


# ------------------------------------------------------------------
# Sign-in: new and returning users
# ------------------------------------------------------------------
@respx.mock
async def test_new_apple_user_gets_account_identity_and_standard_session(db_session, redis_client):
    sub = unique_sub()
    routes = mock_apple(respx.mock, sub=sub, refresh_token="rt-new")
    service, _, events = _make(db_session, redis_client)
    email = _unique_email()

    tokens = await _apple_login(service, sub=sub, email=email, full_name=("Ada", "Lovelace"))

    access, refresh = _decode(tokens.access_token), _decode(tokens.refresh_token)
    assert access.type == TokenType.ACCESS and refresh.type == TokenType.REFRESH
    assert access.sid == refresh.sid
    user = await UserRepository(db_session).get_by_id(uuid.UUID(access.sub))
    assert user.email == email and user.name == "Ada Lovelace"
    assert user.password_hash is None and user.google_id is None and user.phone is None
    assert user.email_verified_at is not None and user.phone_verified_at is None

    identity = await UserIdentityRepository(db_session).get_for_user(user_id=user.id, provider=IdentityProvider.APPLE)
    assert identity.provider_subject == sub
    assert identity.provider_refresh_token == "rt-new"  # decrypted transparently

    session = await SessionRepository(db_session).get_by_id(uuid.UUID(access.sid))
    assert session.login_method == "APPLE"
    assert routes["token"].call_count == 1
    assert "user.registered" in events.names()
    logged_in = [e for e in events.published if e.event_name == "user.logged_in"][-1]
    assert logged_in.auth_method == "APPLE"


@respx.mock
async def test_refresh_token_is_encrypted_at_rest(db_session, redis_client):
    sub = unique_sub()
    mock_apple(respx.mock, sub=sub, refresh_token="rt-plaintext-marker")
    service, _, _ = _make(db_session, redis_client)
    await _apple_login(service, sub=sub)

    raw = (await db_session.execute(
        text(
            "select provider_refresh_token from auth.user_identities where provider_subject = :s"
        ), {"s": sub},
    )).scalar_one()
    assert "rt-plaintext-marker" not in raw


@respx.mock
async def test_returning_user_resolves_by_subject_without_email_or_name(db_session, redis_client):
    sub = unique_sub()
    routes = mock_apple(respx.mock, sub=sub)
    service, _, _ = _make(db_session, redis_client)
    first = await _apple_login(service, sub=sub, full_name=("Ada", None))

    second = await _apple_login(service, sub=sub, email=None, full_name=("Mallory", "Renamed"))

    assert _decode(first.access_token).sub == _decode(second.access_token).sub
    user = await UserRepository(db_session).get_by_id(uuid.UUID(_decode(second.access_token).sub))
    assert user.name == "Ada"  # returning sign-in never overwrites the profile
    assert routes["token"].call_count == 1  # code exchanged only at sign-up


@respx.mock
async def test_returning_user_with_different_email_is_still_the_same_account(db_session, redis_client):
    sub = unique_sub()
    mock_apple(respx.mock, sub=sub)
    service, _, _ = _make(db_session, redis_client)
    first = await _apple_login(service, sub=sub)

    second = await _apple_login(service, sub=sub, email=_unique_email())

    assert _decode(first.access_token).sub == _decode(second.access_token).sub


@respx.mock
async def test_new_user_without_email_gets_actionable_error(db_session, redis_client):
    sub = unique_sub()
    routes = mock_apple(respx.mock, sub=sub)
    service, _, _ = _make(db_session, redis_client)

    with pytest.raises(ValidationException) as exc_info:
        await _apple_login(service, sub=sub, email=None)

    assert exc_info.value.errors[0]["code"] == "APPLE_EMAIL_REQUIRED"
    assert routes["token"].call_count == 0
    assert await UserIdentityRepository(db_session).get_by_subject(
        provider=IdentityProvider.APPLE, provider_subject=sub) is None


@respx.mock
async def test_new_user_with_unverified_email_is_refused(db_session, redis_client):
    sub = unique_sub()
    mock_apple(respx.mock, sub=sub)
    service, _, _ = _make(db_session, redis_client)

    with pytest.raises(ValidationException) as exc_info:
        await _apple_login(service, sub=sub, email_verified="false")
    assert exc_info.value.errors[0]["code"] == "APPLE_EMAIL_REQUIRED"


@respx.mock
async def test_private_relay_email_creates_a_normal_account(db_session, redis_client):
    sub = unique_sub()
    mock_apple(respx.mock, sub=sub)
    service, _, _ = _make(db_session, redis_client)
    relay = f"{uuid.uuid4().hex[:10]}@privaterelay.appleid.com"

    tokens = await _apple_login(service, sub=sub, email=relay, is_private_email="true")

    user = await UserRepository(db_session).get_by_id(uuid.UUID(_decode(tokens.access_token).sub))
    assert user.email == relay
    identity = await UserIdentityRepository(db_session).get_for_user(user_id=user.id, provider=IdentityProvider.APPLE)
    assert identity.is_private_email is True
    assert user.name == PLACEHOLDER_NAME  # a relay address has a random local part


@respx.mock
async def test_matching_email_never_auto_merges(db_session, redis_client):
    existing = await UserRepository(db_session).create_verified_user(
        name="Existing", email=_unique_email()
    )
    sub = unique_sub()
    routes = mock_apple(respx.mock, sub=sub)
    service, notices, _ = _make(db_session, redis_client)

    with pytest.raises(ConflictException) as exc_info:
        await _apple_login(service, sub=sub, email=existing.email.upper())

    assert exc_info.value.errors[0]["code"] == "ACCOUNT_LINK_REQUIRED"
    assert routes["token"].call_count == 0
    assert await UserIdentityRepository(db_session).list_for_user(existing.id) == []
    assert notices.security_notices == []


@respx.mock
@pytest.mark.parametrize("state", ["suspended", "deleted"])
async def test_matching_email_of_inactive_account_fails_generically(db_session, redis_client, state):
    users = UserRepository(db_session)
    existing = await users.create_verified_user(name="X", email=_unique_email())
    if state == "suspended":
        await users.set_active(existing, is_active=False)
    else:
        await users.soft_delete(existing)
    sub = unique_sub()
    mock_apple(respx.mock, sub=sub)
    service, _, _ = _make(db_session, redis_client)

    with pytest.raises(UnauthorizedException) as exc_info:
        await _apple_login(service, sub=sub, email=existing.email)
    assert exc_info.value.message == "Invalid credentials"


@respx.mock
@pytest.mark.parametrize("state", ["suspended", "deleted"])
async def test_linked_apple_identity_of_inactive_account_is_rejected(db_session, redis_client, state):
    sub = unique_sub()
    mock_apple(respx.mock, sub=sub)
    service, _, _ = _make(db_session, redis_client)
    tokens = await _apple_login(service, sub=sub)
    user = await UserRepository(db_session).get_by_id(uuid.UUID(_decode(tokens.access_token).sub))
    admin = AdminUserService(user_repo=UserRepository(db_session), session_repo=SessionRepository(db_session))
    if state == "suspended":
        await admin.set_active(user_id=user.id, is_active=False)
    else:
        await admin.soft_delete(user_id=user.id, reason="test")

    with pytest.raises(UnauthorizedException) as exc_info:
        await _apple_login(service, sub=sub, email=None)
    assert exc_info.value.message == "Invalid credentials"


# ------------------------------------------------------------------
# Replay / nonce / provider failures
# ------------------------------------------------------------------
@respx.mock
async def test_replayed_identity_token_is_rejected(db_session, redis_client):
    sub = unique_sub()
    mock_apple(respx.mock, sub=sub)
    service, _, _ = _make(db_session, redis_client)
    nonce = new_nonce()
    token = sign_identity_token(sub=sub, raw_nonce=nonce, email=_unique_email())
    await service.login_with_apple(identity_token=token, authorization_code="c", raw_nonce=nonce)

    with pytest.raises(InvalidAppleCredential):
        await service.login_with_apple(identity_token=token, authorization_code="c", raw_nonce=nonce)


@respx.mock
async def test_nonce_mismatch_creates_nothing(db_session, redis_client):
    sub = unique_sub()
    routes = mock_apple(respx.mock, sub=sub)
    service, _, _ = _make(db_session, redis_client)
    token = sign_identity_token(sub=sub, raw_nonce=new_nonce(), email=_unique_email())

    with pytest.raises(InvalidAppleCredential):
        await service.login_with_apple(identity_token=token, authorization_code="c", raw_nonce=new_nonce())
    assert routes["token"].call_count == 0


@respx.mock
async def test_rejected_token_does_not_consume_replay_slot(db_session, redis_client):
    """Replay claim happens only after full verification."""
    sub = unique_sub()
    mock_apple(respx.mock, sub=sub)
    service, _, _ = _make(db_session, redis_client)
    nonce = new_nonce()
    token = sign_identity_token(sub=sub, raw_nonce=nonce, email=_unique_email())

    with pytest.raises(InvalidAppleCredential):
        await service.login_with_apple(identity_token=token, authorization_code="c", raw_nonce=new_nonce())
    tokens = await service.login_with_apple(identity_token=token, authorization_code="c", raw_nonce=nonce)
    assert tokens.access_token


@respx.mock
async def test_code_exchange_outage_creates_no_account(db_session, redis_client):
    sub = unique_sub()
    mock_apple(respx.mock)
    respx.post(TOKEN_URL).mock(return_value=httpx.Response(503))
    service, _, _ = _make(db_session, redis_client)
    email = _unique_email()

    with pytest.raises(AppleProviderUnavailable):
        await _apple_login(service, sub=sub, email=email)
    assert await UserRepository(db_session).get_by_email(email) is None


@respx.mock
async def test_code_belonging_to_a_different_apple_id_is_rejected_and_revoked(db_session, redis_client):
    sub = unique_sub()
    routes = mock_apple(respx.mock, sub=unique_sub())  # code exchanges to someone else
    service, _, _ = _make(db_session, redis_client)
    email = _unique_email()

    with pytest.raises(InvalidAppleCredential):
        await _apple_login(service, sub=sub, email=email)
    assert routes["revoke"].call_count == 1
    assert await UserRepository(db_session).get_by_email(email) is None


async def test_disabled_flag_blocks_every_apple_path(db_session, redis_client):
    disabled = get_settings()
    assert disabled.apple_sign_in_enabled is False
    service, _, _ = _make(db_session, redis_client, settings=disabled)

    with pytest.raises(NotFoundException):
        await service.login_with_apple(identity_token="x", authorization_code="c", raw_nonce=new_nonce())
    with pytest.raises(NotFoundException):
        await service.link_apple(user_id=uuid.uuid4(), session_id=uuid.uuid4(), identity_token="x",
                                 authorization_code="c", raw_nonce=new_nonce())
    with pytest.raises(NotFoundException):
        await service.unlink_apple(user_id=uuid.uuid4())


# ------------------------------------------------------------------
# Concurrency: two first sign-ins for the same Apple ID
# ------------------------------------------------------------------
@respx.mock
async def test_concurrent_first_sign_in_creates_exactly_one_account(redis_client):
    """Real concurrency on two separate connections/transactions: the loser's
    insert blocks on the winner's uncommitted row, then hits the unique
    constraint inside its savepoint and resolves to the winner — no 500, no
    duplicate account. The loser's own (orphan) Apple refresh token is
    revoked. Rows are committed for real, so the test cleans up after itself."""
    sub = unique_sub()
    email = _unique_email()
    routes = mock_apple(respx.mock, sub=sub)
    engine = create_async_engine(get_settings().database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def attempt():
        async with factory() as session:
            service, _, _ = _make(session, redis_client)
            nonce = new_nonce()  # distinct tokens: replay protection is not what's under test
            tokens = await service.login_with_apple(
                identity_token=sign_identity_token(sub=sub, raw_nonce=nonce, email=email),
                authorization_code="code", raw_nonce=nonce,
            )
            await session.commit()
            return _decode(tokens.access_token).sub

    try:
        first, second = await asyncio.gather(attempt(), attempt())
        assert first == second
        async with factory() as session:
            identities = await UserIdentityRepository(session).get_by_subject(
                provider=IdentityProvider.APPLE, provider_subject=sub)
            assert identities is not None
            assert await UserRepository(session).get_by_email(email) is not None
        assert routes["revoke"].call_count == 1
    finally:
        async with factory() as session:
            await session.execute(delete(User).where(User.email == email))
            await session.commit()
        await engine.dispose()


# ------------------------------------------------------------------
# Explicit linking
# ------------------------------------------------------------------
async def _phone_user(db_session) -> User:
    return await UserRepository(db_session).create_verified_user(
        name="Linker", email=_unique_email(), phone=f"+9198{uuid.uuid4().int % 10**8:08d}"
    )


async def _session_for(db_session, user, *, created_ago=timedelta(0)) -> uuid.UUID:
    sid = uuid.uuid4()
    record = await SessionRepository(db_session).create(
        session_id=sid, user_id=user.id, refresh_token_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        expires_at=datetime.now(timezone.utc) + timedelta(days=30), login_method="GOOGLE",
    )
    record.created_at = datetime.now(timezone.utc) - created_ago
    await db_session.flush()
    return sid


async def _link(service, user, sid, *, sub, otp_code=None, email=None):
    nonce = new_nonce()
    await service.link_apple(
        user_id=user.id, session_id=sid,
        identity_token=sign_identity_token(sub=sub, raw_nonce=nonce, email=email or _unique_email()),
        authorization_code="code", raw_nonce=nonce, otp_code=otp_code,
    )


@respx.mock
async def test_link_after_a_recent_sign_in_then_sign_in_with_apple(db_session, redis_client):
    user = await _phone_user(db_session)
    sub = unique_sub()
    mock_apple(respx.mock, sub=sub)
    service, notices, _ = _make(db_session, redis_client)
    sid = await _session_for(db_session, user)

    await _link(service, user, sid, sub=sub)

    assert await service.is_apple_linked(user_id=user.id)
    assert notices.security_notices[-1]["message"] == "An Apple ID was linked to your Sendlo account."
    tokens = await _apple_login(service, sub=sub, email=None)
    assert _decode(tokens.access_token).sub == str(user.id)


@respx.mock
async def test_link_on_an_old_session_needs_the_right_step_up_code(db_session, redis_client):
    user = await _phone_user(db_session)
    sub = unique_sub()
    routes = mock_apple(respx.mock, sub=sub)
    service, _, _ = _make(db_session, redis_client)
    sms = []

    async def send_otp_sms(*, phone, code):
        sms.append({"phone": phone, "code": code})

    service._otp._sms_sender.send_otp_sms = send_otp_sms
    sid = await _session_for(db_session, user, created_ago=timedelta(hours=2))

    target = await service.step_up_request(user_id=user.id)
    assert target["channel"] == "phone" and sms[0]["phone"] == user.phone
    assert user.phone not in target["destination"]

    with pytest.raises(ForbiddenException) as exc_info:
        await _link(service, user, sid, sub=sub, otp_code="nope")
    assert exc_info.value.errors[0]["code"] == "OTP_INVALID"
    assert routes["jwks"].call_count == 0  # rejected before touching the Apple credential

    await _link(service, user, sid, sub=sub, otp_code=sms[0]["code"])
    assert await service.is_apple_linked(user_id=user.id)

    with pytest.raises(ForbiddenException):  # the code was used up
        await _link(service, user, sid, sub=sub, otp_code=sms[0]["code"])


@respx.mock
async def test_link_requires_a_recent_login(db_session, redis_client):
    google_only = await UserRepository(db_session).create_verified_user(
        name="G", email=_unique_email(), google_id=f"g-{uuid.uuid4().hex}"
    )
    sub = unique_sub()
    mock_apple(respx.mock, sub=sub)
    service, _, _ = _make(db_session, redis_client)

    stale = await _session_for(db_session, google_only, created_ago=timedelta(hours=2))
    with pytest.raises(ForbiddenException) as exc_info:
        await _link(service, google_only, stale, sub=sub)
    assert exc_info.value.errors[0]["code"] == "REAUTHENTICATION_REQUIRED"

    fresh = await _session_for(db_session, google_only)
    await _link(service, google_only, fresh, sub=sub)
    assert await service.is_apple_linked(user_id=google_only.id)


@respx.mock
async def test_link_rejects_revoked_session_even_if_recent(db_session, redis_client):
    google_only = await UserRepository(db_session).create_verified_user(
        name="G", email=_unique_email(), google_id=f"g-{uuid.uuid4().hex}"
    )
    mock_apple(respx.mock, sub=unique_sub())
    service, _, _ = _make(db_session, redis_client)
    sid = await _session_for(db_session, google_only)
    await SessionRepository(db_session).revoke_all_for_user(google_only.id)

    with pytest.raises(ForbiddenException):
        await _link(service, google_only, sid, sub=unique_sub())


@respx.mock
async def test_apple_id_linked_to_another_account_cannot_be_linked_again(db_session, redis_client):
    sub = unique_sub()
    mock_apple(respx.mock, sub=sub)
    service, _, _ = _make(db_session, redis_client)
    await _apple_login(service, sub=sub)  # owned by an Apple-created account

    other = await _phone_user(db_session)
    sid = await _session_for(db_session, other)
    with pytest.raises(ConflictException) as exc_info:
        await _link(service, other, sid, sub=sub)
    assert exc_info.value.errors[0]["code"] == "APPLE_ALREADY_LINKED"


@respx.mock
async def test_second_different_apple_id_cannot_be_linked(db_session, redis_client):
    user = await _phone_user(db_session)
    first_sub = unique_sub()
    mock_apple(respx.mock, sub=first_sub)
    service, _, _ = _make(db_session, redis_client)
    sid = await _session_for(db_session, user)
    await _link(service, user, sid, sub=first_sub)

    with pytest.raises(ConflictException) as exc_info:
        await _link(service, user, sid, sub=unique_sub())
    assert exc_info.value.errors[0]["code"] == "APPLE_ALREADY_LINKED"


@respx.mock
async def test_relinking_the_same_apple_id_is_idempotent(db_session, redis_client):
    user = await _phone_user(db_session)
    sub = unique_sub()
    routes = mock_apple(respx.mock, sub=sub)
    service, _, _ = _make(db_session, redis_client)
    sid = await _session_for(db_session, user)
    await _link(service, user, sid, sub=sub)

    await _link(service, user, sid, sub=sub)
    assert routes["token"].call_count == 1


@respx.mock
async def test_link_with_invalid_apple_credential_is_403_not_401(db_session, redis_client):
    """401 on an authenticated route makes clients refresh-and-retry."""
    user = await _phone_user(db_session)
    mock_apple(respx.mock, sub=unique_sub())
    service, _, _ = _make(db_session, redis_client)
    sid = await _session_for(db_session, user)

    with pytest.raises(ForbiddenException) as exc_info:
        await service.link_apple(
            user_id=user.id, session_id=sid,
            identity_token=sign_identity_token(sub=unique_sub(), raw_nonce=new_nonce()),
            authorization_code="c", raw_nonce=new_nonce(),
        )
    assert exc_info.value.errors[0]["code"] == "INVALID_APPLE_CREDENTIAL"


# ------------------------------------------------------------------
# Unlinking
# ------------------------------------------------------------------
@respx.mock
async def test_unlink_revokes_apple_then_removes_identity(db_session, redis_client):
    user = await _phone_user(db_session)
    sub = unique_sub()
    routes = mock_apple(respx.mock, sub=sub, refresh_token="rt-to-revoke")
    service, notices, _ = _make(db_session, redis_client)
    sid = await _session_for(db_session, user)
    await _link(service, user, sid, sub=sub)

    await service.unlink_apple(user_id=user.id)

    assert routes["revoke"].call_count == 1
    assert b"rt-to-revoke" in routes["revoke"].calls.last.request.content
    assert not await service.is_apple_linked(user_id=user.id)
    assert notices.security_notices[-1]["message"] == "An Apple ID was unlinked from your Sendlo account."
    # The unlinked Apple ID no longer reaches this account: it would now be
    # treated as a brand-new sign-in (and refused, the email being taken).
    with pytest.raises(ConflictException):
        await _apple_login(service, sub=sub, email=user.email)


@respx.mock
async def test_unlink_with_apple_outage_changes_nothing_and_is_retryable(db_session, redis_client):
    user = await _phone_user(db_session)
    sub = unique_sub()
    mock_apple(respx.mock, sub=sub)
    service, _, _ = _make(db_session, redis_client)
    sid = await _session_for(db_session, user)
    await _link(service, user, sid, sub=sub)
    respx.post(REVOKE_URL).mock(return_value=httpx.Response(503))

    with pytest.raises(AppleProviderUnavailable):
        await service.unlink_apple(user_id=user.id)
    assert await service.is_apple_linked(user_id=user.id)


@respx.mock
async def test_unlink_refused_when_apple_is_the_only_credential(db_session, redis_client):
    sub = unique_sub()
    routes = mock_apple(respx.mock, sub=sub)
    service, _, _ = _make(db_session, redis_client)
    tokens = await _apple_login(service, sub=sub)
    user_id = uuid.UUID(_decode(tokens.access_token).sub)

    with pytest.raises(ValidationException):
        await service.unlink_apple(user_id=user_id)
    assert routes["revoke"].call_count == 0
    assert await service.is_apple_linked(user_id=user_id)


async def test_unlink_when_nothing_linked_is_a_clear_error(db_session, redis_client):
    user = await _phone_user(db_session)
    service, _, _ = _make(db_session, redis_client)

    with pytest.raises(ValidationException) as exc_info:
        await service.unlink_apple(user_id=user.id)
    assert exc_info.value.errors[0]["code"] == "APPLE_NOT_LINKED"


# ------------------------------------------------------------------
# Sessions: refresh rotation / logout / revoke-all are unchanged for Apple
# ------------------------------------------------------------------
@respx.mock
async def test_apple_session_refresh_rotation_and_logout(db_session, redis_client):
    sub = unique_sub()
    mock_apple(respx.mock, sub=sub)
    service, _, _ = _make(db_session, redis_client)
    tokens = await _apple_login(service, sub=sub)

    rotated = await service.refresh(raw_refresh_token=tokens.refresh_token)
    assert rotated.refresh_token != tokens.refresh_token
    with pytest.raises(UnauthorizedException):  # reuse detection still applies
        await service.refresh(raw_refresh_token=tokens.refresh_token)

    tokens2 = await _apple_login(service, sub=sub, email=None)
    await service.logout(session_id=uuid.UUID(_decode(tokens2.access_token).sid))
    with pytest.raises(UnauthorizedException):
        await service.refresh(raw_refresh_token=tokens2.refresh_token)


# ------------------------------------------------------------------
# Account deletion (admin hard-delete saga step) revokes Apple first
# ------------------------------------------------------------------
@respx.mock
async def test_hard_delete_revokes_apple_token_before_deleting(db_session, redis_client):
    sub = unique_sub()
    routes = mock_apple(respx.mock, sub=sub, refresh_token="rt-delete-me")
    service, _, _ = _make(db_session, redis_client)
    tokens = await _apple_login(service, sub=sub)
    user_id = uuid.UUID(_decode(tokens.access_token).sub)
    settings = apple_settings()
    admin = AdminUserService(
        user_repo=UserRepository(db_session), session_repo=SessionRepository(db_session),
        identity_repo=UserIdentityRepository(db_session), apple_client=AppleIdentityClient(settings),
    )

    await admin.hard_delete(user_id=user_id)

    assert routes["revoke"].call_count == 1
    assert b"rt-delete-me" in routes["revoke"].calls.last.request.content
    assert await UserRepository(db_session).get_by_id(user_id, include_deleted=True) is None
    assert await UserIdentityRepository(db_session).get_by_subject(
        provider=IdentityProvider.APPLE, provider_subject=sub) is None  # cascaded


@respx.mock
async def test_hard_delete_fails_cleanly_and_deletes_nothing_when_apple_is_down(db_session, redis_client):
    sub = unique_sub()
    mock_apple(respx.mock, sub=sub)
    service, _, _ = _make(db_session, redis_client)
    tokens = await _apple_login(service, sub=sub)
    user_id = uuid.UUID(_decode(tokens.access_token).sub)
    respx.post(REVOKE_URL).mock(return_value=httpx.Response(503))
    admin = AdminUserService(
        user_repo=UserRepository(db_session), session_repo=SessionRepository(db_session),
        identity_repo=UserIdentityRepository(db_session), apple_client=AppleIdentityClient(apple_settings()),
    )

    with pytest.raises(AppleProviderUnavailable):
        await admin.hard_delete(user_id=user_id)
    assert await UserRepository(db_session).get_by_id(user_id, include_deleted=True) is not None


@respx.mock
async def test_soft_delete_does_not_revoke_apple(db_session, redis_client):
    sub = unique_sub()
    routes = mock_apple(respx.mock, sub=sub)
    service, _, _ = _make(db_session, redis_client)
    tokens = await _apple_login(service, sub=sub)
    admin = AdminUserService(
        user_repo=UserRepository(db_session), session_repo=SessionRepository(db_session),
        identity_repo=UserIdentityRepository(db_session), apple_client=AppleIdentityClient(apple_settings()),
    )

    await admin.soft_delete(user_id=uuid.UUID(_decode(tokens.access_token).sub), reason="test")
    assert routes["revoke"].call_count == 0


# ------------------------------------------------------------------
# Credential capability (Phase B/H)
# ------------------------------------------------------------------
@respx.mock
async def test_apple_only_account_has_credential_but_still_needs_phone(db_session, redis_client):
    sub = unique_sub()
    mock_apple(respx.mock, sub=sub)
    service, _, events = _make(db_session, redis_client)

    await _apple_login(service, sub=sub)

    event = events.last_capability()
    assert event.has_credential is True
    assert event.email_verified is True
    assert event.phone_verified is False  # Apple is not evidence of a verified phone


@pytest.mark.parametrize(
    ("phone", "google", "identity", "expected"),
    [
        (True, False, False, True),
        (False, True, False, True),
        (False, False, True, True),
        (True, True, True, True),
        (False, False, False, False),
    ],
    ids=["phone-only", "google-only", "apple-only", "all-three", "leftover-password-only"],
)
async def test_credential_helper_matrix(db_session, phone, google, identity, expected):
    users = UserRepository(db_session)
    user = await users.create_verified_user(
        name="M", email=_unique_email(), phone=f"+9198{uuid.uuid4().int % 10**8:08d}" if phone else None,
        google_id=f"g-{uuid.uuid4().hex}" if google else None,
    )
    user.password_hash = "leftover"  # never counts
    identities = UserIdentityRepository(db_session)
    if identity:
        await identities.create(
            user_id=user.id, provider=IdentityProvider.APPLE, provider_subject=unique_sub(),
            provider_client_id="com.druvemedia.mobileapp", email_at_link=None, is_private_email=None,
            provider_refresh_token=None,
        )

    assert await compute_has_credential(user, identities) is expected
    batch = await identities.user_ids_with_any_identity([user.id])
    assert has_usable_credential(user, has_linked_identity=user.id in batch) is expected


async def test_admin_service_capability_event_counts_apple_identity(db_session):
    users = UserRepository(db_session)
    user = await users.create_verified_user(name="A", email=_unique_email(), phone=None)
    identities = UserIdentityRepository(db_session)
    await identities.create(
        user_id=user.id, provider=IdentityProvider.APPLE, provider_subject=unique_sub(),
        provider_client_id="com.druvemedia.mobileapp", email_at_link=None, is_private_email=None,
        provider_refresh_token=None,
    )
    events = RecordingPublisher()
    admin = AdminUserService(user_repo=users, session_repo=SessionRepository(db_session), event_publisher=events,
                             identity_repo=identities)

    # 10^8 valid Indian mobile numbers — avoids the 4-digit collision space
    # other suites in this repo use for their test phones.
    await admin.update_profile(user_id=user.id, phone=f"+9198{uuid.uuid4().int % 10**8:08d}")

    assert events.last_capability().has_credential is True
