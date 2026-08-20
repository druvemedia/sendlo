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
from sendlo_shared.cache import EntitlementCacheEntry, WatermarkConfig, entitlement_cache_key, free_plan_cache_key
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
    """Writes the `entitlement:{user_id}` cache entry `get_watermark_config`
    now reads (see `sendlo_shared/watermark.py`) — the same effective-
    entitlement representation `get_effective_features`/`get_effective_limits`
    already use, not a separate watermark-only key."""
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(
            subscription_active=subscription_active,
            features={"branding": {"watermark": watermark.model_dump()}} if watermark is not None else {},
        ).model_dump(mode="json"),
    )


async def _cache_free_plan(redis_client, *, watermark: WatermarkConfig | None) -> None:
    """Writes the canonical, not-per-user `entitlement:free_plan` key — the
    tier `get_watermark_config` now falls back to before the hardcoded
    default, populated in production by `FreePlanChangedEvent`."""
    await redis_client.set_json(
        free_plan_cache_key(),
        EntitlementCacheEntry(
            subscription_active=False,
            features={"branding": {"watermark": watermark.model_dump()}} if watermark is not None else {},
        ).model_dump(mode="json"),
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
async def test_free_tier_default_applied_when_no_cache_at_all(db_session, redis_client):
    """Free Plan Watermark Propagation fix: the hardcoded
    `_FREE_TIER_WATERMARK` default now applies only when NEITHER the
    per-user cache NOR the shared `entitlement:free_plan` cache has an
    entry at all — a genuine cold-boot/disaster-recovery case, not the
    everyday "this user is Free tier" case (see the next test)."""
    account = await _make_account(db_session)
    # Deliberately no per-user cache entry and no `entitlement:free_plan` entry.
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, redis_client=redis_client)

    await manager.send_message_now(
        instagram_account_id=account.id, user_id=account.user_id, recipient_id="fan-1", message="Hi there!"
    )

    assert _FREE_TIER_WATERMARK.text in graph_client.sent_messages[0]["message"]
    assert graph_client.sent_messages[0]["message"] != "Hi there!"


@pytest.mark.asyncio
async def test_free_plan_cache_used_when_no_per_user_entry(db_session, redis_client):
    """The regression this fix exists for: a genuinely Free-tier user (no
    Subscription row, no per-user cache entry) whose Free Plan has been
    admin-edited must see the Free Plan's actual configured watermark —
    not silently fall back to the hardcoded "Powered by Sendlo" default.
    Uses a distinctive, never-hardcoded-anywhere string so a pass can only
    mean the `entitlement:free_plan` tier was genuinely consulted."""
    account = await _make_account(db_session)
    await _cache_free_plan(
        redis_client, watermark=WatermarkConfig(enabled=True, type="text", text="TEST WATERMARK 123", position="footer"),
    )
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, redis_client=redis_client)

    await manager.send_message_now(
        instagram_account_id=account.id, user_id=account.user_id, recipient_id="fan-1", message="Hi there!"
    )

    assert graph_client.sent_messages[0]["message"] == "Hi there!\n\nTEST WATERMARK 123"
    assert "Powered by Sendlo" not in graph_client.sent_messages[0]["message"]


@pytest.mark.asyncio
async def test_free_plan_disabled_means_no_watermark(db_session, redis_client):
    """Free Plan watermark turned OFF must actually suppress the watermark
    for a genuinely Free-tier user — not just update the Admin Panel/DB
    while the runtime keeps watermarking (the exact reported bug)."""
    account = await _make_account(db_session)
    await _cache_free_plan(redis_client, watermark=WatermarkConfig(enabled=False))
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, redis_client=redis_client)

    await manager.send_message_now(
        instagram_account_id=account.id, user_id=account.user_id, recipient_id="fan-1", message="Hi there!"
    )

    assert graph_client.sent_messages[0]["message"] == "Hi there!"


@pytest.mark.asyncio
async def test_per_user_override_takes_precedence_over_free_plan(db_session, redis_client):
    """Precedence: a per-user cache entry (real subscription OR a
    free-tier user with an entitlement override, via
    `republish_entitlement_for_user`) must win over `entitlement:free_plan`
    — the approved precedence model is per-user override -> Free Plan ->
    hardcoded default, never the reverse."""
    account = await _make_account(db_session)
    await _cache_free_plan(
        redis_client, watermark=WatermarkConfig(enabled=True, type="text", text="FREE PLAN TEXT", position="footer"),
    )
    await _cache_watermark(
        redis_client, account.user_id, subscription_active=False,
        watermark=WatermarkConfig(enabled=True, type="text", text="OVERRIDE TEXT", position="footer"),
    )
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, redis_client=redis_client)

    await manager.send_message_now(
        instagram_account_id=account.id, user_id=account.user_id, recipient_id="fan-1", message="Hi there!"
    )

    assert graph_client.sent_messages[0]["message"] == "Hi there!\n\nOVERRIDE TEXT"


@pytest.mark.asyncio
async def test_cached_entry_respected_even_when_subscription_inactive(db_session, redis_client):
    """Free Plan Watermark Propagation fix: a per-user cache entry with
    `subscription_active=False` (e.g. a free-tier user with an entitlement
    override, populated by `republish_entitlement_for_user`'s free-tier
    branch) must have its `watermark` value respected, not silently
    discarded in favor of the hardcoded default — the same fix already
    applied to `get_effective_limits`/`get_effective_features` for exactly
    this scenario (see `sendlo_shared/entitlement.py`'s docstring)."""
    account = await _make_account(db_session)
    await _cache_watermark(
        redis_client, account.user_id, subscription_active=False,
        watermark=WatermarkConfig(enabled=True, type="text", text="MERGED FREE PLUS OVERRIDE", position="footer"),
    )
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, redis_client=redis_client)

    await manager.send_message_now(
        instagram_account_id=account.id, user_id=account.user_id, recipient_id="fan-1", message="Hi there!"
    )

    assert graph_client.sent_messages[0]["message"] == "Hi there!\n\nMERGED FREE PLUS OVERRIDE"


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
