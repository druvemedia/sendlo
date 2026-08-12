"""Usage & Limits Tracking, Phase 5: the `accounts` resource-count limit on
`InstagramOAuthService.handle_callback`. Separate from `test_oauth_service.py`
because those tests deliberately construct the service with `redis_client=None`
(the check is skipped entirely, per its fail-open policy) — these tests need
a real Redis to exercise the check itself.
"""

import uuid

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.oauth_service import InstagramOAuthService
from sendlo_shared.cache import EntitlementCacheEntry, entitlement_cache_key
from sendlo_shared.exceptions import UsageLimitExceededException
from sendlo_shared.redis import RedisClient
from tests.fake_graph_client import FakeInstagramGraphClient

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(get_settings().redis_url)
    yield client
    await client.close()


def _make_service(db_session, redis_client, *, instagram_user_id: str | None = None) -> InstagramOAuthService:
    graph_client = FakeInstagramGraphClient(instagram_user_id=instagram_user_id or f"ig-{uuid.uuid4().hex[:8]}")
    return InstagramOAuthService(
        settings=get_settings(),
        oauth_state_repo=OAuthStateRepository(db_session),
        instagram_account_repo=InstagramAccountRepository(db_session),
        graph_client=graph_client,
        redis_client=redis_client,
        event_publisher=None,
    )


async def _connect(db_session, redis_client, *, user_id: uuid.UUID, instagram_user_id: str | None = None):
    service = _make_service(db_session, redis_client, instagram_user_id=instagram_user_id)
    authorization_url = await service.create_connect_request(user_id=user_id)
    state = authorization_url.split("state=")[1]
    return await service.handle_callback(code="auth-code", state=state)


async def test_second_new_account_rejected_at_free_tier_limit_of_one(db_session, redis_client):
    """FREE_TIER_LIMITS['accounts'] = 1 - connecting a second, genuinely
    different Instagram account for the same user must be rejected."""
    user_id = uuid.uuid4()
    await _connect(db_session, redis_client, user_id=user_id)

    with pytest.raises(UsageLimitExceededException) as exc_info:
        await _connect(db_session, redis_client, user_id=user_id)
    assert exc_info.value.metric == "accounts"
    assert exc_info.value.limit == 1


async def test_reconnecting_the_same_account_is_never_blocked_by_the_limit(db_session, redis_client):
    """Re-authenticating an account this user already has connected must
    stay a no-op against the limit - it consumes no new slot."""
    user_id = uuid.uuid4()
    ig_user_id = f"ig-{uuid.uuid4().hex[:8]}"
    await _connect(db_session, redis_client, user_id=user_id, instagram_user_id=ig_user_id)

    # Same instagram_user_id, same owner - a refresh, not a new connection.
    account = await _connect(db_session, redis_client, user_id=user_id, instagram_user_id=ig_user_id)
    assert account.user_id == user_id


async def test_respects_a_higher_entitlement_cache_limit(db_session, redis_client):
    user_id = uuid.uuid4()
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(subscription_active=True, limits={"accounts": 3}).model_dump(mode="json"),
    )

    for _ in range(3):
        await _connect(db_session, redis_client, user_id=user_id)  # no raise, up to the plan's real limit

    with pytest.raises(UsageLimitExceededException):
        await _connect(db_session, redis_client, user_id=user_id)


async def test_unlimited_sentinel_allows_many_accounts(db_session, redis_client):
    user_id = uuid.uuid4()
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(subscription_active=True, limits={"accounts": -1}).model_dump(mode="json"),
    )

    for _ in range(5):
        await _connect(db_session, redis_client, user_id=user_id)  # no raise, well past the Free-tier default of 1
