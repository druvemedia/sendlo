"""Service-layer tests for `InstagramOAuthService`, run against the real
(migrated) `instagram` schema with a `FakeInstagramGraphClient` standing in
for Meta (see that file's docstring for why).
"""

import uuid

import pytest

from app.core.config import get_settings
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.oauth_service import InstagramOAuthService, UnsupportedAccountTypeError
from sendlo_shared.exceptions import NotFoundException, UnauthorizedException
from tests.fake_graph_client import FakeInstagramGraphClient

pytestmark = pytest.mark.asyncio


def _make_service(db_session, graph_client=None) -> InstagramOAuthService:
    return InstagramOAuthService(
        settings=get_settings(),
        oauth_state_repo=OAuthStateRepository(db_session),
        instagram_account_repo=InstagramAccountRepository(db_session),
        graph_client=graph_client or FakeInstagramGraphClient(),
        event_publisher=None,
    )


async def test_connect_then_callback_persists_account(db_session):
    service = _make_service(db_session)
    user_id = uuid.uuid4()

    authorization_url = await service.create_connect_request(user_id=user_id)
    assert "state=" in authorization_url
    state = authorization_url.split("state=")[1]

    account = await service.handle_callback(code="auth-code", state=state)

    assert account.user_id == user_id
    assert account.instagram_user_id == "fake-ig-user-id"
    assert account.username == "fake_creator"
    assert account.connected is True
    assert account.name == "Fake Creator"
    assert account.profile_picture_url == "https://example.com/fake-profile.jpg"
    assert account.followers_count == 1234
    assert account.media_count == 56
    assert account.biography == "Just a fake creator for tests"
    assert account.website == "https://example.com"
    assert account.profile_refreshed_at is not None


async def test_callback_subscribes_webhooks(db_session):
    graph_client = FakeInstagramGraphClient()
    service = _make_service(db_session, graph_client)
    user_id = uuid.uuid4()

    authorization_url = await service.create_connect_request(user_id=user_id)
    state = authorization_url.split("state=")[1]
    account = await service.handle_callback(code="auth-code", state=state)

    assert graph_client.subscribed_accounts == [account.access_token]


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


async def test_callback_rejects_personal_accounts(db_session):
    graph_client = FakeInstagramGraphClient(
        account_details={"user_id": "fake-ig-user-id", "username": "joe", "account_type": "PERSONAL"}
    )
    service = _make_service(db_session, graph_client)
    user_id = uuid.uuid4()
    authorization_url = await service.create_connect_request(user_id=user_id)
    state = authorization_url.split("state=")[1]

    with pytest.raises(UnsupportedAccountTypeError):
        await service.handle_callback(code="auth-code", state=state)


async def test_disconnect_unsubscribes_and_marks_disconnected(db_session):
    graph_client = FakeInstagramGraphClient()
    service = _make_service(db_session, graph_client)
    user_id = uuid.uuid4()
    authorization_url = await service.create_connect_request(user_id=user_id)
    state = authorization_url.split("state=")[1]
    account = await service.handle_callback(code="auth-code", state=state)
    access_token = account.access_token

    await service.disconnect(user_id=user_id, account_id=account.id)

    accounts = await service.list_accounts(user_id=user_id)
    assert accounts[0].connected is False
    assert graph_client.unsubscribed_accounts == [access_token]


async def test_disconnect_rejects_other_users_account(db_session):
    service = _make_service(db_session)
    owner_id = uuid.uuid4()
    authorization_url = await service.create_connect_request(user_id=owner_id)
    state = authorization_url.split("state=")[1]
    account = await service.handle_callback(code="auth-code", state=state)

    with pytest.raises(NotFoundException):
        await service.disconnect(user_id=uuid.uuid4(), account_id=account.id)


async def test_refresh_profile_updates_stored_fields(db_session):
    graph_client = FakeInstagramGraphClient()
    service = _make_service(db_session, graph_client)
    user_id = uuid.uuid4()
    authorization_url = await service.create_connect_request(user_id=user_id)
    state = authorization_url.split("state=")[1]
    account = await service.handle_callback(code="auth-code", state=state)
    first_refreshed_at = account.profile_refreshed_at

    graph_client.account_details = {**graph_client.account_details, "followers_count": 9999}
    refreshed = await service.refresh_profile(user_id=user_id, account_id=account.id)

    assert refreshed.followers_count == 9999
    assert refreshed.profile_refreshed_at >= first_refreshed_at


async def test_refresh_profile_rejects_other_users_account(db_session):
    service = _make_service(db_session)
    owner_id = uuid.uuid4()
    authorization_url = await service.create_connect_request(user_id=owner_id)
    state = authorization_url.split("state=")[1]
    account = await service.handle_callback(code="auth-code", state=state)

    with pytest.raises(NotFoundException):
        await service.refresh_profile(user_id=uuid.uuid4(), account_id=account.id)
