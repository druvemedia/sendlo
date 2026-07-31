"""End-to-end tests for `workflow_worker`, against real Postgres, real
Redis (rate limiting), and real RabbitMQ (`WorkflowStepCompleted`/
`WorkflowCompleted` actually published and consumed back) — not mocked.
Meta itself is faked via `FakeInstagramGraphClient`. Mirrors
`test_dm_delivery_worker.py`'s structure exactly.
"""

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import WorkflowExecutionStatus
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.workers import workflow_worker
from sendlo_shared.event_bus import EventConsumer, WorkflowCompletedEvent
from sendlo_shared.rabbitmq import RabbitMQClient
from sendlo_shared.redis import RedisClient

from tests.fake_graph_client import FakeInstagramGraphClient
from tests.redis_test_utils import isolated_redis_url

RABBITMQ_URL = "amqp://sendlo:sendlo@localhost:5672/"


@pytest_asyncio.fixture(autouse=True)
async def _clean_workflow_tables():
    """The worker processes *all* non-terminal executions table-wide —
    truncate before every test so other test files' real commits (e.g.
    `test_automation_matched_consumer.py`'s workflow-path tests, which
    commit via `database.session_scope()` directly) don't leak in.
    """
    async with database.session_scope() as session:
        await session.execute(text("DELETE FROM instagram.workflow_execution_steps"))
        await session.execute(text("DELETE FROM instagram.workflow_executions"))
    yield
    await database.dispose()


@pytest_asyncio.fixture(autouse=True)
async def _fresh_worker_connections():
    await workflow_worker.rabbitmq_client.connect()
    yield
    await workflow_worker.rabbitmq_client.close()


@pytest_asyncio.fixture
async def fake_graph_client(monkeypatch):
    fake = FakeInstagramGraphClient()
    monkeypatch.setattr(workflow_worker, "graph_client", fake)
    return fake


@pytest_asyncio.fixture(autouse=True)
async def _fresh_redis_client():
    workflow_worker.redis_client = RedisClient(isolated_redis_url())
    await workflow_worker.redis_client.client.flushdb()
    yield
    await workflow_worker.redis_client.close()


async def _create_account(*, connected: bool = True) -> tuple[uuid.UUID, uuid.UUID]:
    async with database.session_scope() as session:
        repo = InstagramAccountRepository(session)
        account = await repo.upsert_by_instagram_user_id(
            user_id=uuid.uuid4(), instagram_user_id=f"ig-{uuid.uuid4().hex[:8]}", access_token="fake-ig-token"
        )
        if not connected:
            await repo.disconnect(account)
        return account.id, account.user_id


async def _create_committed_execution(
    *, instagram_account_id, user_id, step_configs: list[dict], step_type: str = "SEND_DM"
) -> uuid.UUID:
    async with database.session_scope() as session:
        repo = WorkflowExecutionRepository(session)
        execution = await repo.create_if_not_duplicate(
            event_id=f"evt-{uuid.uuid4().hex[:12]}",
            automation_id=uuid.uuid4(),
            user_id=user_id,
            instagram_account_id=instagram_account_id,
            workflow_id=uuid.uuid4(),
            workflow_version=1,
            recipient_id="fan-1",
            comment_id=f"comment-{uuid.uuid4().hex[:8]}",
            comment_created_at=datetime.now(timezone.utc),
            matched_keyword="guide",
        )
        assert execution is not None
        steps = [
            {"step_order": i, "step_type": step_type, "config": cfg} for i, cfg in enumerate(step_configs)
        ]
        await repo.create_steps(workflow_execution_id=execution.id, steps=steps)
        return execution.id


async def _fetch(execution_id: uuid.UUID):
    async with database.session_scope() as session:
        repo = WorkflowExecutionRepository(session)
        execution = await repo.get_by_id(execution_id)
        steps = await repo.list_steps_for_execution(execution_id)
        return execution, steps


@pytest.mark.asyncio
async def test_run_once_advances_a_single_step_execution_to_completion(fake_graph_client):
    account_id, user_id = await _create_account()
    execution_id = await _create_committed_execution(
        instagram_account_id=account_id, user_id=user_id, step_configs=[{"message_template": "Here's your guide!"}]
    )

    observer_rabbitmq = RabbitMQClient(RABBITMQ_URL)
    await observer_rabbitmq.connect()
    observer_consumer = EventConsumer(observer_rabbitmq)
    received: list[WorkflowCompletedEvent] = []

    async def handler(event):
        received.append(event)

    queue_name = f"test-workflow-completed-observer-{uuid.uuid4().hex[:8]}"
    await observer_consumer.consume(queue_name=queue_name, routing_keys=["workflow.completed"], handler=handler)

    # First pass: runs the one step. Second pass: nothing pending -> completes.
    first = await workflow_worker.run_once(settings=get_settings())
    second = await workflow_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    assert first == 1
    assert second == 1
    execution, steps = await _fetch(execution_id)
    assert execution.status == WorkflowExecutionStatus.COMPLETED
    assert steps[0].status == WorkflowExecutionStatus.COMPLETED
    assert len(fake_graph_client.sent_dms) == 1

    assert len(received) == 1
    assert received[0].status == "COMPLETED"

    await observer_rabbitmq.close()


@pytest.mark.asyncio
async def test_run_once_advances_multi_step_execution_one_step_per_pass(fake_graph_client):
    account_id, user_id = await _create_account()
    execution_id = await _create_committed_execution(
        instagram_account_id=account_id, user_id=user_id, step_configs=[{"message_template": "one"}, {"message_template": "two"}]
    )

    await workflow_worker.run_once(settings=get_settings())  # step 0
    _, steps_after_first = await _fetch(execution_id)
    assert steps_after_first[0].status == WorkflowExecutionStatus.COMPLETED
    assert steps_after_first[1].status == WorkflowExecutionStatus.PENDING
    assert len(fake_graph_client.sent_dms) == 1

    await workflow_worker.run_once(settings=get_settings())  # step 1
    _, steps_after_second = await _fetch(execution_id)
    assert steps_after_second[1].status == WorkflowExecutionStatus.COMPLETED
    assert len(fake_graph_client.sent_dms) == 2

    await workflow_worker.run_once(settings=get_settings())  # completes the execution
    execution, _ = await _fetch(execution_id)
    assert execution.status == WorkflowExecutionStatus.COMPLETED


@pytest.mark.asyncio
async def test_run_once_fails_execution_on_disconnected_account(fake_graph_client):
    account_id, user_id = await _create_account(connected=False)
    execution_id = await _create_committed_execution(
        instagram_account_id=account_id, user_id=user_id, step_configs=[{"message_template": "hi"}]
    )

    processed = await workflow_worker.run_once(settings=get_settings())

    assert processed == 1
    execution, steps = await _fetch(execution_id)
    assert execution.status == WorkflowExecutionStatus.FAILED
    assert steps[0].status == WorkflowExecutionStatus.FAILED
    assert fake_graph_client.sent_dms == []


@pytest.mark.asyncio
async def test_run_once_advances_a_public_reply_step_to_completion(fake_graph_client):
    account_id, user_id = await _create_account()
    execution_id = await _create_committed_execution(
        instagram_account_id=account_id,
        user_id=user_id,
        step_configs=[{"message_template": "Thanks for the comment!"}],
        step_type="PUBLIC_REPLY",
    )

    first = await workflow_worker.run_once(settings=get_settings())
    second = await workflow_worker.run_once(settings=get_settings())

    assert first == 1
    assert second == 1
    execution, steps = await _fetch(execution_id)
    assert execution.status == WorkflowExecutionStatus.COMPLETED
    assert steps[0].status == WorkflowExecutionStatus.COMPLETED
    assert len(fake_graph_client.public_replies) == 1
    assert fake_graph_client.public_replies[0]["message"] == "Thanks for the comment!"


@pytest.mark.asyncio
async def test_run_once_advances_a_hide_comment_step_to_completion(fake_graph_client):
    account_id, user_id = await _create_account()
    execution_id = await _create_committed_execution(
        instagram_account_id=account_id,
        user_id=user_id,
        step_configs=[{}],
        step_type="HIDE_COMMENT",
    )

    first = await workflow_worker.run_once(settings=get_settings())
    second = await workflow_worker.run_once(settings=get_settings())

    assert first == 1
    assert second == 1
    execution, steps = await _fetch(execution_id)
    assert execution.status == WorkflowExecutionStatus.COMPLETED
    assert steps[0].status == WorkflowExecutionStatus.COMPLETED
    assert len(fake_graph_client.hidden_comments) == 1
    assert fake_graph_client.hidden_comments[0]["comment_id"] == execution.comment_id


@pytest.mark.asyncio
async def test_run_once_processes_nothing_when_no_executions_due(fake_graph_client):
    processed = await workflow_worker.run_once(settings=get_settings())
    assert processed == 0


@pytest.mark.asyncio
async def test_run_once_advances_a_wait_for_message_step_to_waiting(fake_graph_client):
    account_id, user_id = await _create_account()
    execution_id = await _create_committed_execution(
        instagram_account_id=account_id,
        user_id=user_id,
        step_configs=[{"timeout_hours": 1}],
        step_type="WAIT_FOR_MESSAGE",
    )

    processed = await workflow_worker.run_once(settings=get_settings())

    assert processed == 1
    execution, steps = await _fetch(execution_id)
    assert execution.status == WorkflowExecutionStatus.WAITING
    assert steps[0].status == WorkflowExecutionStatus.WAITING
    assert steps[0].interaction_expires_at is not None
    assert fake_graph_client.sent_dms == []  # no Meta action performed

    # A WAITING execution is never picked up by the normal poll.
    processed_again = await workflow_worker.run_once(settings=get_settings())
    assert processed_again == 0
    execution, _ = await _fetch(execution_id)
    assert execution.status == WorkflowExecutionStatus.WAITING  # untouched


@pytest.mark.asyncio
async def test_run_once_times_out_an_expired_wait_for_message(fake_graph_client):
    account_id, user_id = await _create_account()
    # A fraction of an hour (~2s) rather than 0: 0 would expire in the same
    # run_once() call that starts the wait (advance() and the sweep both run
    # within one pass), leaving nothing left for the second pass to time out.
    # 2s (not 1s) leaves headroom against system load/scheduling jitter
    # between the two run_once() calls below.
    execution_id = await _create_committed_execution(
        instagram_account_id=account_id,
        user_id=user_id,
        step_configs=[{"timeout_hours": 2 / 3600}],
        step_type="WAIT_FOR_MESSAGE",
    )
    first = await workflow_worker.run_once(settings=get_settings())  # -> WAITING
    assert first == 1
    execution, _ = await _fetch(execution_id)
    assert execution.status == WorkflowExecutionStatus.WAITING

    await asyncio.sleep(3)  # let the ~2s timeout actually elapse
    processed = await workflow_worker.run_once(settings=get_settings())

    assert processed == 1  # the timeout sweep counts as processed work
    execution, steps = await _fetch(execution_id)
    assert execution.status == WorkflowExecutionStatus.FAILED
    assert steps[0].status == WorkflowExecutionStatus.FAILED
    assert "timed out" in steps[0].last_error
