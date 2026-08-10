"""Shared pytest fixtures for analytics-service.

`db_session` runs each test inside an outer transaction that is always
rolled back, so tests can freely call `session.flush()`/`commit()` (via
`join_transaction_mode="create_savepoint"`) against the real, migrated
`analytics` schema without leaving any data behind.

`_dispose_shared_database_pool_between_tests` (autouse) addresses a
separate, real issue: several test files use the app's own module-level
`database` singleton directly (`database.session_scope()`, real committed
sessions — required for tests that span multiple "requests," e.g. the
aggregation-worker tests, and for `TestClient`-based API tests). asyncpg
connections are bound to the event loop they were created on, but this
suite mixes three different loop-creation mechanisms across test functions
(pytest-asyncio's per-function loop for `async def` tests, `TestClient`'s
own internal anyio portal, and plain `asyncio.run()` in a few sync seed
helpers) — without disposing the pool between tests, a connection pooled
under one test's loop gets checked out again under a later test's
*different* loop and fails with "got Future ... attached to a different
loop." Disposing after every test forces the next checkout to open a fresh
connection on whatever loop is current — the same mitigation this
codebase already applies in `test_media_url_refresh_worker.py`'s own
isolation fixture.
"""

import asyncio
from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.db.session import database


@pytest.fixture(autouse=True)
def _dispose_shared_database_pool_between_tests():
    yield
    asyncio.run(database.dispose())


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
