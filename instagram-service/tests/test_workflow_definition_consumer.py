"""End-to-end tests for the workflow_definition_consumer worker — Milestone
3, Phase 3C's verification scenarios (initial publish, edit, replay,
out-of-order delivery) — against real RabbitMQ, real Redis (consumer
idempotency + DLQ), and the real, migrated `instagram.workflow_versions`
table. Mirrors `test_automation_matched_consumer.py`'s structure.
"""

import asyncio
import uuid

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.db.session import database
from app.repositories.workflow_version_repository import WorkflowVersionRepository
from app.workers import workflow_definition_consumer
from sendlo_shared.event_bus import EventPublisher, WorkflowPublishedEvent, WorkflowStepSnapshot
from sendlo_shared.rabbitmq import RabbitMQClient
from sendlo_shared.redis import RedisClient

RABBITMQ_URL = "amqp://sendlo:sendlo@localhost:5672/"


@pytest_asyncio.fixture(autouse=True)
async def _fresh_worker_connections():
    await workflow_definition_consumer.rabbitmq_client.connect()
    workflow_definition_consumer.redis_client = RedisClient(get_settings().redis_url)
    yield
    await workflow_definition_consumer.rabbitmq_client.close()
    await workflow_definition_consumer.redis_client.close()
    await database.dispose()


def _make_event(**overrides) -> WorkflowPublishedEvent:
    defaults = dict(
        automation_id=str(uuid.uuid4()),
        workflow_id=str(uuid.uuid4()),
        version=1,
        steps=[WorkflowStepSnapshot(step_order=0, step_type="SEND_DM", config={"message": "hi"})],
        content_hash="hash-1",
    )
    defaults.update(overrides)
    return WorkflowPublishedEvent(**defaults)


@pytest.mark.asyncio
async def test_initial_publish_creates_a_replica_row():
    event = _make_event()

    await workflow_definition_consumer.handle_workflow_published(event)

    async with database.session_scope() as session:
        repo = WorkflowVersionRepository(session)
        replica = await repo.get_by_workflow_id(uuid.UUID(event.workflow_id))

    assert replica is not None
    assert replica.version == 1
    assert replica.content_hash == "hash-1"
    assert replica.steps == [{"step_order": 0, "step_type": "SEND_DM", "is_active": True, "config": {"message": "hi"}, "condition": None}]


@pytest.mark.asyncio
async def test_edit_creates_a_second_replica_and_preserves_the_first():
    automation_id = str(uuid.uuid4())
    v1 = _make_event(automation_id=automation_id, workflow_id=str(uuid.uuid4()), version=1, content_hash="hash-v1")
    v2 = _make_event(automation_id=automation_id, workflow_id=str(uuid.uuid4()), version=2, content_hash="hash-v2")

    await workflow_definition_consumer.handle_workflow_published(v1)
    await workflow_definition_consumer.handle_workflow_published(v2)

    async with database.session_scope() as session:
        repo = WorkflowVersionRepository(session)
        versions = await repo.list_for_automation(uuid.UUID(automation_id))

    assert [row.version for row in versions] == [2, 1]  # both present, v1 untouched


@pytest.mark.asyncio
async def test_replay_of_identical_event_is_a_no_op():
    event = _make_event()

    await workflow_definition_consumer.handle_workflow_published(event)
    await workflow_definition_consumer.handle_workflow_published(event)  # same event, replayed

    async with database.session_scope() as session:
        repo = WorkflowVersionRepository(session)
        replica = await repo.get_by_workflow_id(uuid.UUID(event.workflow_id))

    assert replica is not None
    assert replica.content_hash == event.content_hash  # unchanged


@pytest.mark.asyncio
async def test_out_of_order_delivery_v2_then_v1_both_land():
    automation_id = str(uuid.uuid4())
    v2 = _make_event(automation_id=automation_id, workflow_id=str(uuid.uuid4()), version=2, content_hash="hash-v2")
    v1 = _make_event(automation_id=automation_id, workflow_id=str(uuid.uuid4()), version=1, content_hash="hash-v1")

    # v2 arrives before v1 -- no "latest wins" logic should reject or reorder this.
    await workflow_definition_consumer.handle_workflow_published(v2)
    await workflow_definition_consumer.handle_workflow_published(v1)

    async with database.session_scope() as session:
        repo = WorkflowVersionRepository(session)
        versions = await repo.list_for_automation(uuid.UUID(automation_id))

    assert {row.version for row in versions} == {1, 2}


@pytest.mark.asyncio
async def test_conflicting_hash_for_same_workflow_id_does_not_overwrite(caplog):
    """Structurally shouldn't happen (automation-service mints a fresh
    workflow_id per version) but must fail safe if it ever does: log, don't
    silently accept the new content.
    """
    workflow_id = str(uuid.uuid4())
    original = _make_event(workflow_id=workflow_id, content_hash="hash-original")
    conflicting = _make_event(
        workflow_id=workflow_id,
        automation_id=original.automation_id,
        version=original.version,
        content_hash="hash-conflicting",
    )

    await workflow_definition_consumer.handle_workflow_published(original)
    await workflow_definition_consumer.handle_workflow_published(conflicting)

    async with database.session_scope() as session:
        repo = WorkflowVersionRepository(session)
        stored = await repo.get_by_workflow_id(uuid.UUID(workflow_id))

    assert stored.content_hash == "hash-original"  # never overwritten
    assert "workflow_definition.hash_mismatch_on_replay" in caplog.text


@pytest.mark.asyncio
async def test_consumer_receives_published_workflow_published_event():
    """A real `WorkflowPublishedEvent` published to the shared exchange is
    actually delivered to and processed by the DLQ-bound consumer queue.
    """
    queue_name = f"test-{get_settings().workflow_published_queue}-{uuid.uuid4().hex[:8]}"
    received: list[WorkflowPublishedEvent] = []

    async def spy_handler(event):
        received.append(event)
        await workflow_definition_consumer.handle_workflow_published(event)

    from sendlo_shared.event_bus import EventConsumer
    from sendlo_shared.rabbitmq import dead_letter_queue_arguments, declare_dead_letter_queue

    consumer = EventConsumer(
        workflow_definition_consumer.rabbitmq_client, redis_client=workflow_definition_consumer.redis_client
    )
    dead_letter_routing_key = f"dead-{uuid.uuid4().hex[:8]}"
    await declare_dead_letter_queue(
        workflow_definition_consumer.rabbitmq_client, queue_name=queue_name, routing_key=dead_letter_routing_key
    )
    await consumer.consume(
        queue_name=queue_name,
        routing_keys=["workflow.published"],
        handler=spy_handler,
        queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=dead_letter_routing_key),
    )

    publisher = EventPublisher(workflow_definition_consumer.rabbitmq_client)
    event = _make_event()
    await publisher.publish(event)
    await asyncio.sleep(0.5)

    assert len(received) == 1
    assert received[0].workflow_id == event.workflow_id
