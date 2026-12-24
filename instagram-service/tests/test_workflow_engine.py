"""Tests for `WorkflowEngine` — pure orchestration, against real Postgres
(`db_session`) with a fake `EventPublisher` and fake `StepExecutor`s (no
real Meta calls; `SendDMExecutor` itself is tested separately in
`test_send_dm_executor.py`).
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.enums import WorkflowExecutionStatus
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.services.follow_verification import FollowCheckResult
from app.services.workflow_engine import WorkflowEngine
from sendlo_shared.cache import EntitlementCacheEntry, entitlement_cache_key
from sendlo_shared.enums import FollowCheckStatus, StepType
from sendlo_shared.event_bus import FollowGateCheckedEvent
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.redis import RedisClient
from tests.fake_event_publisher import FakeEventPublisher
from tests.redis_test_utils import isolated_redis_url

pytestmark = pytest.mark.asyncio

_NOW = datetime.now(timezone.utc)


class _FakeExecutor:
    def __init__(self, *, fail_with: Exception | None = None) -> None:
        self.calls: list[tuple] = []
        self._fail_with = fail_with

    async def execute(self, context, step) -> None:
        self.calls.append((context, step))
        if self._fail_with is not None:
            raise self._fail_with


async def _make_execution_with_steps(db_session, *, step_configs: list[dict]):
    repo = WorkflowExecutionRepository(db_session)
    execution = await repo.create_if_not_duplicate(
        event_id=f"evt-{uuid.uuid4().hex[:12]}",
        automation_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        instagram_account_id=uuid.uuid4(),
        workflow_id=uuid.uuid4(),
        workflow_version=1,
        recipient_id="fan-1",
        comment_id=f"comment-{uuid.uuid4().hex[:8]}",
        comment_created_at=_NOW,
        matched_keyword="guide",
    )
    steps = [
        {"step_order": i, "step_type": "SEND_DM", "config": cfg} for i, cfg in enumerate(step_configs)
    ]
    await repo.create_steps(workflow_execution_id=execution.id, steps=steps)
    return execution, repo


async def test_advance_runs_the_first_pending_step(db_session):
    execution, repo = await _make_execution_with_steps(db_session, step_configs=[{"message": "hi"}])
    executor = _FakeExecutor()
    publisher = FakeEventPublisher()
    engine = WorkflowEngine(
        execution_repo=repo, registry={StepType.SEND_DM: executor}, event_publisher=publisher
    )

    await engine.advance(execution)

    assert len(executor.calls) == 1
    steps = await repo.list_steps_for_execution(execution.id)
    assert steps[0].status == WorkflowExecutionStatus.COMPLETED
    assert execution.status == WorkflowExecutionStatus.IN_PROGRESS  # more steps could follow
    event_names = [e.event_name for e in publisher.published]
    assert event_names == ["workflow_step.started", "workflow_step.completed"]


async def test_advance_marks_execution_completed_when_no_steps_remain(db_session):
    execution, repo = await _make_execution_with_steps(db_session, step_configs=[{"message": "hi"}])
    executor = _FakeExecutor()
    publisher = FakeEventPublisher()
    engine = WorkflowEngine(
        execution_repo=repo, registry={StepType.SEND_DM: executor}, event_publisher=publisher
    )

    await engine.advance(execution)  # runs the only step
    await engine.advance(execution)  # nothing left -> completes the execution

    assert execution.status == WorkflowExecutionStatus.COMPLETED
    assert execution.completed_at is not None
    event_names = [e.event_name for e in publisher.published]
    assert event_names[-1] == "workflow.completed"
    assert publisher.published[-1].status == "COMPLETED"


async def test_advance_processes_exactly_one_step_per_call(db_session):
    execution, repo = await _make_execution_with_steps(
        db_session, step_configs=[{"message": "one"}, {"message": "two"}]
    )
    executor = _FakeExecutor()
    engine = WorkflowEngine(
        execution_repo=repo, registry={StepType.SEND_DM: executor}, event_publisher=FakeEventPublisher()
    )

    await engine.advance(execution)

    assert len(executor.calls) == 1  # not both steps
    steps = await repo.list_steps_for_execution(execution.id)
    assert steps[0].status == WorkflowExecutionStatus.COMPLETED
    assert steps[1].status == WorkflowExecutionStatus.PENDING


async def test_executor_failure_fails_the_step_and_the_execution(db_session):
    execution, repo = await _make_execution_with_steps(db_session, step_configs=[{"message": "hi"}])
    executor = _FakeExecutor(fail_with=ExternalServiceException("Meta rejected it"))
    publisher = FakeEventPublisher()
    engine = WorkflowEngine(
        execution_repo=repo, registry={StepType.SEND_DM: executor}, event_publisher=publisher
    )

    await engine.advance(execution)

    steps = await repo.list_steps_for_execution(execution.id)
    assert steps[0].status == WorkflowExecutionStatus.FAILED
    assert steps[0].last_error == "Meta rejected it"
    assert execution.status == WorkflowExecutionStatus.FAILED

    event_names = [e.event_name for e in publisher.published]
    assert event_names == ["workflow_step.started", "workflow_step.failed", "workflow.completed"]
    failed_event = publisher.published[1]
    assert failed_event.will_retry is False
    assert publisher.published[-1].status == "FAILED"


async def test_missing_executor_fails_gracefully(db_session):
    execution, repo = await _make_execution_with_steps(db_session, step_configs=[{"message": "hi"}])
    engine = WorkflowEngine(execution_repo=repo, registry={}, event_publisher=FakeEventPublisher())

    await engine.advance(execution)

    steps = await repo.list_steps_for_execution(execution.id)
    assert steps[0].status == WorkflowExecutionStatus.FAILED
    assert "No executor registered" in steps[0].last_error
    assert execution.status == WorkflowExecutionStatus.FAILED


async def test_advance_on_already_terminal_execution_is_a_noop(db_session):
    execution, repo = await _make_execution_with_steps(db_session, step_configs=[{"message": "hi"}])
    await repo.mark_execution_completed(execution)
    executor = _FakeExecutor()
    engine = WorkflowEngine(
        execution_repo=repo, registry={StepType.SEND_DM: executor}, event_publisher=FakeEventPublisher()
    )

    await engine.advance(execution)

    assert executor.calls == []


async def test_context_passed_to_executor_carries_execution(db_session):
    execution, repo = await _make_execution_with_steps(db_session, step_configs=[{"message": "hi"}])
    executor = _FakeExecutor()
    engine = WorkflowEngine(
        execution_repo=repo, registry={StepType.SEND_DM: executor}, event_publisher=FakeEventPublisher()
    )

    await engine.advance(execution)

    context, step = executor.calls[0]
    assert context.execution.id == execution.id
    assert step.config == {"message": "hi"}


# ----------------------------------------------------------------------
# WAIT_FOR_MESSAGE (engine-owned, not executor-dispatched)
# ----------------------------------------------------------------------


async def _make_wait_execution(db_session, *, config: dict | None = None):
    repo = WorkflowExecutionRepository(db_session)
    execution = await repo.create_if_not_duplicate(
        event_id=f"evt-{uuid.uuid4().hex[:12]}",
        automation_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        instagram_account_id=uuid.uuid4(),
        workflow_id=uuid.uuid4(),
        workflow_version=1,
        recipient_id="fan-1",
        comment_id=f"comment-{uuid.uuid4().hex[:8]}",
        comment_created_at=_NOW,
        matched_keyword="guide",
    )
    await repo.create_steps(
        workflow_execution_id=execution.id,
        steps=[{"step_order": 0, "step_type": "WAIT_FOR_MESSAGE", "config": config or {}}],
    )
    return execution, repo


async def test_advance_on_wait_for_message_marks_execution_and_step_waiting(db_session):
    execution, repo = await _make_wait_execution(db_session, config={"timeout_hours": 6})
    publisher = FakeEventPublisher()
    engine = WorkflowEngine(execution_repo=repo, registry={}, event_publisher=publisher)

    await engine.advance(execution)

    steps = await repo.list_steps_for_execution(execution.id)
    assert steps[0].status == WorkflowExecutionStatus.WAITING
    assert steps[0].interaction_expires_at is not None
    assert execution.status == WorkflowExecutionStatus.WAITING
    event_names = [e.event_name for e in publisher.published]
    assert event_names == ["workflow_step.started"]  # no "completed" -- it's paused, not done


async def test_advance_on_wait_for_message_defaults_timeout_when_unset(db_session):
    execution, repo = await _make_wait_execution(db_session, config={})

    engine = WorkflowEngine(execution_repo=repo, registry={}, event_publisher=FakeEventPublisher())
    before = datetime.now(timezone.utc)
    await engine.advance(execution)

    steps = await repo.list_steps_for_execution(execution.id)
    delta = steps[0].interaction_expires_at - before
    assert timedelta(hours=23) < delta < timedelta(hours=25)  # ~24h default


async def test_resume_from_message_completes_step_and_returns_execution_in_progress(db_session):
    execution, repo = await _make_wait_execution(db_session)
    publisher = FakeEventPublisher()
    engine = WorkflowEngine(execution_repo=repo, registry={}, event_publisher=publisher)
    await engine.advance(execution)  # -> WAITING
    step = await repo.get_waiting_step(execution.id)
    assert execution.conversation_open is False

    resolved_by = {"interaction_type": "MESSAGE", "payload": "READY", "title": None}
    await engine.resume_from_message(execution, step, resolved_by=resolved_by)

    steps = await repo.list_steps_for_execution(execution.id)
    assert steps[0].status == WorkflowExecutionStatus.COMPLETED
    assert steps[0].resolved_by == resolved_by
    assert execution.status == WorkflowExecutionStatus.IN_PROGRESS
    # A real conversation now exists — any later SEND_DM must use the Send
    # API, not Private Reply (see SendDMExecutor).
    assert execution.conversation_open is True
    event_names = [e.event_name for e in publisher.published]
    assert event_names == ["workflow_step.started", "workflow_step.completed"]


async def test_advance_rejects_second_wait_for_same_account_and_recipient(db_session):
    repo = WorkflowExecutionRepository(db_session)
    account_id = uuid.uuid4()

    async def _make(recipient_id: str):
        execution = await repo.create_if_not_duplicate(
            event_id=f"evt-{uuid.uuid4().hex[:12]}",
            automation_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            instagram_account_id=account_id,
            workflow_id=uuid.uuid4(),
            workflow_version=1,
            recipient_id=recipient_id,
            comment_id=f"comment-{uuid.uuid4().hex[:8]}",
            comment_created_at=_NOW,
            matched_keyword="guide",
        )
        await repo.create_steps(
            workflow_execution_id=execution.id,
            steps=[{"step_order": 0, "step_type": "WAIT_FOR_MESSAGE", "config": {}}],
        )
        return execution

    first_execution = await _make("fan-1")
    second_execution = await _make("fan-1")  # same account + recipient as the first
    publisher = FakeEventPublisher()
    engine = WorkflowEngine(execution_repo=repo, registry={}, event_publisher=publisher)

    await engine.advance(first_execution)
    assert first_execution.status == WorkflowExecutionStatus.WAITING

    await engine.advance(second_execution)

    # SKIPPED, not FAILED — a business-policy decision, not a real failure
    # (see WorkflowExecutionStatus.SKIPPED's docstring).
    assert second_execution.status == WorkflowExecutionStatus.SKIPPED
    second_steps = await repo.list_steps_for_execution(second_execution.id)
    assert second_steps[0].status == WorkflowExecutionStatus.SKIPPED
    assert "already WAITING" in second_steps[0].last_error
    assert first_execution.status == WorkflowExecutionStatus.WAITING  # untouched
    completed_events = [e for e in publisher.published if e.event_name == "workflow.completed"]
    assert completed_events[-1].status == "SKIPPED"


async def test_advance_allows_concurrent_waits_for_different_recipients(db_session):
    repo = WorkflowExecutionRepository(db_session)
    account_id = uuid.uuid4()

    async def _make(recipient_id: str):
        execution = await repo.create_if_not_duplicate(
            event_id=f"evt-{uuid.uuid4().hex[:12]}",
            automation_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            instagram_account_id=account_id,
            workflow_id=uuid.uuid4(),
            workflow_version=1,
            recipient_id=recipient_id,
            comment_id=f"comment-{uuid.uuid4().hex[:8]}",
            comment_created_at=_NOW,
            matched_keyword="guide",
        )
        await repo.create_steps(
            workflow_execution_id=execution.id,
            steps=[{"step_order": 0, "step_type": "WAIT_FOR_MESSAGE", "config": {}}],
        )
        return execution

    execution_a = await _make("fan-a")
    execution_b = await _make("fan-b")
    engine = WorkflowEngine(execution_repo=repo, registry={}, event_publisher=FakeEventPublisher())

    await engine.advance(execution_a)
    await engine.advance(execution_b)

    assert execution_a.status == WorkflowExecutionStatus.WAITING
    assert execution_b.status == WorkflowExecutionStatus.WAITING


async def test_sweep_expired_waits_fails_only_expired_executions(db_session):
    expired_execution, expired_repo = await _make_wait_execution(db_session, config={"timeout_hours": 1})
    fresh_execution, _ = await _make_wait_execution(db_session, config={"timeout_hours": 999})
    publisher = FakeEventPublisher()
    engine = WorkflowEngine(execution_repo=expired_repo, registry={}, event_publisher=publisher)

    await engine.advance(expired_execution)
    await engine.advance(fresh_execution)

    # Force the first one's deadline into the past without waiting real time.
    expired_step = await expired_repo.get_waiting_step(expired_execution.id)
    await expired_repo.mark_step_waiting(
        expired_step, expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)
    )

    timed_out = await engine.sweep_expired_waits()

    assert timed_out == 1
    assert expired_execution.status == WorkflowExecutionStatus.FAILED
    expired_steps = await expired_repo.list_steps_for_execution(expired_execution.id)
    assert expired_steps[0].status == WorkflowExecutionStatus.FAILED
    assert "timed out" in expired_steps[0].last_error
    assert fresh_execution.status == WorkflowExecutionStatus.WAITING  # untouched
    event_names = [e.event_name for e in publisher.published]
    assert event_names[-1] == "workflow.completed"
    assert publisher.published[-1].status == "FAILED"


# ----------------------------------------------------------------------
# FOLLOW_GATE (Follow to Get Link — engine-owned, not executor-dispatched)
# ----------------------------------------------------------------------


class _FakeFollowVerificationService:
    """Queues results to return in order; falls back to `default_status`
    once the queue is empty. Every call is recorded so tests can assert
    the security-critical property: `.check()` is ALWAYS actually called,
    regardless of what a caller's `resolved_by`/postback payload claims.
    """

    def __init__(
        self, *, results: list | None = None, default_status: FollowCheckStatus = FollowCheckStatus.FOLLOWING
    ) -> None:
        self.calls: list[tuple] = []
        self._results = list(results) if results is not None else None
        self._default_status = default_status

    async def check(self, *, instagram_account_id, recipient_id):
        self.calls.append((instagram_account_id, recipient_id))
        status = self._results.pop(0) if self._results else self._default_status
        return FollowCheckResult(status=status, checked_at=datetime.now(timezone.utc))


class _FakeFollowGatePrompter:
    def __init__(self) -> None:
        self.confirms_sent: list = []
        self.prompts_sent: list = []
        self.retries_sent: list = []
        self.unavailable_sent: list = []

    async def send_confirm(self, execution, step) -> None:
        self.confirms_sent.append((execution, step))

    async def send_prompt(self, execution, step) -> None:
        self.prompts_sent.append((execution, step))

    async def send_retry(self, execution, step) -> None:
        self.retries_sent.append((execution, step))

    async def send_unavailable(self, execution, step) -> None:
        self.unavailable_sent.append((execution, step))


class _FakeFollowGateRateLimiter:
    def __init__(self, *, limited: bool = False) -> None:
        self.limited = limited
        self.calls: list = []

    async def is_rate_limited(self, *, instagram_account_id, recipient_id) -> bool:
        self.calls.append((instagram_account_id, recipient_id))
        return self.limited


_FOLLOW_GATE_CONFIG = {
    "confirm_message_template": "Click below to get access!",
    "prompt_message_template": "Please follow!",
    "retry_message_template": "Still not following, try again.",
    "unavailable_message_template": "Can't verify right now.",
}


async def _make_follow_gate_execution(db_session, *, config: dict | None = None):
    repo = WorkflowExecutionRepository(db_session)
    execution = await repo.create_if_not_duplicate(
        event_id=f"evt-{uuid.uuid4().hex[:12]}",
        automation_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        instagram_account_id=uuid.uuid4(),
        workflow_id=uuid.uuid4(),
        workflow_version=1,
        recipient_id="fan-1",
        comment_id=f"comment-{uuid.uuid4().hex[:8]}",
        comment_created_at=_NOW,
        matched_keyword="guide",
    )
    await repo.create_steps(
        workflow_execution_id=execution.id,
        steps=[{"step_order": 0, "step_type": "FOLLOW_GATE", "config": config or _FOLLOW_GATE_CONFIG}],
    )
    return execution, repo


async def _seed_follow_gate_entitlement(redis_client, user_id, *, follow_gate: bool) -> None:
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(
            subscription_active=True, features={"workflow": {"follow_gate": follow_gate}}
        ).model_dump(mode="json"),
    )


def _follow_gate_engine(
    repo, *, publisher=None, verification=None, prompter=None, rate_limiter=None, redis_client=None
) -> WorkflowEngine:
    return WorkflowEngine(
        execution_repo=repo,
        registry={},
        event_publisher=publisher or FakeEventPublisher(),
        follow_verification=verification if verification is not None else _FakeFollowVerificationService(),
        follow_gate_prompter=prompter if prompter is not None else _FakeFollowGatePrompter(),
        follow_gate_rate_limiter=rate_limiter if rate_limiter is not None else _FakeFollowGateRateLimiter(),
        redis_client=redis_client,
        follow_gate_default_max_retries=5,
        follow_gate_default_timeout_hours=24,
    )


async def test_advance_on_follow_gate_sends_confirm_and_marks_waiting(db_session):
    """`_start_follow_gate` sends the initial "click to confirm" access
    message ONLY - the real follow-gate prompt (Visit Profile/I'm
    Following) is never sent at this point, only later from
    `resume_follow_gate`, and only if the Confirm tap's own follow check
    comes back NOT_FOLLOWING."""
    execution, repo = await _make_follow_gate_execution(db_session)
    prompter = _FakeFollowGatePrompter()
    publisher = FakeEventPublisher()
    engine = _follow_gate_engine(repo, publisher=publisher, prompter=prompter)

    await engine.advance(execution)

    assert len(prompter.confirms_sent) == 1
    assert prompter.prompts_sent == []
    steps = await repo.list_steps_for_execution(execution.id)
    assert steps[0].status == WorkflowExecutionStatus.WAITING
    assert steps[0].interaction_expires_at is not None
    assert execution.status == WorkflowExecutionStatus.WAITING
    event_names = [e.event_name for e in publisher.published]
    assert event_names == ["workflow_step.started"]


async def test_start_follow_gate_fails_step_when_unconfigured(db_session):
    """Defense-in-depth: if instagram-service's own deployment forgot to
    wire the follow-gate collaborators (a config-drift bug, not a real
    user path), the step fails loudly instead of silently skipping
    verification."""
    execution, repo = await _make_follow_gate_execution(db_session)
    engine = WorkflowEngine(execution_repo=repo, registry={}, event_publisher=FakeEventPublisher())

    await engine.advance(execution)

    steps = await repo.list_steps_for_execution(execution.id)
    assert steps[0].status == WorkflowExecutionStatus.FAILED
    assert "isn't configured" in steps[0].last_error


# Follow Gate / Phase 2 — Scenario H: runtime execution is blocked when the
# creator's plan doesn't entitle them to Follow Gate, even though the
# automation/step itself is fully configured (automation.follow_gate_enabled
# would be True in the real DB row — this test operates at the execution/
# step level, which is what actually gates a real Meta call).
async def test_start_follow_gate_blocked_when_plan_does_not_entitle_follow_gate(db_session):
    redis = RedisClient(isolated_redis_url())
    try:
        execution, repo = await _make_follow_gate_execution(db_session)
        await _seed_follow_gate_entitlement(redis, execution.user_id, follow_gate=False)
        prompter = _FakeFollowGatePrompter()
        engine = _follow_gate_engine(repo, prompter=prompter, redis_client=redis)

        await engine.advance(execution)

        steps = await repo.list_steps_for_execution(execution.id)
        assert steps[0].status == WorkflowExecutionStatus.FAILED
        assert "no longer available" in steps[0].last_error
        assert prompter.confirms_sent == []  # never sent - nothing was ever offered to the fan
        assert prompter.prompts_sent == []
    finally:
        await redis.close()


# Scenario E (instagram-service half): a downgrade blocks execution but
# never touches the step's own stored config - the next execution attempt
# re-checks live and would succeed again if entitlement is restored.
async def test_start_follow_gate_blocked_leaves_step_config_untouched(db_session):
    redis = RedisClient(isolated_redis_url())
    try:
        execution, repo = await _make_follow_gate_execution(db_session)
        await _seed_follow_gate_entitlement(redis, execution.user_id, follow_gate=False)
        engine = _follow_gate_engine(repo, redis_client=redis)

        await engine.advance(execution)

        steps = await repo.list_steps_for_execution(execution.id)
        assert steps[0].config == _FOLLOW_GATE_CONFIG  # config untouched, only this execution is blocked
    finally:
        await redis.close()


# No entitlement cache entry at all (Free tier, no Subscription row) is
# treated the same as an explicit False - fail-open to FREE_TIER_FEATURES={}.
async def test_start_follow_gate_blocked_when_no_entitlement_cache_entry_exists(db_session):
    redis = RedisClient(isolated_redis_url())
    try:
        execution, repo = await _make_follow_gate_execution(db_session)
        # deliberately not seeding any entitlement cache entry
        engine = _follow_gate_engine(repo, redis_client=redis)

        await engine.advance(execution)

        steps = await repo.list_steps_for_execution(execution.id)
        assert steps[0].status == WorkflowExecutionStatus.FAILED
        assert "no longer available" in steps[0].last_error
    finally:
        await redis.close()


async def test_resume_follow_gate_following_delivers_and_completes_step(db_session):
    execution, repo = await _make_follow_gate_execution(db_session)
    verification = _FakeFollowVerificationService(default_status=FollowCheckStatus.FOLLOWING)
    publisher = FakeEventPublisher()
    engine = _follow_gate_engine(repo, publisher=publisher, verification=verification)
    await engine.advance(execution)  # -> WAITING
    step = await repo.get_waiting_step(execution.id)

    resolved_by = {"interaction_type": "POSTBACK", "payload": "follow_gate_verify", "title": "I'm Following"}
    await engine.resume_follow_gate(execution, step, resolved_by=resolved_by)

    assert len(verification.calls) == 1  # the real check was actually awaited
    steps = await repo.list_steps_for_execution(execution.id)
    assert steps[0].status == WorkflowExecutionStatus.COMPLETED
    assert steps[0].resolved_by == resolved_by
    assert execution.status == WorkflowExecutionStatus.IN_PROGRESS
    assert execution.conversation_open is True
    checked_events = [e for e in publisher.published if isinstance(e, FollowGateCheckedEvent)]
    assert len(checked_events) == 1
    assert checked_events[0].status == "FOLLOWING"


async def test_resume_follow_gate_confirm_tap_not_following_sends_real_gate_prompt_for_the_first_time(db_session):
    """The Confirm tap (the very first `resume_follow_gate` call,
    `step.attempts == 1`) triggers the first live follow check. Not
    following -> the REAL follow-gate prompt (Visit Profile/I'm Following)
    is sent for the first time here - never a "retry" message, since the
    fan has never yet seen the actual gate."""
    execution, repo = await _make_follow_gate_execution(db_session)
    verification = _FakeFollowVerificationService(default_status=FollowCheckStatus.NOT_FOLLOWING)
    prompter = _FakeFollowGatePrompter()
    engine = _follow_gate_engine(repo, verification=verification, prompter=prompter)
    await engine.advance(execution)
    step = await repo.get_waiting_step(execution.id)
    attempts_before = step.attempts
    assert attempts_before == 1  # the Confirm-triggered call

    await engine.resume_follow_gate(
        execution, step, resolved_by={"interaction_type": "POSTBACK", "payload": "x", "title": None}
    )

    assert len(prompter.prompts_sent) == 1  # the real gate message, shown for the first time
    assert prompter.retries_sent == []
    assert prompter.unavailable_sent == []
    steps = await repo.list_steps_for_execution(execution.id)
    assert steps[0].status == WorkflowExecutionStatus.WAITING  # never delivered
    assert steps[0].attempts == attempts_before + 1
    assert execution.status == WorkflowExecutionStatus.WAITING
    # The Confirm tap is itself a real interaction - conversation_open must
    # be true BEFORE send_prompt is called, so FollowGatePrompter._send()
    # routes through the Send API, never a second Private Reply against
    # the same comment_id send_confirm already used.
    assert execution.conversation_open is True


async def test_resume_follow_gate_im_following_tap_not_following_sends_retry(db_session):
    """A SECOND `resume_follow_gate` call (the "I'm Following" tap, after
    the fan already saw the real gate prompt once) that still isn't
    following sends the retry message, not the initial prompt again."""
    execution, repo = await _make_follow_gate_execution(db_session)
    verification = _FakeFollowVerificationService(default_status=FollowCheckStatus.NOT_FOLLOWING)
    prompter = _FakeFollowGatePrompter()
    engine = _follow_gate_engine(repo, verification=verification, prompter=prompter)
    await engine.advance(execution)
    step = await repo.get_waiting_step(execution.id)
    resolved_by = {"interaction_type": "POSTBACK", "payload": "x", "title": None}
    await engine.resume_follow_gate(execution, step, resolved_by=resolved_by)  # Confirm tap -> prompt sent
    attempts_before = step.attempts

    await engine.resume_follow_gate(execution, step, resolved_by=resolved_by)  # I'm Following tap

    assert len(prompter.prompts_sent) == 1  # unchanged - still only the one from the Confirm tap
    assert len(prompter.retries_sent) == 1
    assert prompter.unavailable_sent == []
    steps = await repo.list_steps_for_execution(execution.id)
    assert steps[0].status == WorkflowExecutionStatus.WAITING  # never delivered
    assert steps[0].attempts == attempts_before + 1
    assert execution.status == WorkflowExecutionStatus.WAITING
    assert execution.conversation_open is True  # already opened by the earlier Confirm tap


async def test_resume_follow_gate_im_following_tap_verified_completes_after_confirm_not_following(db_session):
    """The full chain: Confirm tap (not following, real gate prompt shown)
    -> "I'm Following" tap (now following) -> step completes and the
    protected next step becomes reachable. Two `resume_follow_gate` calls,
    not one - proving completion works correctly on the SECOND tap, not
    just the first."""
    execution, repo = await _make_follow_gate_execution(db_session)
    verification = _FakeFollowVerificationService(
        results=[FollowCheckStatus.NOT_FOLLOWING], default_status=FollowCheckStatus.FOLLOWING
    )
    prompter = _FakeFollowGatePrompter()
    publisher = FakeEventPublisher()
    engine = _follow_gate_engine(repo, publisher=publisher, verification=verification, prompter=prompter)
    await engine.advance(execution)
    step = await repo.get_waiting_step(execution.id)
    resolved_by = {"interaction_type": "POSTBACK", "payload": "x", "title": None}

    await engine.resume_follow_gate(execution, step, resolved_by=resolved_by)  # Confirm tap, not following
    assert len(prompter.prompts_sent) == 1
    steps = await repo.list_steps_for_execution(execution.id)
    assert steps[0].status == WorkflowExecutionStatus.WAITING

    await engine.resume_follow_gate(execution, step, resolved_by=resolved_by)  # I'm Following tap, following

    assert len(verification.calls) == 2
    steps = await repo.list_steps_for_execution(execution.id)
    assert steps[0].status == WorkflowExecutionStatus.COMPLETED
    assert execution.status == WorkflowExecutionStatus.IN_PROGRESS  # next advance() picks up the protected step
    assert execution.conversation_open is True


async def test_resume_follow_gate_already_following_on_confirm_tap_skips_gate_message_entirely(db_session):
    """The required "already following" shortcut: FOLLOWING on the very
    first (Confirm-triggered) check completes the step immediately - the
    real follow-gate prompt is never sent at all, only the confirm
    message from `_start_follow_gate`."""
    execution, repo = await _make_follow_gate_execution(db_session)
    verification = _FakeFollowVerificationService(default_status=FollowCheckStatus.FOLLOWING)
    prompter = _FakeFollowGatePrompter()
    publisher = FakeEventPublisher()
    engine = _follow_gate_engine(repo, publisher=publisher, verification=verification, prompter=prompter)
    await engine.advance(execution)  # sends confirm, marks WAITING, attempts=1
    step = await repo.get_waiting_step(execution.id)

    await engine.resume_follow_gate(
        execution, step, resolved_by={"interaction_type": "POSTBACK", "payload": "x", "title": None}
    )

    assert len(prompter.confirms_sent) == 1  # only the initial confirm message
    assert prompter.prompts_sent == []  # the follow-gate prompt was never shown
    assert prompter.retries_sent == []
    steps = await repo.list_steps_for_execution(execution.id)
    assert steps[0].status == WorkflowExecutionStatus.COMPLETED
    assert execution.status == WorkflowExecutionStatus.IN_PROGRESS
    assert execution.conversation_open is True  # the Confirm tap opened it


@pytest.mark.parametrize(
    "status",
    [FollowCheckStatus.CONSENT_REQUIRED, FollowCheckStatus.RATE_LIMITED, FollowCheckStatus.TEMPORARY_ERROR, FollowCheckStatus.UNKNOWN],
)
async def test_resume_follow_gate_never_delivers_on_any_non_following_status(db_session, status):
    """The core security property: only a real, awaited FOLLOWING result
    ever completes the step — every other status (including ones a future
    Meta change might introduce) takes the "can't proceed yet" branch."""
    execution, repo = await _make_follow_gate_execution(db_session)
    verification = _FakeFollowVerificationService(default_status=status)
    engine = _follow_gate_engine(repo, verification=verification)
    await engine.advance(execution)
    step = await repo.get_waiting_step(execution.id)

    await engine.resume_follow_gate(
        execution, step, resolved_by={"interaction_type": "POSTBACK", "payload": "x", "title": None}
    )

    steps = await repo.list_steps_for_execution(execution.id)
    assert steps[0].status != WorkflowExecutionStatus.COMPLETED
    assert execution.status != WorkflowExecutionStatus.IN_PROGRESS


async def test_resume_follow_gate_forged_payload_cannot_bypass_verification(db_session):
    """A malicious/forged postback payload claiming anything at all still
    goes through a real, awaited verification call — the payload's content
    has no bearing on the outcome."""
    execution, repo = await _make_follow_gate_execution(db_session)
    verification = _FakeFollowVerificationService(default_status=FollowCheckStatus.NOT_FOLLOWING)
    engine = _follow_gate_engine(repo, verification=verification)
    await engine.advance(execution)
    step = await repo.get_waiting_step(execution.id)

    forged_resolved_by = {
        "interaction_type": "POSTBACK", "payload": "follow_gate_verify", "title": "I'm Following (forged)",
    }
    await engine.resume_follow_gate(execution, step, resolved_by=forged_resolved_by)

    assert len(verification.calls) == 1  # verification was still actually called
    steps = await repo.list_steps_for_execution(execution.id)
    assert steps[0].status == WorkflowExecutionStatus.WAITING  # not delivered despite the forged claim


async def test_resume_follow_gate_exhausts_retries_and_fails_terminally(db_session):
    execution, repo = await _make_follow_gate_execution(
        db_session, config={**_FOLLOW_GATE_CONFIG, "max_retries": 1}
    )
    verification = _FakeFollowVerificationService(default_status=FollowCheckStatus.NOT_FOLLOWING)
    prompter = _FakeFollowGatePrompter()
    publisher = FakeEventPublisher()
    engine = _follow_gate_engine(repo, publisher=publisher, verification=verification, prompter=prompter)
    await engine.advance(execution)  # attempts=1 already (try_mark_waiting)
    step = await repo.get_waiting_step(execution.id)

    await engine.resume_follow_gate(
        execution, step, resolved_by={"interaction_type": "POSTBACK", "payload": "x", "title": None}
    )

    assert prompter.retries_sent == []  # no more retries - max_retries already reached
    assert len(prompter.unavailable_sent) == 1
    steps = await repo.list_steps_for_execution(execution.id)
    assert steps[0].status == WorkflowExecutionStatus.FAILED
    assert execution.status == WorkflowExecutionStatus.FAILED
    assert "did not succeed" in steps[0].last_error


async def test_resume_follow_gate_locally_rate_limited_skips_verification_entirely(db_session):
    execution, repo = await _make_follow_gate_execution(db_session)
    verification = _FakeFollowVerificationService(default_status=FollowCheckStatus.FOLLOWING)
    rate_limiter = _FakeFollowGateRateLimiter(limited=True)
    engine = _follow_gate_engine(repo, verification=verification, rate_limiter=rate_limiter)
    await engine.advance(execution)
    step = await repo.get_waiting_step(execution.id)

    await engine.resume_follow_gate(
        execution, step, resolved_by={"interaction_type": "POSTBACK", "payload": "x", "title": None}
    )

    assert verification.calls == []  # never even attempted the real check
    steps = await repo.list_steps_for_execution(execution.id)
    assert steps[0].status == WorkflowExecutionStatus.WAITING


async def test_resume_follow_gate_duplicate_taps_only_verify_once(db_session):
    """Two distinct rapid taps (simulated by calling `resume_follow_gate`
    twice back-to-back) on the same WAITING step must only trigger one
    verification call — the idempotency claim needs real Redis. Called
    sequentially (not concurrently — a single `AsyncSession` isn't safe
    for interleaved concurrent use) — this still exercises the real
    property under test: the claim taken by the first call is still held
    (FOLLOWING never releases it, left to expire via TTL) when the second
    call arrives, so it's dropped without ever calling `.check()` again.
    """
    redis = RedisClient(isolated_redis_url())
    try:
        execution, repo = await _make_follow_gate_execution(db_session)
        await _seed_follow_gate_entitlement(redis, execution.user_id, follow_gate=True)
        verification = _FakeFollowVerificationService(default_status=FollowCheckStatus.FOLLOWING)
        engine = _follow_gate_engine(repo, verification=verification, redis_client=redis)
        await engine.advance(execution)
        step = await repo.get_waiting_step(execution.id)
        resolved_by = {"interaction_type": "POSTBACK", "payload": "x", "title": None}

        await engine.resume_follow_gate(execution, step, resolved_by=resolved_by)
        await engine.resume_follow_gate(execution, step, resolved_by=resolved_by)

        assert len(verification.calls) == 1
    finally:
        await redis.close()


async def test_resume_follow_gate_duplicate_im_following_taps_only_verify_once(db_session):
    """Same idempotency property as
    `test_resume_follow_gate_duplicate_taps_only_verify_once`, but for a
    duplicate "I'm Following" tap specifically (attempts > 1, after the
    fan already saw the real gate prompt from a first, not-following
    Confirm-tap check) — proving the claim lock protects every tap, not
    just the first one."""
    redis = RedisClient(isolated_redis_url())
    try:
        execution, repo = await _make_follow_gate_execution(db_session)
        await _seed_follow_gate_entitlement(redis, execution.user_id, follow_gate=True)
        verification = _FakeFollowVerificationService(
            results=[FollowCheckStatus.NOT_FOLLOWING], default_status=FollowCheckStatus.FOLLOWING
        )
        prompter = _FakeFollowGatePrompter()
        engine = _follow_gate_engine(repo, verification=verification, prompter=prompter, redis_client=redis)
        await engine.advance(execution)
        step = await repo.get_waiting_step(execution.id)
        resolved_by = {"interaction_type": "POSTBACK", "payload": "x", "title": None}
        await engine.resume_follow_gate(execution, step, resolved_by=resolved_by)  # Confirm tap, not following
        assert len(prompter.prompts_sent) == 1
        assert len(verification.calls) == 1

        # Two duplicate "I'm Following" taps, back-to-back.
        await engine.resume_follow_gate(execution, step, resolved_by=resolved_by)
        await engine.resume_follow_gate(execution, step, resolved_by=resolved_by)

        assert len(verification.calls) == 2  # only ONE of the two duplicate taps actually verified
        steps = await repo.list_steps_for_execution(execution.id)
        assert steps[0].status == WorkflowExecutionStatus.COMPLETED
    finally:
        await redis.close()


async def test_successful_verification_lets_the_protected_next_step_actually_run(db_session):
    """End-to-end proof that FOLLOW_GATE passing isn't just "the step
    completes" in isolation — a real SEND_DM step placed right after it in
    the workflow actually executes on the next `advance()` pass, dispatched
    through the same executor registry every other step type uses. Never
    runs before that (see `protected_executor.calls == []` after Confirm,
    before the next `advance()` call)."""
    repo = WorkflowExecutionRepository(db_session)
    execution = await repo.create_if_not_duplicate(
        event_id=f"evt-{uuid.uuid4().hex[:12]}",
        automation_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        instagram_account_id=uuid.uuid4(),
        workflow_id=uuid.uuid4(),
        workflow_version=1,
        recipient_id="fan-1",
        comment_id=f"comment-{uuid.uuid4().hex[:8]}",
        comment_created_at=_NOW,
        matched_keyword="guide",
    )
    await repo.create_steps(
        workflow_execution_id=execution.id,
        steps=[
            {"step_order": 0, "step_type": "FOLLOW_GATE", "config": _FOLLOW_GATE_CONFIG},
            {"step_order": 1, "step_type": "SEND_DM", "config": {"message_template": "Here's your guide!"}},
        ],
    )
    protected_executor = _FakeExecutor()
    verification = _FakeFollowVerificationService(default_status=FollowCheckStatus.FOLLOWING)
    engine = WorkflowEngine(
        execution_repo=repo,
        registry={StepType.SEND_DM: protected_executor},
        event_publisher=FakeEventPublisher(),
        follow_verification=verification,
        follow_gate_prompter=_FakeFollowGatePrompter(),
        follow_gate_rate_limiter=_FakeFollowGateRateLimiter(),
        follow_gate_default_max_retries=5,
        follow_gate_default_timeout_hours=24,
    )

    await engine.advance(execution)  # FOLLOW_GATE: sends confirm, WAITING
    assert protected_executor.calls == []  # still gated

    step = await repo.get_waiting_step(execution.id)
    await engine.resume_follow_gate(  # Confirm tap, already following
        execution, step, resolved_by={"interaction_type": "POSTBACK", "payload": "x", "title": None}
    )
    assert protected_executor.calls == []  # FOLLOW_GATE step COMPLETED, but next advance() hasn't run yet

    await engine.advance(execution)  # picks up the SEND_DM step next

    assert len(protected_executor.calls) == 1  # the protected message actually ran
    steps = await repo.list_steps_for_execution(execution.id)
    assert steps[1].status == WorkflowExecutionStatus.COMPLETED
    assert execution.status == WorkflowExecutionStatus.IN_PROGRESS  # advance() is one step per call

    await engine.advance(execution)  # next pass: no pending steps left -> execution itself completes

    assert execution.status == WorkflowExecutionStatus.COMPLETED
