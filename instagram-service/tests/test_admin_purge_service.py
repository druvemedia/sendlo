"""Sendlo V1.1.3 — instagram-service account-deletion purge: rows, the
shared Redis routing/status cache entries, accurate reporting of the
Meta-side webhook unsubscribe (never claimed as token revocation), and the
id-resolution read used by admin-service before this purge.
Real Postgres (`db_session`, rolled back) + an isolated Redis DB index."""

import uuid

import pytest

from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.services.admin_purge_service import AdminPurgeService
from sendlo_shared.cache import instagram_account_cache_key, instagram_status_cache_key
from sendlo_shared.redis import RedisClient
from tests.fake_graph_client import FakeInstagramGraphClient
from tests.redis_test_utils import isolated_redis_url

pytestmark = pytest.mark.asyncio


class _FailingUnsubscribe(FakeInstagramGraphClient):
    async def unsubscribe_account_webhooks(self, *, access_token: str) -> bool:
        raise RuntimeError("meta says no")


def _service(db_session, redis_client, graph=None) -> AdminPurgeService:
    return AdminPurgeService(
        account_repo=InstagramAccountRepository(db_session),
        execution_repo=WorkflowExecutionRepository(db_session),
        delivery_repo=MessageDeliveryRepository(db_session),
        graph_client=graph or FakeInstagramGraphClient(),
        redis_client=redis_client,
    )


async def _account(db_session, user_id):
    return await InstagramAccountRepository(db_session).upsert_by_instagram_user_id(
        user_id=user_id, instagram_user_id=f"ig-{uuid.uuid4().hex[:8]}", access_token="fake-ig-token"
    )


async def test_purge_deletes_rows_and_cache_entries_and_reports_unsubscribe_accurately(db_session):
    redis_client = RedisClient(isolated_redis_url())
    user_id, other_user = uuid.uuid4(), uuid.uuid4()
    mine, theirs = await _account(db_session, user_id), await _account(db_session, other_user)
    for account in (mine, theirs):
        await redis_client.set_json(instagram_account_cache_key(account.instagram_user_id), {"user_id": "x"})
    await redis_client.set_json(instagram_status_cache_key(str(user_id)), {"connected": True})
    service = _service(db_session, redis_client)

    assert await service.list_instagram_user_ids(user_id) == [mine.instagram_user_id]
    result = await service.purge_user(user_id)

    assert result["instagram_accounts_deleted"] == 1
    assert result["webhook_unsubscribed"] == 1 and result["webhook_unsubscribe_failed"] == 0
    assert result["meta_token_revocation"] == "not_supported_by_integration"  # never implies a revocation
    assert result["cache_entries_deleted"] == 2
    assert await redis_client.get_json(instagram_account_cache_key(mine.instagram_user_id)) is None
    assert await redis_client.get_json(instagram_status_cache_key(str(user_id))) is None
    assert await redis_client.get_json(instagram_account_cache_key(theirs.instagram_user_id)) is not None
    assert await InstagramAccountRepository(db_session).list_for_user(other_user) != []

    again = await service.purge_user(user_id)
    assert again["instagram_accounts_found"] == 0 and again["cache_entries_deleted"] == 0
    assert await service.list_instagram_user_ids(user_id) == []
    await redis_client.client.delete(instagram_account_cache_key(theirs.instagram_user_id))
    await redis_client.close()


async def test_failed_meta_unsubscribe_is_counted_and_does_not_block_local_deletion(db_session):
    redis_client = RedisClient(isolated_redis_url())
    user_id = uuid.uuid4()
    await _account(db_session, user_id)
    result = await _service(db_session, redis_client, graph=_FailingUnsubscribe()).purge_user(user_id)
    assert result["webhook_unsubscribed"] == 0 and result["webhook_unsubscribe_failed"] == 1
    assert result["instagram_accounts_deleted"] == 1
    await redis_client.close()
