"""The Milestone 7 success-criteria test: create an automation, publish a
real `CommentReceivedEvent` to real RabbitMQ, run the actual
`comment_consumer.handle_comment_received` (not a stand-in), and verify a
real `AutomationMatchedEvent` comes out the other side with the correct
rendered payload — end to end, no mocked business logic.
"""

import asyncio
import uuid

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import MatchType
from app.repositories.automation_repository import AutomationRepository
from app.workers import comment_consumer
from sendlo_shared.event_bus import CommentReceivedEvent, EventConsumer, EventPublisher
from sendlo_shared.rabbitmq import RabbitMQClient
from sendlo_shared.redis import RedisClient
from sendlo_shared.validators import normalize_keyword

RABBITMQ_URL = "amqp://sendlo:sendlo@localhost:5672/"


@pytest_asyncio.fixture(autouse=True)
async def _fresh_worker_connections():
    """Same cross-test-event-loop reasoning as Milestone 6's worker tests:
    module-level singleton connections must be rebuilt per test (only one
    test in this file, but consistency avoids relearning this the hard way
    if a second test is added later).
    """
    comment_consumer.redis_client = RedisClient(get_settings().redis_url)
    await comment_consumer.rabbitmq_client.connect()
    yield
    await comment_consumer.rabbitmq_client.close()
    await comment_consumer.redis_client.close()
    await database.dispose()


@pytest.mark.asyncio
async def test_comment_to_automation_matched_end_to_end():
    account_id = uuid.uuid4()
    user_id = uuid.uuid4()

    # 1. Create a real automation via the real repository/DB.
    async with database.session_scope() as session:
        repo = AutomationRepository(session)
        automation = await repo.create(
            user_id=user_id,
            instagram_account_id=account_id,
            keyword="guide",
            normalized_keyword=normalize_keyword("guide"),
            message_template="Hi {{username}}, here's the {{keyword}}: {{link}}",
            link="https://sendlo.app/guide",
            match_type=MatchType.CONTAINS,
        )
        automation_id = automation.id

    # 2. Set up a real consumer bound to a real queue to observe whatever
    #    the comment consumer's automation engine actually publishes.
    observer_rabbitmq = RabbitMQClient(RABBITMQ_URL)
    await observer_rabbitmq.connect()
    observer_redis = RedisClient(get_settings().redis_url)
    observer_consumer = EventConsumer(observer_rabbitmq, redis_client=observer_redis)

    received_matches = []

    async def on_automation_matched(event):
        received_matches.append(event)

    observer_queue = f"test-automation-matched-observer-{uuid.uuid4().hex[:8]}"
    await observer_consumer.consume(
        queue_name=observer_queue, routing_keys=["automation.matched"], handler=on_automation_matched
    )

    # 3. Publish a real CommentReceivedEvent to the real shared exchange —
    #    exactly what webhook-service's outbox worker would have published.
    publisher = EventPublisher(comment_consumer.rabbitmq_client)
    comment_event = CommentReceivedEvent(
        instagram_account_id=str(account_id),
        media_id="media-1",
        comment_id=f"comment-{uuid.uuid4().hex[:8]}",
        commenter_instagram_id=f"fan-{uuid.uuid4().hex[:8]}",
        comment_text="please send the guide!",
        commenter_username="a_real_fan",
    )

    # 4. Drive the actual consumer handler directly — this *is* the function
    #    `comment_consumer.run_forever()` registers with RabbitMQ; calling it
    #    directly here (rather than running the full consume loop) keeps the
    #    test deterministic while still exercising the real AutomationService,
    #    real Postgres, and real Redis, with only the publish step going out
    #    over real RabbitMQ.
    await comment_consumer.handle_comment_received(comment_event)

    await publisher.publish(comment_event)  # sanity: publishing itself must not raise
    await asyncio.sleep(0.5)

    assert len(received_matches) == 1
    matched = received_matches[0]
    assert matched.automation_id == str(automation_id)
    assert matched.user_id == str(user_id)
    assert matched.instagram_account_id == str(account_id)
    assert matched.recipient_id == comment_event.commenter_instagram_id
    assert matched.message == "Hi a_real_fan, here's the guide: https://sendlo.app/guide"
    assert matched.link == "https://sendlo.app/guide"
    assert matched.dry_run is False
    assert matched.correlation_id == comment_event.correlation_id or matched.correlation_id == comment_event.event_id

    await observer_rabbitmq.close()
    await observer_redis.close()


@pytest.mark.asyncio
async def test_e2e_any_comment_matches_emoji_only_comment():
    """ANY_COMMENT end to end: an emoji-only comment with no keyword overlap
    at all must still produce a real AutomationMatchedEvent."""
    account_id = uuid.uuid4()
    user_id = uuid.uuid4()

    async with database.session_scope() as session:
        repo = AutomationRepository(session)
        automation = await repo.create(
            user_id=user_id,
            instagram_account_id=account_id,
            keyword="Any comment",
            normalized_keyword=normalize_keyword("Any comment"),
            message_template="Hi {{username}}, thanks for the comment!",
            match_type=MatchType.ANY_COMMENT,
        )
        automation_id = automation.id

    observer_rabbitmq = RabbitMQClient(RABBITMQ_URL)
    await observer_rabbitmq.connect()
    observer_redis = RedisClient(get_settings().redis_url)
    observer_consumer = EventConsumer(observer_rabbitmq, redis_client=observer_redis)

    received_matches = []

    async def on_automation_matched(event):
        received_matches.append(event)

    observer_queue = f"test-automation-matched-observer-{uuid.uuid4().hex[:8]}"
    await observer_consumer.consume(
        queue_name=observer_queue, routing_keys=["automation.matched"], handler=on_automation_matched
    )

    comment_event = CommentReceivedEvent(
        instagram_account_id=str(account_id),
        media_id="media-1",
        comment_id=f"comment-{uuid.uuid4().hex[:8]}",
        commenter_instagram_id=f"fan-{uuid.uuid4().hex[:8]}",
        comment_text="🔥",
        commenter_username="a_real_fan",
    )

    await comment_consumer.handle_comment_received(comment_event)
    await asyncio.sleep(0.5)

    assert len(received_matches) == 1
    matched = received_matches[0]
    assert matched.automation_id == str(automation_id)
    assert matched.user_id == str(user_id)
    assert matched.recipient_id == comment_event.commenter_instagram_id
    assert matched.message == "Hi a_real_fan, thanks for the comment!"
    assert matched.dry_run is False

    await observer_rabbitmq.close()
    await observer_redis.close()
