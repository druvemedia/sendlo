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
from app.services.workflow_engine import WorkflowEngine
from sendlo_shared.enums import StepType
from tests.fake_event_publisher import FakeEventPublisher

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
    executor = _FakeExecutor(fail_with=RuntimeError("Meta rejected it"))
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
