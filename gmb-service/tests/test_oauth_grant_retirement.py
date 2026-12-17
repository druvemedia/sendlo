"""Dead-grant handling in `GmbOAuthService` (GMB invalid_grant fix).

Two harnesses:
  - `db_session` (rollback-scoped, savepoints): lifecycle rules — refresh,
    rotation, invalid_grant retirement, non-grant failures, missing refresh
    token, disconnect -> reconnect, stale-token supersession.
  - real engine + real commits on SEPARATE connections: the properties the
    savepoint harness cannot prove — retirement survives the caller's
    rollback, concurrent failures serialise without deadlock and publish
    once, and a caller already holding the row lock does not hang. Those
    tests create and delete their own rows.

Synthetic tokens only; `FakeGoogleBusinessProfileClient` stands in for Google.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.models.gmb_account import GmbAccount
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.google_client import (
    GoogleOAuthConfigurationError,
    GoogleOAuthGrantInvalidError,
    GoogleOAuthMalformedResponseError,
    GoogleOAuthTransientError,
    GoogleRefreshTokenMissingError,
)
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.exceptions import ExternalServiceException
from tests.fake_event_publisher import FakeEventPublisher
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio


def _service(session, client, events=None) -> GmbOAuthService:
    return GmbOAuthService(
        settings=get_settings(),
        oauth_state_repo=OAuthStateRepository(session),
        gmb_account_repo=GmbAccountRepository(session),
        google_client=client,
        event_publisher=events,
    )


async def _connect(service: GmbOAuthService, user_id: uuid.UUID) -> GmbAccount:
    url = await service.create_connect_request(user_id=user_id)
    return await service.handle_callback(code="auth-code", state=url.split("state=")[1])


def _expire(account: GmbAccount) -> None:
    account.token_expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)


def _status_events(events: FakeEventPublisher):
    return [e for e in events.published if e.event_name == "gmb.status.changed"]


async def _db_state(session, account_id):
    return await GmbAccountRepository(session).get_locked_by_id(account_id)


# ======================================================================
# Lifecycle rules (rollback-scoped harness)
# ======================================================================
async def test_successful_refresh_updates_access_token_and_keeps_refresh_token(db_session):
    client = FakeGoogleBusinessProfileClient()
    service = _service(db_session, client)
    account = await _connect(service, uuid.uuid4())
    _expire(account)

    token = await service.get_valid_access_token(account)

    assert token == "refreshed-1" and client.refresh_tokens_used == ["fake-refresh-token"]
    fresh = await _db_state(db_session, account.id)
    assert fresh.access_token == "refreshed-1"
    assert fresh.refresh_token == "fake-refresh-token"
    assert fresh.token_expires_at > datetime.now(timezone.utc) + timedelta(minutes=50)
    assert fresh.connected is True


async def test_rotated_refresh_token_is_persisted_and_used_next_time(db_session):
    client = FakeGoogleBusinessProfileClient()
    service = _service(db_session, client)
    account = await _connect(service, uuid.uuid4())
    client.rotated_refresh_token = "rotated-refresh-token"

    await service.force_refresh_access_token(account)
    assert (await _db_state(db_session, account.id)).refresh_token == "rotated-refresh-token"

    client.rotated_refresh_token = None
    await service.force_refresh_access_token(account)
    assert client.refresh_tokens_used == ["fake-refresh-token", "rotated-refresh-token"]


async def test_invalid_grant_retires_account_raises_409_and_publishes_once(db_session):
    client = FakeGoogleBusinessProfileClient()
    events = FakeEventPublisher()
    service = _service(db_session, client, events)
    account = await _connect(service, uuid.uuid4())
    _expire(account)
    client.refresh_should_fail = True

    with pytest.raises(GoogleOAuthGrantInvalidError) as exc_info:
        await service.get_valid_access_token(account)

    assert exc_info.value.status_code == 409 and exc_info.value.error_code == "GOOGLE_AUTH_FAILED"
    assert account.connected is False  # caller's object reflects committed state
    assert (await _db_state(db_session, account.id)).connected is False
    [event] = _status_events(events)
    assert (event.gmb_account_id, event.user_id) == (str(account.id), str(account.user_id))
    assert event.connected is False and event.token_expired is True


async def test_retirement_does_not_dirty_the_callers_session(db_session):
    """The caller's copy is updated as COMMITTED state, so a caller that later
    commits can never re-write `connected` (which could undo a reconnect
    committed in between)."""
    client = FakeGoogleBusinessProfileClient()
    service = _service(db_session, client)
    account = await _connect(service, uuid.uuid4())
    client.refresh_should_fail = True

    with pytest.raises(GoogleOAuthGrantInvalidError):
        await service.force_refresh_access_token(account)

    assert account not in db_session.dirty


@pytest.mark.parametrize(
    "refresh_error",
    [
        GoogleOAuthConfigurationError("cfg", grant_type="refresh_token", http_status=401, oauth_error="invalid_client"),
        GoogleOAuthConfigurationError("cfg", grant_type="refresh_token", http_status=400, oauth_error="unauthorized_client"),
        GoogleOAuthTransientError("down", grant_type="refresh_token", http_status=503),
        GoogleOAuthTransientError("down", grant_type="refresh_token", oauth_error="timeout"),
        GoogleOAuthMalformedResponseError("bad", grant_type="refresh_token", http_status=200),
    ],
    ids=["invalid_client", "unauthorized_client", "503", "timeout", "malformed"],
)
async def test_non_grant_failures_propagate_502_and_never_disconnect(db_session, refresh_error):
    client = FakeGoogleBusinessProfileClient()
    events = FakeEventPublisher()
    service = _service(db_session, client, events)
    account = await _connect(service, uuid.uuid4())
    _expire(account)
    client.refresh_error = refresh_error

    with pytest.raises(ExternalServiceException) as exc_info:
        await service.get_valid_access_token(account)

    assert not isinstance(exc_info.value, GoogleOAuthGrantInvalidError)
    assert exc_info.value.status_code == 502
    assert (await _db_state(db_session, account.id)).connected is True
    assert _status_events(events) == []


async def test_missing_refresh_token_is_409_without_calling_google_and_retires(db_session):
    client = FakeGoogleBusinessProfileClient(refresh_token=None)
    events = FakeEventPublisher()
    service = _service(db_session, client, events)
    account = await _connect(service, uuid.uuid4())
    assert account.refresh_token is None
    _expire(account)

    with pytest.raises(GoogleRefreshTokenMissingError) as exc_info:
        await service.get_valid_access_token(account)

    assert exc_info.value.status_code == 409 and exc_info.value.oauth_error == "missing_refresh_token"
    assert client.refresh_calls == 0
    assert (await _db_state(db_session, account.id)).connected is False
    assert len(_status_events(events)) == 1


async def test_reconnect_after_disconnect_uses_the_newly_issued_refresh_token(db_session):
    client = FakeGoogleBusinessProfileClient(refresh_token="refresh-token-grant-1")
    service = _service(db_session, client)
    user_id = uuid.uuid4()
    account = await _connect(service, user_id)
    await service.disconnect(user_id=user_id, account_id=account.id)
    assert (await _db_state(db_session, account.id)).connected is False

    client.refresh_token = "refresh-token-grant-2"
    reconnected = await _connect(service, user_id)

    assert reconnected.id == account.id  # same row: locations/posts stay attached
    fresh = await _db_state(db_session, account.id)
    assert fresh.connected is True and fresh.refresh_token == "refresh-token-grant-2"
    _expire(reconnected)
    await service.get_valid_access_token(reconnected)
    # Task 9B: a reconnect right after a disconnect first confirms the new grant with Google (one extra refresh);
    # only the newly issued token is ever used.
    assert client.refresh_tokens_used == ["refresh-token-grant-2", "refresh-token-grant-2"]


async def test_reconnect_after_invalid_grant_retirement_restores_a_working_account(db_session):
    client = FakeGoogleBusinessProfileClient(refresh_token="dead-refresh-token")
    service = _service(db_session, client)
    user_id = uuid.uuid4()
    account = await _connect(service, user_id)
    client.refresh_should_fail = True
    with pytest.raises(GoogleOAuthGrantInvalidError):
        await service.force_refresh_access_token(account)

    client.refresh_should_fail = False
    client.refresh_token = "fresh-refresh-token"
    reconnected = await _connect(service, user_id)

    assert reconnected.id == account.id and reconnected.connected is True
    await service.force_refresh_access_token(reconnected)
    assert client.refresh_tokens_used[-1] == "fresh-refresh-token"


async def test_disconnected_reconnect_without_new_refresh_token_clears_the_stale_one(db_session):
    """The stale token belongs to a revoked/dead grant: keeping it would just
    defer the same invalid_grant. With none stored, the next refresh fails
    locally as reconnect-required, without calling Google."""
    client = FakeGoogleBusinessProfileClient(refresh_token="dead-refresh-token")
    service = _service(db_session, client)
    user_id = uuid.uuid4()
    account = await _connect(service, user_id)
    await service.disconnect(user_id=user_id, account_id=account.id)

    client.refresh_token = None  # Google omits refresh_token on this consent
    reconnected = await _connect(service, user_id)

    fresh = await _db_state(db_session, account.id)
    assert fresh.connected is True and fresh.refresh_token is None
    _expire(reconnected)
    with pytest.raises(GoogleRefreshTokenMissingError):
        await service.get_valid_access_token(reconnected)
    assert client.refresh_calls == 0  # the dead token never reached Google


async def test_healthy_reconnect_without_new_refresh_token_keeps_the_existing_one(db_session):
    client = FakeGoogleBusinessProfileClient(refresh_token="healthy-refresh-token")
    service = _service(db_session, client)
    user_id = uuid.uuid4()
    account = await _connect(service, user_id)

    client.refresh_token = None
    await _connect(service, user_id)

    assert (await _db_state(db_session, account.id)).refresh_token == "healthy-refresh-token"


async def test_invalid_grant_for_a_token_already_replaced_by_reconnect_never_disconnects(db_session):
    """Stale-token race: request A loaded the account with refresh token R1;
    while A was talking to Google, the owner reconnected (R2 committed). A's
    invalid_grant for R1 must not disconnect the freshly reconnected account."""
    events = FakeEventPublisher()

    class ReconnectDuringRefresh(FakeGoogleBusinessProfileClient):
        async def refresh_access_token(self, *, refresh_token: str) -> dict:
            await db_session.execute(
                update(GmbAccount)
                .where(GmbAccount.id == account.id)
                .values(refresh_token="refresh-token-from-reconnect", connected=True)
                .execution_options(synchronize_session=False)
            )
            raise GoogleOAuthGrantInvalidError(grant_type="refresh_token", http_status=400, oauth_error="invalid_grant")

    client = ReconnectDuringRefresh(refresh_token="refresh-token-before-reconnect")
    service = _service(db_session, client, events)
    account = await _connect(service, uuid.uuid4())

    with pytest.raises(GoogleOAuthGrantInvalidError):
        await service.force_refresh_access_token(account)

    fresh = await _db_state(db_session, account.id)
    assert fresh.connected is True and fresh.refresh_token == "refresh-token-from-reconnect"
    assert _status_events(events) == []


async def test_repeated_invalid_grant_is_idempotent_and_publishes_only_once(db_session):
    client = FakeGoogleBusinessProfileClient()
    events = FakeEventPublisher()
    service = _service(db_session, client, events)
    account = await _connect(service, uuid.uuid4())
    client.refresh_should_fail = True

    for _ in range(3):
        with pytest.raises(GoogleOAuthGrantInvalidError):
            await service.force_refresh_access_token(account)

    assert (await _db_state(db_session, account.id)).connected is False
    assert len(_status_events(events)) == 1


async def test_event_publish_failure_never_masks_the_oauth_error(db_session):
    class BrokenPublisher(FakeEventPublisher):
        async def publish(self, event) -> None:
            raise RuntimeError("broker down")

    client = FakeGoogleBusinessProfileClient()
    service = _service(db_session, client, BrokenPublisher())
    account = await _connect(service, uuid.uuid4())
    client.refresh_should_fail = True

    with pytest.raises(GoogleOAuthGrantInvalidError):
        await service.force_refresh_access_token(account)
    assert (await _db_state(db_session, account.id)).connected is False


async def test_callback_invalid_grant_never_retires_an_existing_account(db_session):
    """invalid_grant on the AUTHORIZATION CODE grant (expired/reused code) is a
    failed sign-in attempt, not evidence that the stored grant is dead."""
    client = FakeGoogleBusinessProfileClient()
    service = _service(db_session, client)
    user_id = uuid.uuid4()
    account = await _connect(service, user_id)

    client.exchange_error = GoogleOAuthGrantInvalidError(
        grant_type="authorization_code", http_status=400, oauth_error="invalid_grant"
    )
    with pytest.raises(GoogleOAuthGrantInvalidError):
        await _connect(service, user_id)

    assert (await _db_state(db_session, account.id)).connected is True
    assert client.refresh_calls == 0


# ======================================================================
# Real commits on separate connections
# ======================================================================
@pytest_asyncio.fixture
async def engine_sessions():
    """A real engine (separate pooled connections, real commits). Every account
    created through `seed` is deleted afterwards."""
    engine = create_async_engine(get_settings().database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    created: list[uuid.UUID] = []

    async def seed(refresh_token: str = "committed-refresh-token") -> uuid.UUID:
        async with factory() as session:
            account = await GmbAccountRepository(session).upsert_by_google_user_id(
                user_id=uuid.uuid4(),
                google_user_id=f"retire-test-{uuid.uuid4().hex}",
                access_token="committed-access-token",
                refresh_token=refresh_token,
                token_expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
                scope="openid email",
                email=None,
            )
            await session.commit()
            created.append(account.id)
            return account.id

    try:
        yield factory, seed
    finally:
        async with factory() as session:
            if created:
                await session.execute(delete(GmbAccount).where(GmbAccount.id.in_(created)))
                await session.commit()
        await engine.dispose()


async def _committed_connected(factory, account_id) -> bool:
    async with factory() as session:
        return (await session.get(GmbAccount, account_id)).connected


async def test_retirement_survives_rollback_of_the_callers_transaction(engine_sessions):
    """The API request session rolls back on the 409 it raises; the
    retirement must already be committed by then."""
    factory, seed = engine_sessions
    account_id = await seed()
    client = FakeGoogleBusinessProfileClient()
    client.refresh_should_fail = True

    async with factory() as session:
        service = _service(session, client)
        account = await session.get(GmbAccount, account_id)
        with pytest.raises(GoogleOAuthGrantInvalidError):
            await service.get_valid_access_token(account)
        await session.rollback()

    assert await _committed_connected(factory, account_id) is False


async def test_transient_failure_leaves_the_committed_account_connected(engine_sessions):
    factory, seed = engine_sessions
    account_id = await seed()
    client = FakeGoogleBusinessProfileClient()
    client.refresh_error = GoogleOAuthTransientError("down", grant_type="refresh_token", http_status=503)

    async with factory() as session:
        account = await session.get(GmbAccount, account_id)
        with pytest.raises(GoogleOAuthTransientError):
            await _service(session, client).get_valid_access_token(account)
        await session.rollback()

    assert await _committed_connected(factory, account_id) is True


async def test_concurrent_invalid_grant_failures_retire_once_without_deadlock(engine_sessions):
    factory, seed = engine_sessions
    account_id = await seed()
    events = FakeEventPublisher()

    class SlowInvalidGrant(FakeGoogleBusinessProfileClient):
        async def refresh_access_token(self, *, refresh_token: str) -> dict:
            await asyncio.sleep(0.05)  # both requests are in flight at once
            raise GoogleOAuthGrantInvalidError(grant_type="refresh_token", http_status=400, oauth_error="invalid_grant")

    async def one_request() -> BaseException | None:
        async with factory() as session:
            account = await session.get(GmbAccount, account_id)
            try:
                await _service(session, SlowInvalidGrant(), events).get_valid_access_token(account)
            except GoogleOAuthGrantInvalidError as exc:
                await session.rollback()
                return exc
            return None

    results = await asyncio.wait_for(asyncio.gather(*(one_request() for _ in range(5))), timeout=20)

    assert all(isinstance(r, GoogleOAuthGrantInvalidError) for r in results)
    assert await _committed_connected(factory, account_id) is False
    assert len(_status_events(events)) == 1


async def test_caller_holding_the_row_lock_does_not_deadlock(engine_sessions):
    """A caller whose own transaction already updated the account row (e.g. a
    worker that flushed an earlier refresh) holds its lock; the independent
    retirement transaction must give up quickly (lock_timeout) instead of
    waiting forever, and the caller's own commit then carries the flag."""
    factory, seed = engine_sessions
    account_id = await seed()
    events = FakeEventPublisher()
    client = FakeGoogleBusinessProfileClient()
    client.refresh_should_fail = True

    async with factory() as session:
        account = await session.get(GmbAccount, account_id)
        account.last_refreshed_at = datetime.now(timezone.utc)
        await session.flush()  # row lock now held by this transaction

        started = asyncio.get_running_loop().time()
        with pytest.raises(GoogleOAuthGrantInvalidError):
            await asyncio.wait_for(_service(session, client, events).force_refresh_access_token(account), timeout=15)
        assert asyncio.get_running_loop().time() - started < 10

        assert account.connected is False
        await session.commit()  # a worker commits its pass

    assert await _committed_connected(factory, account_id) is False
    assert _status_events(events) == []  # not committed by the retirement itself
