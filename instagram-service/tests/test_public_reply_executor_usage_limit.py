"""Usage & Limits Tracking, Phase 6: the `monthly_comments`/`monthly_messages`
flow limit on `PublicReplyExecutor`, plus its new `PublicReplySentEvent`
publish (this executor previously had no event bookkeeping at all).
Separate from `test_public_reply_executor.py` (which constructs the
executor with no `redis_client`/`event_publisher`) - these tests need a
real Redis to exercise the gate itself.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.services.executors.public_reply_executor import PublicReplyExecutor
from app.services.meta_call_guard import MetaCallGuard
from app.services.workflow_context import WorkflowContext
from sendlo_shared.cache import EntitlementCacheEntry, entitlement_cache_key
from sendlo_shared.event_bus import PublicReplySentEvent
from sendlo_shared.exceptions import ExternalServiceException, UsageLimitExceededException
from sendlo_shared.redis import RedisClient

from tests.fake_event_publisher import FakeEventPublisher
from tests.fake_graph_client import FakeInstagramGraphClient

pytestmark = pytest.mark.asyncio


class _StubRateLimiter:
    async def is_rate_limited(self, *, instagram_account_id, user_id) -> bool:
        return False


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(get_settings().redis_url)
    yield client
    await client.close()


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
        steps=[{"step_order": 0, "step_type": "PUBLIC_REPLY", "config": {"message_template": "thanks!"}}],
    )
    return execution, steps[0]


def _guard(db_session) -> MetaCallGuard:
    return MetaCallGuard(account_repo=InstagramAccountRepository(db_session), rate_limiter=_StubRateLimiter())


def _executor(db_session, *, graph_client, redis_client, event_publisher=None) -> PublicReplyExecutor:
    return PublicReplyExecutor(
        graph_client=graph_client, guard=_guard(db_session), redis_client=redis_client, event_publisher=event_publisher
    )


async def _set_entitlement(redis_client, *, user_id, monthly_comments: int, monthly_messages: int | None = None):
    now = datetime.now(timezone.utc)
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(
            subscription_active=True,
            limits={
                "monthly_comments": monthly_comments,
                "monthly_messages": monthly_comments if monthly_messages is None else monthly_messages,
            },
            period_start=now,
            period_end=now + timedelta(days=30),
        ).model_dump(mode="json"),
    )


async def test_reply_rejected_once_entitlement_cache_monthly_comments_limit_reached(db_session, redis_client):
    account = await _make_account(db_session)
    await _set_entitlement(redis_client, user_id=account.user_id, monthly_comments=1)

    execution, step = await _make_execution_with_step(db_session, account=account)
    await _executor(db_session, graph_client=FakeInstagramGraphClient(), redis_client=redis_client).execute(
        WorkflowContext(execution=execution), step
    )  # consumes the only unit

    execution2, step2 = await _make_execution_with_step(db_session, account=account)
    graph_client = FakeInstagramGraphClient()
    executor = _executor(db_session, graph_client=graph_client, redis_client=redis_client)

    with pytest.raises(UsageLimitExceededException) as exc_info:
        await executor.execute(WorkflowContext(execution=execution2), step2)
    assert exc_info.value.metric == "monthly_comments"
    assert exc_info.value.limit == 1
    assert graph_client.public_replies == []


async def test_unlimited_sentinel_allows_many_replies(db_session, redis_client):
    account = await _make_account(db_session)
    await _set_entitlement(redis_client, user_id=account.user_id, monthly_comments=-1, monthly_messages=-1)

    for _ in range(5):
        execution, step = await _make_execution_with_step(db_session, account=account)
        graph_client = FakeInstagramGraphClient()
        await _executor(db_session, graph_client=graph_client, redis_client=redis_client).execute(
            WorkflowContext(execution=execution), step
        )
        assert len(graph_client.public_replies) == 1


async def test_a_failed_meta_call_releases_the_reservation_and_publishes_failure_event(db_session, redis_client):
    account = await _make_account(db_session)
    await _set_entitlement(redis_client, user_id=account.user_id, monthly_comments=1)

    execution, step = await _make_execution_with_step(db_session, account=account)
    failing_graph_client = FakeInstagramGraphClient()
    failing_graph_client.raise_on_reply = ExternalServiceException("Meta API 500")
    events = FakeEventPublisher()
    executor = _executor(db_session, graph_client=failing_graph_client, redis_client=redis_client, event_publisher=events)

    with pytest.raises(ExternalServiceException):
        await executor.execute(WorkflowContext(execution=execution), step)

    assert len(events.published) == 1
    published = events.published[0]
    assert isinstance(published, PublicReplySentEvent)
    assert published.success is False
    assert published.error_message == "Meta API 500"
    assert published.comment_id == execution.comment_id

    # released - the same limit-of-1 quota is available again
    execution2, step2 = await _make_execution_with_step(db_session, account=account)
    graph_client = FakeInstagramGraphClient()
    await _executor(db_session, graph_client=graph_client, redis_client=redis_client).execute(
        WorkflowContext(execution=execution2), step2
    )
    assert len(graph_client.public_replies) == 1


async def test_successful_reply_publishes_success_event(db_session, redis_client):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(db_session, account=account)
    graph_client = FakeInstagramGraphClient()
    graph_client.next_reply_id = "reply-123"
    events = FakeEventPublisher()
    executor = _executor(db_session, graph_client=graph_client, redis_client=redis_client, event_publisher=events)

    await executor.execute(WorkflowContext(execution=execution), step)

    assert len(events.published) == 1
    published = events.published[0]
    assert isinstance(published, PublicReplySentEvent)
    assert published.success is True
    assert published.reply_comment_id == "reply-123"
    assert published.automation_id == str(execution.automation_id)
    assert published.user_id == str(execution.user_id)
    assert published.instagram_account_id == str(execution.instagram_account_id)


async def test_gate_rejection_publishes_no_event(db_session, redis_client):
    """No attempt was ever made against Meta - nothing to record."""
    account = await _make_account(db_session)
    await _set_entitlement(redis_client, user_id=account.user_id, monthly_comments=0)

    execution, step = await _make_execution_with_step(db_session, account=account)
    events = FakeEventPublisher()
    executor = _executor(db_session, graph_client=FakeInstagramGraphClient(), redis_client=redis_client, event_publisher=events)

    with pytest.raises(UsageLimitExceededException):
        await executor.execute(WorkflowContext(execution=execution), step)

    assert events.published == []


async def test_no_redis_client_skips_the_gate_entirely(db_session):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(db_session, account=account)
    graph_client = FakeInstagramGraphClient()
    executor = PublicReplyExecutor(graph_client=graph_client, guard=_guard(db_session))  # no redis_client

    await executor.execute(WorkflowContext(execution=execution), step)

    assert len(graph_client.public_replies) == 1
