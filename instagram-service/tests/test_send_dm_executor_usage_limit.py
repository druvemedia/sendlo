"""Usage & Limits Tracking, Phase 6: the `monthly_dm`/`monthly_messages`
flow limit on `SendDMExecutor`. Separate from `test_send_dm_executor.py`
(which constructs the executor with no `redis_client`, so the gate is
skipped entirely per its fail-open policy) — these tests need a real Redis
to exercise the gate itself.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from app.core.config import Settings, get_settings
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.services.delivery_manager import DeliveryManager
from app.services.eligibility_checker import EligibilityChecker
from app.services.executors.send_dm_executor import SendDMExecutor
from app.services.workflow_context import WorkflowContext
from sendlo_shared.cache import EntitlementCacheEntry, WatermarkCacheEntry, WatermarkConfig, entitlement_cache_key
from sendlo_shared.exceptions import ExternalServiceException, UsageLimitExceededException
from sendlo_shared.redis import RedisClient
from sendlo_shared.usage.gate import usage_counter_key, usage_period_id

from tests.fake_event_publisher import FakeEventPublisher
from tests.fake_graph_client import FakeInstagramGraphClient

pytestmark = pytest.mark.asyncio


class StubRateLimiter:
    async def is_rate_limited(self, *, instagram_account_id, user_id) -> bool:
        return False


class _NoWatermarkRedisStub:
    async def get_json(self, key: str):
        return WatermarkCacheEntry(subscription_active=True, watermark=WatermarkConfig(enabled=False)).model_dump()


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(get_settings().redis_url)
    yield client
    await client.close()


def _settings(**overrides) -> Settings:
    defaults = dict(DELIVERY_MAX_ATTEMPTS=3)
    defaults.update(overrides)
    return Settings(**defaults)


async def _make_account(db_session):
    repo = InstagramAccountRepository(db_session)
    return await repo.upsert_by_instagram_user_id(
        user_id=uuid.uuid4(), instagram_user_id=f"ig-{uuid.uuid4().hex[:8]}", access_token="fake-ig-token"
    )


async def _make_execution_with_step(db_session, *, account):
    repo = WorkflowExecutionRepository(db_session)
    execution = await repo.create_if_not_duplicate(
        event_id=f"evt-{uuid.uuid4().hex[:12]}",
        automation_id=uuid.uuid4(),
        user_id=account.user_id,
        instagram_account_id=account.id,
        workflow_id=uuid.uuid4(),
        workflow_version=1,
        recipient_id="fan-1",
        comment_id=f"comment-{uuid.uuid4().hex[:8]}",
        comment_created_at=datetime.now(timezone.utc),
        matched_keyword="guide",
        commenter_username="a_real_fan",
        comment_text="send me the guide",
    )
    steps = await repo.create_steps(
        workflow_execution_id=execution.id,
        steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {"message_template": "hi"}}],
    )
    return execution, steps[0]


def _executor(db_session, *, graph_client, redis_client) -> SendDMExecutor:
    manager = DeliveryManager(
        settings=_settings(),
        delivery_repo=MessageDeliveryRepository(db_session),
        account_repo=InstagramAccountRepository(db_session),
        eligibility_checker=EligibilityChecker(messaging_window_hours=24),
        rate_limiter=StubRateLimiter(),
        graph_client=graph_client,
        event_publisher=FakeEventPublisher(),
        redis_client=_NoWatermarkRedisStub(),
    )
    return SendDMExecutor(delivery_manager=manager, redis_client=redis_client)


async def _send(db_session, redis_client, *, account):
    execution, step = await _make_execution_with_step(db_session, account=account)
    graph_client = FakeInstagramGraphClient()
    executor = _executor(db_session, graph_client=graph_client, redis_client=redis_client)
    await executor.execute(WorkflowContext(execution=execution), step)
    return graph_client


async def _set_entitlement(redis_client, *, user_id, monthly_dm: int, monthly_messages: int | None = None):
    now = datetime.now(timezone.utc)
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(
            subscription_active=True,
            limits={
                "monthly_dm": monthly_dm,
                "monthly_messages": monthly_dm if monthly_messages is None else monthly_messages,
            },
            period_start=now,
            period_end=now + timedelta(days=30),
        ).model_dump(mode="json"),
    )


async def test_send_rejected_once_entitlement_cache_monthly_dm_limit_reached(db_session, redis_client):
    account = await _make_account(db_session)
    await _set_entitlement(redis_client, user_id=account.user_id, monthly_dm=1)

    await _send(db_session, redis_client, account=account)  # consumes the only unit

    execution, step = await _make_execution_with_step(db_session, account=account)
    graph_client = FakeInstagramGraphClient()
    executor = _executor(db_session, graph_client=graph_client, redis_client=redis_client)

    with pytest.raises(UsageLimitExceededException) as exc_info:
        await executor.execute(WorkflowContext(execution=execution), step)
    assert exc_info.value.metric == "monthly_dm"
    assert exc_info.value.limit == 1
    assert graph_client.sent_dms == []  # rejected before ever reaching Meta


async def test_paired_monthly_messages_pool_also_blocks_the_send(db_session, redis_client):
    """monthly_dm has room but the shared monthly_messages pool doesn't -
    the whole reservation must fail (see the gate's all-or-nothing test)."""
    account = await _make_account(db_session)
    await _set_entitlement(redis_client, user_id=account.user_id, monthly_dm=100, monthly_messages=0)

    execution, step = await _make_execution_with_step(db_session, account=account)
    graph_client = FakeInstagramGraphClient()
    executor = _executor(db_session, graph_client=graph_client, redis_client=redis_client)

    with pytest.raises(UsageLimitExceededException):
        await executor.execute(WorkflowContext(execution=execution), step)
    assert graph_client.sent_dms == []


async def test_unlimited_sentinel_allows_many_sends(db_session, redis_client):
    account = await _make_account(db_session)
    await _set_entitlement(redis_client, user_id=account.user_id, monthly_dm=-1, monthly_messages=-1)

    for _ in range(5):
        graph_client = await _send(db_session, redis_client, account=account)
        assert len(graph_client.sent_dms) == 1


async def test_a_failed_meta_call_releases_the_reservation(db_session, redis_client):
    """The audit's 'don't double-charge attempts/retries' finding: a Meta
    failure must not cost quota - the very next send must still succeed at
    the same limit of 1.
    """
    account = await _make_account(db_session)
    await _set_entitlement(redis_client, user_id=account.user_id, monthly_dm=1)

    execution, step = await _make_execution_with_step(db_session, account=account)
    failing_graph_client = FakeInstagramGraphClient()
    failing_graph_client.raise_on_send = ExternalServiceException("Meta API 500")
    executor = _executor(db_session, graph_client=failing_graph_client, redis_client=redis_client)

    with pytest.raises(ExternalServiceException):
        await executor.execute(WorkflowContext(execution=execution), step)

    # released - the same limit-of-1 quota is available again
    graph_client = await _send(db_session, redis_client, account=account)
    assert len(graph_client.sent_dms) == 1


async def test_no_redis_client_skips_the_gate_entirely(db_session):
    """Fail-open: constructing without a redis_client (as legacy call sites
    and test_send_dm_executor.py already do) must never block a send."""
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(db_session, account=account)
    graph_client = FakeInstagramGraphClient()
    manager = DeliveryManager(
        settings=_settings(),
        delivery_repo=MessageDeliveryRepository(db_session),
        account_repo=InstagramAccountRepository(db_session),
        eligibility_checker=EligibilityChecker(messaging_window_hours=24),
        rate_limiter=StubRateLimiter(),
        graph_client=graph_client,
        event_publisher=FakeEventPublisher(),
        redis_client=_NoWatermarkRedisStub(),
    )
    executor = SendDMExecutor(delivery_manager=manager)  # no redis_client

    await executor.execute(WorkflowContext(execution=execution), step)

    assert len(graph_client.sent_dms) == 1


async def test_free_tier_default_applies_when_no_entitlement_cache_entry(db_session, redis_client):
    """No cache entry at all (never a paid Subscription) - falls back to
    FREE_TIER_LIMITS, generous enough that a single send is never blocked."""
    account = await _make_account(db_session)

    graph_client = await _send(db_session, redis_client, account=account)

    assert len(graph_client.sent_dms) == 1
    period_id = usage_period_id(datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0))
    assert (
        int(await redis_client.client.get(usage_counter_key(str(account.user_id), "monthly_dm", period_id))) == 1
    )
