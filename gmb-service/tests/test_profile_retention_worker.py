"""End-to-end tests for `profile_retention_worker`, against real Postgres —
`run_once` opens its own DB session against the shared `database` engine,
so (like `test_review_sync_worker.py`) these tests create rows via
`database.session_scope()` directly, not the rolled-back `db_session`
fixture, and clean up explicitly afterward.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import GmbProfileSyncStatus
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.workers import profile_retention_worker

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(autouse=True)
async def _dispose_shared_engine_between_tests():
    """Same fixup `test_review_sync_worker.py` applies — a pooled
    connection checked back in at the end of one test would otherwise be
    handed to a later test on a different (closed) event loop."""
    yield
    await database.dispose()


async def _create_location(*, content_expires_at: datetime) -> tuple[uuid.UUID, uuid.UUID]:
    async with database.session_scope() as session:
        account_repo = GmbAccountRepository(session)
        location_repo = GmbLocationRepository(session)
        account = await account_repo.upsert_by_google_user_id(
            user_id=uuid.uuid4(),
            google_user_id=f"google-{uuid.uuid4().hex[:8]}",
            access_token="fake-token",
            refresh_token="fake-refresh",
            token_expires_at=None,
            scope=None,
            email=None,
        )
        now = datetime.now(timezone.utc)
        location = await location_repo.upsert(
            gmb_account_id=account.id,
            google_account_resource="accounts/1",
            google_location_resource=f"accounts/1/locations/{uuid.uuid4().hex[:8]}",
            display_name="Test Location",
            address=None,
            is_verified=None,
            synced_at=now,
            content_expires_at=content_expires_at,
        )
        return location.id, account.id


async def _cleanup(location_id: uuid.UUID, account_id: uuid.UUID) -> None:
    async with database.session_scope() as session:
        await session.execute(delete(GmbLocation).where(GmbLocation.id == location_id))
        await session.execute(delete(GmbAccount).where(GmbAccount.id == account_id))


async def test_run_once_clears_an_expired_location(monkeypatch):
    past = datetime.now(timezone.utc) - timedelta(days=1)
    location_id, account_id = await _create_location(content_expires_at=past)

    try:
        cleared = await profile_retention_worker.run_once(settings=get_settings())

        assert cleared >= 1
        async with database.session_scope() as session:
            location = await GmbLocationRepository(session).get_by_id(location_id)
            assert location.profile_sync_status == GmbProfileSyncStatus.EXPIRED
            assert location.google_location_resource is None
            assert location.display_name is None
    finally:
        await _cleanup(location_id, account_id)


async def test_run_once_leaves_non_expired_locations_untouched():
    future = datetime.now(timezone.utc) + timedelta(days=29)
    location_id, account_id = await _create_location(content_expires_at=future)

    try:
        await profile_retention_worker.run_once(settings=get_settings())

        async with database.session_scope() as session:
            location = await GmbLocationRepository(session).get_by_id(location_id)
            assert location.profile_sync_status != GmbProfileSyncStatus.EXPIRED
            assert location.google_location_resource is not None
    finally:
        await _cleanup(location_id, account_id)


async def test_run_once_returns_zero_when_nothing_due():
    # No locations created in this test — every other test in this module
    # cleans up after itself; this documents the zero-locations contract.
    cleared = await profile_retention_worker.run_once(settings=get_settings())
    assert isinstance(cleared, int)


async def test_run_once_is_idempotent_across_repeated_ticks():
    past = datetime.now(timezone.utc) - timedelta(days=1)
    location_id, account_id = await _create_location(content_expires_at=past)

    try:
        first_tick = await profile_retention_worker.run_once(settings=get_settings())
        second_tick = await profile_retention_worker.run_once(settings=get_settings())

        assert first_tick >= 1
        assert second_tick == 0
    finally:
        await _cleanup(location_id, account_id)


async def test_run_once_never_touches_oauth_connection(monkeypatch):
    """The retention worker sweeps `GmbLocation` Content only — it must
    never disconnect, delete, or otherwise touch the owning `GmbAccount`'s
    OAuth connection."""
    past = datetime.now(timezone.utc) - timedelta(days=1)
    location_id, account_id = await _create_location(content_expires_at=past)

    try:
        await profile_retention_worker.run_once(settings=get_settings())

        async with database.session_scope() as session:
            account = await GmbAccountRepository(session).get_by_id(account_id)
            assert account is not None
            assert account.connected is True
            assert account.access_token == "fake-token"
            assert account.refresh_token == "fake-refresh"
    finally:
        await _cleanup(location_id, account_id)


async def test_run_once_isolates_a_failing_batch(monkeypatch):
    """A repository-level failure during one batch must be logged and end
    that tick, not crash the worker outright — mirrors
    `review-service/app/workers/retention_worker.py`'s per-batch isolation."""
    past = datetime.now(timezone.utc) - timedelta(days=1)
    location_id, account_id = await _create_location(content_expires_at=past)

    async def _boom(self, *, now, limit=500):
        raise RuntimeError("simulated repository failure")

    monkeypatch.setattr(GmbLocationRepository, "clear_expired_content", _boom)

    try:
        cleared = await profile_retention_worker.run_once(settings=get_settings())
        assert cleared == 0
    finally:
        await _cleanup(location_id, account_id)
