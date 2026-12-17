"""Shared pytest fixtures for admin-service.

`db_session` runs each test inside an outer transaction that is always
rolled back, so tests can freely call `session.flush()`/`commit()` (via
`join_transaction_mode="create_savepoint"`) against the real, migrated
`admin` schema without leaving any data behind — including the RBAC
reference data (`admin_roles`/`permissions`/`role_permissions`) seeded by
the init migration, which every test can rely on already existing.

`_dispose_shared_database_pool_between_tests` (autouse) addresses the same
cross-event-loop issue documented in `analytics-service/tests/conftest.py`:
this suite mixes `db_session` (pytest-asyncio's per-function loop) with
`TestClient`-based API tests (TestClient's own internal anyio loop) against
the same module-level `database` singleton — without disposing the pool
between tests, a connection pooled under one test's loop gets checked out
again under a later test's different loop and fails with "attached to a
different loop."
"""

import asyncio
from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.db.session import database
from tests._helpers import FakeOtpClient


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


@pytest.fixture
def otp():
    """Replaces the code endpoints of auth-service and lifts the per-IP
    limits, which every test would otherwise share (one client address)."""
    from app.api import deps
    from app.main import app

    fake = FakeOtpClient()
    overrides = {
        deps.get_auth_service_client: lambda: fake,
        deps.otp_request_rate_limit: lambda: None,
        deps.otp_verify_rate_limit: lambda: None,
    }
    app.dependency_overrides.update(overrides)
    yield fake
    for dependency in overrides:
        app.dependency_overrides.pop(dependency, None)
