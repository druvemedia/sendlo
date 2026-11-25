"""Sendlo V1.1.2 account-deletion worker tests.

Real admin Postgres (committed rows, real row locks, real DB clock); the
peer services (auth-service lifecycle endpoints, each service's purge
endpoint) are faked at the client boundary — the same tiering as
`test_user_deletion_service.py`. auth-service's own DB-clock lifecycle
rules are proven in auth-service's tests and end-to-end in
`test_account_deletion_worker_e2e.py`.

Every test uses unique deletion-request ids and removes its operations
and heartbeat rows afterwards.
"""

import asyncio
import time
import uuid
from contextlib import asynccontextmanager

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import get_settings
from app.models.deletion_operation import (
    OPERATION_BLOCKED,
    OPERATION_COMPLETED,
    OPERATION_IN_PROGRESS,
    OPERATION_NEEDS_ATTENTION,
    STEP_BLOCKED,
    STEP_COMPLETED,
    STEP_DEAD,
    STEP_FAILED,
    STEP_IN_PROGRESS,
    STEP_PENDING,
    DeletionOperationStep,
)
from app.repositories.account_deletion_operation_repository import AccountDeletionOperationRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.deletion_operation_repository import DeletionOperationRepository
from app.services.account_deletion_worker_service import (
    FINAL_STEP,
    STEP_PLAN,
    V1_1_3_DEPENDENCIES,
    AccountDeletionWorkerService,
    PassReport,
    compute_operation_status,
)
from app.services.deletion_plan import ADMIN_STEP_PLAN
from app.services.user_deletion_service import UserDeletionService
from app.workers.account_deletion_worker import run_pass_safely
from sendlo_shared.exceptions import ConflictException, ExternalServiceException
from tests._helpers import create_real_admin

pytestmark = pytest.mark.asyncio

IMPLEMENTED = [s for s in STEP_PLAN if s not in V1_1_3_DEPENDENCIES]  # every step since D6 (none blocked)
#: The BLOCKED mechanism is still generic (any future unimplemented dependency);
#: tests exercise it with an explicit test-only block.
TEST_BLOCKED = {"review-service:historical-retention": "test: dependency not implemented"}


# ---------------------------------------------------------------------------
# Fakes (true external boundary)
# ---------------------------------------------------------------------------
class FakePurge:
    def __init__(self, name: str, log: list, *, fail_times: int = 0, exc: Exception | None = None, hook=None):
        self.name, self.log, self.fail_times, self.exc, self.hook = name, log, fail_times, exc, hook
        self.calls = 0

    async def __call__(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict:
        self.calls += 1
        self.log.append(self.name)
        if self.hook is not None:
            await self.hook(self)
        if self.calls <= self.fail_times:
            raise self.exc or ExternalServiceException("simulated downstream failure http://internal:8000")
        return {"data": {"purged": True}}


class ConfirmingGuard:
    """H1 / M-B: a restriction guard whose preflight confirms enforcement in every gated service (the precondition
    every test here assumes; the refusal cases are in `test_account_deletion_worker_preflight.py`)."""

    def __init__(self) -> None:
        self.preflights = 0

    async def preflight(self, *, admin_user_id: str, action_id: str) -> dict:
        self.preflights += 1
        return {}


class FakeAuth:
    """In-memory stand-in for auth-service's worker-facing endpoints."""

    def __init__(self):
        self.to_approve: list[str] = []
        self.to_start: list[dict] = []
        self.deleting: list[dict] = []
        self.completed: set[str] = set()
        self.complete_failures = 0
        self.unavailable = False
        self.stats = {"pending_review_overdue": 0, "approved_start_overdue": 0}
        self.complete_calls = 0
        self.open_requests: dict[str, list[dict]] = {"PENDING": [], "APPROVED": []}

    def _check(self):
        if self.unavailable:
            raise ExternalServiceException("Failed to reach auth-service")

    async def auto_approve_due_deletion_requests(self, **_):
        self._check()
        out, self.to_approve = self.to_approve, []
        return out

    async def start_due_deletion_requests(self, **_):
        self._check()
        out, self.to_start = self.to_start, []
        self.deleting.extend(out)
        return out

    async def list_deletion_requests(self, *, page, page_size, status, **_):
        self._check()
        if status != "DELETING":
            items = self.open_requests.get(status, [])
            return {"data": items[(page - 1) * page_size: page * page_size], "metadata": {"total": len(items)}}
        items = [d for d in self.deleting if d["id"] not in self.completed]
        return {"data": items[(page - 1) * page_size: page * page_size], "metadata": {"total": len(items)}}

    async def complete_deletion_request(self, *, request_id, **_):
        self._check()
        self.complete_calls += 1
        if self.complete_failures:
            self.complete_failures -= 1
            raise ExternalServiceException("simulated")
        if request_id in self.completed:
            raise ConflictException("already COMPLETED")
        self.completed.add(request_id)
        return {"data": {"id": request_id, "status": "COMPLETED"}}

    async def get_deletion_request(self, *, request_id, **_):
        self._check()
        return {"data": {"id": request_id, "status": "COMPLETED" if request_id in self.completed else "DELETING"}}

    async def deletion_request_stats(self, **_):
        self._check()
        return self.stats

    def new_deleting(self) -> dict:
        entry = {"id": str(uuid.uuid4()), "user_id": str(uuid.uuid4())}
        self.to_start.append(entry)
        return entry


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
class Env:
    def __init__(self, engine):
        self.engine = engine
        self.request_ids: list[str] = []
        self.instances: list[str] = []
        self.log: list[str] = []

    @asynccontextmanager
    async def session(self):
        async with AsyncSession(self.engine, expire_on_commit=False) as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    async def sql(self, statement: str, params: dict | None = None):
        async with self.engine.begin() as conn:
            result = await conn.execute(text(statement), params or {})
            return result.all() if result.returns_rows else None

    def worker(self, auth: FakeAuth, *, clients=None, plan=None, deps=None, shutdown=None, guard="confirming",
               **overrides):
        base = get_settings()
        unknown = [k for k in overrides if k not in type(base).model_fields]
        assert not unknown, f"unknown settings override(s): {unknown}"  # never silently ignore a test knob
        settings = base.model_copy(
            update={
                "account_deletion_retry_base_seconds": 10,
                "account_deletion_retry_max_seconds": 25,
                "account_deletion_max_attempts": 3,
                "account_deletion_worker_lease_seconds": 300,
                "account_deletion_overdue_grace_seconds": 0,
                **overrides,
            }
        )
        instance = f"test-{uuid.uuid4().hex[:8]}"
        self.instances.append(instance)
        plan = plan if plan is not None else IMPLEMENTED
        deps = deps if deps is not None else {}
        clients = clients if clients is not None else {s: FakePurge(s, self.log) for s in plan if s not in deps}
        return AccountDeletionWorkerService(
            settings=settings, session_factory=self.session, auth_client=auth, purge_clients=clients,
            instance_id=instance, shutdown=shutdown, step_plan=plan, dependencies=deps,
            restriction_guard=ConfirmingGuard() if guard == "confirming" else guard,
        )

    def track(self, auth: FakeAuth) -> dict:
        entry = auth.new_deleting()
        self.request_ids.append(entry["id"])
        return entry

    async def operation(self, request_id: str):
        async with self.session() as s:
            repo = AccountDeletionOperationRepository(s)
            op = await repo.get_by_request_id(request_id)
            steps = {st.service: st for st in await repo.list_steps(op.id)} if op else {}
            return op, steps


@pytest_asyncio.fixture
async def env():
    engine = create_async_engine(get_settings().database_url, pool_size=10)
    e = Env(engine)
    yield e
    async with engine.begin() as conn:
        for request_id in e.request_ids:
            await conn.execute(text("DELETE FROM admin.deletion_operations WHERE deletion_request_id = :r"), {"r": request_id})
        for instance in e.instances:
            await conn.execute(text("DELETE FROM admin.worker_heartbeats WHERE instance_id = :i"), {"i": instance})
    await engine.dispose()


def _clients(env: Env, plan, **specials) -> dict:
    return {s: specials.get(s) or FakePurge(s, env.log) for s in plan if s not in V1_1_3_DEPENDENCIES}


async def _unused_purge(**_):
    raise AssertionError("re-arming a worker step must not execute a purge inline")


def _deletion_service(session) -> UserDeletionService:
    """`UserDeletionService` needs a purge call for every plan step (H1: the
    shared plan); the re-arm path must never call one."""
    return UserDeletionService(
        operation_repo=DeletionOperationRepository(session), audit_log_repo=AuditLogRepository(session),
        auth_client=object(), purge_clients={name: _unused_purge for name in ADMIN_STEP_PLAN},
        restriction_guard=object(),
    )


# ---------------------------------------------------------------------------
# Pure status rule
# ---------------------------------------------------------------------------
def _st(service, status):
    return DeletionOperationStep(service=service, status=status)


async def test_status_rule_never_reports_completed_while_anything_is_outstanding():
    done = [_st(s, STEP_COMPLETED) for s in IMPLEMENTED]
    assert compute_operation_status(done) == OPERATION_COMPLETED
    assert compute_operation_status(done + [_st("gmb-service", STEP_BLOCKED)]) != OPERATION_COMPLETED
    assert compute_operation_status([*done[:-1], _st(FINAL_STEP, STEP_PENDING)]) == OPERATION_IN_PROGRESS
    blocked = [_st("a", STEP_COMPLETED), _st("gmb-service", STEP_BLOCKED), _st(FINAL_STEP, STEP_PENDING)]
    assert compute_operation_status(blocked) == OPERATION_BLOCKED  # auth gated → nothing runnable
    assert compute_operation_status([_st("a", STEP_DEAD), _st(FINAL_STEP, STEP_PENDING)]) == OPERATION_NEEDS_ATTENTION
    assert compute_operation_status([_st("a", STEP_FAILED), _st("gmb-service", STEP_BLOCKED)]) == OPERATION_IN_PROGRESS
    assert compute_operation_status([]) != OPERATION_COMPLETED


async def test_a_step_without_client_or_tracked_dependency_is_rejected_at_startup(env):
    with pytest.raises(ValueError):
        env.worker(FakeAuth(), clients={}, plan=["automation-service"], deps={})


# ---------------------------------------------------------------------------
# Happy path, ordering, completion
# ---------------------------------------------------------------------------
async def test_full_pipeline_completes_with_identity_step_last(env):
    auth = FakeAuth()
    entry = env.track(auth)
    worker = env.worker(auth)

    report = await worker.run_once()

    op, steps = await env.operation(entry["id"])
    assert report.started == 1 and report.operations_created == 1
    assert all(s.status == STEP_COMPLETED for s in steps.values())
    assert env.log[-1] == FINAL_STEP and env.log.count(FINAL_STEP) == 1
    assert op.status == OPERATION_COMPLETED and op.request_completed_at is not None
    assert entry["id"] in auth.completed
    assert op.claim_token is None  # claim released


async def test_a_blocked_dependency_is_never_run_and_never_completes(env):
    """No false COMPLETED: unimplemented cleanup is BLOCKED, never run,
    and the identity step + request completion never happen."""
    auth = FakeAuth()
    entry = env.track(auth)
    worker = env.worker(auth, plan=STEP_PLAN, deps=TEST_BLOCKED, clients=_clients(env, STEP_PLAN))

    report = await worker.run_once()
    await worker.run_once()  # a second pass changes nothing

    op, steps = await env.operation(entry["id"])
    assert op.status == OPERATION_BLOCKED
    for name in TEST_BLOCKED:
        assert steps[name].status == STEP_BLOCKED and steps[name].attempts == 0
        assert steps[name].error_code == "DEPENDENCY_NOT_IMPLEMENTED"
    assert steps[FINAL_STEP].status == STEP_PENDING and FINAL_STEP not in env.log
    assert auth.complete_calls == 0 and op.request_completed_at is None
    assert {"code": "OPERATION_BLOCKED_ON_DEPENDENCY", "count": 1} in report.alerts or any(
        a["code"] == "OPERATION_BLOCKED_ON_DEPENDENCY" for a in report.alerts
    )


async def test_reconcile_creates_missing_operation_for_a_deleting_request(env):
    """Crash between auth's DELETING commit and the operation insert: the
    next pass finds the DELETING request and creates its operation once."""
    auth = FakeAuth()
    entry = {"id": str(uuid.uuid4()), "user_id": str(uuid.uuid4())}
    env.request_ids.append(entry["id"])
    auth.deleting.append(entry)  # DELETING in auth, nothing in admin

    await asyncio.gather(env.worker(auth).run_once(), env.worker(auth).run_once())

    rows = await env.sql("SELECT count(*) FROM admin.deletion_operations WHERE deletion_request_id = :r", {"r": entry["id"]})
    assert rows[0][0] == 1  # unique per request even with two concurrent workers
    op, _ = await env.operation(entry["id"])
    assert op.status == OPERATION_COMPLETED


# ---------------------------------------------------------------------------
# Retry, backoff, dead letter
# ---------------------------------------------------------------------------
async def test_failed_step_backs_off_exponentially_by_db_clock_and_never_counts_as_success(env):
    auth = FakeAuth()
    entry = env.track(auth)
    flaky = FakePurge("instagram-service", env.log, fail_times=2)
    worker = env.worker(auth, clients=_clients(env, IMPLEMENTED, **{"instagram-service": flaky}), account_deletion_max_attempts=5)

    await worker.run_once()
    op, steps = await env.operation(entry["id"])
    step = steps["instagram-service"]
    assert step.status == STEP_FAILED and step.attempts == 1 and step.error_code == "EXTERNAL_SERVICE_ERROR"
    assert step.error == "EXTERNAL_SERVICE_ERROR"  # classification only, no downstream message/URL
    delay = (await env.sql(
        "SELECT extract(epoch FROM next_attempt_at - completed_at) FROM admin.deletion_operation_steps WHERE id = :i",
        {"i": step.id},
    ))[0][0]
    assert 9.5 <= float(delay) <= 10.5  # base * 2^0
    assert op.status == OPERATION_IN_PROGRESS and FINAL_STEP not in env.log  # identity step gated

    await worker.run_once()  # not due yet → not retried
    assert flaky.calls == 1

    await env.sql("UPDATE admin.deletion_operation_steps SET next_attempt_at = now() WHERE id = :i", {"i": step.id})
    await worker.run_once()
    _, steps = await env.operation(entry["id"])
    delay2 = (await env.sql(
        "SELECT extract(epoch FROM next_attempt_at - completed_at) FROM admin.deletion_operation_steps WHERE id = :i",
        {"i": step.id},
    ))[0][0]
    assert steps["instagram-service"].attempts == 2 and 19.5 <= float(delay2) <= 20.5  # base * 2^1

    await env.sql("UPDATE admin.deletion_operation_steps SET next_attempt_at = now() WHERE id = :i", {"i": step.id})
    await worker.run_once()
    op, steps = await env.operation(entry["id"])
    assert steps["instagram-service"].status == STEP_COMPLETED and steps["instagram-service"].attempts == 3
    assert op.status == OPERATION_COMPLETED and env.log[-1] == FINAL_STEP


async def test_backoff_is_capped(env):
    auth = FakeAuth()
    entry = env.track(auth)
    flaky = FakePurge("automation-service", env.log, fail_times=99)
    worker = env.worker(auth, clients=_clients(env, IMPLEMENTED, **{"automation-service": flaky}), account_deletion_max_attempts=9)
    await worker.run_once()
    _, steps = await env.operation(entry["id"])
    step_id = steps["automation-service"].id
    for _ in range(3):
        await env.sql("UPDATE admin.deletion_operation_steps SET next_attempt_at = now() WHERE id = :i", {"i": step_id})
        await worker.run_once()
    delay = (await env.sql(
        "SELECT extract(epoch FROM next_attempt_at - completed_at), attempts FROM admin.deletion_operation_steps WHERE id = :i",
        {"i": step_id},
    ))[0]
    assert delay[1] == 4 and 24.5 <= float(delay[0]) <= 25.5  # min(10 * 2^3, 25)


async def test_max_attempts_dead_letters_alerts_and_super_admin_rearm_recovers(env, db_session):
    auth = FakeAuth()
    entry = env.track(auth)
    broken = FakePurge("payment-service", env.log, fail_times=3)
    worker = env.worker(auth, clients=_clients(env, IMPLEMENTED, **{"payment-service": broken}), account_deletion_max_attempts=3)

    report = None
    for _ in range(3):
        report = await worker.run_once()
        await env.sql(
            "UPDATE admin.deletion_operation_steps SET next_attempt_at = now() "
            "WHERE status = 'FAILED' AND operation_id = (SELECT id FROM admin.deletion_operations WHERE deletion_request_id = :r)",
            {"r": entry["id"]},
        )
    op, steps = await env.operation(entry["id"])
    assert steps["payment-service"].status == STEP_DEAD and steps["payment-service"].attempts == 3
    assert op.status == OPERATION_NEEDS_ATTENTION
    assert any(a["code"] == "OPERATION_DEAD_LETTER" for a in report.alerts)
    assert FINAL_STEP not in env.log and auth.complete_calls == 0

    await worker.run_once()  # a DEAD step is never retried automatically
    assert broken.calls == 3

    # SUPER_ADMIN re-arm through the existing retry path (no inline execution).
    admin, _ = await create_real_admin(roles=["SUPER_ADMIN"])
    async with env.session() as session:
        service = _deletion_service(session)
        rearmed = await service.retry_step(operation_id=op.id, service="payment-service", admin_id=admin.id)
        assert rearmed.status == STEP_PENDING and rearmed.attempts == 0
    assert broken.calls == 3  # re-arming did not call the service

    await worker.run_once()
    op, steps = await env.operation(entry["id"])
    assert steps["payment-service"].status == STEP_COMPLETED
    assert op.status == OPERATION_COMPLETED and entry["id"] in auth.completed


async def test_blocked_step_cannot_be_rearmed(env):
    auth = FakeAuth()
    entry = env.track(auth)
    await env.worker(auth, plan=STEP_PLAN, deps=TEST_BLOCKED, clients=_clients(env, STEP_PLAN)).run_once()
    op, _ = await env.operation(entry["id"])
    admin, _ = await create_real_admin(roles=["SUPER_ADMIN"])
    async with env.session() as session:
        service = _deletion_service(session)
        with pytest.raises(ConflictException):
            await service.retry_step(
                operation_id=op.id, service="review-service:historical-retention", admin_id=admin.id
            )


# ---------------------------------------------------------------------------
# Concurrency: claims, takeovers, fencing
# ---------------------------------------------------------------------------
async def test_two_workers_claim_different_operations(env):
    auth = FakeAuth()
    first, second = env.track(auth), env.track(auth)
    # Create both operations (with their real step plan) without executing them.
    await env.worker(auth)._start_due(PassReport())
    for entry in (first, second):
        op, steps = await env.operation(entry["id"])
        assert op is not None and len(steps) == len(IMPLEMENTED)

    async with env.session() as s1, env.session() as s2:
        a = await AccountDeletionOperationRepository(s1).claim_next(worker_id="A", lease_seconds=300, exclude=[])
        b = await asyncio.wait_for(
            AccountDeletionOperationRepository(s2).claim_next(worker_id="B", lease_seconds=300, exclude=[]), timeout=5
        )
    assert a is not None and b is not None and a[0] != b[0]


async def test_two_workers_competing_for_one_operation_run_each_step_exactly_once(env):
    auth = FakeAuth()
    entry = env.track(auth)

    async def slow(_purge):
        await asyncio.sleep(0.05)

    shared = {s: FakePurge(s, env.log, hook=slow) for s in IMPLEMENTED}
    w1 = env.worker(auth, clients=shared)
    w2 = env.worker(auth, clients=shared)
    auth.deleting.append(auth.to_start.pop())  # make it visible to both via reconcile

    await asyncio.gather(w1.run_once(), w2.run_once())

    assert all(p.calls == 1 for p in shared.values()), {k: p.calls for k, p in shared.items()}
    op, _ = await env.operation(entry["id"])
    assert op.status == OPERATION_COMPLETED


async def test_worker_killed_after_claiming_is_taken_over_only_after_lease_expiry(env):
    auth = FakeAuth()
    entry = env.track(auth)
    worker = env.worker(auth)


    await worker._start_due(PassReport())  # creates the operation, executes nothing
    async with env.session() as s:
        dead_claim = await AccountDeletionOperationRepository(s).claim_next(worker_id="dead", lease_seconds=300, exclude=[])
    assert dead_claim is not None  # ...and the "dead" worker never comes back

    await worker.run_once()
    assert env.log == []  # fresh claim respected: nothing ran

    await env.sql("UPDATE admin.deletion_operations SET claimed_at = now() - interval '301 seconds' WHERE id = :i",
                  {"i": dead_claim[0]})
    await worker.run_once()
    op, steps = await env.operation(entry["id"])
    assert op.status == OPERATION_COMPLETED
    # The dead worker's stale token is fenced out of every write.
    async with env.session() as s:
        repo = AccountDeletionOperationRepository(s)
        assert await repo.complete_step(step_id=steps["automation-service"].id, operation_id=op.id,
                                        token=dead_claim[1], result=None) is False
        assert await repo.renew_claim(op.id, dead_claim[1]) is False


async def test_worker_killed_during_a_step_is_resumed_forward(env):
    auth = FakeAuth()
    entry = env.track(auth)
    worker = env.worker(auth)


    await worker._start_due(PassReport())
    op, steps = await env.operation(entry["id"])
    async with env.session() as s:
        repo = AccountDeletionOperationRepository(s)
        _, token = await repo.claim_next(worker_id="dead", lease_seconds=300, exclude=[])
        assert await repo.start_step(step_id=steps["automation-service"].id, operation_id=op.id, token=token) == 1
    # Killed mid-call: step IN_PROGRESS, claim abandoned.
    await env.sql("UPDATE admin.deletion_operations SET claimed_at = now() - interval '1 hour' WHERE id = :i", {"i": op.id})

    await worker.run_once()
    op, steps = await env.operation(entry["id"])
    assert steps["automation-service"].status == STEP_COMPLETED
    assert steps["automation-service"].attempts == 2  # re-run (idempotent), never assumed done
    assert op.status == OPERATION_COMPLETED


async def test_repeated_step_execution_is_harmless_and_recorded_once(env):
    """Downstream success, then the claim is lost before recording: the
    next holder re-runs the (idempotent) purge and records it once."""
    auth = FakeAuth()
    entry = env.track(auth)

    async def expire_claim_during_call(purge):
        if purge.calls == 1:
            await env.sql(
                "UPDATE admin.deletion_operations SET claim_token = gen_random_uuid() WHERE deletion_request_id = :r",
                {"r": entry["id"]},
            )

    stolen = FakePurge("automation-service", env.log, hook=expire_claim_during_call)
    worker = env.worker(auth, clients=_clients(env, IMPLEMENTED, **{"automation-service": stolen}))
    report = await worker.run_once()
    assert report.claims_lost == 1
    _, steps = await env.operation(entry["id"])
    assert steps["automation-service"].status == STEP_IN_PROGRESS  # not marked done by the fenced-out worker

    await env.sql("UPDATE admin.deletion_operations SET claimed_at = now() - interval '1 hour' WHERE deletion_request_id = :r",
                  {"r": entry["id"]})
    await worker.run_once()
    op, steps = await env.operation(entry["id"])
    assert stolen.calls == 2 and steps["automation-service"].status == STEP_COMPLETED
    assert op.status == OPERATION_COMPLETED


async def test_worker_host_clock_is_never_used_for_due_times(env, monkeypatch):
    """Worker clock 10 days ahead of the DB: a fresh claim is not taken
    over and a FAILED step whose DB-clock retry time is in the future is
    not retried."""
    auth = FakeAuth()
    entry = env.track(auth)
    flaky = FakePurge("automation-service", env.log, fail_times=1)
    worker = env.worker(auth, clients=_clients(env, IMPLEMENTED, **{"automation-service": flaky}))
    await worker.run_once()
    assert flaky.calls == 1

    real_time = time.time
    monkeypatch.setattr(time, "time", lambda: real_time() + 10 * 86400)
    await worker.run_once()
    assert flaky.calls == 1  # still not due by the database clock
    _, steps = await env.operation(entry["id"])
    assert steps["automation-service"].status == STEP_FAILED


# ---------------------------------------------------------------------------
# Shutdown, outages, completion confirmation, heartbeat
# ---------------------------------------------------------------------------
async def test_graceful_shutdown_finishes_current_step_records_it_and_releases_claim(env):
    auth = FakeAuth()
    entry = env.track(auth)
    shutdown = asyncio.Event()

    async def stop_now(_purge):
        shutdown.set()

    first = FakePurge("automation-service", env.log, hook=stop_now)
    worker = env.worker(auth, clients=_clients(env, IMPLEMENTED, **{"automation-service": first}), shutdown=shutdown)
    await worker.run_once()

    op, steps = await env.operation(entry["id"])
    assert steps["automation-service"].status == STEP_COMPLETED  # in-flight step finished and recorded
    assert steps["instagram-service"].status == STEP_PENDING  # nothing new started
    assert op.claim_token is None and op.status == OPERATION_IN_PROGRESS

    await env.worker(auth).run_once()  # a restarted worker resumes forward
    op, _ = await env.operation(entry["id"])
    assert op.status == OPERATION_COMPLETED


async def test_auth_service_unavailable_pass_survives_and_alerts(env):
    auth = FakeAuth()
    auth.unavailable = True
    worker = env.worker(auth)
    report = await worker.run_once()
    codes = {a["code"] for a in report.alerts}
    assert {"WORKER_PASS_ERRORS", "REQUEST_STATS_UNAVAILABLE"} <= codes
    rows = await env.sql("SELECT last_pass_error_code FROM admin.worker_heartbeats WHERE instance_id = :i",
                         {"i": env.instances[-1]})
    assert rows[0][0] is not None


async def test_database_unavailable_pass_fails_safely_without_killing_the_worker(env):
    bad_engine = create_async_engine("postgresql+asyncpg://nobody:nothing@127.0.0.1:1/none")

    @asynccontextmanager
    async def bad_session():
        async with AsyncSession(bad_engine) as session:
            yield session

    worker = env.worker(FakeAuth())
    worker._sessions = bad_session
    with pytest.raises(Exception):
        await worker.run_once()
    assert await run_pass_safely(worker) is False  # logged, not raised
    await bad_engine.dispose()


async def test_worker_has_no_redis_dependency():
    """Redis unavailability is not applicable: the worker never touches
    Redis (durable state is Postgres only)."""
    import app.services.account_deletion_worker_service as svc
    import app.workers.account_deletion_worker as proc

    for module in (svc, proc):
        source = open(module.__file__, encoding="utf-8").read()
        assert "redis" not in source.lower()


async def test_completion_confirmation_is_retried_and_recovers_from_a_lost_response(env):
    auth = FakeAuth()
    entry = env.track(auth)
    auth.complete_failures = 1
    worker = env.worker(auth)

    report = await worker.run_once()
    op, _ = await env.operation(entry["id"])
    assert op.status == OPERATION_COMPLETED and op.request_completed_at is None
    assert any(e.startswith("confirm:") for e in report.errors)

    # The request actually completed but our recording was lost → 409 path.
    auth.completed.add(entry["id"])
    report = await worker.run_once()
    op, _ = await env.operation(entry["id"])
    assert op.request_completed_at is not None and report.requests_completed == 1


async def test_heartbeat_row_and_stopped_marker(env):
    worker = env.worker(FakeAuth())
    await worker.run_once()
    rows = await env.sql(
        "SELECT worker_name, last_pass_completed_at IS NOT NULL, stopped_at FROM admin.worker_heartbeats WHERE instance_id = :i",
        {"i": env.instances[-1]},
    )
    assert rows[0][0] == "account-deletion-worker" and rows[0][1] is True and rows[0][2] is None
    await worker.mark_stopped()
    rows = await env.sql("SELECT stopped_at FROM admin.worker_heartbeats WHERE instance_id = :i", {"i": env.instances[-1]})
    assert rows[0][0] is not None


# ---------------------------------------------------------------------------
# Sendlo V1.1.3: ordering dependencies, blocked customer data, plan upgrade,
# renewal protection
# ---------------------------------------------------------------------------
async def test_webhook_failure_holds_back_instagram_and_whatsapp_purges(env):
    """webhook-service needs the Meta ids instagram/whatsapp still hold:
    those purges never run until the webhook step has COMPLETED."""
    auth = FakeAuth()
    entry = env.track(auth)
    webhook = FakePurge("webhook-service", env.log, fail_times=1)
    worker = env.worker(auth, clients=_clients(env, IMPLEMENTED, **{"webhook-service": webhook}))

    await worker.run_once()
    assert "instagram-service" not in env.log and "whatsapp-service" not in env.log and FINAL_STEP not in env.log

    await env.sql(
        "UPDATE admin.deletion_operation_steps SET next_attempt_at = now() WHERE status = 'FAILED' AND operation_id = "
        "(SELECT id FROM admin.deletion_operations WHERE deletion_request_id = :r)",
        {"r": entry["id"]},
    )
    await worker.run_once()
    op, _ = await env.operation(entry["id"])
    assert op.status == OPERATION_COMPLETED
    assert env.log.index("webhook-service") < env.log.index("instagram-service")
    assert env.log.index("webhook-service") < env.log.index("whatsapp-service")


async def test_billing_rows_never_purged_before_mandates_are_cancelled_and_analytics_runs_after_both(env):
    auth = FakeAuth()
    entry = env.track(auth)
    cancel = FakePurge("payment-service:subscription-cancel", env.log, fail_times=1)
    worker = env.worker(auth, clients=_clients(env, IMPLEMENTED, **{"payment-service:subscription-cancel": cancel}))

    await worker.run_once()
    for held_back in ("payment-service", "analytics-service", FINAL_STEP):
        assert held_back not in env.log

    await env.sql(
        "UPDATE admin.deletion_operation_steps SET next_attempt_at = now() WHERE status = 'FAILED' AND operation_id = "
        "(SELECT id FROM admin.deletion_operations WHERE deletion_request_id = :r)",
        {"r": entry["id"]},
    )
    await worker.run_once()
    order = [s for s in env.log if s in ("payment-service:subscription-cancel", "payment-service", "analytics-service")]
    assert order[-3:] == ["payment-service:subscription-cancel", "payment-service", "analytics-service"]
    assert env.log[-1] == FINAL_STEP


async def test_d6_plan_runs_every_step_records_retention_and_removes_identity_last(env):
    """D6 (2026-11-06): nothing is blocked any more. Every step runs, the
    review retention step runs only after collection was stopped, the
    identity step runs LAST, and only then is the request completed."""
    auth = FakeAuth()
    entry = env.track(auth)
    worker = env.worker(auth, plan=STEP_PLAN, deps=V1_1_3_DEPENDENCIES, clients=_clients(env, STEP_PLAN))
    assert V1_1_3_DEPENDENCIES == {} and "review-service:customer-data" not in STEP_PLAN

    for _ in range(3):
        await worker.run_once()

    op, steps = await env.operation(entry["id"])
    assert all(s.status == STEP_COMPLETED for s in steps.values())
    assert env.log.index("review-service") < env.log.index("review-service:historical-retention")
    assert env.log[-1] == FINAL_STEP
    assert op.status == OPERATION_COMPLETED and entry["id"] in auth.completed


async def test_superseded_blocked_step_is_replaced_not_stranded(env):
    """An operation created while the old D6 step was BLOCKED (before the
    product decision) must not wait forever: the never-run old step is
    removed and the new retention step runs."""
    old_plan = [s if s != "review-service:historical-retention" else "review-service:customer-data" for s in STEP_PLAN]
    old_blocked = {"review-service:customer-data": "Legal decision D6 open"}
    auth = FakeAuth()
    entry = env.track(auth)
    await env.worker(auth, plan=old_plan, deps=old_blocked, clients=_clients(env, IMPLEMENTED)).run_once()
    op, steps = await env.operation(entry["id"])
    assert op.status == OPERATION_BLOCKED and steps["review-service:customer-data"].status == STEP_BLOCKED

    worker = env.worker(auth, plan=STEP_PLAN, deps=V1_1_3_DEPENDENCIES, clients=_clients(env, STEP_PLAN))
    for _ in range(3):
        await worker.run_once()

    op, steps = await env.operation(entry["id"])
    assert "review-service:customer-data" not in steps
    assert steps["review-service:historical-retention"].status == STEP_COMPLETED
    assert op.status == OPERATION_COMPLETED and env.log[-1] == FINAL_STEP


async def test_operation_created_under_the_v112_plan_is_upgraded_not_stranded(env):
    old_plan = [
        "automation-service", "instagram-service", "webhook-service", "gmb-service", "review-service",
        "notification-service", "usage-service", "analytics-service", "payment-service",
        "payment-service:subscription-cancel", "whatsapp-service", "auth-service:avatar-object", FINAL_STEP,
    ]
    old_blocked = {
        name: "V1.1.3: not implemented"
        for name in ("webhook-service", "gmb-service", "review-service", "usage-service", "analytics-service",
                     "payment-service:subscription-cancel", "auth-service:avatar-object")
    }
    auth = FakeAuth()
    entry = env.track(auth)
    await env.worker(auth, plan=old_plan, deps=old_blocked, clients=_clients(env, IMPLEMENTED)).run_once()
    op, steps = await env.operation(entry["id"])
    assert op.status == OPERATION_BLOCKED and steps["gmb-service"].status == STEP_BLOCKED

    report = await env.worker(auth, plan=STEP_PLAN, deps=V1_1_3_DEPENDENCIES, clients=_clients(env, STEP_PLAN)).run_once()

    op, steps = await env.operation(entry["id"])
    for name in old_blocked:  # unblocked and actually executed
        assert steps[name].status == STEP_COMPLETED, name
    assert "review-service:historical-retention" in steps  # newly added plan step
    assert report.steps_completed >= len(old_blocked)


async def test_renewal_protection_sweep_covers_pending_and_approved_only(env):
    auth = FakeAuth()
    deadline = "2031-01-15T10:00:00+00:00"
    auth.open_requests = {
        "PENDING": [{"id": "p1", "user_id": "u-pending", "deadline_at": deadline}],
        "APPROVED": [{"id": "a1", "user_id": "u-approved", "deadline_at": deadline}],
    }
    env.track(auth)  # a DELETING request must NOT be swept
    calls: list[dict] = []

    async def protect(**kwargs):
        calls.append(kwargs)
        return {"data": {}}

    worker = env.worker(auth)
    worker._renewal_protection = protect
    await worker.run_once()

    assert sorted(c["user_id"] for c in calls) == ["u-approved", "u-pending"]
    assert {c["renewal_before"] for c in calls} == {"2031-01-16T10:00:00+00:00"}  # deadline + 1 day


async def test_renewal_protection_failure_is_alerted(env):
    auth = FakeAuth()
    auth.open_requests["PENDING"] = [{"id": "p1", "user_id": "u1", "deadline_at": "2031-01-15T10:00:00+00:00"}]

    async def protect(**_):
        raise ExternalServiceException("Razorpay subscription cancellation could not be confirmed")

    worker = env.worker(auth)
    worker._renewal_protection = protect
    report = await worker.run_once()
    assert any(a["code"] == "RENEWAL_PROTECTION_FAILED" for a in report.alerts)


# ---------------------------------------------------------------------------
# Sendlo V1.1.4: user-visible progress + notification dispatch
# ---------------------------------------------------------------------------
from app.services.account_deletion_worker_service import summarize_progress  # noqa: E402


async def test_progress_summary_never_claims_deleted_before_every_step_is_done():
    steps = [
        _st("auth-service:avatar-object", STEP_COMPLETED), _st(FINAL_STEP, STEP_PENDING),  # account: half done
        _st("usage-service", STEP_COMPLETED),
        _st("payment-service", STEP_COMPLETED),
        _st("review-service:historical-retention", STEP_COMPLETED),
        _st("review-service", STEP_BLOCKED),
        _st("analytics-service", STEP_DEAD),
        _st("gmb-service", STEP_FAILED),
    ]
    steps[-1].attempts = 2
    states = {row["code"]: row["state"] for row in summarize_progress(steps)}
    assert states["account"] == "in_progress"  # identity not yet removed → not "deleted"
    assert states["account_access"] == "pending"  # access not claimed revoked before the identity step
    assert states["usage"] == "deleted"
    assert states["billing_records"] == "retained"  # completed step KEEPS records
    assert states["review_customer_data"] == "retained"  # D6: retained, never "deleted"
    assert states["review_collector"] == "blocked"
    assert states["analytics"] == "failed"  # dead-lettered
    assert states["google_business_profile"] == "in_progress"  # retrying shows as in progress

    done = summarize_progress([_st("auth-service:avatar-object", STEP_COMPLETED), _st(FINAL_STEP, STEP_COMPLETED),
                               _st("gmb-service", STEP_COMPLETED)])
    done_states = {row["code"]: row["state"] for row in done}
    assert done_states == {"account": "deleted", "account_access": "access_revoked",
                           "google_business_profile": "retained"}


class FakeAuthV114(FakeAuth):
    def __init__(self):
        super().__init__()
        self.progress: dict[str, list] = {}
        self.dispatch_calls = 0
        self.dispatch_fails = False

    async def put_deletion_progress(self, *, request_id, categories, **_):
        self.progress[request_id] = categories
        return {"data": {}}

    async def dispatch_deletion_notifications(self, **_):
        self.dispatch_calls += 1
        if self.dispatch_fails:
            raise ExternalServiceException("auth down")
        return {"sent": 2, "failed": 0, "dead": 0, "skipped": 0}


async def test_worker_pushes_progress_and_dispatches_notifications_every_pass(env):
    auth = FakeAuthV114()
    entry = env.track(auth)
    worker = env.worker(auth, plan=STEP_PLAN, deps=V1_1_3_DEPENDENCIES, clients=_clients(env, STEP_PLAN))

    report = await worker.run_once()

    states = {row["code"]: row["state"] for row in auth.progress[entry["id"]]}
    assert states["review_customer_data"] == "retained" and states["google_business_profile"] == "retained"
    assert states["billing_records"] == "retained" and states["usage"] == "deleted"
    assert auth.dispatch_calls == 1 and report.notifications_sent == 2


async def test_notification_dispatch_failure_and_dead_letters_are_alerted(env):
    auth = FakeAuthV114()
    auth.dispatch_fails = True
    auth.stats = {"pending_review_overdue": 0, "approved_start_overdue": 0, "notifications_dead": 1}
    report = await env.worker(auth).run_once()
    codes = {a["code"] for a in report.alerts}
    assert "NOTIFICATION_DEAD_LETTER" in codes and "WORKER_PASS_ERRORS" in codes
    assert any(e.startswith("notifications:") for e in report.errors)
