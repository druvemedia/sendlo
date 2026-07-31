"""End-to-end tests for the workflow_interaction_consumer worker, against
real Postgres, real RabbitMQ, and real Redis (consumer idempotency + DLQ) —
not mocked. Mirrors `test_automation_matched_consumer.py`'s structure.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import WorkflowExecutionStatus
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.workers import workflow_interaction_consumer
from sendlo_shared.event_bus import (
    EventPublisher,
    InstagramMessageReceivedEvent,
    InstagramPostbackReceivedEvent,
)
from sendlo_shared.rabbitmq import RabbitMQClient
from sendlo_shared.redis import RedisClient

RABBITMQ_URL = "amqp://sendlo:sendlo@localhost:5672/"


@pytest_asyncio.fixture(autouse=True)
async def _fresh_worker_connections():
    await workflow_interaction_consumer.rabbitmq_client.connect()
    workflow_interaction_consumer.redis_client = RedisClient(get_settings().redis_url)
    yield
    await workflow_interaction_consumer.rabbitmq_client.close()
    await workflow_interaction_consumer.redis_client.close()
    await database.dispose()


def _make_event(**overrides) -> InstagramMessageReceivedEvent:
    defaults = dict(
        instagram_account_id=str(uuid.uuid4()),
        sender_id="fan-1",
        message_id=f"mid-{uuid.uuid4().hex[:8]}",
        text="yes please",
    )
    defaults.update(overrides)
    return InstagramMessageReceivedEvent(**defaults)


def _make_postback_event(**overrides) -> InstagramPostbackReceivedEvent:
    defaults = dict(
        instagram_account_id=str(uuid.uuid4()),
        sender_id="fan-1",
        payload="confirm_follow",
        title="I've Followed You",
        mid=f"mid-{uuid.uuid4().hex[:8]}",
    )
    defaults.update(overrides)
    return InstagramPostbackReceivedEvent(**defaults)


async def _make_waiting_execution(
    *, instagram_account_id: uuid.UUID, sender_id: str, config: dict | None = None
) -> uuid.UUID:
    async with database.session_scope() as session:
        repo = WorkflowExecutionRepository(session)
        execution = await repo.create_if_not_duplicate(
            event_id=f"evt-{uuid.uuid4().hex[:12]}",
            automation_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            instagram_account_id=instagram_account_id,
            workflow_id=uuid.uuid4(),
            workflow_version=1,
            recipient_id=sender_id,
            comment_id=f"comment-{uuid.uuid4().hex[:8]}",
            comment_created_at=datetime.now(timezone.utc),
            matched_keyword="guide",
        )
        steps = await repo.create_steps(
            workflow_execution_id=execution.id,
            steps=[{"step_order": 0, "step_type": "WAIT_FOR_MESSAGE", "config": config or {}}],
        )
        await repo.mark_step_waiting(
            steps[0], expires_at=datetime.now(timezone.utc) + timedelta(hours=1)
        )
        await repo.mark_execution_waiting(execution)
        return execution.id


@pytest.mark.asyncio
async def test_resumes_matching_waiting_execution():
    account_id = uuid.uuid4()
    execution_id = await _make_waiting_execution(instagram_account_id=account_id, sender_id="fan-1")
    event = _make_event(instagram_account_id=str(account_id), sender_id="fan-1")

    await workflow_interaction_consumer.handle_instagram_message_received(event)

    async with database.session_scope() as session:
        repo = WorkflowExecutionRepository(session)
        execution = await repo.get_by_id(execution_id)
        steps = await repo.list_steps_for_execution(execution_id)

    assert execution.status == WorkflowExecutionStatus.IN_PROGRESS
    assert steps[0].status == WorkflowExecutionStatus.COMPLETED


@pytest.mark.asyncio
async def test_no_matching_waiting_execution_is_a_noop():
    event = _make_event(instagram_account_id=str(uuid.uuid4()), sender_id="stranger")

    await workflow_interaction_consumer.handle_instagram_message_received(event)  # must not raise


@pytest.mark.asyncio
async def test_does_not_resume_execution_for_a_different_sender():
    account_id = uuid.uuid4()
    execution_id = await _make_waiting_execution(instagram_account_id=account_id, sender_id="fan-1")
    event = _make_event(instagram_account_id=str(account_id), sender_id="a-different-fan")

    await workflow_interaction_consumer.handle_instagram_message_received(event)

    async with database.session_scope() as session:
        execution = await WorkflowExecutionRepository(session).get_by_id(execution_id)
    assert execution.status == WorkflowExecutionStatus.WAITING  # untouched


@pytest.mark.asyncio
async def test_consumer_receives_published_instagram_message_received_event():
    queue_name = f"test-{get_settings().workflow_interaction_queue}-{uuid.uuid4().hex[:8]}"
    received: list[InstagramMessageReceivedEvent] = []

    async def spy_handler(event):
        received.append(event)
        await workflow_interaction_consumer.handle_instagram_message_received(event)

    from sendlo_shared.event_bus import EventConsumer
    from sendlo_shared.rabbitmq import dead_letter_queue_arguments, declare_dead_letter_queue

    consumer = EventConsumer(
        workflow_interaction_consumer.rabbitmq_client,
        redis_client=workflow_interaction_consumer.redis_client,
    )
    dead_letter_routing_key = f"dead-{uuid.uuid4().hex[:8]}"
    await declare_dead_letter_queue(
        workflow_interaction_consumer.rabbitmq_client,
        queue_name=queue_name,
        routing_key=dead_letter_routing_key,
    )
    await consumer.consume(
        queue_name=queue_name,
        routing_keys=["instagram_message.received"],
        handler=spy_handler,
        queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=dead_letter_routing_key),
    )

    publisher = EventPublisher(workflow_interaction_consumer.rabbitmq_client)
    event = _make_event()
    await publisher.publish(event)
    await asyncio.sleep(0.5)

    assert len(received) == 1
    assert received[0].sender_id == event.sender_id


# ----------------------------------------------------------------------
# Postback resume + interaction_types acceptance
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resumes_on_postback_when_accepted():
    account_id = uuid.uuid4()
    execution_id = await _make_waiting_execution(
        instagram_account_id=account_id,
        sender_id="fan-1",
        config={"interaction_types": ["MESSAGE", "POSTBACK"]},
    )
    event = _make_postback_event(instagram_account_id=str(account_id), sender_id="fan-1")

    await workflow_interaction_consumer.handle_instagram_postback_received(event)

    async with database.session_scope() as session:
        repo = WorkflowExecutionRepository(session)
        execution = await repo.get_by_id(execution_id)
        steps = await repo.list_steps_for_execution(execution_id)

    assert execution.status == WorkflowExecutionStatus.IN_PROGRESS
    assert steps[0].status == WorkflowExecutionStatus.COMPLETED
    assert steps[0].resolved_by == {
        "interaction_type": "POSTBACK",
        "payload": "confirm_follow",
        "title": "I've Followed You",
    }


@pytest.mark.asyncio
async def test_default_interaction_types_is_message_only_postback_ignored():
    """A step with no `interaction_types` config (today's existing
    behavior, unchanged) only resumes on a plain message — a postback tap
    must be ignored, not silently accepted.
    """
    account_id = uuid.uuid4()
    execution_id = await _make_waiting_execution(instagram_account_id=account_id, sender_id="fan-1")
    event = _make_postback_event(instagram_account_id=str(account_id), sender_id="fan-1")

    await workflow_interaction_consumer.handle_instagram_postback_received(event)

    async with database.session_scope() as session:
        execution = await WorkflowExecutionRepository(session).get_by_id(execution_id)
    assert execution.status == WorkflowExecutionStatus.WAITING  # untouched — postback not accepted


@pytest.mark.asyncio
async def test_postback_only_step_ignores_plain_message():
    account_id = uuid.uuid4()
    execution_id = await _make_waiting_execution(
        instagram_account_id=account_id, sender_id="fan-1", config={"interaction_types": ["POSTBACK"]}
    )
    event = _make_event(instagram_account_id=str(account_id), sender_id="fan-1")

    await workflow_interaction_consumer.handle_instagram_message_received(event)

    async with database.session_scope() as session:
        execution = await WorkflowExecutionRepository(session).get_by_id(execution_id)
    assert execution.status == WorkflowExecutionStatus.WAITING  # untouched — message not accepted


@pytest.mark.asyncio
async def test_message_resolved_by_records_text():
    account_id = uuid.uuid4()
    execution_id = await _make_waiting_execution(instagram_account_id=account_id, sender_id="fan-1")
    event = _make_event(instagram_account_id=str(account_id), sender_id="fan-1", text="READY")

    await workflow_interaction_consumer.handle_instagram_message_received(event)

    async with database.session_scope() as session:
        steps = await WorkflowExecutionRepository(session).list_steps_for_execution(execution_id)
    assert steps[0].resolved_by == {"interaction_type": "MESSAGE", "payload": "READY", "title": None}


@pytest.mark.asyncio
async def test_no_matching_waiting_execution_for_postback_is_a_noop():
    event = _make_postback_event(instagram_account_id=str(uuid.uuid4()), sender_id="stranger")

    await workflow_interaction_consumer.handle_instagram_postback_received(event)  # must not raise


@pytest.mark.asyncio
async def test_consumer_receives_published_instagram_postback_received_event():
    queue_name = f"test-{get_settings().workflow_interaction_queue}-{uuid.uuid4().hex[:8]}"
    received: list[InstagramPostbackReceivedEvent] = []

    async def spy_handler(event):
        received.append(event)
        await workflow_interaction_consumer.handle_instagram_postback_received(event)

    from sendlo_shared.event_bus import EventConsumer
    from sendlo_shared.rabbitmq import dead_letter_queue_arguments, declare_dead_letter_queue

    consumer = EventConsumer(
        workflow_interaction_consumer.rabbitmq_client,
        redis_client=workflow_interaction_consumer.redis_client,
    )
    dead_letter_routing_key = f"dead-{uuid.uuid4().hex[:8]}"
    await declare_dead_letter_queue(
        workflow_interaction_consumer.rabbitmq_client,
        queue_name=queue_name,
        routing_key=dead_letter_routing_key,
    )
    await consumer.consume(
        queue_name=queue_name,
        routing_keys=["instagram_postback.received"],
        handler=spy_handler,
        queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=dead_letter_routing_key),
    )

    publisher = EventPublisher(workflow_interaction_consumer.rabbitmq_client)
    event = _make_postback_event()
    await publisher.publish(event)
    await asyncio.sleep(0.5)

    assert len(received) == 1
    assert received[0].payload == event.payload


@pytest.mark.asyncio
async def test_dispatch_routes_message_and_postback_to_the_right_handler():
    """`_dispatch` (bound to both routing keys on one queue) must route by
    concrete event type, not just call one handler for everything.
    """
    account_id = uuid.uuid4()
    execution_id = await _make_waiting_execution(
        instagram_account_id=account_id,
        sender_id="fan-1",
        config={"interaction_types": ["MESSAGE", "POSTBACK"]},
    )

    postback_event = _make_postback_event(instagram_account_id=str(account_id), sender_id="fan-1")
    await workflow_interaction_consumer._dispatch(postback_event)

    async with database.session_scope() as session:
        repo = WorkflowExecutionRepository(session)
        execution = await repo.get_by_id(execution_id)
        steps = await repo.list_steps_for_execution(execution_id)
    assert execution.status == WorkflowExecutionStatus.IN_PROGRESS
    assert steps[0].resolved_by["interaction_type"] == "POSTBACK"
