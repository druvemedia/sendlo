"""End-to-end Sendlo V1.1.2 tests: the account-deletion worker against the
REAL running auth-service (DB-clock lifecycle, SKIP LOCKED sweeps, the
auth purge guard) and the real admin API (health, re-arm). Only the
non-auth purge endpoints are faked (V1.1.3 owns real cleanup coverage).

Requests are seeded directly in the `auth` schema with the same DB-clock
expressions the repository uses, then moved in time with SQL (all three
deadline columns together, so the exact 7/14-day CHECKs hold).
"""

import uuid
from contextlib import asynccontextmanager

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.clients.auth_service_client import AuthServiceClient
from app.core.config import get_settings
from app.main import app
from app.services.account_deletion_worker_service import (
    FINAL_STEP,
    STEP_PLAN,
    V1_1_3_DEPENDENCIES,
    AccountDeletionWorkerService,
)
from tests._helpers import auth_header, create_real_admin
from tests.test_account_deletion_worker import ConfirmingGuard

pytestmark = pytest.mark.asyncio
settings = get_settings()
IMPLEMENTED = [s for s in STEP_PLAN if s not in V1_1_3_DEPENDENCIES]
TEST_BLOCKED = {"review-service:historical-retention": "test: dependency not implemented"}


class Recorder:
    def __init__(self, name, log):
        self.name, self.log = name, log

    async def __call__(self, **_):
        self.log.append(self.name)
        return {"data": {"purged": True}}


@pytest_asyncio.fixture
async def ctx():
    engine = create_async_engine(settings.database_url, pool_size=10)
    async with engine.begin() as conn:
        started = (await conn.execute(text("SELECT now()"))).scalar_one()
    seeded: list[tuple[uuid.UUID, uuid.UUID]] = []
    instances: list[str] = []

    @asynccontextmanager
    async def session():
        async with AsyncSession(engine, expire_on_commit=False) as s:
            try:
                yield s
                await s.commit()
            except Exception:
                await s.rollback()
                raise

    async def sql(statement, params=None):
        async with engine.begin() as conn:
            result = await conn.execute(text(statement), params or {})
            return result.all() if result.returns_rows else None

    async def seed(status: str, offset: str) -> tuple[str, str]:
        user_id, request_id = uuid.uuid4(), uuid.uuid4()
        await sql(
            "INSERT INTO auth.users (id, name, email, is_active, deletion_requested_at) VALUES (:u, 'E2E', :e, true, now())",
            {"u": user_id, "e": f"e2e-del-{uuid.uuid4().hex[:10]}@example.com"},
        )
        await sql(
            "INSERT INTO auth.account_deletion_requests (id, user_id, status, channel, requested_at, cancel_until, deadline_at, "
            "approved_at, decided_by_admin_id) VALUES (:r, :u, CAST(:s AS varchar), 'APP', "
            "now() + CAST(CAST(:o AS text) AS interval), "
            "now() + CAST(CAST(:o AS text) AS interval) + interval '7 days', "
            "now() + CAST(CAST(:o AS text) AS interval) + interval '14 days', "
            "CASE WHEN CAST(:s AS varchar) = 'APPROVED' THEN now() END, "
            "CASE WHEN CAST(:s AS varchar) = 'APPROVED' THEN 'sa-e2e' END)",
            {"r": request_id, "u": user_id, "s": status, "o": offset},
        )
        seeded.append((user_id, request_id))
        return str(user_id), str(request_id)

    def worker(log, *, plan=None, deps=None):
        auth = AuthServiceClient(settings)
        plan = plan if plan is not None else IMPLEMENTED
        deps = deps if deps is not None else {}
        clients = {s: Recorder(s, log) for s in plan if s not in deps and s != FINAL_STEP}
        clients[FINAL_STEP] = auth.purge_user  # REAL auth-service identity purge
        instance = f"e2e-{uuid.uuid4().hex[:8]}"
        instances.append(instance)
        return AccountDeletionWorkerService(
            settings=settings.model_copy(update={"account_deletion_overdue_grace_seconds": 0}),
            session_factory=session, auth_client=auth, purge_clients=clients, instance_id=instance,
            step_plan=plan, dependencies=deps,
            restriction_guard=ConfirmingGuard(),  # H1 / M-B: enforcement confirmed (refusals: *_preflight.py)
        )

    class C:
        pass

    c = C()
    c.seed, c.sql, c.worker = seed, sql, worker
    yield c

    async with engine.begin() as conn:
        # Every operation created during this test (the worker also
        # processes any other due request already in the local DB).
        await conn.execute(
            text("DELETE FROM admin.deletion_operations WHERE type = 'ACCOUNT_DELETION_REQUEST' AND started_at >= :t"),
            {"t": started},
        )
        for instance in instances:
            await conn.execute(text("DELETE FROM admin.worker_heartbeats WHERE instance_id = :i"), {"i": instance})
        for user_id, request_id in seeded:
            await conn.execute(text("DELETE FROM auth.account_deletion_requests WHERE id = :r"), {"r": request_id})
            await conn.execute(text("DELETE FROM auth.users WHERE id = :u"), {"u": user_id})
    await engine.dispose()


async def _request(ctx, request_id):
    return (await ctx.sql(
        "SELECT status, user_id, deletion_started_at FROM auth.account_deletion_requests WHERE id = :r", {"r": request_id}
    ))[0]


async def test_worker_drives_the_real_lifecycle_by_the_database_clock(ctx):
    log: list[str] = []
    _, day14 = await ctx.seed("PENDING", "-14 days")  # review deadline reached
    _, day13 = await ctx.seed("PENDING", "-13 days 23:59:00")  # not yet
    _, approved_day6 = await ctx.seed("APPROVED", "-6 days")  # early approval, window still open
    _, approved_day7 = await ctx.seed("APPROVED", "-7 days")  # window just closed

    report = await ctx.worker(log).run_once()

    # Day 14: auto-approved, started, every step run (identity last via the
    # REAL auth purge), and only then COMPLETED in auth-service.
    status, user_id, started_at = await _request(ctx, day14)
    assert status == "COMPLETED" and started_at is not None
    assert user_id is None  # real auth purge removed the user; the receipt survived (SET NULL)
    # Day 7 exactly-closed window: started and completed too.
    assert (await _request(ctx, approved_day7))[0] == "COMPLETED"
    # Day 13 PENDING: untouched. Approved but inside the window: NOT started.
    assert (await _request(ctx, day13))[0] == "PENDING"
    status, _, started_at = await _request(ctx, approved_day6)
    assert status == "APPROVED" and started_at is None
    assert not await ctx.sql(
        "SELECT 1 FROM admin.deletion_operations WHERE deletion_request_id IN (:a, :b)", {"a": day13, "b": approved_day6}
    )
    assert report.requests_completed >= 2
    events = await ctx.sql(
        "SELECT to_status, actor_type FROM auth.account_deletion_request_events WHERE request_id = :r ORDER BY sequence",
        {"r": day14},
    )
    assert [tuple(e) for e in events] == [("APPROVED", "SYSTEM"), ("DELETING", "SYSTEM"), ("COMPLETED", "SYSTEM")]


async def test_d6_full_plan_completes_with_the_real_identity_purge_last(ctx):
    log: list[str] = []
    _, request_id = await ctx.seed("APPROVED", "-8 days")
    worker = ctx.worker(log, plan=STEP_PLAN, deps=V1_1_3_DEPENDENCIES)
    for _ in range(3):
        await worker.run_once()

    status, still_user, _ = await _request(ctx, request_id)
    assert status == "COMPLETED" and still_user is None  # identity removed by the REAL auth purge, last
    assert log.index("review-service") < log.index("review-service:historical-retention")
    op = (await ctx.sql("SELECT status FROM admin.deletion_operations WHERE deletion_request_id = :r", {"r": request_id}))[0]
    assert op[0] == "COMPLETED"


async def test_a_blocked_dependency_keeps_the_real_request_in_deleting(ctx):
    log: list[str] = []
    user_id, request_id = await ctx.seed("APPROVED", "-8 days")
    await ctx.worker(log, plan=STEP_PLAN, deps=TEST_BLOCKED).run_once()

    status, still_user, _ = await _request(ctx, request_id)
    assert status == "DELETING"  # recovers forward only; never back to APPROVED, never COMPLETED
    assert str(still_user) == user_id and FINAL_STEP not in log  # identity not removed
    op = (await ctx.sql("SELECT status FROM admin.deletion_operations WHERE deletion_request_id = :r", {"r": request_id}))[0]
    assert op[0] == "BLOCKED"


async def test_real_auth_refuses_identity_purge_before_deleting(ctx):
    """Defense in depth: even if something called the auth purge for an
    APPROVED (not yet DELETING) request, auth-service refuses."""
    from sendlo_shared.exceptions import ConflictException

    user_id, _ = await ctx.seed("APPROVED", "-6 days")
    with pytest.raises(ConflictException):
        await AuthServiceClient(settings).purge_user(admin_user_id="sa", action_id=str(uuid.uuid4()), user_id=user_id)


async def test_health_endpoint_reports_worker_and_counts_without_pii(ctx):
    await ctx.seed("PENDING", "-1 day")
    await ctx.worker([]).run_once()  # writes a fresh heartbeat
    _, analyst = await create_real_admin(roles=["ANALYST"])
    _, finance = await create_real_admin(roles=["FINANCE"])
    with TestClient(app) as client:
        assert client.get("/api/v1/admin/deletion-requests/health", headers=auth_header(finance)).status_code == 403
        response = client.get("/api/v1/admin/deletion-requests/health", headers=auth_header(analyst))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["worker"]["running"] is True
    assert data["requests"]["pending"] >= 1
    assert set(data["operations"]) >= {"in_progress", "blocked", "needs_attention", "stale_claims", "stuck"}
    assert set(data["steps"]) >= {"retrying", "dead", "blocked", "running"}
    assert "@" not in response.text  # no emails anywhere in the payload


async def test_retry_endpoint_refuses_blocked_dependency_and_detail_shows_operation(ctx):
    _, request_id = await ctx.seed("APPROVED", "-8 days")
    await ctx.worker([], plan=STEP_PLAN, deps=TEST_BLOCKED).run_once()
    operation_id = (await ctx.sql(
        "SELECT id FROM admin.deletion_operations WHERE deletion_request_id = :r", {"r": request_id}
    ))[0][0]
    _, super_admin = await create_real_admin(roles=["SUPER_ADMIN"])
    with TestClient(app) as client:
        retry = client.post(
            f"/api/v1/admin/operations/{operation_id}/retry",
            headers=auth_header(super_admin),
            json={"service": "review-service:historical-retention"},
        )
        detail = client.get(f"/api/v1/admin/deletion-requests/{request_id}", headers=auth_header(super_admin))
    assert retry.status_code == 409
    operation = detail.json()["data"]["operation"]
    assert operation["status"] == "BLOCKED"
    blocked = next(s for s in operation["steps"] if s["service"] == "review-service:historical-retention")
    assert blocked["status"] == "BLOCKED" and blocked["error_code"] == "DEPENDENCY_NOT_IMPLEMENTED"
    assert "test" in blocked["error"]


async def test_real_progress_and_completion_notice_only_after_the_identity_is_removed(ctx):
    _, request_id = await ctx.seed("APPROVED", "-8 days")
    worker = ctx.worker([], plan=STEP_PLAN, deps=V1_1_3_DEPENDENCIES)
    for _ in range(3):
        await worker.run_once()

    progress = (await ctx.sql(
        "SELECT progress FROM auth.account_deletion_requests WHERE id = :r", {"r": request_id}
    ))[0][0]
    states = {c["code"]: c["state"] for c in progress["categories"]}
    assert states["review_customer_data"] == "retained" and states["google_business_profile"] == "retained"
    assert states["account_access"] == "access_revoked" and states["account"] == "deleted"
    events = [row[0] for row in await ctx.sql(
        "SELECT event FROM auth.account_deletion_notifications WHERE request_id = :r", {"r": request_id}
    )]
    assert "DELETING" in events and "COMPLETED" in events  # completion notice only once truly COMPLETED
