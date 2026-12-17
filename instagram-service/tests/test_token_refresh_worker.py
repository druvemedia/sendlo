"""End-to-end tests for `token_refresh_worker`, against real Postgres and
real RabbitMQ (`InstagramStatusChangedEvent` actually published) — not
mocked. Meta itself is faked via `FakeInstagramGraphClient` swapped in for
the worker's module-level `graph_client` singleton (no real Meta
credentials in this environment).

Deliberately does NOT use the `db_session` rollback fixture: the worker
opens its own DB session from the shared `database` singleton (a separate
connection), so test data must be genuinely committed to be visible to it —
same reasoning as `test_dm_delivery_worker.py`/`test_outbox_worker.py`.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.db.session import database
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.services.graph_client import TokenRefreshError, TokenRefreshFailure
from app.workers import token_refresh_worker
from sendlo_shared.event_bus import EventConsumer, InstagramStatusChangedEvent
from sendlo_shared.rabbitmq import RabbitMQClient
from sendlo_shared.redis import RedisClient

from tests.fake_graph_client import FakeInstagramGraphClient

RABBITMQ_URL = get_settings().rabbitmq_url


@pytest_asyncio.fixture(autouse=True)
async def _fresh_worker_connections():
    await token_refresh_worker.rabbitmq_client.connect()
    yield
    await token_refresh_worker.rabbitmq_client.close()
    await database.dispose()


@pytest_asyncio.fixture(autouse=True)
async def _fresh_redis_client():
    token_refresh_worker.redis_client = RedisClient(get_settings().redis_url)
    yield
    await token_refresh_worker.redis_client.close()


@pytest_asyncio.fixture(autouse=True)
async def _isolate_from_preexisting_accounts():
    """`run_once` processes every due account table-wide, by design — same
    as production. Without this, a REAL account already in this shared dev
    database whose token happens to fall within the refresh window at test
    time would also be processed (refreshed, or even disconnected on the
    failure-path test) using the monkeypatched fake graph client. Same
    class of bug confirmed live in `test_profile_refresh_worker.py` — fixed
    here proactively before it has a chance to happen with a real token
    expiry coincidence.
    """
    settings = get_settings()
    cutoff = datetime.now(timezone.utc) + timedelta(days=settings.token_refresh_before_expiry_days)
    async with database.session_scope() as session:
        repo = InstagramAccountRepository(session)
        for account in await repo.get_by_token_expiring_before(cutoff):
            account.token_expires_at = datetime.now(timezone.utc) + timedelta(days=365)
        await session.flush()
    yield


@pytest_asyncio.fixture
async def fake_graph_client(monkeypatch):
    fake = FakeInstagramGraphClient()
    monkeypatch.setattr(token_refresh_worker, "graph_client", fake)
    return fake


async def _create_account(*, expires_in_days: float) -> tuple[uuid.UUID, str]:
    async with database.session_scope() as session:
        repo = InstagramAccountRepository(session)
        instagram_user_id = f"ig-{uuid.uuid4().hex[:8]}"
        account = await repo.upsert_by_instagram_user_id(
            user_id=uuid.uuid4(),
            instagram_user_id=instagram_user_id,
            access_token="long-lived-token",
        )
        account.token_expires_at = datetime.now(timezone.utc) + timedelta(days=expires_in_days)
        await repo.save(account)
        return account.id, instagram_user_id


async def _fetch(account_id: uuid.UUID):
    async with database.session_scope() as session:
        return await InstagramAccountRepository(session).get_by_id(account_id)


@pytest.mark.asyncio
async def test_run_once_refreshes_accounts_expiring_soon(fake_graph_client):
    account_id, _ = await _create_account(expires_in_days=1)

    observer_rabbitmq = RabbitMQClient(RABBITMQ_URL)
    await observer_rabbitmq.connect()
    observer_consumer = EventConsumer(observer_rabbitmq)
    received: list[InstagramStatusChangedEvent] = []

    async def handler(event):
        received.append(event)

    queue_name = f"test-token-refresh-observer-{uuid.uuid4().hex[:8]}"
    await observer_consumer.consume(
        queue_name=queue_name, routing_keys=["instagram_status.changed"], handler=handler
    )

    processed = await token_refresh_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    assert processed >= 1
    account = await _fetch(account_id)
    assert account.connected is True
    assert account.access_token == fake_graph_client.next_refresh_token
    assert account.token_expires_at > datetime.now(timezone.utc) + timedelta(days=59)
    assert fake_graph_client.refresh_calls == ["long-lived-token"]

    assert any(e.connected is True and e.token_expired is False for e in received)
    await observer_rabbitmq.close()


@pytest.mark.asyncio
async def test_run_once_ignores_accounts_not_yet_due(fake_graph_client):
    account_id, _ = await _create_account(expires_in_days=45)

    await token_refresh_worker.run_once(settings=get_settings())

    account = await _fetch(account_id)
    assert fake_graph_client.refresh_calls == []
    assert account.access_token == "long-lived-token"


@pytest.mark.asyncio
async def test_run_once_disconnects_account_when_meta_rejects_the_token(fake_graph_client):
    """Every other kind of failure: `test_token_refresh_resilience.py`."""
    fake_graph_client.raise_on_refresh = TokenRefreshError(
        "Token has been revoked", failure=TokenRefreshFailure.REAUTH_REQUIRED
    )
    account_id, instagram_user_id = await _create_account(expires_in_days=1)

    await token_refresh_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.2)

    account = await _fetch(account_id)
    assert account.connected is False
