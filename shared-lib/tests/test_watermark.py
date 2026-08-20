"""Unit tests for `get_watermark_config` — the read-side helper
`instagram-service`'s `DeliveryManager` calls at DM-send time. See
docs/FREE_PLAN_WATERMARK_PROPAGATION_AUDIT.md: this used to read its own
parallel per-user cache with a two-tier fallback that never consulted the
canonical `entitlement:free_plan` cache at all, and separately discarded a
valid cached watermark whenever `subscription_active=False` — the exact
defect `test_entitlement.py` already pins for `get_effective_limits`/
`get_effective_features`. These tests pin the parallel fix for watermark.
"""

import os
import uuid

import pytest
import pytest_asyncio

from sendlo_shared.cache import EntitlementCacheEntry, WatermarkConfig, entitlement_cache_key, free_plan_cache_key
from sendlo_shared.redis import RedisClient
from sendlo_shared.watermark import get_watermark_config

REDIS_URL = os.environ.get("SHARED_LIB_TEST_REDIS_URL", "redis://localhost:6379/0")

_HARDCODED_DEFAULT = WatermarkConfig(enabled=True, type="text", text="Powered by Sendlo", position="footer")


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(REDIS_URL)
    await client.client.flushdb()
    yield client
    await client.close()


def _unique_user_id() -> str:
    return str(uuid.uuid4())


async def _seed_entitlement(redis_client, user_id, *, subscription_active: bool, watermark: WatermarkConfig | None) -> None:
    features = {"branding": {"watermark": watermark.model_dump()}} if watermark is not None else {}
    await redis_client.set_json(
        entitlement_cache_key(user_id),
        EntitlementCacheEntry(subscription_active=subscription_active, features=features).model_dump(mode="json"),
    )


async def _seed_free_plan(redis_client, *, watermark: WatermarkConfig | None) -> None:
    features = {"branding": {"watermark": watermark.model_dump()}} if watermark is not None else {}
    await redis_client.set_json(
        free_plan_cache_key(),
        EntitlementCacheEntry(subscription_active=False, features=features).model_dump(mode="json"),
    )


@pytest.mark.asyncio
async def test_no_cache_at_all_returns_hardcoded_default(redis_client):
    """Genuine cold-boot/disaster-recovery case: no per-user entry, no
    `entitlement:free_plan` entry either. Only here should the hardcoded
    default apply."""
    user_id = _unique_user_id()

    config = await get_watermark_config(redis_client, user_id, free_tier_default=_HARDCODED_DEFAULT)

    assert config == _HARDCODED_DEFAULT


@pytest.mark.asyncio
async def test_free_plan_cache_used_for_never_subscribed_user(redis_client):
    """The regression this fix exists for: `entitlement:free_plan` exists
    (populated by `FreePlanChangedEvent`) and must be used for a genuinely
    Free-tier user — the runtime must NOT fall through to the hardcoded
    "Powered by Sendlo" default when a real, different, configured value
    is available."""
    user_id = _unique_user_id()
    await _seed_free_plan(
        redis_client, watermark=WatermarkConfig(enabled=True, type="text", text="Powered by Sendlo ❤️", position="footer"),
    )

    config = await get_watermark_config(redis_client, user_id, free_tier_default=_HARDCODED_DEFAULT)

    assert config.text == "Powered by Sendlo ❤️"
    assert config.text != _HARDCODED_DEFAULT.text


@pytest.mark.asyncio
async def test_free_plan_disabled_is_respected(redis_client):
    user_id = _unique_user_id()
    await _seed_free_plan(redis_client, watermark=WatermarkConfig(enabled=False))

    config = await get_watermark_config(redis_client, user_id, free_tier_default=_HARDCODED_DEFAULT)

    assert config.enabled is False


@pytest.mark.asyncio
async def test_free_plan_custom_text_is_not_a_stale_cache_artifact(redis_client):
    """A distinctive string that has never appeared anywhere else in the
    system — a pass here can only mean the live `entitlement:free_plan`
    value was read, not some previously-cached "Powered by Sendlo" text."""
    user_id = _unique_user_id()
    await _seed_free_plan(
        redis_client, watermark=WatermarkConfig(enabled=True, type="text", text="TEST WATERMARK 123", position="footer"),
    )

    config = await get_watermark_config(redis_client, user_id, free_tier_default=_HARDCODED_DEFAULT)

    assert config.text == "TEST WATERMARK 123"


@pytest.mark.asyncio
async def test_active_subscription_returns_its_own_plan_watermark(redis_client):
    user_id = _unique_user_id()
    await _seed_entitlement(
        redis_client, user_id, subscription_active=True,
        watermark=WatermarkConfig(enabled=False, type="text", text="Powered by Sendlo", opacity=30),
    )
    await _seed_free_plan(redis_client, watermark=WatermarkConfig(enabled=True, text="Powered by Sendlo"))

    config = await get_watermark_config(redis_client, user_id, free_tier_default=_HARDCODED_DEFAULT)

    assert config.enabled is False
    assert config.opacity == 30


@pytest.mark.asyncio
async def test_per_user_cache_takes_precedence_over_free_plan(redis_client):
    """Approved precedence: per-user (subscription OR entitlement
    override) beats `entitlement:free_plan`, which beats the hardcoded
    default — never the reverse."""
    user_id = _unique_user_id()
    await _seed_free_plan(redis_client, watermark=WatermarkConfig(enabled=True, text="FREE PLAN TEXT"))
    await _seed_entitlement(
        redis_client, user_id, subscription_active=False,
        watermark=WatermarkConfig(enabled=True, text="OVERRIDE TEXT"),
    )

    config = await get_watermark_config(redis_client, user_id, free_tier_default=_HARDCODED_DEFAULT)

    assert config.text == "OVERRIDE TEXT"


@pytest.mark.asyncio
async def test_inactive_subscription_entry_is_trusted_not_discarded(redis_client):
    """Free Plan Watermark Propagation fix: `subscription_active=False`
    must no longer discard a real cached watermark (e.g. a free-tier user
    with an entitlement override, populated by
    `SubscriptionService.republish_entitlement_for_user`) in favor of the
    hardcoded default — mirrors `test_entitlement.py`'s identical fix for
    `get_effective_limits`/`get_effective_features`."""
    user_id = _unique_user_id()
    await _seed_entitlement(
        redis_client, user_id, subscription_active=False,
        watermark=WatermarkConfig(enabled=True, type="text", text="MERGED FREE PLUS OVERRIDE"),
    )

    config = await get_watermark_config(redis_client, user_id, free_tier_default=_HARDCODED_DEFAULT)

    assert config.text == "MERGED FREE PLUS OVERRIDE"


@pytest.mark.asyncio
async def test_cache_entry_with_no_branding_key_means_no_watermark_not_hardcoded_default(redis_client):
    """A real cache tier answered (e.g. an Enterprise plan with no
    `branding.watermark` configured at all) — this must resolve to
    "explicitly no watermark", not silently substitute the Free-tier
    hardcoded default onto a paying Enterprise customer."""
    user_id = _unique_user_id()
    await _seed_entitlement(redis_client, user_id, subscription_active=True, watermark=None)

    config = await get_watermark_config(redis_client, user_id, free_tier_default=_HARDCODED_DEFAULT)

    assert config.enabled is False
    assert config != _HARDCODED_DEFAULT


@pytest.mark.asyncio
async def test_removing_free_plan_cache_reverts_to_hardcoded_default(redis_client):
    user_id = _unique_user_id()
    await _seed_free_plan(redis_client, watermark=WatermarkConfig(enabled=True, text="Powered by Sendlo ❤️"))
    await redis_client.delete(free_plan_cache_key())

    config = await get_watermark_config(redis_client, user_id, free_tier_default=_HARDCODED_DEFAULT)

    assert config == _HARDCODED_DEFAULT
