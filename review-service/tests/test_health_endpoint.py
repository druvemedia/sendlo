"""RC-9: `GET /health`'s `outbox_publishing` signal.

Real HTTP via `TestClient`, real committed `review_outbox` rows via
`database.session_scope()` (own `asyncio.run` loop, dispose before opening
the client) — same posture as `test_outbox_publisher.py`, which this file's
seeding helpers mirror, since `/health` reads the real committed table, not
the rollback `db_session` fixture.
"""

import asyncio
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.enums import OutboxStatus
from app.models.review_outbox import ReviewOutbox
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from sendlo_shared.event_bus import ReviewRatingSelectedEvent
from sendlo_shared.redis import RedisClient
from sendlo_shared.utils import utcnow


@pytest.fixture(autouse=True)
def _fresh_redis(monkeypatch):
    # `/health` calls `app.main.redis_client.check_connection()` — a fresh
    # client per test keeps its connection pool bound to *this* test's
    # event loop, same reasoning as every other file that opens more than
    # one `TestClient(app)` context in a session.
    monkeypatch.setattr("app.main.redis_client", RedisClient(get_settings().redis_url))


def _event() -> ReviewRatingSelectedEvent:
    return ReviewRatingSelectedEvent(
        business_id=str(uuid.uuid4()),
        location_id=str(uuid.uuid4()),
        campaign_id=str(uuid.uuid4()),
        session_id=str(uuid.uuid4()),
        rating=5,
        route="GOOGLE",
    )


async def _wipe() -> None:
    async with database.session_scope() as session:
        await session.execute(ReviewOutbox.__table__.delete())


async def _seed(status: OutboxStatus, *, created_days_ago: float = 0.0) -> None:
    async with database.session_scope() as session:
        row = await ReviewOutboxRepository(session).enqueue(_event())
        values = {"processing_status": status}
        if created_days_ago:
            values["created_at"] = utcnow() - timedelta(days=created_days_ago)
        await session.execute(
            update(ReviewOutbox).where(ReviewOutbox.id == row.id).values(**values)
        )


def test_health_reports_outbox_publishing_healthy_when_quiet():
    async def impl():
        await _wipe()
        await database.dispose()

    asyncio.run(impl())

    with TestClient(app) as client:
        body = client.get("/health").json()["data"]

    assert body["dependencies"]["outbox_publishing"] == "healthy"
    assert body["status"] == "healthy"


def test_health_reports_outbox_publishing_healthy_below_thresholds():
    settings = get_settings()

    async def impl():
        await _wipe()
        # A couple of FAILED rows and one PENDING row created just now —
        # both comfortably inside tolerance; must not flip health.
        for _ in range(max(settings.outbox_failed_alert_threshold - 1, 0)):
            await _seed(OutboxStatus.FAILED)
        await _seed(OutboxStatus.PENDING)
        await database.dispose()

    async def cleanup():
        await _wipe()
        await database.dispose()

    asyncio.run(impl())
    try:
        with TestClient(app) as client:
            body = client.get("/health").json()["data"]
        assert body["dependencies"]["outbox_publishing"] == "healthy"
    finally:
        asyncio.run(cleanup())


def test_health_reports_outbox_publishing_unhealthy_over_failed_threshold():
    settings = get_settings()

    async def impl():
        await _wipe()
        for _ in range(settings.outbox_failed_alert_threshold):
            await _seed(OutboxStatus.FAILED)
        await database.dispose()

    async def cleanup():
        await _wipe()
        await database.dispose()

    asyncio.run(impl())
    try:
        with TestClient(app) as client:
            body = client.get("/health").json()["data"]
        assert body["dependencies"]["outbox_publishing"] == "unhealthy"
        assert body["status"] == "degraded"
    finally:
        asyncio.run(cleanup())


def test_health_reports_outbox_publishing_unhealthy_when_pending_is_stale():
    settings = get_settings()
    stale_days = settings.outbox_stale_pending_seconds / 86400 + 1

    async def impl():
        await _wipe()
        await _seed(OutboxStatus.PENDING, created_days_ago=stale_days)
        await database.dispose()

    async def cleanup():
        await _wipe()
        await database.dispose()

    asyncio.run(impl())
    try:
        with TestClient(app) as client:
            body = client.get("/health").json()["data"]
        assert body["dependencies"]["outbox_publishing"] == "unhealthy"
    finally:
        asyncio.run(cleanup())
