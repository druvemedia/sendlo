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
        "interaction_id": event.event_id,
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
    assert steps[0].resolved_by == {
        "interaction_type": "MESSAGE", "payload": "READY", "title": None, "interaction_id": event.event_id,
    }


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


# ----------------------------------------------------------------------
# FOLLOW_GATE dispatch (Follow to Get Link)
# ----------------------------------------------------------------------


@pytest_asyncio.fixture
async def fake_graph_client():
    """`_make_engine`'s `MetaFollowVerificationService`/`FollowGatePrompter`
    are built from the module-level `graph_client` singleton — patched here
    exactly like the existing `_fresh_worker_connections` fixture already
    patches `workflow_interaction_consumer.redis_client`, so a FOLLOW_GATE
    resume in these tests never attempts a real Meta call.
    """
    from tests.fake_graph_client import FakeInstagramGraphClient

    original = workflow_interaction_consumer.graph_client
    fake = FakeInstagramGraphClient()
    workflow_interaction_consumer.graph_client = fake
    yield fake
    workflow_interaction_consumer.graph_client = original


_FOLLOW_GATE_CONFIG = {
    "confirm_message_template": "Click below to get access!",
    "prompt_message_template": "Please follow!",
    "retry_message_template": "Still not following.",
    "unavailable_message_template": "Can't verify right now.",
}


async def _make_account() -> uuid.UUID:
    from app.repositories.instagram_account_repository import InstagramAccountRepository

    async with database.session_scope() as session:
        repo = InstagramAccountRepository(session)
        account = await repo.upsert_by_instagram_user_id(
            user_id=uuid.uuid4(), instagram_user_id=f"ig-{uuid.uuid4().hex[:8]}", access_token="fake-ig-token"
        )
        return account.id


async def _make_waiting_follow_gate_execution(*, instagram_account_id: uuid.UUID, sender_id: str) -> uuid.UUID:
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
            steps=[{"step_order": 0, "step_type": "FOLLOW_GATE", "config": _FOLLOW_GATE_CONFIG}],
        )
        await repo.mark_step_waiting(steps[0], expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
        await repo.mark_execution_waiting(execution)
        return execution.id


@pytest.mark.asyncio
async def test_postback_on_follow_gate_step_resumes_via_real_verification_when_following(fake_graph_client):
    account_id = await _make_account()
    fake_graph_client.next_is_user_follow_business = True
    execution_id = await _make_waiting_follow_gate_execution(instagram_account_id=account_id, sender_id="fan-1")
    event = _make_postback_event(instagram_account_id=str(account_id), sender_id="fan-1", payload="follow_gate_verify")

    await workflow_interaction_consumer.handle_instagram_postback_received(event)

    assert len(fake_graph_client.get_user_follow_status_calls) == 1  # the real verification path was used
    async with database.session_scope() as session:
        repo = WorkflowExecutionRepository(session)
        execution = await repo.get_by_id(execution_id)
        steps = await repo.list_steps_for_execution(execution_id)
    assert execution.status == WorkflowExecutionStatus.IN_PROGRESS
    assert steps[0].status == WorkflowExecutionStatus.COMPLETED


@pytest.mark.asyncio
async def test_postback_with_a_custom_button_label_still_resumes_follow_gate(fake_graph_client):
    """The visible button label is presentation only, never the execution
    identifier - a postback whose `title` is a creator-customized string
    (e.g. "Get Access", not the literal "Confirm"/"I'm Following" this
    service itself generates) still correctly resumes the waiting
    FOLLOW_GATE step, because routing is keyed on interaction_type +
    "which step is WAITING", never on the button's title text."""
    account_id = await _make_account()
    fake_graph_client.next_is_user_follow_business = True
    execution_id = await _make_waiting_follow_gate_execution(instagram_account_id=account_id, sender_id="fan-1")
    event = _make_postback_event(
        instagram_account_id=str(account_id), sender_id="fan-1", payload="follow_gate_confirm", title="Get Access"
    )

    await workflow_interaction_consumer.handle_instagram_postback_received(event)

    assert len(fake_graph_client.get_user_follow_status_calls) == 1
    async with database.session_scope() as session:
        repo = WorkflowExecutionRepository(session)
        execution = await repo.get_by_id(execution_id)
        steps = await repo.list_steps_for_execution(execution_id)
    assert execution.status == WorkflowExecutionStatus.IN_PROGRESS
    assert steps[0].status == WorkflowExecutionStatus.COMPLETED
    assert steps[0].resolved_by["title"] == "Get Access"  # recorded verbatim, never interpreted


@pytest.mark.asyncio
async def test_postback_on_follow_gate_step_does_not_deliver_when_not_following(fake_graph_client):
    account_id = await _make_account()
    fake_graph_client.next_is_user_follow_business = False
    execution_id = await _make_waiting_follow_gate_execution(instagram_account_id=account_id, sender_id="fan-1")
    event = _make_postback_event(instagram_account_id=str(account_id), sender_id="fan-1", payload="follow_gate_verify")

    await workflow_interaction_consumer.handle_instagram_postback_received(event)

    async with database.session_scope() as session:
        repo = WorkflowExecutionRepository(session)
        execution = await repo.get_by_id(execution_id)
        steps = await repo.list_steps_for_execution(execution_id)
    assert steps[0].status == WorkflowExecutionStatus.WAITING  # never delivered
    assert execution.status == WorkflowExecutionStatus.WAITING


@pytest.mark.asyncio
async def test_typed_message_is_ignored_by_a_waiting_follow_gate_step(fake_graph_client):
    """FOLLOW_GATE only ever accepts a button tap - a stray typed message
    must be ignored (left WAITING), never trigger a verification call."""
    account_id = await _make_account()
    execution_id = await _make_waiting_follow_gate_execution(instagram_account_id=account_id, sender_id="fan-1")
    event = _make_event(instagram_account_id=str(account_id), sender_id="fan-1", text="I followed!")

    await workflow_interaction_consumer.handle_instagram_message_received(event)

    assert fake_graph_client.get_user_follow_status_calls == []
    async with database.session_scope() as session:
        execution = await WorkflowExecutionRepository(session).get_by_id(execution_id)
    assert execution.status == WorkflowExecutionStatus.WAITING


@pytest.mark.asyncio
async def test_im_following_tap_after_a_not_following_confirm_tap_verifies_and_delivers(fake_graph_client):
    """Two real, sequential postback deliveries through the actual
    consumer path - a Confirm tap (not following, real gate prompt shown)
    followed by an "I'm Following" tap (now following) - both resume the
    SAME execution/step (no second execution is ever created), and the
    step only completes on the second, real, awaited FOLLOWING result."""
    account_id = await _make_account()
    execution_id = await _make_waiting_follow_gate_execution(instagram_account_id=account_id, sender_id="fan-1")

    fake_graph_client.next_is_user_follow_business = False
    confirm_event = _make_postback_event(
        instagram_account_id=str(account_id), sender_id="fan-1", payload="follow_gate_confirm", title="Confirm"
    )
    await workflow_interaction_consumer.handle_instagram_postback_received(confirm_event)

    async with database.session_scope() as session:
        repo = WorkflowExecutionRepository(session)
        execution = await repo.get_by_id(execution_id)
        steps = await repo.list_steps_for_execution(execution_id)
    assert execution.status == WorkflowExecutionStatus.WAITING  # still gating, not delivered
    assert steps[0].status == WorkflowExecutionStatus.WAITING

    fake_graph_client.next_is_user_follow_business = True
    im_following_event = _make_postback_event(
        instagram_account_id=str(account_id), sender_id="fan-1", payload="follow_gate_verify", title="I'm Following"
    )
    await workflow_interaction_consumer.handle_instagram_postback_received(im_following_event)

    assert len(fake_graph_client.get_user_follow_status_calls) == 2  # one real check per tap
    async with database.session_scope() as session:
        repo = WorkflowExecutionRepository(session)
        execution = await repo.get_by_id(execution_id)
        steps = await repo.list_steps_for_execution(execution_id)
    assert execution.status == WorkflowExecutionStatus.IN_PROGRESS
    assert steps[0].status == WorkflowExecutionStatus.COMPLETED
    assert steps[0].resolved_by["interaction_id"] == im_following_event.event_id


@pytest.mark.asyncio
async def test_im_following_tap_verification_still_failing_keeps_execution_waiting(fake_graph_client):
    """Verification failing on the "I'm Following" tap must NOT deliver
    the actual protected message - the execution stays in the Follow Gate
    waiting state so the fan can retry."""
    account_id = await _make_account()
    execution_id = await _make_waiting_follow_gate_execution(instagram_account_id=account_id, sender_id="fan-1")
    fake_graph_client.next_is_user_follow_business = False

    confirm_event = _make_postback_event(
        instagram_account_id=str(account_id), sender_id="fan-1", payload="follow_gate_confirm", title="Confirm"
    )
    await workflow_interaction_consumer.handle_instagram_postback_received(confirm_event)

    im_following_event = _make_postback_event(
        instagram_account_id=str(account_id), sender_id="fan-1", payload="follow_gate_verify", title="I'm Following"
    )
    await workflow_interaction_consumer.handle_instagram_postback_received(im_following_event)

    assert len(fake_graph_client.get_user_follow_status_calls) == 2
    async with database.session_scope() as session:
        repo = WorkflowExecutionRepository(session)
        execution = await repo.get_by_id(execution_id)
        steps = await repo.list_steps_for_execution(execution_id)
    assert steps[0].status == WorkflowExecutionStatus.WAITING  # protected message NOT sent
    assert execution.status == WorkflowExecutionStatus.WAITING


@pytest.mark.asyncio
async def test_worker_restart_can_still_resume_a_waiting_follow_gate_execution(fake_graph_client):
    """Execution/step state is Postgres-persisted, not held in any
    in-process object - a fresh `WorkflowExecutionRepository`/consumer
    call (standing in for a restarted worker process) reads the SAME
    WAITING row and resumes it correctly, proving restart-safety."""
    account_id = await _make_account()
    execution_id = await _make_waiting_follow_gate_execution(instagram_account_id=account_id, sender_id="fan-1")
    fake_graph_client.next_is_user_follow_business = True

    # A brand-new session/repo lookup, exactly what a freshly restarted
    # worker process would do on its first poll - no shared in-memory
    # state with whatever created the WAITING row above.
    async with database.session_scope() as session:
        repo = WorkflowExecutionRepository(session)
        execution_before = await repo.get_by_id(execution_id)
        step_before = await repo.get_waiting_step(execution_id)
    assert execution_before.status == WorkflowExecutionStatus.WAITING
    assert step_before.status == WorkflowExecutionStatus.WAITING

    event = _make_postback_event(instagram_account_id=str(account_id), sender_id="fan-1", payload="follow_gate_verify")
    await workflow_interaction_consumer.handle_instagram_postback_received(event)

    async with database.session_scope() as session:
        repo = WorkflowExecutionRepository(session)
        execution_after = await repo.get_by_id(execution_id)
        steps = await repo.list_steps_for_execution(execution_id)
    assert execution_after.status == WorkflowExecutionStatus.IN_PROGRESS
    assert steps[0].status == WorkflowExecutionStatus.COMPLETED
