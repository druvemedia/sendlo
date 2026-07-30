"""End-to-end tests for the dm_delivery_worker, against real Postgres, real
Redis (rate limiting), and real RabbitMQ (`DMSentEvent` actually published
and consumed back) — not mocked. Meta itself is faked via
`FakeInstagramGraphClient` swapped in for the worker's module-level
`graph_client` singleton (no real Meta credentials in this environment).

Deliberately does NOT use the `db_session` rollback fixture: the worker opens
its own DB session from the shared `database` singleton (a separate
connection), so test data must be genuinely committed to be visible to it —
same reasoning as webhook-service's `test_outbox_worker.py`.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import DeliveryStatus
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from app.workers import dm_delivery_worker
from sendlo_shared.event_bus import DMSentEvent, EventConsumer
from sendlo_shared.rabbitmq import RabbitMQClient
from sendlo_shared.redis import RedisClient

from tests.fake_graph_client import FakeInstagramGraphClient
from tests.redis_test_utils import isolated_redis_url

RABBITMQ_URL = "amqp://sendlo:sendlo@localhost:5672/"


@pytest_asyncio.fixture(autouse=True)
async def _clean_message_deliveries_table():
    """The worker processes *all* due PENDING rows table-wide — truncate
    before every test so an earlier test's (or interrupted run's) real
    commits don't leak into another test's assertions.
    """
    async with database.session_scope() as session:
        await session.execute(text("DELETE FROM instagram.message_deliveries"))
    yield
    await database.dispose()


@pytest_asyncio.fixture(autouse=True)
async def _fresh_worker_connections():
    await dm_delivery_worker.rabbitmq_client.connect()
    yield
    await dm_delivery_worker.rabbitmq_client.close()


@pytest_asyncio.fixture
async def fake_graph_client(monkeypatch):
    fake = FakeInstagramGraphClient()
    monkeypatch.setattr(dm_delivery_worker, "graph_client", fake)
    return fake


@pytest_asyncio.fixture(autouse=True)
async def _fresh_redis_client():
    """`dm_delivery_worker.redis_client` (imported from `app.core.redis`) is a
    module-level singleton bound to whichever event loop first used it — same
    cross-test-loop issue `_fresh_worker_connections` handles for RabbitMQ.
    Rebind it fresh per test, and flush so the rate limiter's fixed-window
    counters don't leak between tests.
    """
    dm_delivery_worker.redis_client = RedisClient(isolated_redis_url())
    await dm_delivery_worker.redis_client.client.flushdb()
    yield
    await dm_delivery_worker.redis_client.close()


async def _create_account(*, connected: bool = True) -> tuple[uuid.UUID, uuid.UUID]:
    async with database.session_scope() as session:
        repo = InstagramAccountRepository(session)
        account = await repo.upsert_by_instagram_user_id(
            user_id=uuid.uuid4(),
            instagram_user_id=f"ig-{uuid.uuid4().hex[:8]}",
            access_token="fake-ig-token",
        )
        if not connected:
            await repo.disconnect(account)
        return account.id, account.user_id


async def _create_committed_delivery(*, instagram_account_id, user_id, comment_created_at=None) -> str:
    async with database.session_scope() as session:
        repo = MessageDeliveryRepository(session)
        delivery = await repo.create_if_not_duplicate(
            event_id=f"evt-{uuid.uuid4().hex[:12]}",
            automation_id=uuid.uuid4(),
            user_id=user_id,
            instagram_account_id=instagram_account_id,
            recipient_id="fan-1",
            comment_id=f"comment-{uuid.uuid4().hex[:8]}",
            matched_keyword="guide",
            message="Here's your guide!",
            comment_created_at=comment_created_at or datetime.now(timezone.utc),
        )
        assert delivery is not None
        return delivery.event_id


async def _fetch_by_event_id(event_id: str):
    async with database.session_scope() as session:
        return await MessageDeliveryRepository(session).get_by_event_id(event_id)


@pytest.mark.asyncio
async def test_run_once_sends_due_delivery_and_marks_sent(fake_graph_client):
    account_id, user_id = await _create_account()
    event_id = await _create_committed_delivery(instagram_account_id=account_id, user_id=user_id)

    # Observe the real DMSentEvent this run publishes.
    observer_rabbitmq = RabbitMQClient(RABBITMQ_URL)
    await observer_rabbitmq.connect()
    observer_consumer = EventConsumer(observer_rabbitmq)
    received: list[DMSentEvent] = []

    async def handler(event):
        received.append(event)

    queue_name = f"test-dm-sent-observer-{uuid.uuid4().hex[:8]}"
    await observer_consumer.consume(queue_name=queue_name, routing_keys=["dm.sent"], handler=handler)

    processed = await dm_delivery_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    assert processed == 1
    delivery = await _fetch_by_event_id(event_id)
    assert delivery.status == DeliveryStatus.SENT
    assert delivery.meta_message_id == "fake-meta-message-id"
    assert len(fake_graph_client.sent_dms) == 1

    assert len(received) == 1
    assert received[0].success is True
    assert received[0].delivery_id == str(delivery.id)

    await observer_rabbitmq.close()


@pytest.mark.asyncio
async def test_run_once_gives_up_on_ineligible_delivery_without_sending(fake_graph_client):
    account_id, user_id = await _create_account()
    # Private Replies are valid for 7 days (168h) after the comment — must
    # be older than that to be genuinely ineligible.
    old_comment = datetime.now(timezone.utc) - timedelta(hours=200)
    event_id = await _create_committed_delivery(
        instagram_account_id=account_id, user_id=user_id, comment_created_at=old_comment
    )

    processed = await dm_delivery_worker.run_once(settings=get_settings())

    assert processed == 1
    delivery = await _fetch_by_event_id(event_id)
    assert delivery.status == DeliveryStatus.FAILED
    assert fake_graph_client.sent_dms == []


@pytest.mark.asyncio
async def test_run_once_processes_nothing_when_queue_is_empty(fake_graph_client):
    processed = await dm_delivery_worker.run_once(settings=get_settings())
    assert processed == 0


@pytest.mark.asyncio
async def test_run_once_retries_on_transient_send_failure(fake_graph_client):
    from sendlo_shared.exceptions import ExternalServiceException

    account_id, user_id = await _create_account()
    event_id = await _create_committed_delivery(instagram_account_id=account_id, user_id=user_id)
    fake_graph_client.raise_on_send = ExternalServiceException("Meta API 500")

    await dm_delivery_worker.run_once(settings=get_settings())

    delivery = await _fetch_by_event_id(event_id)
    assert delivery.status == DeliveryStatus.PENDING
    assert delivery.attempts == 1
    assert delivery.next_retry_at is not None
