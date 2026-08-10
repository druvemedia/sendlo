"""Service-layer tests for `InstagramOAuthService`, run against the real
(migrated) `instagram` schema with a `FakeInstagramGraphClient` standing in
for Meta (see that file's docstring for why).
"""

import asyncio
import uuid

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.models.instagram_account import InstagramAccount
from app.models.oauth_state import OAuthState
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.oauth_service import InstagramOAuthService, UnsupportedAccountTypeError
from sendlo_shared.exceptions import ConflictException, NotFoundException, UnauthorizedException
from tests.fake_graph_client import FakeInstagramGraphClient

pytestmark = pytest.mark.asyncio


def _make_service(db_session, graph_client=None) -> InstagramOAuthService:
    # A fixed default instagram_user_id would collide with real, committed
    # rows left behind by *other* tests/files hitting the real (non-rolled-
    # back) DB — see test_media_api.py's fixture for the original rationale,
    # now load-bearing here too since accounts have single-owner enforcement.
    default_graph_client = graph_client or FakeInstagramGraphClient(
        instagram_user_id=f"ig-{uuid.uuid4().hex[:8]}"
    )
    return InstagramOAuthService(
        settings=get_settings(),
        oauth_state_repo=OAuthStateRepository(db_session),
        instagram_account_repo=InstagramAccountRepository(db_session),
        graph_client=default_graph_client,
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
    assert account.instagram_user_id  # persisted, value comes from the fake graph client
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


async def test_second_user_cannot_connect_already_connected_account(db_session):
    """The core ownership rule: Instagram account X is actively connected to
    user A; user B completing OAuth for the same X must be rejected, not
    silently reassigned."""
    shared_graph_client = FakeInstagramGraphClient(instagram_user_id="ig-shared-account")
    owner_service = _make_service(db_session, shared_graph_client)
    owner_id = uuid.uuid4()
    owner_auth_url = await owner_service.create_connect_request(user_id=owner_id)
    owner_state = owner_auth_url.split("state=")[1]
    owned_account = await owner_service.handle_callback(code="auth-code", state=owner_state)

    intruder_service = _make_service(db_session, shared_graph_client)
    intruder_id = uuid.uuid4()
    intruder_auth_url = await intruder_service.create_connect_request(user_id=intruder_id)
    intruder_state = intruder_auth_url.split("state=")[1]

    with pytest.raises(ConflictException):
        await intruder_service.handle_callback(code="another-auth-code", state=intruder_state)

    # Ownership must be completely unchanged after the rejected attempt.
    still_owned = await InstagramAccountRepository(db_session).get_by_id(owned_account.id)
    assert still_owned.user_id == owner_id
    assert still_owned.connected is True


async def test_owner_reconnecting_own_account_still_works(db_session):
    """Preserve existing behavior: the SAME owner completing OAuth again for
    an account they already actively own must succeed (idempotent), not be
    treated as a conflict with themselves."""
    graph_client = FakeInstagramGraphClient(instagram_user_id="ig-owner-reconnect")
    service = _make_service(db_session, graph_client)
    user_id = uuid.uuid4()

    first_url = await service.create_connect_request(user_id=user_id)
    first_state = first_url.split("state=")[1]
    first_account = await service.handle_callback(code="auth-code-1", state=first_state)

    second_url = await service.create_connect_request(user_id=user_id)
    second_state = second_url.split("state=")[1]
    second_account = await service.handle_callback(code="auth-code-2", state=second_state)

    assert second_account.id == first_account.id
    assert second_account.user_id == user_id
    assert second_account.connected is True


async def test_new_owner_can_connect_after_original_owner_disconnects(db_session):
    """Preserve existing behavior: disconnecting frees the account up for a
    genuinely different owner to connect — must still work after adding the
    ownership guard."""
    graph_client = FakeInstagramGraphClient(instagram_user_id="ig-freed-after-disconnect")
    original_owner_service = _make_service(db_session, graph_client)
    original_owner_id = uuid.uuid4()
    first_url = await original_owner_service.create_connect_request(user_id=original_owner_id)
    first_state = first_url.split("state=")[1]
    account = await original_owner_service.handle_callback(code="auth-code-1", state=first_state)
    await original_owner_service.disconnect(user_id=original_owner_id, account_id=account.id)

    new_owner_service = _make_service(db_session, graph_client)
    new_owner_id = uuid.uuid4()
    second_url = await new_owner_service.create_connect_request(user_id=new_owner_id)
    second_state = second_url.split("state=")[1]
    reconnected = await new_owner_service.handle_callback(code="auth-code-2", state=second_state)

    assert reconnected.id == account.id
    assert reconnected.user_id == new_owner_id
    assert reconnected.connected is True


async def test_concurrent_connect_attempts_for_same_account_only_one_succeeds(db_session):
    """The race the row lock exists for: two different users completing
    OAuth for the same never-before-seen Instagram account at the same
    time. Uses two genuinely independent DB connections/transactions (not
    the shared `db_session` fixture, which nests everything in one outer
    transaction) so the row lock actually contends for real.

    Each side commits its own transaction immediately after its own
    `handle_callback` call, inside the same gathered coroutine — mirroring
    how a real request's session commits as soon as that request's route
    handler returns. Without this, whichever side's INSERT lands first
    would sit uncommitted while the other blocks waiting on the unique
    constraint, and neither can ever resolve — a self-inflicted deadlock,
    not the one the row lock is meant to catch.

    Uses its own throwaway engine (same pattern as `conftest.py`'s
    `db_session` fixture), not the app's shared `database` singleton — a
    pooled connection opened here would otherwise outlive this test's
    event loop (pytest-asyncio is function-scoped) and break whichever
    later test happens to check it back out, with a confusing
    "attached to a different loop" error that has nothing to do with this
    test itself.
    """
    instagram_user_id = f"ig-race-{uuid.uuid4().hex[:8]}"
    state_a = state_b = None
    engine = create_async_engine(get_settings().database_url)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async def _connect_as(user_id: uuid.UUID, code: str):
        async with session_factory() as session:
            try:
                service = _make_service(
                    session, FakeInstagramGraphClient(instagram_user_id=instagram_user_id)
                )
                url = await service.create_connect_request(user_id=user_id)
                state = url.split("state=")[1]
                nonlocal state_a, state_b
                if code == "code-a":
                    state_a = state
                else:
                    state_b = state
                account = await service.handle_callback(code=code, state=state)
                await session.commit()
                return account
            except Exception:
                await session.rollback()
                raise

    try:
        results = await asyncio.gather(
            _connect_as(uuid.uuid4(), "code-a"),
            _connect_as(uuid.uuid4(), "code-b"),
            return_exceptions=True,
        )

        successes = [r for r in results if not isinstance(r, BaseException)]
        conflicts = [r for r in results if isinstance(r, ConflictException)]
        assert len(successes) == 1
        assert len(conflicts) == 1
    finally:
        async with session_factory() as cleanup:
            await cleanup.execute(
                delete(InstagramAccount).where(InstagramAccount.instagram_user_id == instagram_user_id)
            )
            await cleanup.execute(
                delete(OAuthState).where(OAuthState.state.in_([s for s in (state_a, state_b) if s]))
            )
            await cleanup.commit()
        await engine.dispose()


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


async def test_create_connect_request_persists_platform(db_session):
    service = _make_service(db_session)
    user_id = uuid.uuid4()

    authorization_url = await service.create_connect_request(user_id=user_id, platform="ios")
    state = authorization_url.split("state=")[1]

    assert await service._oauth_states.get_platform_by_state(state) == "ios"


async def test_create_connect_request_defaults_platform_to_web(db_session):
    service = _make_service(db_session)
    authorization_url = await service.create_connect_request(user_id=uuid.uuid4())
    state = authorization_url.split("state=")[1]

    assert await service._oauth_states.get_platform_by_state(state) == "web"


async def test_resolve_redirect_platform_returns_platform_for_known_state(db_session):
    service = _make_service(db_session)
    authorization_url = await service.create_connect_request(user_id=uuid.uuid4(), platform="android")
    state = authorization_url.split("state=")[1]

    assert await service.resolve_redirect_platform(state) == "android"


async def test_resolve_redirect_platform_survives_state_already_consumed(db_session):
    """Even after the state is burned by a completed callback, the platform
    is still resolvable — needed so a *retried*/duplicate callback hit still
    redirects the user back to the right app instead of stranding them."""
    service = _make_service(db_session)
    user_id = uuid.uuid4()
    authorization_url = await service.create_connect_request(user_id=user_id, platform="ios")
    state = authorization_url.split("state=")[1]
    await service.handle_callback(code="auth-code", state=state)

    assert await service.resolve_redirect_platform(state) == "ios"


async def test_resolve_redirect_platform_defaults_to_web_for_unknown_state(db_session):
    service = _make_service(db_session)
    assert await service.resolve_redirect_platform("never-issued-state") == "web"


async def test_resolve_redirect_platform_defaults_to_web_for_missing_state(db_session):
    service = _make_service(db_session)
    assert await service.resolve_redirect_platform(None) == "web"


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
