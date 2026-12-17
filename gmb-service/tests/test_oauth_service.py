"""Service-layer tests for `GmbOAuthService`, run against the real
(migrated) `gmb` schema with a `FakeGoogleBusinessProfileClient` standing
in for Google.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import get_settings
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.exceptions import ConflictException, ExternalServiceException, NotFoundException, UnauthorizedException
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio


def _make_service(db_session, google_client=None) -> GmbOAuthService:
    default_client = google_client or FakeGoogleBusinessProfileClient()
    return GmbOAuthService(
        settings=get_settings(),
        oauth_state_repo=OAuthStateRepository(db_session),
        gmb_account_repo=GmbAccountRepository(db_session),
        google_client=default_client,
    )


async def test_connect_then_callback_persists_account(db_session):
    service = _make_service(db_session)
    user_id = uuid.uuid4()

    authorization_url = await service.create_connect_request(user_id=user_id)
    assert "state=" in authorization_url
    state = authorization_url.split("state=")[1]

    account = await service.handle_callback(code="auth-code", state=state)

    assert account.user_id == user_id
    assert account.google_user_id
    assert account.email == "owner@example.com"
    assert account.connected is True
    assert account.refresh_token == "fake-refresh-token"
    assert account.token_expires_at is not None


async def test_callback_rejects_unknown_state(db_session):
    service = _make_service(db_session)

    with pytest.raises(UnauthorizedException):
        await service.handle_callback(code="auth-code", state="never-issued-state")


async def test_callback_rejects_reused_state(db_session):
    service = _make_service(db_session)
    user_id = uuid.uuid4()
    authorization_url = await service.create_connect_request(user_id=user_id)
    state = authorization_url.split("state=")[1]

    await service.handle_callback(code="auth-code", state=state)

    with pytest.raises(UnauthorizedException):
        await service.handle_callback(code="another-code", state=state)


async def test_second_user_cannot_connect_already_connected_account(db_session):
    """The core ownership rule: Google account X is actively connected to
    user A; user B completing OAuth for the same X must be rejected, not
    silently reassigned."""
    shared_client = FakeGoogleBusinessProfileClient(google_user_id="google-shared-account")
    owner_service = _make_service(db_session, shared_client)
    owner_id = uuid.uuid4()
    owner_url = await owner_service.create_connect_request(user_id=owner_id)
    owner_state = owner_url.split("state=")[1]
    owned_account = await owner_service.handle_callback(code="auth-code", state=owner_state)

    intruder_service = _make_service(db_session, shared_client)
    intruder_id = uuid.uuid4()
    intruder_url = await intruder_service.create_connect_request(user_id=intruder_id)
    intruder_state = intruder_url.split("state=")[1]

    with pytest.raises(ConflictException):
        await intruder_service.handle_callback(code="another-auth-code", state=intruder_state)

    still_owned = await GmbAccountRepository(db_session).get_by_id(owned_account.id)
    assert still_owned.user_id == owner_id
    assert still_owned.connected is True


async def test_owner_reconnecting_own_account_still_works(db_session):
    client = FakeGoogleBusinessProfileClient(google_user_id="google-owner-reconnect")
    service = _make_service(db_session, client)
    user_id = uuid.uuid4()

    first_url = await service.create_connect_request(user_id=user_id)
    first_state = first_url.split("state=")[1]
    first_account = await service.handle_callback(code="auth-code-1", state=first_state)

    second_url = await service.create_connect_request(user_id=user_id)
    second_state = second_url.split("state=")[1]
    second_account = await service.handle_callback(code="auth-code-2", state=second_state)

    assert second_account.id == first_account.id
    assert second_account.connected is True


async def test_reconnect_without_new_refresh_token_keeps_existing_one(db_session):
    """Google omits `refresh_token` on a re-consent without `prompt=consent`
    forced fresh — a reconnect that doesn't return one must not null out the
    previously stored refresh_token (see `GmbAccountRepository
    .upsert_by_google_user_id`'s docstring)."""
    client = FakeGoogleBusinessProfileClient(google_user_id="google-refresh-keep")
    service = _make_service(db_session, client)
    user_id = uuid.uuid4()

    first_url = await service.create_connect_request(user_id=user_id)
    first_state = first_url.split("state=")[1]
    first_account = await service.handle_callback(code="auth-code-1", state=first_state)
    assert first_account.refresh_token == "fake-refresh-token"

    client.refresh_token = None  # simulate Google omitting it on reconsent
    second_url = await service.create_connect_request(user_id=user_id)
    second_state = second_url.split("state=")[1]
    second_account = await service.handle_callback(code="auth-code-2", state=second_state)

    assert second_account.refresh_token == "fake-refresh-token"


async def test_disconnect_revokes_and_marks_disconnected(db_session):
    client = FakeGoogleBusinessProfileClient()
    service = _make_service(db_session, client)
    user_id = uuid.uuid4()
    authorization_url = await service.create_connect_request(user_id=user_id)
    state = authorization_url.split("state=")[1]
    account = await service.handle_callback(code="auth-code", state=state)
    access_token = account.access_token

    await service.disconnect(user_id=user_id, account_id=account.id)

    accounts = await service.list_accounts(user_id=user_id)
    assert accounts[0].connected is False
    assert client.revoked_tokens == ["fake-refresh-token", access_token]


async def test_disconnect_rejects_other_users_account(db_session):
    service = _make_service(db_session)
    owner_id = uuid.uuid4()
    authorization_url = await service.create_connect_request(user_id=owner_id)
    state = authorization_url.split("state=")[1]
    account = await service.handle_callback(code="auth-code", state=state)

    with pytest.raises(NotFoundException):
        await service.disconnect(user_id=uuid.uuid4(), account_id=account.id)


async def test_get_valid_access_token_returns_unexpired_token_unchanged(db_session):
    client = FakeGoogleBusinessProfileClient()
    service = _make_service(db_session, client)
    account = await service.handle_callback(
        code="auth-code",
        state=(await service.create_connect_request(user_id=uuid.uuid4())).split("state=")[1],
    )

    token = await service.get_valid_access_token(account)

    assert token == account.access_token
    assert client.refresh_calls == 0


async def test_get_valid_access_token_refreshes_when_near_expiry(db_session):
    client = FakeGoogleBusinessProfileClient()
    service = _make_service(db_session, client)
    account = await service.handle_callback(
        code="auth-code",
        state=(await service.create_connect_request(user_id=uuid.uuid4())).split("state=")[1],
    )
    account.token_expires_at = datetime.now(timezone.utc) + timedelta(seconds=10)

    token = await service.get_valid_access_token(account)

    assert client.refresh_calls == 1
    assert token == "refreshed-1"
    assert account.access_token == "refreshed-1"


async def test_get_valid_access_token_without_refresh_token_raises(db_session):
    client = FakeGoogleBusinessProfileClient(refresh_token=None)
    service = _make_service(db_session, client)
    account = await service.handle_callback(
        code="auth-code",
        state=(await service.create_connect_request(user_id=uuid.uuid4())).split("state=")[1],
    )
    account.token_expires_at = datetime.now(timezone.utc) - timedelta(seconds=10)

    with pytest.raises(ExternalServiceException):
        await service.get_valid_access_token(account)
