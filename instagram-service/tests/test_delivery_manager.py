"""Tests for `DeliveryManager` orchestration: eligibility -> account lookup ->
rate limit -> send -> record outcome -> publish `DMSentEvent`. Uses the real,
migrated Postgres schema (via `db_session`) and `FakeInstagramGraphClient` (no
real Meta credentials in this environment) plus an in-file stub rate limiter
for deterministic control over the one branch real Redis makes awkward to
force from a unit test.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from app.core.config import Settings
from app.models.enums import DeliveryStatus
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from app.services.delivery_manager import DeliveryManager
from app.services.eligibility_checker import EligibilityChecker
from sendlo_shared.cache import EntitlementCacheEntry, WatermarkConfig, entitlement_cache_key
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.redis import RedisClient

from tests.fake_event_publisher import FakeEventPublisher
from tests.fake_graph_client import FakeInstagramGraphClient
from tests.redis_test_utils import isolated_redis_url

REDIS_URL = isolated_redis_url()


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(REDIS_URL)
    yield client
    await client.close()


async def _disable_watermark(redis_client: RedisClient, user_id) -> None:
    """Not every test in this file cares about watermark behavior (that's
    `test_delivery_manager_watermark.py`'s job) — this keeps their exact
    message-content assertions unaffected by the free-tier-default-enabled
    fallback (see `delivery_manager.py`'s `_FREE_TIER_WATERMARK`). Writes the
    same `entitlement:{user_id}` cache entry `get_watermark_config` now reads
    (see `sendlo_shared/watermark.py`), not a separate watermark-only key."""
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(
            subscription_active=True,
            features={"branding": {"watermark": WatermarkConfig(enabled=False).model_dump()}},
        ).model_dump(mode="json"),
    )


class StubRateLimiter:
    def __init__(self, *, limited: bool = False) -> None:
        self.limited = limited
        self.calls: list[dict] = []

    async def is_rate_limited(self, *, instagram_account_id, user_id) -> bool:
        self.calls.append({"instagram_account_id": instagram_account_id, "user_id": user_id})
        return self.limited


def _settings(**overrides) -> Settings:
    defaults = dict(DELIVERY_MAX_ATTEMPTS=3)
    defaults.update(overrides)
    return Settings(**defaults)


async def _make_account(db_session, *, connected: bool = True):
    repo = InstagramAccountRepository(db_session)
    account = await repo.upsert_by_instagram_user_id(
        user_id=uuid.uuid4(),
        instagram_user_id=f"ig-{uuid.uuid4().hex[:8]}",
        access_token="fake-ig-token",
    )
    if not connected:
        await repo.disconnect(account)
    return account


async def _make_delivery(db_session, *, instagram_account_id, user_id, comment_created_at=None):
    repo = MessageDeliveryRepository(db_session)
    return await repo.create_if_not_duplicate(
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


def _manager(db_session, *, graph_client, rate_limiter, redis_client, settings=None) -> DeliveryManager:
    return DeliveryManager(
        settings=settings or _settings(),
        delivery_repo=MessageDeliveryRepository(db_session),
        account_repo=InstagramAccountRepository(db_session),
        eligibility_checker=EligibilityChecker(messaging_window_hours=24),
        rate_limiter=rate_limiter,
        graph_client=graph_client,
        event_publisher=FakeEventPublisher(),
        redis_client=redis_client,
    )


@pytest.mark.asyncio
async def test_eligible_healthy_account_sends_and_marks_sent(db_session, redis_client):
    account = await _make_account(db_session)
    delivery = await _make_delivery(db_session, instagram_account_id=account.id, user_id=account.user_id)
    graph_client = FakeInstagramGraphClient()
    publisher = FakeEventPublisher()
    manager = DeliveryManager(
        settings=_settings(),
        delivery_repo=MessageDeliveryRepository(db_session),
        account_repo=InstagramAccountRepository(db_session),
        eligibility_checker=EligibilityChecker(messaging_window_hours=24),
        rate_limiter=StubRateLimiter(limited=False),
        graph_client=graph_client,
        event_publisher=publisher,
        redis_client=redis_client,
    )

    await manager.attempt_delivery(delivery)

    assert delivery.status == DeliveryStatus.SENT
    assert delivery.meta_message_id == "fake-meta-message-id"
    assert len(graph_client.sent_dms) == 1
    assert graph_client.sent_dms[0]["comment_id"] == delivery.comment_id
    assert graph_client.sent_dms[0]["instagram_user_id"] == account.instagram_user_id
    assert len(publisher.published) == 1
    assert publisher.published[0].success is True
    assert publisher.published[0].delivery_id == str(delivery.id)


@pytest.mark.asyncio
async def test_ineligible_comment_marks_failed_without_sending(db_session, redis_client):
    account = await _make_account(db_session)
    old_comment = datetime.now(timezone.utc) - timedelta(hours=48)
    delivery = await _make_delivery(
        db_session, instagram_account_id=account.id, user_id=account.user_id, comment_created_at=old_comment
    )
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False), redis_client=redis_client)

    await manager.attempt_delivery(delivery)

    assert delivery.status == DeliveryStatus.FAILED
    assert graph_client.sent_dms == []


@pytest.mark.asyncio
async def test_missing_account_marks_failed_without_sending(db_session, redis_client):
    delivery = await _make_delivery(db_session, instagram_account_id=uuid.uuid4(), user_id=uuid.uuid4())
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False), redis_client=redis_client)

    await manager.attempt_delivery(delivery)

    assert delivery.status == DeliveryStatus.FAILED
    assert graph_client.sent_dms == []


@pytest.mark.asyncio
async def test_disconnected_account_marks_failed_without_sending(db_session, redis_client):
    account = await _make_account(db_session, connected=False)
    delivery = await _make_delivery(db_session, instagram_account_id=account.id, user_id=account.user_id)
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False), redis_client=redis_client)

    await manager.attempt_delivery(delivery)

    assert delivery.status == DeliveryStatus.FAILED
    assert graph_client.sent_dms == []


@pytest.mark.asyncio
async def test_rate_limited_schedules_retry_without_sending(db_session, redis_client):
    account = await _make_account(db_session)
    delivery = await _make_delivery(db_session, instagram_account_id=account.id, user_id=account.user_id)
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=True), redis_client=redis_client)

    await manager.attempt_delivery(delivery)

    assert delivery.status == DeliveryStatus.PENDING
    assert delivery.attempts == 1
    assert delivery.next_retry_at is not None
    assert graph_client.sent_dms == []


@pytest.mark.asyncio
async def test_send_failure_schedules_retry(db_session, redis_client):
    account = await _make_account(db_session)
    delivery = await _make_delivery(db_session, instagram_account_id=account.id, user_id=account.user_id)
    graph_client = FakeInstagramGraphClient()
    graph_client.raise_on_send = ExternalServiceException("Meta API 500")
    manager = _manager(
        db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False),
        redis_client=redis_client, settings=_settings(DELIVERY_MAX_ATTEMPTS=8),
    )

    await manager.attempt_delivery(delivery)

    assert delivery.status == DeliveryStatus.PENDING
    assert delivery.attempts == 1
    assert delivery.last_error == "Meta API 500"


@pytest.mark.asyncio
async def test_send_failure_at_max_attempts_gives_up(db_session, redis_client):
    account = await _make_account(db_session)
    delivery = await _make_delivery(db_session, instagram_account_id=account.id, user_id=account.user_id)
    delivery.attempts = 2  # one more failure hits DELIVERY_MAX_ATTEMPTS=3
    graph_client = FakeInstagramGraphClient()
    graph_client.raise_on_send = ExternalServiceException("Meta API 500")
    publisher = FakeEventPublisher()
    manager = DeliveryManager(
        settings=_settings(DELIVERY_MAX_ATTEMPTS=3),
        delivery_repo=MessageDeliveryRepository(db_session),
        account_repo=InstagramAccountRepository(db_session),
        eligibility_checker=EligibilityChecker(messaging_window_hours=24),
        rate_limiter=StubRateLimiter(limited=False),
        graph_client=graph_client,
        event_publisher=publisher,
        redis_client=redis_client,
    )

    await manager.attempt_delivery(delivery)

    assert delivery.status == DeliveryStatus.FAILED
    assert publisher.published[0].success is False


# ----------------------------------------------------------------------
# send_message_now — the Send-API counterpart to send_dm_now, used once a
# conversation has opened (see SendDMExecutor.conversation_open branch)
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_message_now_sends_via_send_api_not_private_reply(db_session, redis_client):
    account = await _make_account(db_session)
    await _disable_watermark(redis_client, account.user_id)  # this test is about the send path, not watermarking
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False), redis_client=redis_client)

    meta_message_id = await manager.send_message_now(
        instagram_account_id=account.id, user_id=account.user_id, recipient_id="fan-1", message="Welcome back!"
    )

    assert meta_message_id == "fake-meta-message-id"
    assert graph_client.sent_dms == []  # Private Reply never called
    assert len(graph_client.sent_messages) == 1
    assert graph_client.sent_messages[0]["recipient_id"] == "fan-1"
    assert graph_client.sent_messages[0]["message"] == "Welcome back!"


@pytest.mark.asyncio
async def test_send_message_now_does_not_check_eligibility():
    """No comment_created_at is even accepted — this path has no Private
    Reply window to check (see the method's own docstring on why)."""
    import inspect

    from app.services.delivery_manager import DeliveryManager

    params = inspect.signature(DeliveryManager.send_message_now).parameters
    assert "comment_created_at" not in params


@pytest.mark.asyncio
async def test_send_message_now_raises_for_disconnected_account(db_session, redis_client):
    from app.services.exceptions import AccountUnavailable

    account = await _make_account(db_session, connected=False)
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False), redis_client=redis_client)

    with pytest.raises(AccountUnavailable):
        await manager.send_message_now(
            instagram_account_id=account.id, user_id=account.user_id, recipient_id="fan-1", message="hi"
        )

    assert graph_client.sent_messages == []


@pytest.mark.asyncio
async def test_send_message_now_raises_when_rate_limited(db_session, redis_client):
    from app.services.exceptions import MetaRateLimited

    account = await _make_account(db_session)
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=True), redis_client=redis_client)

    with pytest.raises(MetaRateLimited):
        await manager.send_message_now(
            instagram_account_id=account.id, user_id=account.user_id, recipient_id="fan-1", message="hi"
        )

    assert graph_client.sent_messages == []
