"""Tests for `HideCommentExecutor`, using a real `MetaCallGuard` (with
`FakeInstagramGraphClient`) rather than a mock, same reasoning as
`test_send_dm_executor.py`/`test_public_reply_executor.py`.
"""

import uuid
from datetime import datetime, timezone

import pytest

from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.services.exceptions import AccountUnavailable, MetaRateLimited
from app.services.executors.hide_comment_executor import HideCommentExecutor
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


async def _make_execution_with_step(db_session, *, account, config: dict | None = None):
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
    )
    steps = await repo.create_steps(
        workflow_execution_id=execution.id,
        steps=[{"step_order": 0, "step_type": "HIDE_COMMENT", "config": config or {}}],
    )
    return execution, steps[0]


def _guard(db_session, *, limited: bool = False) -> MetaCallGuard:
    return MetaCallGuard(
        account_repo=InstagramAccountRepository(db_session), rate_limiter=_StubRateLimiter(limited=limited)
    )


async def test_hides_the_triggering_comment(db_session):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(db_session, account=account)
    graph_client = FakeInstagramGraphClient()
    executor = HideCommentExecutor(graph_client=graph_client, guard=_guard(db_session))

    await executor.execute(WorkflowContext(execution=execution), step)

    assert len(graph_client.hidden_comments) == 1
    assert graph_client.hidden_comments[0]["comment_id"] == execution.comment_id


async def test_requires_no_config_at_all(db_session):
    """Unlike SEND_DM/PUBLIC_REPLY, an empty config is completely valid —
    there's no message to have forgotten.
    """
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(db_session, account=account, config={})
    graph_client = FakeInstagramGraphClient()
    executor = HideCommentExecutor(graph_client=graph_client, guard=_guard(db_session))

    await executor.execute(WorkflowContext(execution=execution), step)  # must not raise

    assert len(graph_client.hidden_comments) == 1


async def test_disconnected_account_raises_and_does_not_hide(db_session):
    account = await _make_account(db_session, connected=False)
    execution, step = await _make_execution_with_step(db_session, account=account)
    graph_client = FakeInstagramGraphClient()
    executor = HideCommentExecutor(graph_client=graph_client, guard=_guard(db_session))

    with pytest.raises(AccountUnavailable):
        await executor.execute(WorkflowContext(execution=execution), step)

    assert graph_client.hidden_comments == []


async def test_rate_limited_raises_and_does_not_hide(db_session):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(db_session, account=account)
    graph_client = FakeInstagramGraphClient()
    executor = HideCommentExecutor(graph_client=graph_client, guard=_guard(db_session, limited=True))

    with pytest.raises(MetaRateLimited):
        await executor.execute(WorkflowContext(execution=execution), step)

    assert graph_client.hidden_comments == []


async def test_graph_client_failure_propagates(db_session):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(db_session, account=account)
    graph_client = FakeInstagramGraphClient()
    graph_client.raise_on_hide = ExternalServiceException("Meta API 500")
    executor = HideCommentExecutor(graph_client=graph_client, guard=_guard(db_session))

    with pytest.raises(ExternalServiceException):
        await executor.execute(WorkflowContext(execution=execution), step)
