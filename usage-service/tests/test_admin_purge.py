"""Sendlo V1.1.3 — usage-service account-deletion purge
(`DELETE /api/v1/internal/users/{user_id}/purge`): ledger, periods and the
shared Redis usage counters of ONE user, nothing of anyone else's.
Real Postgres + Redis, through the real app."""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import redis as sync_redis
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.config import get_settings
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from app.main import app
from app.models.usage_period import UsagePeriod
from app.repositories.usage_ledger_repository import UsageLedgerRepository
from app.repositories.usage_period_repository import UsagePeriodRepository
from sendlo_shared.usage.gate import usage_counter_key

settings = get_settings()


def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": "system:account-deletion-worker",
    }


def _session_engine():
    """Own throwaway engine — never the app's loop-bound `database` pool,
    which the TestClient's event loop also uses."""
    return create_async_engine(settings.database_url)


def _seed(user_id: uuid.UUID) -> None:
    async def run():
        now = datetime.now(timezone.utc)
        engine = _session_engine()
        async with AsyncSession(engine, expire_on_commit=False) as session:
            period = await UsagePeriodRepository(session).create(
                UsagePeriod(user_id=user_id, period_start=now, period_end=now + timedelta(days=30))
            )
            await UsageLedgerRepository(session).record_if_not_duplicate(
                event_id=f"evt-{uuid.uuid4().hex}", user_id=user_id, usage_period_id=period.id, metric="monthly_dm",
                quantity=3, occurred_at=now, source_event_name="dm.sent",
            )
            await session.commit()
        await engine.dispose()
        return period.id

    period_id = asyncio.run(run())
    sync_redis.Redis.from_url(settings.redis_url).set(usage_counter_key(str(user_id), "monthly_dm", str(period_id)), 3)


def _counts(user_id: uuid.UUID) -> tuple[int, int, int]:
    async def q():
        engine = _session_engine()
        async with engine.connect() as s:
            ledger = await s.scalar(text("SELECT count(*) FROM usage.usage_ledger WHERE user_id = :u"), {"u": user_id})
            periods = await s.scalar(text("SELECT count(*) FROM usage.usage_periods WHERE user_id = :u"), {"u": user_id})
        await engine.dispose()
        return ledger, periods

    ledger, periods = asyncio.run(q())
    keys = len(list(sync_redis.Redis.from_url(settings.redis_url).scan_iter(match=f"usage:{user_id}:*")))
    return ledger, periods, keys


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def test_purge_requires_the_admin_service_credential(client):
    assert client.delete(f"/api/v1/internal/users/{uuid.uuid4()}/purge").status_code == 401


def test_purge_removes_only_that_users_usage_and_is_idempotent(client):
    target, bystander = uuid.uuid4(), uuid.uuid4()
    _seed(target)
    _seed(bystander)

    first = client.delete(f"/api/v1/internal/users/{target}/purge", headers=_headers())
    assert first.status_code == 200
    assert first.json()["data"] == {"usage_ledger_deleted": 1, "usage_periods_deleted": 1, "usage_counters_deleted": 1,
                                   "purged_subject_tombstone_new": 1}  # H1: late-event guard written
    assert _counts(target) == (0, 0, 0)
    assert _counts(bystander) == (1, 1, 1)  # nobody else touched

    again = client.delete(f"/api/v1/internal/users/{target}/purge", headers=_headers())
    assert again.status_code == 200
    assert again.json()["data"] == {"usage_ledger_deleted": 0, "usage_periods_deleted": 0, "usage_counters_deleted": 0,
                                   "purged_subject_tombstone_new": 0}  # idempotent: tombstone already there
    client.delete(f"/api/v1/internal/users/{bystander}/purge", headers=_headers())  # cleanup


def test_missing_user_is_a_successful_no_op(client):
    r = client.delete(f"/api/v1/internal/users/{uuid.uuid4()}/purge", headers=_headers())
    assert r.status_code == 200 and r.json()["data"]["usage_ledger_deleted"] == 0
