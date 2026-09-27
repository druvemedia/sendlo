"""Shared pytest fixtures for gmb-service.

`db_session` runs each test inside an outer transaction that is always
rolled back, so tests can freely call `session.flush()`/`commit()` (via
`join_transaction_mode="create_savepoint"`) against the real, migrated
`gmb` schema without leaving any data behind. Identical shape to
instagram-service's `conftest.py`.

`safe_close_redis_client` (GMB-10G-FIX-1) is the shared teardown helper for
tests that close `app.core.redis.redis_client` — see its own docstring for the
event-loop lifecycle problem it exists to solve.
"""

from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.tests")


@pytest_asyncio.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    settings = get_settings()
    engine = create_async_engine(settings.database_url)

    async with engine.connect() as connection:
        outer_transaction = await connection.begin()
        session_factory = async_sessionmaker(
            bind=connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        async with session_factory() as session:
            yield session
        await outer_transaction.rollback()

    await engine.dispose()


async def safe_close_redis_client(client) -> None:
    """GMB-10G-FIX-1: the correct shared teardown for a test that closes
    `app.core.redis.redis_client` — the process-wide singleton several worker/
    race test files (both 10F and 10G) import directly (`from app.core.redis
    import redis_client`) so their own tests exercise the SAME client the real
    worker entrypoints use by default.

    Root cause of `RuntimeError: Event loop is closed` at that `close()` call:
    pytest-asyncio gives EVERY test function its own fresh event loop (no
    `asyncio_default_fixture_loop_scope` is configured anywhere in this repo, so
    the function-scoped default applies), but `redis_client` is a single
    MODULE-LEVEL object shared across the whole test session. `RedisClient
    .close()` (`sendlo_shared.redis.RedisClient`) calls `self.client.aclose()`
    then `self._pool.disconnect()`, both of which ultimately reach
    `asyncio.selector_events.close() -> loop.call_soon(...)` on the transport
    that first connection was opened on. Once THAT loop is destroyed (pytest-
    asyncio tears it down at the end of the test that first used the
    connection), any LATER test's `close()` call — same singleton, new loop —
    hits `call_soon` on the now-dead loop and `RuntimeError('Event loop is
    closed')` is raised deep inside asyncio, not from Redis itself. This is a
    test-harness-only failure mode: production code holds exactly one event
    loop for the service's whole process lifetime, so `close()` there is always
    called on the loop that created the connection — the mismatch this guards
    against cannot occur outside this exact multi-event-loop test pattern.

    By the time this fires, the connection's underlying transport is already
    invalid garbage on a destroyed loop — there is nothing left to actually
    clean up, so skipping the close is not a resource leak. This is why the
    exact string is checked rather than catching `RuntimeError` broadly: any
    OTHER `RuntimeError` (or any other exception) from a real close failure
    still propagates and fails the test, exactly as before.
    """
    try:
        await client.close()
    except RuntimeError as exc:
        if str(exc) != "Event loop is closed":
            raise
        logger.debug("redis_client.close_skipped_dead_loop")


@pytest.fixture(autouse=True)
def recovery_backoffs(monkeypatch) -> list[float]:
    """The immediate `updateReply`-404 recovery pauses briefly (`GMB_REPLY_WRITE_404_RECOVERY_
    DELAY_SECONDS`, default 3 s) before re-reading the review. Tests must not really sleep, so the
    pause is replaced by a recorder; a test that cares injects this fixture and asserts on the
    requested delays. (`tests/test_gmb_review_write_404_immediate_recovery.py` also exercises the
    real `asyncio.sleep` path.)"""
    from app.services.gmb_reply_generation_service import GmbReplyGenerationService

    recorded: list[float] = []

    async def _record(self, seconds: float) -> None:  # noqa: ARG001
        recorded.append(seconds)

    monkeypatch.setattr(GmbReplyGenerationService, "_recovery_backoff", _record)
    return recorded
