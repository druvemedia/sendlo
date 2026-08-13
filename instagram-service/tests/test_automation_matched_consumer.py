"""End-to-end tests for the automation_matched_consumer worker, against real
RabbitMQ, real Redis (consumer idempotency + DLQ), and the real, migrated
`instagram.message_deliveries` table — not mocked. Mirrors
automation-service's `test_comment_consumer.py` structure.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import WorkflowExecutionStatus
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.repositories.workflow_version_repository import WorkflowVersionRepository
from app.services.exceptions import WorkflowVersionNotReplicated
from app.workers import automation_matched_consumer
from sendlo_shared.event_bus import AutomationMatchedEvent, EventPublisher
from sendlo_shared.rabbitmq import RabbitMQClient
from sendlo_shared.redis import RedisClient

RABBITMQ_URL = "amqp://sendlo:sendlo@localhost:5672/"


@pytest_asyncio.fixture(autouse=True)
async def _fresh_worker_connections():
    """Same cross-test-event-loop reasoning as automation-service's worker
    tests: module-level singleton connections must be rebuilt per test.
    """
    await automation_matched_consumer.rabbitmq_client.connect()
    automation_matched_consumer.redis_client = RedisClient(get_settings().redis_url)
    yield
    await automation_matched_consumer.rabbitmq_client.close()
    await automation_matched_consumer.redis_client.close()
    await database.dispose()


def _make_event(**overrides) -> AutomationMatchedEvent:
    defaults = dict(
        automation_id=str(uuid.uuid4()),
        user_id=str(uuid.uuid4()),
        instagram_account_id=str(uuid.uuid4()),
        comment_id=f"comment-{uuid.uuid4().hex[:8]}",
        recipient_id="fan-1",
        matched_keyword="guide",
        message="Here's your guide!",
        comment_created_at=datetime.now(timezone.utc),
    )
    defaults.update(overrides)
    return AutomationMatchedEvent(**defaults)


@pytest.mark.asyncio
async def test_handle_automation_matched_records_pending_delivery():
    event = _make_event()

    await automation_matched_consumer.handle_automation_matched(event)

    async with database.session_scope() as session:
        repo = MessageDeliveryRepository(session)
        delivery = await repo.get_by_event_id(event.event_id)

    assert delivery is not None
    assert delivery.recipient_id == "fan-1"
    assert delivery.comment_id == event.comment_id
    assert delivery.message == "Here's your guide!"
    assert str(delivery.automation_id) == event.automation_id


@pytest.mark.asyncio
async def test_handle_automation_matched_is_idempotent_on_duplicate_event_id():
    event = _make_event()

    await automation_matched_consumer.handle_automation_matched(event)
    await automation_matched_consumer.handle_automation_matched(event)  # same event_id

    async with database.session_scope() as session:
        repo = MessageDeliveryRepository(session)
        delivery = await repo.get_by_event_id(event.event_id)

    assert delivery is not None  # exactly one row exists; no exception raised on the repeat


@pytest.mark.asyncio
async def test_dry_run_event_is_skipped_without_recording_a_delivery():
    event = _make_event(dry_run=True)

    await automation_matched_consumer.handle_automation_matched(event)

    async with database.session_scope() as session:
        repo = MessageDeliveryRepository(session)
        delivery = await repo.get_by_event_id(event.event_id)

    assert delivery is None


@pytest.mark.asyncio
async def test_consumer_receives_published_automation_matched_event():
    """A real `AutomationMatchedEvent` published to the shared exchange is
    actually delivered to and processed by the DLQ-bound consumer queue.
    """
    queue_name = f"test-{get_settings().automation_matched_queue}-{uuid.uuid4().hex[:8]}"
    received: list[AutomationMatchedEvent] = []

    async def spy_handler(event):
        received.append(event)
        await automation_matched_consumer.handle_automation_matched(event)

    from sendlo_shared.event_bus import EventConsumer
    from sendlo_shared.rabbitmq import dead_letter_queue_arguments, declare_dead_letter_queue

    consumer = EventConsumer(
        automation_matched_consumer.rabbitmq_client, redis_client=automation_matched_consumer.redis_client
    )
    dead_letter_routing_key = f"dead-{uuid.uuid4().hex[:8]}"
    await declare_dead_letter_queue(
        automation_matched_consumer.rabbitmq_client, queue_name=queue_name, routing_key=dead_letter_routing_key
    )
    await consumer.consume(
        queue_name=queue_name,
        routing_keys=["automation.matched"],
        handler=spy_handler,
        queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=dead_letter_routing_key),
    )

    publisher = EventPublisher(automation_matched_consumer.rabbitmq_client)
    event = _make_event()
    await publisher.publish(event)
    await asyncio.sleep(0.5)

    assert len(received) == 1
    assert received[0].comment_id == event.comment_id


@pytest.mark.asyncio
async def test_second_independent_consumer_does_not_block_instagram_processing():
    """Incident replay (queue-scoped idempotency fix): a second, independent
    consumer racing for the same event_id - representing analytics-service's/
    usage-service's real role in the confirmed production bug, where
    analytics-service won the shared Redis lock and instagram-service's own
    consumer was silently skipped - must NOT prevent instagram-service's real
    automation_matched_consumer.handle_automation_matched from running.
    """
    from sendlo_shared.event_bus import EventConsumer

    instagram_queue = f"test-{get_settings().automation_matched_queue}-{uuid.uuid4().hex[:8]}"
    observer_queue = f"test-observer-{uuid.uuid4().hex[:8]}"

    instagram_consumer = EventConsumer(
        automation_matched_consumer.rabbitmq_client, redis_client=automation_matched_consumer.redis_client
    )
    observer_consumer = EventConsumer(
        automation_matched_consumer.rabbitmq_client, redis_client=automation_matched_consumer.redis_client
    )

    observer_received: list[AutomationMatchedEvent] = []

    async def observer_handler(event):
        observer_received.append(event)

    # instagram-service's REAL handler, bound to a queue name shaped like its
    # real one - this is what a lost race against the observer used to
    # silently skip entirely before the fix.
    await instagram_consumer.consume(
        queue_name=instagram_queue, routing_keys=["automation.matched"], handler=automation_matched_consumer.handle_automation_matched
    )
    # The independent second consumer - stands in for analytics-service/
    # usage-service, which also subscribe to automation.matched today.
    await observer_consumer.consume(
        queue_name=observer_queue, routing_keys=["automation.matched"], handler=observer_handler
    )

    event = _make_event()
    publisher = EventPublisher(automation_matched_consumer.rabbitmq_client)
    await publisher.publish(event)
    await asyncio.sleep(0.5)

    async with database.session_scope() as session:
        repo = MessageDeliveryRepository(session)
        delivery = await repo.get_by_event_id(event.event_id)

    assert delivery is not None  # instagram-service's own consumer actually ran, unlike the incident
    assert len(observer_received) == 1  # the independent observer consumer also ran
    assert observer_received[0].event_id == event.event_id


# ----------------------------------------------------------------------
# Milestone 4, Checkpoint 4.1: the workflow path
# ----------------------------------------------------------------------

async def _make_replicated_version(*, automation_id: str, steps: list[dict], version: int = 1) -> str:
    workflow_id = str(uuid.uuid4())
    async with database.session_scope() as session:
        repo = WorkflowVersionRepository(session)
        await repo.create_if_not_duplicate(
            workflow_id=uuid.UUID(workflow_id),
            automation_id=uuid.UUID(automation_id),
            version=version,
            steps=steps,
            content_hash="test-hash",
            published_at=datetime.now(timezone.utc),
        )
    return workflow_id


@pytest.mark.asyncio
async def test_workflow_path_creates_execution_and_step_snapshot():
    automation_id = str(uuid.uuid4())
    workflow_id = await _make_replicated_version(
        automation_id=automation_id,
        steps=[
            {"step_order": 0, "step_type": "SEND_DM", "is_active": True, "config": {"message": "hi"}, "condition": None}
        ],
    )
    event = _make_event(automation_id=automation_id, workflow_id=workflow_id, workflow_version=1)

    await automation_matched_consumer.handle_automation_matched(event)

    async with database.session_scope() as session:
        executions = WorkflowExecutionRepository(session)
        execution = await executions.get_by_event_id(event.event_id)
        steps = await executions.list_steps_for_execution(execution.id)

    assert execution is not None
    assert execution.status == WorkflowExecutionStatus.PENDING
    assert execution.workflow_id == uuid.UUID(workflow_id)
    assert len(steps) == 1
    assert steps[0].config == {"message": "hi"}  # copied verbatim, not re-derived


@pytest.mark.asyncio
async def test_workflow_path_is_idempotent_on_duplicate_event_id():
    automation_id = str(uuid.uuid4())
    workflow_id = await _make_replicated_version(
        automation_id=automation_id,
        steps=[{"step_order": 0, "step_type": "SEND_DM", "is_active": True, "config": {}, "condition": None}],
    )
    event = _make_event(automation_id=automation_id, workflow_id=workflow_id, workflow_version=1)

    await automation_matched_consumer.handle_automation_matched(event)
    await automation_matched_consumer.handle_automation_matched(event)  # same event_id

    async with database.session_scope() as session:
        executions = WorkflowExecutionRepository(session)
        execution = await executions.get_by_event_id(event.event_id)
        steps = await executions.list_steps_for_execution(execution.id)

    assert len(steps) == 1  # not duplicated


@pytest.mark.asyncio
async def test_workflow_path_skips_inactive_steps():
    automation_id = str(uuid.uuid4())
    workflow_id = await _make_replicated_version(
        automation_id=automation_id,
        steps=[
            {"step_order": 0, "step_type": "SEND_DM", "is_active": False, "config": {"skip": "me"}, "condition": None},
            {"step_order": 1, "step_type": "SEND_DM", "is_active": True, "config": {"keep": "me"}, "condition": None},
        ],
    )
    event = _make_event(automation_id=automation_id, workflow_id=workflow_id, workflow_version=1)

    await automation_matched_consumer.handle_automation_matched(event)

    async with database.session_scope() as session:
        executions = WorkflowExecutionRepository(session)
        execution = await executions.get_by_event_id(event.event_id)
        steps = await executions.list_steps_for_execution(execution.id)

    assert len(steps) == 1
    assert steps[0].config == {"keep": "me"}


@pytest.mark.asyncio
async def test_workflow_path_with_all_steps_inactive_completes_immediately():
    automation_id = str(uuid.uuid4())
    workflow_id = await _make_replicated_version(
        automation_id=automation_id,
        steps=[{"step_order": 0, "step_type": "SEND_DM", "is_active": False, "config": {}, "condition": None}],
    )
    event = _make_event(automation_id=automation_id, workflow_id=workflow_id, workflow_version=1)

    await automation_matched_consumer.handle_automation_matched(event)

    async with database.session_scope() as session:
        executions = WorkflowExecutionRepository(session)
        execution = await executions.get_by_event_id(event.event_id)
        steps = await executions.list_steps_for_execution(execution.id)

    assert execution.status == WorkflowExecutionStatus.COMPLETED
    assert steps == []


@pytest.mark.asyncio
async def test_workflow_path_skips_new_execution_when_recipient_already_waiting():
    """Live-test-discovered fix: the concurrency guard must fire at intake,
    before this execution's own SEND_DM ever runs — not only later at the
    WAIT_FOR_MESSAGE step (by then the "reply to continue" DM has already
    gone out a second time). No step rows are created at all; the
    execution itself is marked SKIPPED, not FAILED.
    """
    instagram_account_id = str(uuid.uuid4())
    recipient_id = "same-fan"

    first_automation_id = str(uuid.uuid4())
    first_workflow_id = await _make_replicated_version(
        automation_id=first_automation_id,
        steps=[
            {"step_order": 0, "step_type": "SEND_DM", "is_active": True, "config": {"message_template": "hi"}, "condition": None},
            {"step_order": 1, "step_type": "WAIT_FOR_MESSAGE", "is_active": True, "config": {}, "condition": None},
        ],
    )
    first_event = _make_event(
        automation_id=first_automation_id,
        workflow_id=first_workflow_id,
        workflow_version=1,
        instagram_account_id=instagram_account_id,
        recipient_id=recipient_id,
    )
    await automation_matched_consumer.handle_automation_matched(first_event)

    async with database.session_scope() as session:
        executions = WorkflowExecutionRepository(session)
        first_execution = await executions.get_by_event_id(first_event.event_id)
        first_steps = await executions.list_steps_for_execution(first_execution.id)
        await executions.mark_step_waiting(
            first_steps[1], expires_at=datetime.now(timezone.utc) + timedelta(hours=1)
        )
        await executions.mark_execution_waiting(first_execution)

    second_automation_id = str(uuid.uuid4())
    second_workflow_id = await _make_replicated_version(
        automation_id=second_automation_id,
        steps=[
            {"step_order": 0, "step_type": "SEND_DM", "is_active": True, "config": {"message_template": "hi again"}, "condition": None},
            {"step_order": 1, "step_type": "WAIT_FOR_MESSAGE", "is_active": True, "config": {}, "condition": None},
        ],
    )
    second_event = _make_event(
        automation_id=second_automation_id,
        workflow_id=second_workflow_id,
        workflow_version=1,
        instagram_account_id=instagram_account_id,
        recipient_id=recipient_id,
    )

    await automation_matched_consumer.handle_automation_matched(second_event)

    async with database.session_scope() as session:
        executions = WorkflowExecutionRepository(session)
        second_execution = await executions.get_by_event_id(second_event.event_id)
        second_steps = await executions.list_steps_for_execution(second_execution.id)
        first_execution_reloaded = await executions.get_by_id(first_execution.id)

    assert second_execution.status == WorkflowExecutionStatus.SKIPPED
    assert second_steps == []  # SEND_DM never even created, let alone sent
    assert first_execution_reloaded.status == WorkflowExecutionStatus.WAITING  # untouched


@pytest.mark.asyncio
async def test_workflow_path_raises_when_version_not_yet_replicated():
    """Simulates workflow_definition_consumer lagging behind — the handler
    must raise (nacking for redelivery) rather than silently drop the match.
    """
    event = _make_event(
        automation_id=str(uuid.uuid4()), workflow_id=str(uuid.uuid4()), workflow_version=1
    )

    with pytest.raises(WorkflowVersionNotReplicated):
        await automation_matched_consumer.handle_automation_matched(event)


@pytest.mark.asyncio
async def test_legacy_path_unaffected_when_workflow_id_is_none():
    event = _make_event()  # no workflow_id, default None

    await automation_matched_consumer.handle_automation_matched(event)

    async with database.session_scope() as session:
        repo = MessageDeliveryRepository(session)
        delivery = await repo.get_by_event_id(event.event_id)
        executions = WorkflowExecutionRepository(session)
        execution = await executions.get_by_event_id(event.event_id)

    assert delivery is not None
    assert execution is None
