"""Milestone 3, Phase 3A success criteria: publishing a workflow actually
puts a real, correctly-shaped `WorkflowPublishedEvent` on the real shared
RabbitMQ exchange — payload, schema, serialization, and replay (publishing
twice) all verified against the wire, not just the in-process fake
publisher (see `test_workflow_service.py` for the orchestration-level
tests). No consumer exists yet — this only proves the publish side.
"""

import asyncio
import uuid

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.repositories.automation_repository import AutomationRepository
from app.repositories.message_template_repository import MessageTemplateRepository
from app.repositories.workflow_repository import WorkflowRepository
from app.services.message_template_service import MessageTemplateService
from app.services.workflow_service import WorkflowService
from sendlo_shared.event_bus import EventConsumer, WorkflowPublishedEvent
from sendlo_shared.rabbitmq import RabbitMQClient
from sendlo_shared.redis import RedisClient
from sendlo_shared.validators import normalize_keyword

RABBITMQ_URL = "amqp://sendlo:sendlo@localhost:5672/"


@pytest_asyncio.fixture(autouse=True)
async def _fresh_connections():
    await rabbitmq_client.connect()
    yield
    await rabbitmq_client.close()
    await database.dispose()


@pytest.mark.asyncio
async def test_publish_workflow_puts_real_event_on_the_exchange():
    user_id = uuid.uuid4()

    async with database.session_scope() as session:
        automation_repo = AutomationRepository(session)
        automation = await automation_repo.create(
            user_id=user_id,
            instagram_account_id=uuid.uuid4(),
            keyword="guide",
            normalized_keyword=normalize_keyword("guide"),
            message_template="hi",
        )
        automation_id = automation.id

        service = WorkflowService(
            workflow_repo=WorkflowRepository(session),
            automation_repo=automation_repo,
            template_service=MessageTemplateService(template_repo=MessageTemplateRepository(session), redis_client=redis_client),
            event_publisher=event_publisher,
            redis_client=redis_client,
        )

        observer_rabbitmq = RabbitMQClient(RABBITMQ_URL)
        await observer_rabbitmq.connect()
        observer_redis = RedisClient(get_settings().redis_url)
        observer_consumer = EventConsumer(observer_rabbitmq, redis_client=observer_redis)

        received: list[WorkflowPublishedEvent] = []

        async def on_workflow_published(event):
            received.append(event)

        observer_queue = f"test-workflow-published-observer-{uuid.uuid4().hex[:8]}"
        await observer_consumer.consume(
            queue_name=observer_queue, routing_keys=["workflow.published"], handler=on_workflow_published
        )

        workflow, _ = await service.publish_workflow(
            user_id=user_id,
            automation_id=automation_id,
            steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {"message_template": "hi {{username}}"}}],
        )
        await asyncio.sleep(0.5)

        assert len(received) == 1
        event = received[0]
        assert event.automation_id == str(automation_id)
        assert event.workflow_id == str(workflow.id)
        assert event.version == 1
        assert len(event.steps) == 1
        assert event.steps[0].step_type == "SEND_DM"
        assert event.steps[0].config == {"message_template": "hi {{username}}"}
        assert len(event.content_hash) == 64  # sha256 hex digest

        # Replay: publishing a *second*, independent version is a distinct
        # event (different version/workflow_id/hash) — this is not a replay
        # of the same event, just proof the exchange carries multiple
        # deliveries correctly. True replay/idempotency is the consumer's
        # concern (Phase 3B), not the publisher's.
        await service.publish_workflow(
            user_id=user_id,
            automation_id=automation_id,
            steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {"message_template": "hi again"}}],
        )
        await asyncio.sleep(0.5)

        assert len(received) == 2
        assert received[1].version == 2
        assert received[1].workflow_id != received[0].workflow_id

        await observer_rabbitmq.close()
        await observer_redis.close()
