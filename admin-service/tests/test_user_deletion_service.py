"""Unit tests for `UserDeletionService` — the manual admin hard-delete saga
(`USER_HARD_DELETE`) after H1 (2026-11-24) and its review fixes (H-1, H-2, M-1).

Peer services are faked with hand-rolled recorders (no network): every purge
step gets a `_Fake` that records the order of calls across the whole saga and
can be told to fail or to wait on an `asyncio.Event`; the restriction guard is
a `_FakeGuard`. This proves the orchestration — the shared plan, the
enforcement preflight, lock -> propagation -> cleanup, the identity-last gate,
BLOCKED/FAILED/retry semantics, per-operation claims, concurrency guards and
old-operation compatibility. Concurrency tests synchronise with events, never
sleeps. `RestrictionGuard` itself is tested against a fake status fetcher and
a fake clock.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.clients.analytics_service_client import AnalyticsServiceClient
from app.clients.auth_service_client import AuthServiceClient
from app.clients.automation_service_client import AutomationServiceClient
from app.clients.gmb_service_client import GmbServiceClient
from app.clients.instagram_service_client import InstagramServiceClient
from app.clients.notification_service_client import NotificationServiceClient
from app.clients.payment_service_client import PaymentServiceClient
from app.clients.review_service_client import ReviewServiceClient
from app.clients.usage_service_client import UsageServiceClient
from app.clients.whatsapp_service_client import WhatsAppServiceClient
from app.core.config import get_settings
from app.models.admin_audit_log import AdminAuditLog
from app.models.deletion_operation import (
    OPERATION_COMPLETED,
    OPERATION_IN_PROGRESS,
    OPERATION_PARTIALLY_FAILED,
    STEP_BLOCKED,
    STEP_COMPLETED,
    STEP_FAILED,
    STEP_PENDING,
    DeletionOperation,
    DeletionOperationStep,
)
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.deletion_operation_repository import DeletionOperationRepository
from app.services.account_deletion_worker_service import DEPENDS_ON, FINAL_STEP, STEP_PLAN
from app.services.deletion_plan import (
    ADMIN_LOCK_STEP,
    ADMIN_PRELUDE,
    ADMIN_PROPAGATION_STEP,
    ADMIN_STEP_PLAN,
    PROPAGATION_MARGIN_SECONDS,
    RESTRICTION_GATED_SERVICES,
    RestrictionEnforcementInactiveException,
    RestrictionEnforcementUnavailableException,
    RestrictionGuard,
    build_admin_purge_clients,
    build_purge_clients,
)
from app.services.user_deletion_service import PREREQUISITES_INCOMPLETE, UserDeletionService
from sendlo_shared.account_restriction_workers import REQUIRED_WORKERS
from sendlo_shared.exceptions import (
    ConflictException,
    ExternalServiceException,
    NotFoundException,
    UnauthorizedException,
    ValidationException,
)
from sendlo_shared.utils import utcnow
from tests._helpers import create_real_admin, healthy_status, worker_state

pytestmark = pytest.mark.asyncio

CLEANUP_STEPS = [s for s in STEP_PLAN if s != FINAL_STEP]
PURGE_STEPS = [s for s in ADMIN_STEP_PLAN if s != ADMIN_PROPAGATION_STEP]


class _Fake:
    """One step's purge call. `fail` = number of leading calls that raise (`-1` = always). `lost_response`
    performs the work, then raises (the response is lost). `hold` makes the call signal `entered` and wait for
    `hold` before doing anything; `on_call` runs an arbitrary coroutine inside the call."""

    def __init__(self, name: str, order: list[str], *, fail: int = 0, exc: Exception | None = None,
                 lost_response: bool = False, hold: asyncio.Event | None = None, on_call=None) -> None:
        self.name, self.order, self.fail, self.lost_response = name, order, fail, lost_response
        self.exc = exc or ExternalServiceException(f"simulated {name} failure")
        self.hold, self.on_call = hold, on_call
        self.entered = asyncio.Event()
        self.calls: list[str] = []
        self.effects = 0

    async def __call__(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict:
        self.calls.append(user_id)
        self.order.append(self.name)
        self.entered.set()
        if self.hold is not None:
            await self.hold.wait()
        if self.on_call is not None:
            await self.on_call()
        if self.lost_response and len(self.calls) == 1:
            self.effects += 1
            raise ExternalServiceException(f"{self.name}: response lost after the work was done")
        if self.fail == -1 or len(self.calls) <= self.fail:
            raise self.exc
        if self.effects == 0:
            self.effects += 1
            return {"data": {"step": self.name, "changed": True}}
        return {"data": {"step": self.name, "changed": False}}


class _GoneLock(_Fake):
    """The lock step for a user that no longer exists (auth-service answers `user_found: false`)."""

    def __init__(self, order):
        super().__init__(ADMIN_LOCK_STEP, order)

    async def __call__(self, **kwargs):
        await super().__call__(**kwargs)
        return {"data": {"user_found": False, "locked": False, "already_locked": False}}


class _FakeGuard:
    def __init__(self, order: list[str], *, preflight_exc: Exception | None = None, propagate_fail: int = 0) -> None:
        self.order, self.preflight_exc, self.propagate_fail = order, preflight_exc, propagate_fail
        self.preflights = 0
        self.propagations: list[dict] = []

    async def preflight(self, *, admin_user_id: str, action_id: str) -> dict:
        self.preflights += 1
        if self.preflight_exc is not None:
            raise self.preflight_exc
        return {}

    async def propagate(self, *, admin_user_id, action_id, user_id, locked_at, identity_present) -> dict:
        self.order.append(ADMIN_PROPAGATION_STEP)
        self.propagations.append({"locked_at": locked_at, "identity_present": identity_present})
        if self.propagate_fail == -1 or len(self.propagations) <= self.propagate_fail:
            raise RestrictionEnforcementUnavailableException("not yet restricted everywhere")
        return {"identity_present": identity_present}


class _Saga:
    def __init__(self, db_session, *, guard: dict | None = None, **overrides) -> None:
        self.order: list[str] = []
        self.fakes = {name: _Fake(name, self.order) for name in PURGE_STEPS}
        for name, kwargs in overrides.items():
            self.fakes[name] = _Fake(name, self.order, **kwargs)
        self.guard = _FakeGuard(self.order, **(guard or {}))
        self.service = UserDeletionService(
            operation_repo=DeletionOperationRepository(db_session),
            audit_log_repo=AuditLogRepository(db_session),
            auth_client=object(),
            purge_clients=dict(self.fakes),
            restriction_guard=self.guard,
        )

    async def steps(self, operation_id) -> dict[str, DeletionOperationStep]:
        _, steps = await self.service.get_operation(operation_id)
        return {s.service: s for s in steps}


async def _admin():
    admin, _ = await create_real_admin(roles=["SUPER_ADMIN"])
    return admin


class _Committed:
    """Real sessions on separate connections for concurrency tests (their rows are removed afterwards).

    Teardown never hangs, even when an assertion fails mid-test: every background task is awaited (cancelled after
    a bound) BEFORE cleanup, so no session is left idle in a transaction holding row locks, and cleanup itself runs
    with a lock timeout."""

    def __init__(self) -> None:
        self.engine = create_async_engine(get_settings().database_url)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.targets: list[str] = []
        self.tasks: list[asyncio.Task] = []

    def track(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        return task

    async def cleanup(self) -> None:
        if self.tasks:
            _, pending = await asyncio.wait(self.tasks, timeout=30)
            for task in pending:
                task.cancel()
            await asyncio.gather(*self.tasks, return_exceptions=True)
        async with self.sessions() as s:
            await s.execute(text("SET LOCAL lock_timeout = '10s'"))
            for target in self.targets:
                await s.execute(delete(DeletionOperation).where(DeletionOperation.target_id == target))
                await s.execute(delete(AdminAuditLog).where(AdminAuditLog.target_id == target))
            await s.commit()
        await self.engine.dispose()


# An upper bound, never a delay the tests depend on: every wait below is event-driven, and the bound only exists so a
# regression shows up as a FAILURE instead of hanging the run (e.g. a runner that exits without reaching its held step
# would otherwise leave `entered.wait()` pending forever).
WAIT_BOUND_SECONDS = 30


async def _reached(fake: _Fake, task: asyncio.Task) -> None:
    """Wait until `fake`'s call has started inside `task`. Fails at once if `task` finishes first."""
    entered = asyncio.ensure_future(fake.entered.wait())
    done, _ = await asyncio.wait({entered, task}, timeout=WAIT_BOUND_SECONDS, return_when=asyncio.FIRST_COMPLETED)
    if entered in done:
        return
    entered.cancel()
    if task in done:
        outcome = "was cancelled" if task.cancelled() else f"ended with {task.exception() or task.result()!r}"
        pytest.fail(f"the runner finished without reaching the '{fake.name}' step ({outcome})")
    pytest.fail(f"the '{fake.name}' step was not reached within {WAIT_BOUND_SECONDS}s")


async def _bounded(awaitable):
    return await asyncio.wait_for(awaitable, WAIT_BOUND_SECONDS)


# ---------------------------------------------------------------------------------------------------------- plan parity
async def test_admin_plan_is_lock_then_propagation_then_exactly_the_shared_self_service_plan():
    assert ADMIN_PRELUDE == [ADMIN_LOCK_STEP, ADMIN_PROPAGATION_STEP]
    assert ADMIN_STEP_PLAN == [*ADMIN_PRELUDE, *STEP_PLAN]
    assert ADMIN_STEP_PLAN[-1] == FINAL_STEP == "auth-service"
    assert len(ADMIN_STEP_PLAN) == len(set(ADMIN_STEP_PLAN))


async def test_no_required_service_is_omitted_from_the_admin_plan():
    required = {
        "automation-service", "webhook-service", "instagram-service", "whatsapp-service", "gmb-service",
        "review-service", "review-service:historical-retention", "notification-service", "usage-service",
        "payment-service:subscription-cancel", "payment-service", "analytics-service", "auth-service:avatar-object",
        "auth-service",
    }
    assert required <= set(ADMIN_STEP_PLAN)


async def test_plan_order_respects_every_dependency_rule():
    index = {name: i for i, name in enumerate(ADMIN_STEP_PLAN)}
    for step, deps in DEPENDS_ON.items():
        for dep in deps:
            assert index[dep] < index[step], f"{dep} must run before {step}"
    assert index["webhook-service"] < index["instagram-service"] < index["whatsapp-service"]
    assert index["review-service"] < index["review-service:historical-retention"]
    assert index["payment-service:subscription-cancel"] < index["payment-service"] < index["analytics-service"]
    assert all(index[ADMIN_LOCK_STEP] < index[ADMIN_PROPAGATION_STEP] < index[s] for s in STEP_PLAN)


async def test_shared_client_builders_cover_both_plans_exactly():
    settings = get_settings()
    assert set(build_purge_clients(settings)) == set(STEP_PLAN)
    assert set(build_admin_purge_clients(settings)) == set(PURGE_STEPS)


async def test_every_step_calls_exactly_the_right_client_method():
    """L-3: the keys alone could hide a miswiring (e.g. review stop <-> retention, or the lock wired to the
    identity purge). Each step must be bound to precisely this client method."""
    expected = {
        ADMIN_LOCK_STEP: (AuthServiceClient, AuthServiceClient.lock_user_for_deletion),
        "automation-service": (AutomationServiceClient, AutomationServiceClient.purge_user),
        "instagram-service": (InstagramServiceClient, InstagramServiceClient.purge_user),
        "whatsapp-service": (WhatsAppServiceClient, WhatsAppServiceClient.purge_user),
        "gmb-service": (GmbServiceClient, GmbServiceClient.purge_user),
        "review-service": (ReviewServiceClient, ReviewServiceClient.stop_review_collection),
        "review-service:historical-retention": (ReviewServiceClient, ReviewServiceClient.record_review_data_retention),
        "notification-service": (NotificationServiceClient, NotificationServiceClient.purge_user),
        "usage-service": (UsageServiceClient, UsageServiceClient.purge_user),
        "payment-service:subscription-cancel": (PaymentServiceClient, PaymentServiceClient.cancel_subscriptions_for_deletion),
        "payment-service": (PaymentServiceClient, PaymentServiceClient.purge_user),
        "analytics-service": (AnalyticsServiceClient, AnalyticsServiceClient.purge_user),
        "auth-service:avatar-object": (AuthServiceClient, AuthServiceClient.purge_avatar_objects),
        FINAL_STEP: (AuthServiceClient, AuthServiceClient.purge_user),
    }
    clients = build_admin_purge_clients(get_settings())
    for step, (cls, method) in expected.items():
        bound = clients[step]
        assert isinstance(bound.__self__, cls) and bound.__func__ is method, step
    assert clients["webhook-service"].__qualname__ == "make_webhook_purge.<locals>.purge"
    assert set(expected) | {"webhook-service"} == set(clients)
    worker = build_purge_clients(get_settings())  # the self-service worker's map: the same calls minus the lock
    for step in STEP_PLAN:
        if step != "webhook-service":
            assert worker[step].__func__ is clients[step].__func__, step


async def test_the_service_refuses_to_run_without_a_client_for_every_step(db_session):
    clients = {name: _Fake(name, []) for name in PURGE_STEPS}
    del clients["gmb-service"]
    with pytest.raises(ValueError, match="gmb-service"):
        UserDeletionService(operation_repo=DeletionOperationRepository(db_session),
                            audit_log_repo=AuditLogRepository(db_session), auth_client=object(),
                            purge_clients=clients, restriction_guard=_FakeGuard([]))


# ------------------------------------------------------------------------------------------------- the happy path
async def test_start_requires_a_non_empty_reason(db_session):
    admin = await _admin()
    with pytest.raises(ValidationException):
        await _Saga(db_session).service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="   ")


async def test_success_runs_every_step_once_in_plan_order(db_session):
    admin = await _admin()
    saga = _Saga(db_session)
    user_id = uuid.uuid4()

    operation = await saga.service.start(user_id=user_id, admin_id=admin.id, reason="test cleanup")

    assert operation.status == OPERATION_COMPLETED
    assert saga.order == ADMIN_STEP_PLAN  # lock, propagation, every cleanup step, identity last
    steps = await saga.steps(operation.id)
    assert list(steps) == ADMIN_STEP_PLAN
    assert all(s.status == STEP_COMPLETED and s.error is None for s in steps.values())
    assert all(f.calls == [str(user_id)] for f in saga.fakes.values())
    assert saga.guard.preflights == 1  # before the operation exists (propagation re-checks inside the real guard)
    operation_after, _ = await saga.service.get_operation(operation.id)
    assert operation_after.claim_token is None  # the claim is released when the run ends


async def test_propagation_gets_the_lock_time_and_whether_an_identity_was_found(db_session):
    admin = await _admin()
    saga = _Saga(db_session)
    operation = await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="propagation inputs")
    lock = (await saga.steps(operation.id))[ADMIN_LOCK_STEP]
    assert saga.guard.propagations == [{"locked_at": lock.completed_at, "identity_present": True}]

    gone = _Saga(db_session)
    gone.fakes[ADMIN_LOCK_STEP] = gone.service._clients[ADMIN_LOCK_STEP] = _GoneLock(gone.order)
    await gone.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="identity already gone")
    assert gone.guard.propagations[0]["identity_present"] is False


# ------------------------------------------------------------------------------------------- identity-step safety
@pytest.mark.parametrize("failing", CLEANUP_STEPS)
async def test_any_failed_cleanup_step_blocks_identity_deletion(db_session, failing):
    admin = await _admin()
    saga = _Saga(db_session, **{failing: {"fail": -1}})

    operation = await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason=f"{failing} fails")

    assert operation.status == OPERATION_PARTIALLY_FAILED
    steps = await saga.steps(operation.id)
    assert steps[failing].status == STEP_FAILED
    assert steps[FINAL_STEP].status == STEP_BLOCKED
    assert steps[FINAL_STEP].error_code == PREREQUISITES_INCOMPLETE
    assert failing in steps[FINAL_STEP].error
    assert saga.fakes[FINAL_STEP].calls == []
    assert steps[ADMIN_LOCK_STEP].status == STEP_COMPLETED  # the account stays locked


async def test_a_failed_lock_runs_nothing_else(db_session):
    admin = await _admin()
    saga = _Saga(db_session, **{ADMIN_LOCK_STEP: {"fail": -1}})
    operation = await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="lock fails")
    assert operation.status == OPERATION_PARTIALLY_FAILED
    assert saga.order == [ADMIN_LOCK_STEP]
    steps = await saga.steps(operation.id)
    assert all(steps[s].status == STEP_BLOCKED for s in [ADMIN_PROPAGATION_STEP, *STEP_PLAN])


async def test_failed_propagation_runs_no_cleanup_and_a_retry_resumes(db_session):
    """H-2: until every gated service reports the user RESTRICTED, nothing is cleaned up."""
    admin = await _admin()
    saga = _Saga(db_session, guard={"propagate_fail": 1})
    operation = await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="not yet propagated")

    assert saga.order == [ADMIN_LOCK_STEP, ADMIN_PROPAGATION_STEP]
    steps = await saga.steps(operation.id)
    assert steps[ADMIN_PROPAGATION_STEP].status == STEP_FAILED
    assert steps[ADMIN_PROPAGATION_STEP].error_code == "RESTRICTION_ENFORCEMENT_UNAVAILABLE"
    assert all(steps[s].status == STEP_BLOCKED for s in STEP_PLAN)

    await saga.service.retry_step(operation_id=operation.id, service=ADMIN_PROPAGATION_STEP, admin_id=admin.id)
    assert all(s.status == STEP_COMPLETED for s in (await saga.steps(operation.id)).values())


async def test_steps_depending_on_a_failed_step_are_blocked_not_run(db_session):
    admin = await _admin()
    saga = _Saga(db_session, **{"webhook-service": {"fail": 1}})
    operation = await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="webhook fails")

    steps = await saga.steps(operation.id)
    for dependent in ("instagram-service", "whatsapp-service"):
        assert steps[dependent].status == STEP_BLOCKED and saga.fakes[dependent].calls == []
    assert steps["gmb-service"].status == STEP_COMPLETED

    await saga.service.retry_step(operation_id=operation.id, service="webhook-service", admin_id=admin.id)

    assert all(s.status == STEP_COMPLETED for s in (await saga.steps(operation.id)).values())
    assert saga.order[-4:] == ["webhook-service", "instagram-service", "whatsapp-service", FINAL_STEP]


async def test_retrying_the_failed_step_resumes_and_completes_the_identity_step(db_session):
    admin = await _admin()
    saga = _Saga(db_session, **{"gmb-service": {"fail": 1}})
    operation = await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="gmb fails once")
    assert saga.fakes[FINAL_STEP].calls == []

    step = await saga.service.retry_step(operation_id=operation.id, service="gmb-service", admin_id=admin.id)

    assert step.status == STEP_COMPLETED and step.error is None and step.error_code is None
    assert all(s.status == STEP_COMPLETED for s in (await saga.steps(operation.id)).values())
    assert len(saga.fakes[FINAL_STEP].calls) == 1
    operation_after, _ = await saga.service.get_operation(operation.id)
    assert operation_after.status == OPERATION_COMPLETED and operation_after.claim_token is None


async def test_a_blocked_identity_step_cannot_be_retried_directly(db_session):
    admin = await _admin()
    saga = _Saga(db_session, **{"gmb-service": {"fail": -1}})
    operation = await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="gmb keeps failing")
    with pytest.raises(ConflictException, match="gmb-service"):
        await saga.service.retry_step(operation_id=operation.id, service=FINAL_STEP, admin_id=admin.id)
    assert (await saga.steps(operation.id))[FINAL_STEP].status == STEP_BLOCKED
    assert saga.fakes[FINAL_STEP].calls == []


async def test_a_retry_that_fails_again_keeps_everything_blocked(db_session):
    admin = await _admin()
    saga = _Saga(db_session, **{"payment-service:subscription-cancel": {"fail": -1}})
    operation = await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="razorpay down")
    step = await saga.service.retry_step(
        operation_id=operation.id, service="payment-service:subscription-cancel", admin_id=admin.id)
    assert step.status == STEP_FAILED
    operation_after, _ = await saga.service.get_operation(operation.id)
    assert operation_after.status == OPERATION_PARTIALLY_FAILED
    assert saga.fakes[FINAL_STEP].calls == []


async def test_retry_of_a_completed_step_is_idempotent_and_does_not_recall_the_client(db_session):
    admin = await _admin()
    saga = _Saga(db_session)
    operation = await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="idempotent retry")
    step = await saga.service.retry_step(operation_id=operation.id, service="notification-service", admin_id=admin.id)
    assert step.status == STEP_COMPLETED and len(saga.fakes["notification-service"].calls) == 1


async def test_the_identity_decision_reads_step_statuses_fresh_from_the_database(db_session):
    """M-1: the session does not expire objects on commit. A step whose recorded status changed behind this
    session's back (here: a direct write marks gmb FAILED while the avatar step runs) must block the identity —
    the decision is never taken on the session's stale copy."""
    admin = await _admin()
    holder: dict = {}

    async def mark_gmb_failed():
        await db_session.execute(
            update(DeletionOperationStep)
            .where(DeletionOperationStep.operation_id == holder["op"], DeletionOperationStep.service == "gmb-service")
            .values(status=STEP_FAILED)
            .execution_options(synchronize_session=False)
        )

    saga = _Saga(db_session, **{"auth-service:avatar-object": {"on_call": mark_gmb_failed}})
    original = saga.service._create_operation

    async def capture(**kwargs):
        op = await original(**kwargs)
        holder["op"] = op.id
        return op

    saga.service._create_operation = capture
    operation = await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="stale state")

    steps = await saga.steps(operation.id)
    assert steps["gmb-service"].status == STEP_FAILED
    assert steps[FINAL_STEP].status == STEP_BLOCKED
    assert saga.fakes[FINAL_STEP].calls == []
    assert operation.status == OPERATION_PARTIALLY_FAILED


# ------------------------------------------------------------------------------------------------ Razorpay / reviews
async def test_razorpay_cancellation_runs_before_the_payment_purge_and_analytics(db_session):
    admin = await _admin()
    saga = _Saga(db_session)
    await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="ordering")
    assert saga.order.index("payment-service:subscription-cancel") < saga.order.index("payment-service")
    assert saga.order.index("payment-service") < saga.order.index("analytics-service")


async def test_failed_razorpay_cancellation_blocks_the_payment_purge_analytics_and_identity(db_session):
    admin = await _admin()
    saga = _Saga(db_session, **{"payment-service:subscription-cancel": {"fail": 1}})
    operation = await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="cancel unconfirmed")
    steps = await saga.steps(operation.id)
    for blocked in ("payment-service", "analytics-service", FINAL_STEP):
        assert steps[blocked].status == STEP_BLOCKED and saga.fakes[blocked].calls == []
    await saga.service.retry_step(
        operation_id=operation.id, service="payment-service:subscription-cancel", admin_id=admin.id)
    assert all(s.status == STEP_COMPLETED for s in (await saga.steps(operation.id)).values())
    assert len(saga.fakes["payment-service"].calls) == 1


@pytest.mark.parametrize("failing", ["review-service", "review-service:historical-retention"])
async def test_review_stop_then_retention_and_either_failure_blocks_identity(db_session, failing):
    admin = await _admin()
    saga = _Saga(db_session, **{failing: {"fail": -1}})
    operation = await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="reviews")
    steps = await saga.steps(operation.id)
    assert steps[FINAL_STEP].status == STEP_BLOCKED
    if failing == "review-service":
        assert steps["review-service:historical-retention"].status == STEP_BLOCKED
        assert saga.fakes["review-service:historical-retention"].calls == []


async def test_review_retention_runs_after_collection_is_stopped(db_session):
    admin = await _admin()
    saga = _Saga(db_session)
    await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="ordering")
    assert saga.order.index("review-service") < saga.order.index("review-service:historical-retention")


async def test_gmb_usage_analytics_and_webhook_steps_run(db_session):
    admin = await _admin()
    saga = _Saga(db_session)
    await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="participation")
    for name in ("gmb-service", "usage-service", "analytics-service", "webhook-service"):
        assert len(saga.fakes[name].calls) == 1


# ------------------------------------------------------------------------------------------------ failure modes
async def test_timeout_or_unavailable_downstream_is_recorded_as_failed_never_success(db_session):
    admin = await _admin()
    saga = _Saga(db_session, **{
        "gmb-service": {"fail": -1, "exc": ExternalServiceException("Failed to reach gmb-service: ReadTimeout")},
        "usage-service": {"fail": -1, "exc": ExternalServiceException("Failed to reach usage-service: refused")},
    })
    operation = await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="timeouts")
    steps = await saga.steps(operation.id)
    assert steps["gmb-service"].status == STEP_FAILED and "ReadTimeout" in steps["gmb-service"].error
    assert steps["usage-service"].status == STEP_FAILED
    assert steps[FINAL_STEP].status == STEP_BLOCKED


async def test_an_unexpected_exception_is_recorded_without_its_message_and_blocks_identity(db_session):
    admin = await _admin()
    saga = _Saga(db_session, **{"analytics-service": {"fail": -1, "exc": RuntimeError("secret-ish downstream text")}})
    operation = await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="bug")
    steps = await saga.steps(operation.id)
    assert steps["analytics-service"].error_code == "UNEXPECTED_ERROR"
    assert "secret-ish" not in steps["analytics-service"].error
    assert steps[FINAL_STEP].status == STEP_BLOCKED and operation.status == OPERATION_PARTIALLY_FAILED


async def test_a_lost_response_after_successful_work_is_retried_idempotently(db_session):
    admin = await _admin()
    saga = _Saga(db_session, **{"gmb-service": {"lost_response": True}})
    operation = await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="lost response")
    assert (await saga.steps(operation.id))["gmb-service"].status == STEP_FAILED
    await saga.service.retry_step(operation_id=operation.id, service="gmb-service", admin_id=admin.id)
    steps = await saga.steps(operation.id)
    assert steps["gmb-service"].result == {"step": "gmb-service", "changed": False}
    assert saga.fakes["gmb-service"].effects == 1
    assert all(s.status == STEP_COMPLETED for s in steps.values())


async def test_repeated_hard_delete_of_the_same_user_is_idempotent(db_session):
    admin = await _admin()
    saga = _Saga(db_session)
    user_id = uuid.uuid4()
    first = await saga.service.start(user_id=user_id, admin_id=admin.id, reason="first")
    second = await saga.service.start(user_id=user_id, admin_id=admin.id, reason="second")
    assert first.status == second.status == OPERATION_COMPLETED and first.id != second.id
    assert all(len(f.calls) == 2 for f in saga.fakes.values())
    assert saga.fakes["gmb-service"].effects == 1


async def test_a_second_start_is_refused_while_an_operation_is_in_progress(db_session):
    admin = await _admin()
    user_id = uuid.uuid4()
    running = await DeletionOperationRepository(db_session).create_operation(
        type="USER_HARD_DELETE", target_id=str(user_id), initiated_by_admin_id=admin.id, reason="still running",
        action_id="a", started_at=utcnow())
    saga = _Saga(db_session)
    with pytest.raises(ConflictException, match=str(running.id)):
        await saga.service.start(user_id=user_id, admin_id=admin.id, reason="second")
    assert saga.order == []


async def test_an_abandoned_in_progress_operation_does_not_block_forever(db_session):
    admin = await _admin()
    user_id = uuid.uuid4()
    await DeletionOperationRepository(db_session).create_operation(
        type="USER_HARD_DELETE", target_id=str(user_id), initiated_by_admin_id=admin.id, reason="crashed",
        action_id="a", started_at=utcnow() - timedelta(hours=2))
    operation = await _Saga(db_session).service.start(user_id=user_id, admin_id=admin.id, reason="after a crash")
    assert operation.status == OPERATION_COMPLETED


# ----------------------------------------------------------------------------- H-2: enforcement preflight (service)
@pytest.mark.parametrize("exc", [
    RestrictionEnforcementInactiveException("enforcement disabled in gmb-service"),
    RestrictionEnforcementUnavailableException("gmb-service unreachable"),
])
async def test_start_is_refused_before_anything_happens_when_enforcement_is_not_confirmed(db_session, exc):
    admin = await _admin()
    user_id = uuid.uuid4()
    saga = _Saga(db_session, guard={"preflight_exc": exc})

    with pytest.raises(type(exc)):
        await saga.service.start(user_id=user_id, admin_id=admin.id, reason="no enforcement")

    assert saga.order == []  # not even the lock
    ops = list(await db_session.scalars(select(DeletionOperation).where(DeletionOperation.target_id == str(user_id))))
    assert ops == []
    refused = list(await db_session.scalars(select(AdminAuditLog).where(
        AdminAuditLog.target_id == str(user_id), AdminAuditLog.action == "user.hard_delete_refused")))
    assert [r.payload["reason"] for r in refused] == [exc.error_code]


async def test_a_retry_is_refused_when_enforcement_has_been_switched_off_since(db_session):
    admin = await _admin()
    saga = _Saga(db_session, **{"gmb-service": {"fail": 1}})
    operation = await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="then flag off")
    saga.guard.preflight_exc = RestrictionEnforcementInactiveException("disabled now")

    with pytest.raises(RestrictionEnforcementInactiveException):
        await saga.service.retry_step(operation_id=operation.id, service="gmb-service", admin_id=admin.id)

    assert len(saga.fakes["gmb-service"].calls) == 1 and saga.fakes[FINAL_STEP].calls == []


# ------------------------------------------------------------------------- H-2: RestrictionGuard (fake fetch + clock)
class _Fetch:
    def __init__(self, per_service=None, user_state="RESTRICTED", raise_for=None) -> None:
        self.per_service = per_service or {}
        self.user_state = user_state
        self.raise_for = raise_for or {}
        self.calls: list[tuple[str, str | None]] = []

    async def __call__(self, *, service, admin_user_id, action_id, user_id):
        self.calls.append((service, user_id))
        if service in self.raise_for:
            raise self.raise_for[service]
        data = dict(self.per_service.get(service, healthy_status(service)))
        if user_id is not None and "user_state_for_user" not in data:
            data["user_state"] = data.get("user_state") or self.user_state
        return data


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now
        self.slept: list[float] = []

    def __call__(self) -> datetime:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += timedelta(seconds=seconds)


def _guard(fetch, clock=None) -> RestrictionGuard:
    clock = clock or _Clock(datetime(2026, 11, 24, tzinfo=timezone.utc))
    return RestrictionGuard(fetch_status=fetch, sleep=clock.sleep, clock=clock)  # the shipped margin and limit


async def test_preflight_passes_only_when_every_gated_service_is_enabled_and_ready():
    fetch = _Fetch()
    statuses = await _guard(fetch).preflight(admin_user_id="a", action_id="x")
    assert set(statuses) == set(RESTRICTION_GATED_SERVICES) == {
        "automation-service", "instagram-service", "notification-service", "review-service", "whatsapp-service",
        "gmb-service", "payment-service"}
    assert {s for s, _ in fetch.calls} == set(RESTRICTION_GATED_SERVICES)


@pytest.mark.parametrize("state, expected", [
    ({"enabled": False, "ready": False}, RestrictionEnforcementInactiveException),  # disabled
    ({}, RestrictionEnforcementInactiveException),  # setting missing / field absent: never ALLOW by default
    ({"enabled": True, "ready": False}, RestrictionEnforcementUnavailableException),  # gate UNKNOWN
])
async def test_preflight_fails_closed_for_disabled_missing_or_not_ready(state, expected):
    with pytest.raises(expected, match="whatsapp-service"):
        await _guard(_Fetch({"whatsapp-service": state})).preflight(admin_user_id="a", action_id="x")


@pytest.mark.parametrize("exc", [
    ExternalServiceException("Failed to reach http://review-service:8000"),  # unreachable / timeout
    NotFoundException("Resource not found upstream"),  # an old deployment without the probe route
    UnauthorizedException("admin-service was rejected"),  # credential mismatch
])
async def test_preflight_fails_closed_when_a_service_cannot_be_asked(exc):
    with pytest.raises(RestrictionEnforcementUnavailableException, match="review-service"):
        await _guard(_Fetch(raise_for={"review-service": exc})).preflight(admin_user_id="a", action_id="x")


WORKERS = [(service, worker) for service, names in REQUIRED_WORKERS.items() for worker in names]


@pytest.mark.parametrize("service, worker", WORKERS)
async def test_preflight_refuses_a_worker_with_enforcement_off_although_its_api_reports_on(service, worker):
    """Audit T-05: a partial restart left one worker container on the old setting."""
    fetch = _Fetch({service: worker_state(service, worker, "disabled")})
    with pytest.raises(RestrictionEnforcementInactiveException, match=worker):
        await _guard(fetch).preflight(admin_user_id="a", action_id="x")


@pytest.mark.parametrize("service, worker", WORKERS)
@pytest.mark.parametrize("state", ["stale", "missing", "outdated", "not_ready", "unavailable", None])
async def test_preflight_refuses_a_worker_that_does_not_confirm(service, worker, state):
    fetch = _Fetch({service: worker_state(service, worker, state)})
    with pytest.raises(RestrictionEnforcementUnavailableException, match=worker):
        await _guard(fetch).preflight(admin_user_id="a", action_id="x")


async def test_preflight_refuses_a_service_that_only_vouches_for_its_api():
    """The answer of a service from before AD-03: healthy API, nothing about its workers."""
    old = {k: v for k, v in healthy_status("gmb-service").items() if k not in ("workers", "enforcement_version")}
    with pytest.raises(RestrictionEnforcementUnavailableException, match="gmb-service"):
        await _guard(_Fetch({"gmb-service": old})).preflight(admin_user_id="a", action_id="x")


@pytest.mark.parametrize("answer", [
    healthy_status("payment-service"),  # REVIEW_SERVICE_URL points at payment-service (D1, Task 8C)
    {k: v for k, v in healthy_status("review-service").items() if k != "service"},
    healthy_status("review-service", service=""),
    healthy_status("review-service", service="Review-Service"),
    healthy_status("review-service", service=["review-service"]),
], ids=["another-service", "missing", "empty", "wrong-case", "not-a-string"])
async def test_preflight_refuses_an_answer_that_is_not_from_the_service_asked(answer):
    with pytest.raises(RestrictionEnforcementUnavailableException, match="REVIEW_SERVICE_URL"):
        await _guard(_Fetch({"review-service": answer})).preflight(admin_user_id="a", action_id="x")


async def test_propagation_waits_out_the_longest_staleness_from_the_lock_then_checks_every_service():
    """Audit AD-06: a process that can't reach auth-service uses its old copy for the whole staleness limit, so the
    refresh time (15 s) is not enough."""
    clock = _Clock(datetime(2026, 11, 24, 12, 0, 3, tzinfo=timezone.utc))
    locked_at = datetime(2026, 11, 24, 12, 0, 0, tzinfo=timezone.utc)
    fetch = _Fetch({"gmb-service": healthy_status("gmb-service", max_staleness_seconds=90.0)})

    result = await _guard(fetch, clock).propagate(admin_user_id="a", action_id="x", user_id="u",
                                                  locked_at=locked_at, identity_present=True)

    assert clock.slept == [102.0]  # 90 s (longest) + 15 s margin - 3 s already elapsed
    assert {s for s, u in fetch.calls if u == "u"} == set(RESTRICTION_GATED_SERVICES)
    assert result["identity_present"] is True and result["waited_seconds"] == 102


async def test_propagation_with_the_default_settings_outlasts_the_maximum_staleness():
    now = datetime(2026, 12, 16, tzinfo=timezone.utc)
    clock = _Clock(now)
    await _guard(_Fetch(), clock).propagate(admin_user_id="a", action_id="x", user_id="u", locked_at=now,
                                            identity_present=True)
    default = get_settings().account_restriction_max_staleness_seconds
    assert default == 60.0 and clock.slept == [default + PROPAGATION_MARGIN_SECONDS] == [75.0]


async def test_propagation_waits_for_a_worker_that_tolerates_older_snapshots_than_its_api():
    now = datetime(2026, 12, 16, tzinfo=timezone.utc)
    clock = _Clock(now)
    service, worker = "whatsapp-service", "whatsapp_outbound_worker"
    fetch = _Fetch({service: worker_state(service, worker, "ok", max_staleness_seconds=100.0)})
    await _guard(fetch, clock).propagate(admin_user_id="a", action_id="x", user_id="u", locked_at=now,
                                         identity_present=True)
    assert clock.slept == [115.0]


async def test_propagation_fails_if_a_worker_stops_confirming_during_the_wait():
    service, worker = "gmb-service", "post_schedule_worker"
    now = datetime(2026, 12, 16, tzinfo=timezone.utc)
    clock = _Clock(now)
    fetch = _Fetch()

    async def sleep(seconds: float) -> None:
        await clock.sleep(seconds)
        fetch.per_service[service] = worker_state(service, worker, "missing")

    guard = RestrictionGuard(fetch_status=fetch, sleep=sleep, clock=clock)
    with pytest.raises(RestrictionEnforcementUnavailableException, match=worker):
        await guard.propagate(admin_user_id="a", action_id="x", user_id="u", locked_at=now, identity_present=True)


async def test_propagation_refuses_when_a_staleness_limit_is_not_reported():
    fetch = _Fetch({"gmb-service": healthy_status("gmb-service", max_staleness_seconds=None)})
    with pytest.raises(RestrictionEnforcementUnavailableException, match="did not report"):
        await _guard(fetch).propagate(admin_user_id="a", action_id="x", user_id="u",
                                      locked_at=datetime(2026, 11, 24, tzinfo=timezone.utc), identity_present=True)


async def test_propagation_does_not_sleep_once_the_window_has_passed():
    clock = _Clock(datetime(2026, 11, 24, 12, 5, tzinfo=timezone.utc))
    await _guard(_Fetch(), clock).propagate(admin_user_id="a", action_id="x", user_id="u",
                                            locked_at=datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc),
                                            identity_present=True)
    assert clock.slept == []


@pytest.mark.parametrize("user_state", ["ALLOW", "UNKNOWN", None])
async def test_propagation_fails_unless_every_service_reports_the_user_restricted(user_state):
    fetch = _Fetch({"instagram-service": healthy_status("instagram-service", user_state=user_state,
                                                        user_state_for_user=True)})
    with pytest.raises(RestrictionEnforcementUnavailableException, match="instagram-service"):
        await _guard(fetch).propagate(admin_user_id="a", action_id="x", user_id="u",
                                      locked_at=datetime(2026, 11, 23, tzinfo=timezone.utc), identity_present=True)


async def test_propagation_skips_the_wait_when_no_identity_was_found_but_still_requires_enforcement():
    clock = _Clock(datetime(2026, 11, 24, tzinfo=timezone.utc))
    fetch = _Fetch()
    result = await _guard(fetch, clock).propagate(admin_user_id="a", action_id="x", user_id="u", locked_at=None,
                                                  identity_present=False)
    assert result["identity_present"] is False and clock.slept == []
    assert all(u is None for _, u in fetch.calls)  # preflight only
    with pytest.raises(RestrictionEnforcementInactiveException):
        await _guard(_Fetch({"gmb-service": {"enabled": False}}), clock).propagate(
            admin_user_id="a", action_id="x", user_id="u", locked_at=None, identity_present=False)


async def test_propagation_refuses_a_staleness_longer_than_it_will_wait():
    fetch = _Fetch({"gmb-service": healthy_status("gmb-service", max_staleness_seconds=600.0)})
    with pytest.raises(RestrictionEnforcementUnavailableException, match="exceeds"):
        await _guard(fetch).propagate(admin_user_id="a", action_id="x", user_id="u",
                                      locked_at=datetime(2026, 11, 24, tzinfo=timezone.utc), identity_present=True)


# ----------------------------------------------------------------------------------------- M-1: one runner at a time
async def test_concurrent_starts_for_the_same_user_run_exactly_one_saga():
    admin = await _admin()
    db = _Committed()
    user_id = uuid.uuid4()
    db.targets.append(str(user_id))
    release = asyncio.Event()
    try:
        async with db.sessions() as s1, db.sessions() as s2:
            first = _Saga(s1, **{ADMIN_LOCK_STEP: {"hold": release}})
            second = _Saga(s2)
            task = db.track(first.service.start(user_id=user_id, admin_id=admin.id, reason="one"))
            await _reached(first.fakes[ADMIN_LOCK_STEP], task)  # the first operation exists and is running
            with pytest.raises(ConflictException):
                await second.service.start(user_id=user_id, admin_id=admin.id, reason="two")
            release.set()
            operation = await _bounded(task)
        assert operation.status == OPERATION_COMPLETED
        assert second.order == [] and first.order == ADMIN_STEP_PLAN
    finally:
        release.set()
        await db.cleanup()


async def test_simultaneous_starts_are_serialised_so_only_one_operation_is_created():
    admin = await _admin()
    db = _Committed()
    user_id = uuid.uuid4()
    db.targets.append(str(user_id))
    release = asyncio.Event()
    try:
        async with db.sessions() as s1, db.sessions() as s2:
            sagas = [_Saga(s1, **{ADMIN_LOCK_STEP: {"hold": release}}),
                     _Saga(s2, **{ADMIN_LOCK_STEP: {"hold": release}})]
            tasks = [db.track(s.service.start(user_id=user_id, admin_id=admin.id, reason=f"race {i}"))
                     for i, s in enumerate(sagas)]
            done, _ = await asyncio.wait(tasks, timeout=WAIT_BOUND_SECONDS,
                                         return_when=asyncio.FIRST_COMPLETED)  # the loser fails fast
            assert done, "neither start finished: both are running the saga at once"
            assert isinstance(next(iter(done)).exception(), ConflictException)
            release.set()
            results = await _bounded(asyncio.gather(*tasks, return_exceptions=True))
        assert sum(isinstance(r, ConflictException) for r in results) == 1
        assert sum(isinstance(r, DeletionOperation) for r in results) == 1
        async with db.sessions() as check:
            ops = list(await check.scalars(select(DeletionOperation).where(DeletionOperation.target_id == str(user_id))))
        assert len(ops) == 1
    finally:
        release.set()
        await db.cleanup()


async def _failed_operation(db: _Committed, admin, failing: str = "gmb-service"):
    user_id = uuid.uuid4()
    db.targets.append(str(user_id))
    async with db.sessions() as s:
        saga = _Saga(s, **{failing: {"fail": -1}})
        operation = await saga.service.start(user_id=user_id, admin_id=admin.id, reason="fails, to be retried")
    assert operation.status == OPERATION_PARTIALLY_FAILED
    return operation, user_id


async def test_a_retry_is_refused_while_a_start_is_running_the_same_operation():
    admin = await _admin()
    db = _Committed()
    user_id = uuid.uuid4()
    db.targets.append(str(user_id))
    release = asyncio.Event()
    try:
        async with db.sessions() as s1, db.sessions() as s2:
            runner = _Saga(s1, **{"gmb-service": {"hold": release}})
            task = db.track(runner.service.start(user_id=user_id, admin_id=admin.id, reason="running"))
            await _reached(runner.fakes["gmb-service"], task)  # gmb step IN_PROGRESS, claim held
            operation_id = await s2.scalar(select(DeletionOperation.id).where(
                DeletionOperation.target_id == str(user_id)))
            other = _Saga(s2)
            with pytest.raises(ConflictException, match="already being run"):
                await other.service.retry_step(operation_id=operation_id, service="gmb-service", admin_id=admin.id)
            assert other.order == []
            release.set()
            operation = await _bounded(task)
        assert operation.status == OPERATION_COMPLETED
        assert len(runner.fakes[FINAL_STEP].calls) == 1
    finally:
        release.set()
        await db.cleanup()


async def test_two_concurrent_retries_of_the_same_operation_run_once():
    admin = await _admin()
    db = _Committed()
    release = asyncio.Event()
    try:
        operation, _ = await _failed_operation(db, admin)
        async with db.sessions() as s1, db.sessions() as s2:
            first = _Saga(s1, **{"gmb-service": {"hold": release}})
            second = _Saga(s2)
            task = db.track(first.service.retry_step(
                operation_id=operation.id, service="gmb-service", admin_id=admin.id))
            await _reached(first.fakes["gmb-service"], task)
            with pytest.raises(ConflictException):
                await second.service.retry_step(operation_id=operation.id, service="gmb-service", admin_id=admin.id)
            release.set()
            await _bounded(task)
            final, steps = await first.service.get_operation(operation.id)
        assert second.order == []
        assert final.status == OPERATION_COMPLETED and final.claim_token is None
        assert all(s.status == STEP_COMPLETED for s in steps)
        assert len(first.fakes[FINAL_STEP].calls) == 1
    finally:
        release.set()
        await db.cleanup()


async def test_a_retry_is_refused_while_another_operation_for_the_same_user_is_running():
    admin = await _admin()
    db = _Committed()
    release = asyncio.Event()
    try:
        old, user_id = await _failed_operation(db, admin)
        async with db.sessions() as s1, db.sessions() as s2:
            # A fresh start for the same user is allowed (the old operation is PARTIALLY_FAILED, not running) …
            runner = _Saga(s1, **{"gmb-service": {"hold": release}})
            task = db.track(runner.service.start(user_id=user_id, admin_id=admin.id, reason="new run"))
            await _reached(runner.fakes["gmb-service"], task)
            # … but while it runs, the old operation can't be retried in parallel.
            retrier = _Saga(s2)
            with pytest.raises(ConflictException, match="Another hard delete for this user is running"):
                await retrier.service.retry_step(operation_id=old.id, service="gmb-service", admin_id=admin.id)
            assert retrier.order == []
            release.set()
            await _bounded(task)
    finally:
        release.set()
        await db.cleanup()


async def test_a_runner_that_lost_its_claim_stops_and_never_deletes_the_identity():
    """M-1: if the claim expired and another runner took the operation, the first must not keep going — in
    particular it must not run the identity step or write the final status."""
    admin = await _admin()
    db = _Committed()
    user_id = uuid.uuid4()
    db.targets.append(str(user_id))
    try:
        async with db.sessions() as s1, db.sessions() as thief:
            async def steal():
                await thief.execute(update(DeletionOperation)
                                    .where(DeletionOperation.target_id == str(user_id))
                                    .values(claim_token=uuid.uuid4(), claimed_at=text("now()")))
                await thief.commit()

            saga = _Saga(s1, **{"gmb-service": {"on_call": steal}})
            operation = await saga.service.start(user_id=user_id, admin_id=admin.id, reason="claim stolen")

            assert saga.order[-1] == "gmb-service"  # nothing after the step during which the claim was lost
            assert saga.fakes[FINAL_STEP].calls == []
            row = await thief.scalar(select(DeletionOperation).where(DeletionOperation.id == operation.id))
            await thief.refresh(row)
            assert row.status == OPERATION_IN_PROGRESS and row.claim_token is not None  # left to the new holder
    finally:
        await db.cleanup()


# ----------------------------------------------------------------------------------- pre-H1 operation compatibility
async def test_an_operation_from_the_old_six_step_plan_is_never_completed_by_a_retry(db_session):
    admin = await _admin()
    user_id = uuid.uuid4()
    repo = DeletionOperationRepository(db_session)
    old = await repo.create_operation(type="USER_HARD_DELETE", target_id=str(user_id), initiated_by_admin_id=admin.id,
                                      reason="pre-H1", action_id="a", started_at=utcnow() - timedelta(days=3))
    for name in ("automation-service", "instagram-service", "notification-service", "payment-service",
                 "whatsapp-service", "auth-service"):
        step = await repo.create_step(operation_id=old.id, service=name)
        step.status = STEP_FAILED if name == "payment-service" else STEP_COMPLETED
        await repo.save(step)
    old.status = OPERATION_PARTIALLY_FAILED
    await repo.save(old)
    saga = _Saga(db_session)

    with pytest.raises(ConflictException, match="backfill") as refused:
        await saga.service.retry_step(operation_id=old.id, service="payment-service", admin_id=admin.id)
    assert "gmb-service" in refused.value.message
    assert saga.order == [] and saga.guard.preflights == 0
    step = await saga.service.retry_step(operation_id=old.id, service="notification-service", admin_id=admin.id)
    assert step.status == STEP_COMPLETED


# ----------------------------------------------------------------------------------------------------- audit trail
async def test_audit_records_capture_start_outcomes_blocking_and_completion(db_session):
    admin = await _admin()
    user_id = uuid.uuid4()
    saga = _Saga(db_session, **{"gmb-service": {"fail": 1}})
    operation = await saga.service.start(user_id=user_id, admin_id=admin.id, reason="audit trail")
    await saga.service.retry_step(operation_id=operation.id, service="gmb-service", admin_id=admin.id)

    rows = list(await db_session.scalars(select(AdminAuditLog).where(AdminAuditLog.target_id == str(user_id))))
    actions = [r.action for r in rows]
    for action in ("user.hard_delete_started", "user.hard_delete_step_failed", "user.hard_delete_step_blocked",
                   "user.hard_delete_step_completed"):
        assert action in actions
    blocked = [r.payload for r in rows if r.action == "user.hard_delete_step_blocked"]
    assert any(p["service"] == FINAL_STEP and "gmb-service" in p["waiting_for"] for p in blocked)
    statuses = [r.payload["status"] for r in rows if r.action == "user.hard_delete_completed"]
    assert statuses == [OPERATION_PARTIALLY_FAILED, OPERATION_COMPLETED]
    serialized = str([r.payload for r in rows])
    for forbidden in ("credential", "device_token", "private_key", "password", "token"):
        assert forbidden not in serialized


async def test_every_step_row_exists_from_the_start(db_session):
    admin = await _admin()
    saga = _Saga(db_session, **{ADMIN_LOCK_STEP: {"fail": -1}})
    operation = await saga.service.start(user_id=uuid.uuid4(), admin_id=admin.id, reason="early failure")
    steps = await saga.steps(operation.id)
    assert list(steps) == ADMIN_STEP_PLAN
    assert STEP_PENDING not in {s.status for s in steps.values()}
    assert operation.status != OPERATION_IN_PROGRESS
