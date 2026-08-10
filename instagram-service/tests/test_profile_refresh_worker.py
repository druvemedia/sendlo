"""End-to-end tests for `profile_refresh_worker`, against real Postgres.
Meta itself is faked via `FakeInstagramGraphClient` swapped in for the
worker's module-level `graph_client` singleton (no real Meta credentials
in this environment) — same reasoning as `test_token_refresh_worker.py`.

Analytics Platform, Phase 2: a successful refresh now also publishes
`InstagramAccountProfileSnapshotEvent` via the worker's module-level
`rabbitmq_client`/`event_publisher` (see `app/workers/profile_refresh_worker.py`).
`_fresh_worker_connections` connects that RabbitMQ client before each test
(`run_once` — unlike `run_forever` — never calls `.connect()` itself, same
reasoning as `test_dm_delivery_worker.py`'s identical fixture) so `_refresh_one`'s
publish call doesn't raise `RabbitMQClient.connect() must be called before use`.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.db.session import database
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.workers import profile_refresh_worker
from sendlo_shared.exceptions import ExternalServiceException

from tests.fake_graph_client import FakeInstagramGraphClient


@pytest_asyncio.fixture(autouse=True)
async def _fresh_worker_connections():
    await profile_refresh_worker.rabbitmq_client.connect()
    yield
    await profile_refresh_worker.rabbitmq_client.close()


@pytest_asyncio.fixture(autouse=True)
async def _isolate_from_preexisting_accounts():
    """`run_once` processes every due account table-wide, by design — same
    as production. Without this, it also processes (and, via the
    monkeypatched fake graph client, overwrites with fake data) every
    REAL account already in this shared dev database, since
    `profile_refreshed_at` being a brand-new column means every
    pre-existing account starts out "due". Confirmed live: this corrupted
    the actual connected Instagram account's stored profile (username,
    name, follower count, etc.) with `FakeInstagramGraphClient`'s fixture
    data the first time this test file ran, before this fixture existed —
    repaired manually afterward, but the test itself needed fixing so it
    can't happen again. Marking every currently-due account as "just
    refreshed" (touches only `profile_refreshed_at`, nothing else) before
    each test means only that test's own freshly-created account is due.
    """
    async with database.session_scope() as session:
        repo = InstagramAccountRepository(session)
        now = datetime.now(timezone.utc)
        for account in await repo.get_by_profile_refresh_due(now):
            account.profile_refreshed_at = now
        await session.flush()

    yield
    await database.dispose()


@pytest_asyncio.fixture
async def fake_graph_client(monkeypatch):
    fake = FakeInstagramGraphClient()
    monkeypatch.setattr(profile_refresh_worker, "graph_client", fake)
    return fake


async def _create_account(*, profile_refreshed_at=None) -> tuple[uuid.UUID, str]:
    async with database.session_scope() as session:
        repo = InstagramAccountRepository(session)
        instagram_user_id = f"ig-{uuid.uuid4().hex[:8]}"
        account = await repo.upsert_by_instagram_user_id(
            user_id=uuid.uuid4(), instagram_user_id=instagram_user_id, access_token="fake-ig-token"
        )
        account.profile_refreshed_at = profile_refreshed_at
        await repo.save(account)
        return account.id, instagram_user_id


async def _fetch(account_id: uuid.UUID):
    async with database.session_scope() as session:
        return await InstagramAccountRepository(session).get_by_id(account_id)


@pytest.mark.asyncio
async def test_run_once_refreshes_never_refreshed_accounts(fake_graph_client):
    account_id, _ = await _create_account(profile_refreshed_at=None)

    processed = await profile_refresh_worker.run_once(settings=get_settings())

    assert processed >= 1
    account = await _fetch(account_id)
    assert account.followers_count == fake_graph_client.account_details["followers_count"]
    assert account.profile_picture_url == fake_graph_client.account_details["profile_picture_url"]
    assert account.profile_refreshed_at is not None


@pytest.mark.asyncio
async def test_run_once_ignores_recently_refreshed_accounts(fake_graph_client):
    account_id, _ = await _create_account(
        profile_refreshed_at=datetime.now(timezone.utc) - timedelta(hours=1)
    )

    await profile_refresh_worker.run_once(settings=get_settings())

    account = await _fetch(account_id)
    assert account.followers_count is None  # never touched


@pytest.mark.asyncio
async def test_run_once_advances_profile_refreshed_at_even_on_fetch_failure(fake_graph_client):
    """A permanently-failing account (revoked token, deleted account, ...)
    must not stay perpetually "due" — otherwise `run_once` never returns 0
    and `run_forever` never sleeps, hammering Meta in a tight, backoff-free
    loop. Confirmed live against real leftover test-fixture accounts with
    invalid tokens before this fix existed.
    """
    fake_graph_client.raise_on_get_account_details = ExternalServiceException("Meta API 500")
    account_id, _ = await _create_account(profile_refreshed_at=None)

    await profile_refresh_worker.run_once(settings=get_settings())

    account = await _fetch(account_id)
    assert account.profile_refreshed_at is not None  # advanced despite the failure
    assert account.followers_count is None  # no data was actually stored, though
    assert account.connected is True  # unlike token refresh, a fetch failure never disconnects
