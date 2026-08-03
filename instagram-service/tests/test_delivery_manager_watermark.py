"""`DeliveryManager._apply_watermark` — Payment Service 2.0.2. Real Redis
(isolated per test), `FakeInstagramGraphClient` for the actual send. See
`test_delivery_manager.py` for the rest of `DeliveryManager`'s orchestration
coverage (eligibility, rate limiting, retry) — this file is scoped to
watermark behavior only.
"""

import uuid

import pytest
import pytest_asyncio

from app.core.config import Settings
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from app.services.delivery_manager import DeliveryManager, _FREE_TIER_WATERMARK
from app.services.eligibility_checker import EligibilityChecker
from sendlo_shared.cache import WatermarkCacheEntry, WatermarkConfig, watermark_cache_key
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


class _AlwaysAllowedRateLimiter:
    async def is_rate_limited(self, *, instagram_account_id, user_id) -> bool:
        return False


async def _make_account(db_session):
    return await InstagramAccountRepository(db_session).upsert_by_instagram_user_id(
        user_id=uuid.uuid4(), instagram_user_id=f"ig-{uuid.uuid4().hex[:8]}", access_token="fake-ig-token"
    )


async def _cache_watermark(redis_client, user_id, *, subscription_active: bool, watermark: WatermarkConfig | None) -> None:
    await redis_client.set_json(
        watermark_cache_key(str(user_id)),
        WatermarkCacheEntry(subscription_active=subscription_active, watermark=watermark).model_dump(),
    )


def _manager(db_session, *, graph_client, redis_client) -> DeliveryManager:
    return DeliveryManager(
        settings=Settings(DELIVERY_MAX_ATTEMPTS=3),
        delivery_repo=MessageDeliveryRepository(db_session),
        account_repo=InstagramAccountRepository(db_session),
        eligibility_checker=EligibilityChecker(messaging_window_hours=24),
        rate_limiter=_AlwaysAllowedRateLimiter(),
        graph_client=graph_client,
        event_publisher=FakeEventPublisher(),
        redis_client=redis_client,
    )


@pytest.mark.asyncio
async def test_watermark_appended_when_enabled_and_cached(db_session, redis_client):
    account = await _make_account(db_session)
    await _cache_watermark(
        redis_client, account.user_id, subscription_active=True,
        watermark=WatermarkConfig(enabled=True, type="text", text="Powered by Sendlo", position="footer"),
    )
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, redis_client=redis_client)

    await manager.send_message_now(
        instagram_account_id=account.id, user_id=account.user_id, recipient_id="fan-1", message="Hi there!"
    )

    assert graph_client.sent_messages[0]["message"] == "Hi there!\n\nPowered by Sendlo"


@pytest.mark.asyncio
async def test_watermark_prepended_for_header_position(db_session, redis_client):
    account = await _make_account(db_session)
    await _cache_watermark(
        redis_client, account.user_id, subscription_active=True,
        watermark=WatermarkConfig(enabled=True, type="text", text="New arrival!", position="header"),
    )
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, redis_client=redis_client)

    await manager.send_message_now(
        instagram_account_id=account.id, user_id=account.user_id, recipient_id="fan-1", message="Hi there!"
    )

    assert graph_client.sent_messages[0]["message"] == "New arrival!\n\nHi there!"


@pytest.mark.asyncio
async def test_no_watermark_when_active_plan_has_it_disabled(db_session, redis_client):
    account = await _make_account(db_session)
    await _cache_watermark(redis_client, account.user_id, subscription_active=True, watermark=WatermarkConfig(enabled=False))
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, redis_client=redis_client)

    await manager.send_message_now(
        instagram_account_id=account.id, user_id=account.user_id, recipient_id="fan-1", message="Hi there!"
    )

    assert graph_client.sent_messages[0]["message"] == "Hi there!"


@pytest.mark.asyncio
async def test_free_tier_default_applied_on_cache_miss(db_session, redis_client):
    """The core Payment Service 2.0.2 design decision: a user who has
    never populated the watermark cache (never had a Subscription row at
    all, i.e. genuinely Free) gets the free-tier default, not "no
    watermark" — see `delivery_manager.py`'s `_FREE_TIER_WATERMARK` and
    the plan's reasoning."""
    account = await _make_account(db_session)
    # Deliberately no cache entry written for this account.
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, redis_client=redis_client)

    await manager.send_message_now(
        instagram_account_id=account.id, user_id=account.user_id, recipient_id="fan-1", message="Hi there!"
    )

    assert _FREE_TIER_WATERMARK.text in graph_client.sent_messages[0]["message"]
    assert graph_client.sent_messages[0]["message"] != "Hi there!"


@pytest.mark.asyncio
async def test_free_tier_default_applied_when_subscription_inactive(db_session, redis_client):
    """A cache entry exists (e.g. from a PAST_DUE/expired/cancelled
    transition) but `subscription_active` is False — treated the same as a
    cache miss, not as "the last known watermark config still applies"."""
    account = await _make_account(db_session)
    await _cache_watermark(
        redis_client, account.user_id, subscription_active=False,
        watermark=WatermarkConfig(enabled=False),  # even an explicit "off" from the old active plan
    )
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, redis_client=redis_client)

    await manager.send_message_now(
        instagram_account_id=account.id, user_id=account.user_id, recipient_id="fan-1", message="Hi there!"
    )

    assert _FREE_TIER_WATERMARK.text in graph_client.sent_messages[0]["message"]


@pytest.mark.asyncio
async def test_image_type_watermark_is_a_safe_noop(db_session, redis_client):
    """`type: "image"` has no behavior built yet (Payment Service 2.0.1's
    own framing for image/size/opacity as forward-compatible reserved
    fields) — must not raise or otherwise mutate the message."""
    account = await _make_account(db_session)
    await _cache_watermark(
        redis_client, account.user_id, subscription_active=True,
        watermark=WatermarkConfig(enabled=True, type="image", image="https://example.com/logo.png"),
    )
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, redis_client=redis_client)

    await manager.send_message_now(
        instagram_account_id=account.id, user_id=account.user_id, recipient_id="fan-1", message="Hi there!"
    )

    assert graph_client.sent_messages[0]["message"] == "Hi there!"


@pytest.mark.asyncio
async def test_watermark_applied_on_send_dm_now_too(db_session, redis_client):
    """Same behavior on the Private Reply path, not just the Send API
    path — both funnel through `_apply_watermark`."""
    from datetime import datetime, timezone

    account = await _make_account(db_session)
    await _cache_watermark(
        redis_client, account.user_id, subscription_active=True,
        watermark=WatermarkConfig(enabled=True, type="text", text="Powered by Sendlo", position="footer"),
    )
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, redis_client=redis_client)

    await manager.send_dm_now(
        instagram_account_id=account.id, user_id=account.user_id, comment_id="c1",
        comment_created_at=datetime.now(timezone.utc), message="Hi there!",
    )

    assert graph_client.sent_dms[0]["message"] == "Hi there!\n\nPowered by Sendlo"
