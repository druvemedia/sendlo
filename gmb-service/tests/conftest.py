"""Shared pytest fixtures for gmb-service.

`db_session` runs each test inside an outer transaction that is always
rolled back, so tests can freely call `session.flush()`/`commit()` (via
`join_transaction_mode="create_savepoint"`) against the real, migrated
`gmb` schema without leaving any data behind. Identical shape to
instagram-service's `conftest.py`.
"""

from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings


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
