"""Shared pytest fixtures for usage-service.

`db_session` runs each test inside an outer transaction that is always
rolled back, so tests can freely call `session.flush()`/`commit()` (via
`join_transaction_mode="create_savepoint"`) against the real, migrated
`usage` schema without leaving any data behind. Identical to every other
service's `conftest.py` in this codebase (e.g. admin-service's) — same
cross-event-loop pool-disposal reasoning applies once this service grows
API-layer tests mixing `TestClient` with `db_session`.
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
