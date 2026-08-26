"""Phase 0C Stage 3, item 2: `Database.check_connection()` and
`RedisClient.check_connection()` previously failed completely silently
(`except Exception: return False`) — a down dependency was only ever
visible as a boolean flip in a `/health` response, never in the logs. Both
now log one `logger.warning(...)` before returning `False`, carrying only
the exception's class name — never `str(exc)`/the connection URL, since a
driver's exception message can embed the DSN (including credentials).

No real Postgres/Redis needed: pointing at `localhost:1` (a port nothing
ever listens on) reliably produces a real connection failure.
"""

import pytest

from sendlo_shared.database import Database
from sendlo_shared.redis import RedisClient

_FAKE_POSTGRES_URL = "postgresql+asyncpg://user:super-secret-password@localhost:1/nonexistent"
_FAKE_REDIS_URL = "redis://:super-secret-password@localhost:1/0"


@pytest.mark.asyncio
async def test_database_check_connection_returns_false_on_failure():
    db = Database(_FAKE_POSTGRES_URL)
    assert await db.check_connection() is False
    await db.dispose()


@pytest.mark.asyncio
async def test_database_check_connection_logs_a_warning_with_no_secrets(caplog):
    db = Database(_FAKE_POSTGRES_URL)

    with caplog.at_level("WARNING", logger="sendlo.database"):
        await db.check_connection()

    warnings = [r for r in caplog.records if r.getMessage() == "database.check_connection_failed"]
    assert len(warnings) == 1
    assert "error_type" in warnings[0].__dict__
    assert warnings[0].error_type  # non-empty class name

    serialized = str(warnings[0].__dict__)
    assert "super-secret-password" not in serialized
    assert _FAKE_POSTGRES_URL not in serialized
    await db.dispose()


@pytest.mark.asyncio
async def test_redis_check_connection_returns_false_on_failure():
    client = RedisClient(_FAKE_REDIS_URL)
    assert await client.check_connection() is False
    await client.close()


@pytest.mark.asyncio
async def test_redis_check_connection_logs_a_warning_with_no_secrets(caplog):
    client = RedisClient(_FAKE_REDIS_URL)

    with caplog.at_level("WARNING", logger="sendlo.redis"):
        await client.check_connection()

    warnings = [r for r in caplog.records if r.getMessage() == "redis.check_connection_failed"]
    assert len(warnings) == 1
    assert "error_type" in warnings[0].__dict__
    assert warnings[0].error_type  # non-empty class name

    serialized = str(warnings[0].__dict__)
    assert "super-secret-password" not in serialized
    assert _FAKE_REDIS_URL not in serialized
    await client.close()
