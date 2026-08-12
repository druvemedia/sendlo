"""Integration tests for `WorkflowExecutionRepository`, against the real
(migrated) `instagram` schema.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.enums import WorkflowExecutionStatus
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository

pytestmark = pytest.mark.asyncio

_NOW = datetime.now(timezone.utc)


async def _make_execution(repo, **overrides):
    defaults = dict(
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
    defaults.update(overrides)
    return await repo.create_if_not_duplicate(**defaults)


async def test_create_if_not_duplicate_inserts_pending_execution(db_session):
    repo = WorkflowExecutionRepository(db_session)

    execution = await _make_execution(repo)

    assert execution is not None
    assert execution.status == WorkflowExecutionStatus.PENDING
    assert execution.current_step_order == 0


async def test_duplicate_event_id_returns_none(db_session):
    repo = WorkflowExecutionRepository(db_session)
    event_id = f"evt-{uuid.uuid4().hex[:12]}"

    first = await _make_execution(repo, event_id=event_id)
    second = await _make_execution(repo, event_id=event_id)

    assert first is not None
    assert second is None


async def test_create_steps_orders_by_step_order(db_session):
    repo = WorkflowExecutionRepository(db_session)
    execution = await _make_execution(repo)

    steps = await repo.create_steps(
        workflow_execution_id=execution.id,
        steps=[
            {"step_order": 1, "step_type": "SEND_DM", "config": {"b": 2}},
            {"step_order": 0, "step_type": "SEND_DM", "config": {"a": 1}},
        ],
    )

    assert [s.step_order for s in steps] == [0, 1]
    assert steps[0].config == {"a": 1}  # verbatim copy, not re-derived


async def test_get_next_pending_step_returns_lowest_order_pending(db_session):
    repo = WorkflowExecutionRepository(db_session)
    execution = await _make_execution(repo)
    steps = await repo.create_steps(
        workflow_execution_id=execution.id,
        steps=[
            {"step_order": 0, "step_type": "SEND_DM", "config": {}},
            {"step_order": 1, "step_type": "SEND_DM", "config": {}},
        ],
    )
    await repo.mark_step_completed(steps[0])

    next_step = await repo.get_next_pending_step(execution.id)

    assert next_step.id == steps[1].id


async def test_get_next_pending_step_returns_none_when_all_done(db_session):
    repo = WorkflowExecutionRepository(db_session)
    execution = await _make_execution(repo)
    steps = await repo.create_steps(
        workflow_execution_id=execution.id, steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {}}]
    )
    await repo.mark_step_completed(steps[0])

    assert await repo.get_next_pending_step(execution.id) is None


async def test_mark_execution_running_only_transitions_from_pending(db_session):
    repo = WorkflowExecutionRepository(db_session)
    execution = await _make_execution(repo)

    await repo.mark_execution_running(execution)
    assert execution.status == WorkflowExecutionStatus.IN_PROGRESS
    assert execution.started_at is not None

    first_started_at = execution.started_at
    await repo.mark_execution_running(execution)  # already IN_PROGRESS -- no-op
    assert execution.started_at == first_started_at


async def test_mark_execution_completed_clears_current_step_order(db_session):
    repo = WorkflowExecutionRepository(db_session)
    execution = await _make_execution(repo)

    await repo.mark_execution_completed(execution)

    assert execution.status == WorkflowExecutionStatus.COMPLETED
    assert execution.completed_at is not None
    assert execution.current_step_order is None


async def test_mark_step_failed_records_error_and_duration(db_session):
    repo = WorkflowExecutionRepository(db_session)
    execution = await _make_execution(repo)
    steps = await repo.create_steps(
        workflow_execution_id=execution.id, steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {}}]
    )

    await repo.mark_step_running(steps[0])
    await repo.mark_step_failed(steps[0], error="boom")

    assert steps[0].status == WorkflowExecutionStatus.FAILED
    assert steps[0].last_error == "boom"
    assert steps[0].attempts == 1
    assert steps[0].duration_ms is not None


async def test_mark_step_completed_with_resolution_records_resolved_by(db_session):
    repo = WorkflowExecutionRepository(db_session)
    execution = await _make_execution(repo)
    steps = await repo.create_steps(
        workflow_execution_id=execution.id,
        steps=[{"step_order": 0, "step_type": "WAIT_FOR_MESSAGE", "config": {}}],
    )
    await repo.mark_step_waiting(steps[0], expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    resolved_by = {"interaction_type": "POSTBACK", "payload": "confirm_follow", "title": "I've Followed You"}

    await repo.mark_step_completed_with_resolution(steps[0], resolved_by=resolved_by)

    assert steps[0].status == WorkflowExecutionStatus.COMPLETED
    assert steps[0].resolved_by == resolved_by
    assert steps[0].duration_ms is not None


# ----------------------------------------------------------------------
# WAIT_FOR_MESSAGE
# ----------------------------------------------------------------------


async def test_mark_step_waiting_and_execution_waiting(db_session):
    repo = WorkflowExecutionRepository(db_session)
    execution = await _make_execution(repo)
    steps = await repo.create_steps(
        workflow_execution_id=execution.id,
        steps=[{"step_order": 0, "step_type": "WAIT_FOR_MESSAGE", "config": {}}],
    )
    expires_at = datetime.now(timezone.utc) + timedelta(hours=24)

    await repo.mark_step_waiting(steps[0], expires_at=expires_at)
    await repo.mark_execution_waiting(execution)

    assert steps[0].status == WorkflowExecutionStatus.WAITING
    assert steps[0].interaction_expires_at == expires_at
    assert steps[0].attempts == 1
    assert execution.status == WorkflowExecutionStatus.WAITING


async def test_mark_execution_skipped(db_session):
    repo = WorkflowExecutionRepository(db_session)
    execution = await _make_execution(repo)

    await repo.mark_execution_skipped(execution)

    assert execution.status == WorkflowExecutionStatus.SKIPPED
    assert execution.completed_at is not None
    assert execution.current_step_order is None


async def test_mark_step_skipped_records_reason_and_duration(db_session):
    repo = WorkflowExecutionRepository(db_session)
    execution = await _make_execution(repo)
    steps = await repo.create_steps(
        workflow_execution_id=execution.id,
        steps=[{"step_order": 0, "step_type": "WAIT_FOR_MESSAGE", "config": {}}],
    )
    await repo.mark_step_waiting(steps[0], expires_at=datetime.now(timezone.utc) + timedelta(hours=1))

    await repo.mark_step_skipped(steps[0], reason="Another execution is already WAITING")

    assert steps[0].status == WorkflowExecutionStatus.SKIPPED
    assert steps[0].last_error == "Another execution is already WAITING"
    assert steps[0].duration_ms is not None


async def test_mark_conversation_opened(db_session):
    repo = WorkflowExecutionRepository(db_session)
    execution = await _make_execution(repo)
    assert execution.conversation_open is False

    await repo.mark_conversation_opened(execution)

    assert execution.conversation_open is True


async def test_mark_execution_resumed_returns_to_in_progress(db_session):
    repo = WorkflowExecutionRepository(db_session)
    execution = await _make_execution(repo)
    await repo.mark_execution_waiting(execution)

    await repo.mark_execution_resumed(execution)

    assert execution.status == WorkflowExecutionStatus.IN_PROGRESS


async def test_get_waiting_execution_matches_on_account_and_sender(db_session):
    repo = WorkflowExecutionRepository(db_session)
    account_id = uuid.uuid4()
    execution = await _make_execution(repo, instagram_account_id=account_id, recipient_id="fan-42")
    steps = await repo.create_steps(
        workflow_execution_id=execution.id,
        steps=[{"step_order": 0, "step_type": "WAIT_FOR_MESSAGE", "config": {}}],
    )
    await repo.mark_step_waiting(steps[0], expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    await repo.mark_execution_waiting(execution)

    found = await repo.get_waiting_execution(instagram_account_id=account_id, sender_id="fan-42")
    assert found is not None
    assert found.id == execution.id

    assert await repo.get_waiting_execution(instagram_account_id=account_id, sender_id="someone-else") is None
    assert await repo.get_waiting_execution(instagram_account_id=uuid.uuid4(), sender_id="fan-42") is None


async def test_get_waiting_execution_ignores_non_waiting_executions(db_session):
    repo = WorkflowExecutionRepository(db_session)
    account_id = uuid.uuid4()
    execution = await _make_execution(repo, instagram_account_id=account_id, recipient_id="fan-42")
    await repo.create_steps(
        workflow_execution_id=execution.id,
        steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {}}],
    )

    assert await repo.get_waiting_execution(instagram_account_id=account_id, sender_id="fan-42") is None


async def test_get_waiting_step_returns_none_when_not_waiting(db_session):
    repo = WorkflowExecutionRepository(db_session)
    execution = await _make_execution(repo)
    await repo.create_steps(
        workflow_execution_id=execution.id, steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {}}]
    )

    assert await repo.get_waiting_step(execution.id) is None


async def test_try_mark_waiting_succeeds_for_a_single_execution(db_session):
    repo = WorkflowExecutionRepository(db_session)
    execution = await _make_execution(repo)
    steps = await repo.create_steps(
        workflow_execution_id=execution.id,
        steps=[{"step_order": 0, "step_type": "WAIT_FOR_MESSAGE", "config": {}}],
    )

    ok = await repo.try_mark_waiting(
        execution, steps[0], expires_at=datetime.now(timezone.utc) + timedelta(hours=1)
    )

    assert ok is True
    assert execution.status == WorkflowExecutionStatus.WAITING
    assert steps[0].status == WorkflowExecutionStatus.WAITING


async def test_try_mark_waiting_rejects_second_wait_for_same_account_and_recipient(db_session):
    repo = WorkflowExecutionRepository(db_session)
    account_id = uuid.uuid4()

    first_execution = await _make_execution(repo, instagram_account_id=account_id, recipient_id="fan-1")
    first_steps = await repo.create_steps(
        workflow_execution_id=first_execution.id,
        steps=[{"step_order": 0, "step_type": "WAIT_FOR_MESSAGE", "config": {}}],
    )
    first_ok = await repo.try_mark_waiting(
        first_execution, first_steps[0], expires_at=datetime.now(timezone.utc) + timedelta(hours=1)
    )
    assert first_ok is True

    first_execution_id = first_execution.id
    second_execution = await _make_execution(repo, instagram_account_id=account_id, recipient_id="fan-1")
    second_execution_id = second_execution.id
    second_steps = await repo.create_steps(
        workflow_execution_id=second_execution_id,
        steps=[{"step_order": 0, "step_type": "WAIT_FOR_MESSAGE", "config": {}}],
    )
    second_ok = await repo.try_mark_waiting(
        second_execution, second_steps[0], expires_at=datetime.now(timezone.utc) + timedelta(hours=1)
    )

    assert second_ok is False
    # The failed nested transaction expires these objects (even `.id`) —
    # re-fetch by the ids captured *before* the attempt rather than access
    # attributes directly (an expired-attribute lazy-load needs an explicit
    # await under the async ORM, not a bare attribute read).
    reloaded_second = await repo.get_by_id(second_execution_id)
    reloaded_first = await repo.get_by_id(first_execution_id)
    assert reloaded_second.status == WorkflowExecutionStatus.PENDING  # unchanged by the rollback
    # The first execution's WAITING state must survive the second's failed attempt.
    assert reloaded_first.status == WorkflowExecutionStatus.WAITING


async def test_list_expired_waits_only_returns_past_deadline(db_session):
    repo = WorkflowExecutionRepository(db_session)

    expired_execution = await _make_execution(repo)
    expired_steps = await repo.create_steps(
        workflow_execution_id=expired_execution.id,
        steps=[{"step_order": 0, "step_type": "WAIT_FOR_MESSAGE", "config": {}}],
    )
    await repo.mark_step_waiting(
        expired_steps[0], expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)
    )
    await repo.mark_execution_waiting(expired_execution)

    fresh_execution = await _make_execution(repo)
    fresh_steps = await repo.create_steps(
        workflow_execution_id=fresh_execution.id,
        steps=[{"step_order": 0, "step_type": "WAIT_FOR_MESSAGE", "config": {}}],
    )
    await repo.mark_step_waiting(fresh_steps[0], expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    await repo.mark_execution_waiting(fresh_execution)

    expired = await repo.list_expired_waits()

    assert len(expired) == 1
    execution, step = expired[0]
    assert execution.id == expired_execution.id
    assert step.id == expired_steps[0].id


async def test_extend_waiting_step_rearms_deadline_and_increments_attempts_without_changing_status(db_session):
    repo = WorkflowExecutionRepository(db_session)
    execution = await _make_execution(repo)
    steps = await repo.create_steps(
        workflow_execution_id=execution.id,
        steps=[{"step_order": 0, "step_type": "FOLLOW_GATE", "config": {}}],
    )
    first_expiry = datetime.now(timezone.utc) + timedelta(hours=24)
    await repo.mark_step_waiting(steps[0], expires_at=first_expiry)
    original_started_at = steps[0].started_at

    second_expiry = datetime.now(timezone.utc) + timedelta(hours=48)
    await repo.extend_waiting_step(steps[0], expires_at=second_expiry)

    assert steps[0].status == WorkflowExecutionStatus.WAITING  # still waiting, not re-transitioned
    assert steps[0].interaction_expires_at == second_expiry
    assert steps[0].attempts == 2  # incremented from mark_step_waiting's 1
    assert steps[0].started_at == original_started_at  # unchanged - reflects the FIRST wait, not this retry
