"""Liveness, readiness and worker reporting (WA-2)."""

import asyncio

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

import app.main as main_module
import app.services.readiness as readiness
import app.workers.whatsapp_outbound_worker as outbound_worker
from app.core.config import get_settings
from app.main import app
from sendlo_shared.database import Database
from sendlo_shared.redis import RedisClient
from tests.redis_test_utils import isolated_redis_url

WORKERS = (readiness.INBOUND_CONSUMER, readiness.OUTBOUND_WORKER)


@pytest.fixture
def isolated(monkeypatch):
    """Fresh clients for the app's own health routes; returns a function that sets which workers have reported."""
    redis_client = RedisClient(isolated_redis_url())
    database = Database(get_settings().database_url)
    monkeypatch.setattr(main_module, "redis_client", redis_client)
    monkeypatch.setattr(main_module, "database", database)

    def report(*workers: str) -> None:
        async def run() -> None:
            client = RedisClient(isolated_redis_url())
            await client.client.delete(*(readiness._heartbeat_key(worker) for worker in WORKERS))
            for worker in workers:
                await readiness.reporting_health(worker, _true, client)()
            await client.close()

        asyncio.run(run())

    report()
    yield report
    report()


async def _true() -> bool:
    return True


async def _false() -> bool:
    return False


def _get(path: str):
    with TestClient(app) as client:
        return client.get(path)


def test_ready_when_everything_works(isolated):
    isolated(*WORKERS)
    response = _get("/health/ready")
    assert response.status_code == 200, response.json()
    assert response.json()["data"]["status"] == "ready"
    assert set(response.json()["data"]["components"]) == {"database", "redis", "schema", *WORKERS}


@pytest.mark.parametrize("missing", WORKERS)
def test_not_ready_when_a_worker_does_not_report(isolated, missing):
    isolated(*(worker for worker in WORKERS if worker != missing))
    response = _get("/health/ready")
    assert response.status_code == 503
    assert response.json()["success"] is False
    unhealthy = {name for name, state in response.json()["data"]["components"].items() if state == "unhealthy"}
    assert unhealthy == {missing}


def test_health_shows_the_new_components_and_still_answers_200(isolated):
    response = _get("/health")
    assert response.status_code == 200
    assert response.json()["data"]["status"] == "degraded"
    assert response.json()["data"]["dependencies"]["database"] == "healthy"
    assert response.json()["data"]["dependencies"][readiness.OUTBOUND_WORKER] == "unhealthy"


def test_database_down_is_not_ready_but_alive_and_leaks_nothing(isolated, monkeypatch):
    isolated(*WORKERS)
    monkeypatch.setattr(
        main_module, "database", Database("postgresql+asyncpg://someuser:top-secret@127.0.0.1:1/somedb")
    )
    ready = _get("/health/ready")
    assert ready.status_code == 503
    assert ready.json()["data"]["components"]["schema"] == "unhealthy"
    assert not any(word in ready.text for word in ("top-secret", "someuser", "127.0.0.1", "somedb"))
    assert _get("/health/live").status_code == 200


def test_a_hanging_dependency_counts_as_unhealthy(isolated, monkeypatch):
    async def hang(*_args):
        await asyncio.sleep(60)

    isolated(*WORKERS)
    monkeypatch.setattr(readiness, "CHECK_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(readiness, "schema_is_current", hang)
    assert _get("/health/ready").json()["data"]["components"]["schema"] == "unhealthy"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "revision,expected",
    [
        ("HEAD", True),
        ("c4a1f9d2e6b8", False),  # known but old: migrations are missing
        ("ffffffffffff", True),  # unknown: the database is ahead after a rollback of the code
        (None, False),  # version table exists but is empty
        ("NO TABLE", False),
        ("NO SCHEMA", False),
    ],
)
async def test_schema_revision(monkeypatch, revision, expected):
    schema = "wa_readiness_test"
    database = Database(get_settings().database_url)
    monkeypatch.setattr(readiness, "get_settings", lambda: get_settings().model_copy(update={"postgres_schema": schema}))
    try:
        async with database.session_scope() as session:
            await session.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
            if revision != "NO SCHEMA":
                await session.execute(text(f"CREATE SCHEMA {schema}"))
            if revision not in ("NO SCHEMA", "NO TABLE"):
                await session.execute(text(f"CREATE TABLE {schema}.alembic_version (version_num varchar(32))"))
                if revision is not None:
                    value = readiness._code_revisions()[0] if revision == "HEAD" else revision
                    await session.execute(text(f"INSERT INTO {schema}.alembic_version VALUES (:v)"), {"v": value})
        assert await readiness.schema_is_current(database) is expected
    finally:
        async with database.session_scope() as session:
            await session.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await database.dispose()


@pytest.mark.asyncio
async def test_unhealthy_worker_does_not_report():
    client = RedisClient(isolated_redis_url())
    await client.client.delete(readiness._heartbeat_key("some-worker"))
    assert await readiness.reporting_health("some-worker", _false, client)() is False
    assert not await client.client.exists(readiness._heartbeat_key("some-worker"))
    assert await readiness.reporting_health("some-worker", _true, client)() is True
    assert 0 < await client.client.ttl(readiness._heartbeat_key("some-worker")) <= readiness.HEARTBEAT_TTL_SECONDS
    await client.close()


@pytest.mark.asyncio
async def test_failed_report_does_not_make_the_worker_unhealthy():
    class BrokenRedis:
        @property
        def client(self):
            raise ConnectionError("redis is down")

    assert await readiness.reporting_health("some-worker", _true, BrokenRedis())() is True


@pytest.mark.asyncio
async def test_stalled_outbound_worker_is_unhealthy(monkeypatch):
    monkeypatch.setattr(outbound_worker.database, "check_connection", _true)
    outbound_worker._mark_progress()
    assert await outbound_worker._is_healthy() is True
    monkeypatch.setattr(outbound_worker, "_STALL_THRESHOLD_SECONDS", -1.0)
    assert await outbound_worker._is_healthy() is False
