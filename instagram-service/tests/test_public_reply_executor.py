"""Tests for `PublicReplyExecutor`, using a real `MetaCallGuard` (with
`FakeInstagramGraphClient` — no real Meta credentials in this environment)
rather than a mock, same reasoning as `test_send_dm_executor.py`.
"""

import uuid
from datetime import datetime, timezone

import pytest

from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.services.exceptions import AccountUnavailable, MetaRateLimited
from app.services.executors.public_reply_executor import PublicReplyExecutor
from app.services.meta_call_guard import MetaCallGuard
from app.services.workflow_context import WorkflowContext
from sendlo_shared.exceptions import ExternalServiceException

from tests.fake_graph_client import FakeInstagramGraphClient

pytestmark = pytest.mark.asyncio


class _StubRateLimiter:
    def __init__(self, *, limited: bool = False) -> None:
        self.limited = limited

    async def is_rate_limited(self, *, instagram_account_id, user_id) -> bool:
        return self.limited


async def _make_account(db_session, *, connected: bool = True):
    repo = InstagramAccountRepository(db_session)
    account = await repo.upsert_by_instagram_user_id(
        user_id=uuid.uuid4(), instagram_user_id=f"ig-{uuid.uuid4().hex[:8]}", access_token="fake-ig-token"
    )
    if not connected:
        await repo.disconnect(account)
    return account


async def _make_execution_with_step(
    db_session,
    *,
    account,
    config: dict,
    matched_keyword: str = "guide",
    commenter_username: str | None = "a_real_fan",
    comment_text: str | None = "send me the guide",
):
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
        matched_keyword=matched_keyword,
        commenter_username=commenter_username,
        comment_text=comment_text,
    )
    steps = await repo.create_steps(
        workflow_execution_id=execution.id,
        steps=[{"step_order": 0, "step_type": "PUBLIC_REPLY", "config": config}],
    )
    return execution, steps[0]


def _guard(db_session, *, limited: bool = False) -> MetaCallGuard:
    return MetaCallGuard(
        account_repo=InstagramAccountRepository(db_session), rate_limiter=_StubRateLimiter(limited=limited)
    )


async def test_posts_plain_text_reply_verbatim(db_session):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(
        db_session, account=account, config={"message_template": "Thanks for the comment!"}
    )
    graph_client = FakeInstagramGraphClient()
    executor = PublicReplyExecutor(graph_client=graph_client, guard=_guard(db_session))

    await executor.execute(WorkflowContext(execution=execution), step)

    assert len(graph_client.public_replies) == 1
    assert graph_client.public_replies[0]["comment_id"] == execution.comment_id
    assert graph_client.public_replies[0]["message"] == "Thanks for the comment!"


async def test_renders_supported_variables_in_reply(db_session):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(
        db_session,
        account=account,
        config={
            "message_template": "Hi {{username}}, thanks for asking about {{keyword}}! Link: {{link}}",
            "link": "https://sendlo.app/guide",
        },
        matched_keyword="guide",
        commenter_username="a_real_fan",
    )
    graph_client = FakeInstagramGraphClient()
    executor = PublicReplyExecutor(graph_client=graph_client, guard=_guard(db_session))

    await executor.execute(WorkflowContext(execution=execution), step)

    assert graph_client.public_replies[0]["message"] == (
        "Hi a_real_fan, thanks for asking about guide! Link: https://sendlo.app/guide"
    )


async def test_missing_message_template_in_config_raises(db_session):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(db_session, account=account, config={})
    executor = PublicReplyExecutor(graph_client=FakeInstagramGraphClient(), guard=_guard(db_session))

    with pytest.raises(ValueError, match="message_template"):
        await executor.execute(WorkflowContext(execution=execution), step)


async def test_disconnected_account_raises_and_does_not_reply(db_session):
    account = await _make_account(db_session, connected=False)
    execution, step = await _make_execution_with_step(
        db_session, account=account, config={"message_template": "hi"}
    )
    graph_client = FakeInstagramGraphClient()
    executor = PublicReplyExecutor(graph_client=graph_client, guard=_guard(db_session))

    with pytest.raises(AccountUnavailable):
        await executor.execute(WorkflowContext(execution=execution), step)

    assert graph_client.public_replies == []


async def test_rate_limited_raises_and_does_not_reply(db_session):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(
        db_session, account=account, config={"message_template": "hi"}
    )
    graph_client = FakeInstagramGraphClient()
    executor = PublicReplyExecutor(graph_client=graph_client, guard=_guard(db_session, limited=True))

    with pytest.raises(MetaRateLimited):
        await executor.execute(WorkflowContext(execution=execution), step)

    assert graph_client.public_replies == []


async def test_graph_client_failure_propagates(db_session):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(
        db_session, account=account, config={"message_template": "hi"}
    )
    graph_client = FakeInstagramGraphClient()
    graph_client.raise_on_reply = ExternalServiceException("Meta API 500")
    executor = PublicReplyExecutor(graph_client=graph_client, guard=_guard(db_session))

    with pytest.raises(ExternalServiceException):
        await executor.execute(WorkflowContext(execution=execution), step)


async def test_does_not_check_eligibility_window(db_session):
    """Unlike SEND_DM, a public reply has no messaging-window restriction —
    an old comment must still get a successful reply.
    """
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(
        db_session, account=account, config={"message_template": "still relevant!"}
    )
    # Backdate the execution's comment far outside SEND_DM's 7-day window.
    from datetime import timedelta

    execution.comment_created_at = datetime.now(timezone.utc) - timedelta(days=30)
    await db_session.flush()

    graph_client = FakeInstagramGraphClient()
    executor = PublicReplyExecutor(graph_client=graph_client, guard=_guard(db_session))

    await executor.execute(WorkflowContext(execution=execution), step)

    assert len(graph_client.public_replies) == 1
