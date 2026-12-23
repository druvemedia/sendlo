"""What this service needs before it can really do its job (WA-2).

`/health` once reported "healthy" while the `whatsapp` schema did not exist
and no worker was running. Results are booleans only: no hostnames, no
revisions, no error texts.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from functools import lru_cache
from pathlib import Path

from alembic.script import ScriptDirectory
from sqlalchemy import text

from app.core.config import get_settings
from sendlo_shared.database import Database
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient

logger = get_logger("whatsapp-service.readiness")

INBOUND_CONSUMER = "whatsapp_inbound_consumer"
OUTBOUND_WORKER = "whatsapp_outbound_worker"

# Workers report every 15 s (`run_heartbeat`); four missed reports count as down.
HEARTBEAT_TTL_SECONDS = 60
CHECK_TIMEOUT_SECONDS = 3.0

_ALEMBIC_DIR = Path(__file__).resolve().parents[2] / "alembic"


def _heartbeat_key(worker: str) -> str:
    return f"whatsapp:worker_heartbeat:{worker}"


@lru_cache
def _code_revisions() -> tuple[str, frozenset[str]]:
    """The newest migration in this image, and all migrations it knows."""
    script = ScriptDirectory(str(_ALEMBIC_DIR))
    return script.get_current_head(), frozenset(revision.revision for revision in script.walk_revisions())


async def schema_is_current(database: Database) -> bool:
    """False if the schema is missing or behind this code. A revision this
    code does not know means the database is ahead (a rolled-back release),
    which additive migrations allow."""
    head, known = _code_revisions()
    schema = get_settings().postgres_schema
    async with database.session_scope() as session:
        if await session.scalar(text("SELECT to_regclass(:name)"), {"name": f'"{schema}".alembic_version'}) is None:
            return False
        revision = await session.scalar(text(f'SELECT version_num FROM "{schema}".alembic_version'))
    return revision is not None and (revision == head or revision not in known)


def reporting_health(
    worker: str, is_healthy: Callable[[], Awaitable[bool]], redis_client: RedisClient
) -> Callable[[], Awaitable[bool]]:
    """Wrap a worker's own health check so a healthy result is also visible to
    the API process. Failing to report never makes the worker unhealthy."""

    async def check() -> bool:
        healthy = await is_healthy()
        if healthy:
            try:
                await asyncio.wait_for(
                    redis_client.client.set(_heartbeat_key(worker), int(time.time()), ex=HEARTBEAT_TTL_SECONDS),
                    CHECK_TIMEOUT_SECONDS,
                )
            except Exception as exc:  # noqa: BLE001 - reporting must never affect the worker
                logger.warning("worker_heartbeat.report_failed", extra={"exception_type": type(exc).__name__})
        return healthy

    return check


async def _worker_is_reporting(redis_client: RedisClient, worker: str) -> bool:
    return bool(await redis_client.client.exists(_heartbeat_key(worker)))


async def _safely(check: Awaitable[bool]) -> bool:
    try:
        return bool(await asyncio.wait_for(check, CHECK_TIMEOUT_SECONDS))
    except Exception:  # noqa: BLE001 - a check that fails or hangs means "not healthy"
        return False


async def check_components(database: Database, redis_client: RedisClient) -> dict[str, bool]:
    checks = {
        "database": database.check_connection(),
        "redis": redis_client.check_connection(),
        "schema": schema_is_current(database),
        INBOUND_CONSUMER: _worker_is_reporting(redis_client, INBOUND_CONSUMER),
        OUTBOUND_WORKER: _worker_is_reporting(redis_client, OUTBOUND_WORKER),
    }
    results = await asyncio.gather(*(_safely(check) for check in checks.values()))
    return dict(zip(checks, results, strict=True))
