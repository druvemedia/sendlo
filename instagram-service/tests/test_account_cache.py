"""Verifies instagram-service actually writes/updates the shared Redis cache
(`sendlo_shared.cache.instagram_account`) that webhook-service's Milestone 6
outbox worker will read to resolve `instagram_user_id` -> account, without a
synchronous HTTP call between the two services.
"""

import uuid

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.oauth_service import InstagramOAuthService
from sendlo_shared.cache import InstagramAccountCacheEntry, instagram_account_cache_key
from sendlo_shared.redis import RedisClient
from tests.fake_graph_client import FakeInstagramGraphClient
from tests.redis_test_utils import isolated_redis_url

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(isolated_redis_url())
    await client.client.flushdb()
    yield client
    await client.close()


def _make_service(db_session, redis_client) -> InstagramOAuthService:
    return InstagramOAuthService(
        settings=get_settings(),
        oauth_state_repo=OAuthStateRepository(db_session),
        instagram_account_repo=InstagramAccountRepository(db_session),
        graph_client=FakeInstagramGraphClient(),
        redis_client=redis_client,
        event_publisher=None,
    )


async def test_connect_populates_instagram_user_id_cache(db_session, redis_client):
    service = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    authorization_url = await service.create_connect_request(user_id=user_id)
    state = authorization_url.split("state=")[1]

    account = await service.handle_callback(code="auth-code", state=state)

    cached = await redis_client.get_json(instagram_account_cache_key("fake-ig-user-id"))
    assert cached is not None
    entry = InstagramAccountCacheEntry.model_validate(cached)
    assert entry.user_id == str(user_id)
    assert entry.instagram_account_id == str(account.id)
    assert entry.connected is True


async def test_disconnect_marks_cache_entry_disconnected_not_deleted(db_session, redis_client):
    service = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    authorization_url = await service.create_connect_request(user_id=user_id)
    state = authorization_url.split("state=")[1]
    account = await service.handle_callback(code="auth-code", state=state)

    await service.disconnect(user_id=user_id, account_id=account.id)

    cached = await redis_client.get_json(instagram_account_cache_key("fake-ig-user-id"))
    assert cached is not None
    entry = InstagramAccountCacheEntry.model_validate(cached)
    assert entry.connected is False
