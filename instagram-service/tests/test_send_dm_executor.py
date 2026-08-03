"""Tests for `SendDMExecutor`, using a *real* `DeliveryManager` (with
`FakeInstagramGraphClient` — no real Meta credentials in this environment)
rather than a mock, to actually prove the integration works, not just that
a method was called. See `test_delivery_manager.py` for the equivalent
legacy-path coverage of the same shared `send_dm_now` core.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import Settings
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.services.delivery_manager import DeliveryManager
from app.services.eligibility_checker import EligibilityChecker
from app.services.exceptions import AccountUnavailable, DeliveryIneligible, MetaRateLimited
from app.services.executors.send_dm_executor import SendDMExecutor
from app.services.workflow_context import WorkflowContext
from sendlo_shared.cache import WatermarkCacheEntry, WatermarkConfig
from sendlo_shared.exceptions import ExternalServiceException

from tests.fake_event_publisher import FakeEventPublisher
from tests.fake_graph_client import FakeInstagramGraphClient

pytestmark = pytest.mark.asyncio


class StubRateLimiter:
    def __init__(self, *, limited: bool = False) -> None:
        self.limited = limited

    async def is_rate_limited(self, *, instagram_account_id, user_id) -> bool:
        return self.limited


class _NoWatermarkRedisStub:
    """This file is about `SendDMExecutor`'s own behavior, not watermarking
    (see `test_delivery_manager_watermark.py` for that) — stubs out the
    Redis dependency `_apply_watermark` reads, same reasoning as
    `StubRateLimiter` above stubbing out real rate-limiting Redis calls,
    so every test here keeps its exact message-content assertions
    unaffected by the free-tier-default-enabled fallback."""

    async def get_json(self, key: str):
        return WatermarkCacheEntry(subscription_active=True, watermark=WatermarkConfig(enabled=False)).model_dump()


def _settings(**overrides) -> Settings:
    defaults = dict(DELIVERY_MAX_ATTEMPTS=3)
    defaults.update(overrides)
    return Settings(**defaults)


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
    comment_created_at=None,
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
        comment_created_at=comment_created_at or datetime.now(timezone.utc),
        matched_keyword=matched_keyword,
        commenter_username=commenter_username,
        comment_text=comment_text,
    )
    steps = await repo.create_steps(
        workflow_execution_id=execution.id, steps=[{"step_order": 0, "step_type": "SEND_DM", "config": config}]
    )
    return execution, steps[0]


def _manager(db_session, *, graph_client, rate_limiter) -> DeliveryManager:
    return DeliveryManager(
        settings=_settings(),
        delivery_repo=MessageDeliveryRepository(db_session),  # unused by send_dm_now, kept for a real DeliveryManager
        account_repo=InstagramAccountRepository(db_session),
        eligibility_checker=EligibilityChecker(messaging_window_hours=24),
        rate_limiter=rate_limiter,
        graph_client=graph_client,
        event_publisher=FakeEventPublisher(),
        redis_client=_NoWatermarkRedisStub(),
    )


async def test_sends_plain_text_template_verbatim(db_session):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(
        db_session, account=account, config={"message_template": "Hi there!"}
    )
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False))
    executor = SendDMExecutor(delivery_manager=manager)

    await executor.execute(WorkflowContext(execution=execution), step)

    assert len(graph_client.sent_dms) == 1
    assert graph_client.sent_dms[0]["comment_id"] == execution.comment_id
    assert graph_client.sent_dms[0]["message"] == "Hi there!"


async def test_renders_supported_variables(db_session):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(
        db_session,
        account=account,
        config={
            "message_template": "Hi {{username}}, you said {{comment}} about {{keyword}}. Link: {{link}}",
            "link": "https://sendlo.app/guide",
        },
        matched_keyword="guide",
        commenter_username="a_real_fan",
        comment_text="send me the guide",
    )
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False))
    executor = SendDMExecutor(delivery_manager=manager)

    await executor.execute(WorkflowContext(execution=execution), step)

    assert graph_client.sent_dms[0]["message"] == (
        "Hi a_real_fan, you said send me the guide about guide. Link: https://sendlo.app/guide"
    )


async def test_unsupported_variable_is_left_literal(db_session):
    """Instagram-owned variables (creator_name, media_caption) aren't
    resolvable yet — a template using one shouldn't crash, it should just
    leave the token untouched (see TemplateRenderer's own docstring).
    """
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(
        db_session, account=account, config={"message_template": "Thanks! - {{creator_name}}"}
    )
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False))
    executor = SendDMExecutor(delivery_manager=manager)

    await executor.execute(WorkflowContext(execution=execution), step)

    assert graph_client.sent_dms[0]["message"] == "Thanks! - {{creator_name}}"


async def test_missing_message_template_in_config_raises(db_session):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(db_session, account=account, config={})
    manager = _manager(
        db_session, graph_client=FakeInstagramGraphClient(), rate_limiter=StubRateLimiter(limited=False)
    )
    executor = SendDMExecutor(delivery_manager=manager)

    with pytest.raises(ValueError, match="message_template"):
        await executor.execute(WorkflowContext(execution=execution), step)


async def test_ineligible_comment_raises_and_does_not_send(db_session):
    account = await _make_account(db_session)
    old_comment = datetime.now(timezone.utc) - timedelta(hours=48)
    execution, step = await _make_execution_with_step(
        db_session, account=account, config={"message_template": "hi"}, comment_created_at=old_comment
    )
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False))
    executor = SendDMExecutor(delivery_manager=manager)

    with pytest.raises(DeliveryIneligible):
        await executor.execute(WorkflowContext(execution=execution), step)

    assert graph_client.sent_dms == []


async def test_disconnected_account_raises_and_does_not_send(db_session):
    account = await _make_account(db_session, connected=False)
    execution, step = await _make_execution_with_step(
        db_session, account=account, config={"message_template": "hi"}
    )
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False))
    executor = SendDMExecutor(delivery_manager=manager)

    with pytest.raises(AccountUnavailable):
        await executor.execute(WorkflowContext(execution=execution), step)

    assert graph_client.sent_dms == []


async def test_rate_limited_raises_and_does_not_send(db_session):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(
        db_session, account=account, config={"message_template": "hi"}
    )
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=True))
    executor = SendDMExecutor(delivery_manager=manager)

    with pytest.raises(MetaRateLimited):
        await executor.execute(WorkflowContext(execution=execution), step)

    assert graph_client.sent_dms == []


async def test_graph_client_failure_propagates(db_session):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(
        db_session, account=account, config={"message_template": "hi"}
    )
    graph_client = FakeInstagramGraphClient()
    graph_client.raise_on_send = ExternalServiceException("Meta API 500")
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False))
    executor = SendDMExecutor(delivery_manager=manager)

    with pytest.raises(ExternalServiceException):
        await executor.execute(WorkflowContext(execution=execution), step)


# ----------------------------------------------------------------------
# Transport selection: Private Reply vs Send API (conversation_open)
# ----------------------------------------------------------------------


async def test_uses_private_reply_when_conversation_not_open(db_session):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(
        db_session, account=account, config={"message_template": "hi"}
    )
    assert execution.conversation_open is False
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False))
    executor = SendDMExecutor(delivery_manager=manager)

    await executor.execute(WorkflowContext(execution=execution), step)

    assert len(graph_client.sent_dms) == 1
    assert graph_client.sent_messages == []


async def test_uses_send_api_when_conversation_is_open(db_session):
    """Discovered via a live test: Meta rejects a second Private Reply
    against the same comment_id once a real conversation has opened (e.g.
    after WAIT_FOR_MESSAGE resumes) — this SEND_DM must use the regular
    Send API instead, keyed on `recipient_id`, not `comment_id`.
    """
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(
        db_session, account=account, config={"message_template": "Welcome back!"}
    )
    execution.conversation_open = True
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False))
    executor = SendDMExecutor(delivery_manager=manager)

    await executor.execute(WorkflowContext(execution=execution), step)

    assert graph_client.sent_dms == []  # Private Reply never called
    assert len(graph_client.sent_messages) == 1
    assert graph_client.sent_messages[0]["recipient_id"] == execution.recipient_id
    assert graph_client.sent_messages[0]["message"] == "Welcome back!"


async def test_send_api_path_does_not_check_comment_eligibility(db_session):
    """The Send-API branch must not raise DeliveryIneligible for an old
    comment — that window applies to Private Reply, not an already-open
    conversation (see DeliveryManager.send_message_now's docstring).
    """
    account = await _make_account(db_session)
    old_comment = datetime.now(timezone.utc) - timedelta(hours=48)
    execution, step = await _make_execution_with_step(
        db_session, account=account, config={"message_template": "hi"}, comment_created_at=old_comment
    )
    execution.conversation_open = True
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False))
    executor = SendDMExecutor(delivery_manager=manager)

    await executor.execute(WorkflowContext(execution=execution), step)  # must not raise

    assert len(graph_client.sent_messages) == 1


# ----------------------------------------------------------------------
# Buttons — a generic capability, confirmed live on both transports
# ----------------------------------------------------------------------


async def test_buttons_pass_through_on_private_reply(db_session):
    account = await _make_account(db_session)
    buttons = [{"type": "postback", "title": "I've Followed You", "payload": "confirm_follow"}]
    execution, step = await _make_execution_with_step(
        db_session,
        account=account,
        config={"message_template": "Follow us!", "buttons": buttons},
    )
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False))
    executor = SendDMExecutor(delivery_manager=manager)

    await executor.execute(WorkflowContext(execution=execution), step)

    assert len(graph_client.sent_dms) == 1
    assert graph_client.sent_dms[0]["buttons"] == buttons


async def test_buttons_pass_through_on_send_api(db_session):
    account = await _make_account(db_session)
    buttons = [{"type": "web_url", "title": "Visit Website", "url": "https://sendlo.app"}]
    execution, step = await _make_execution_with_step(
        db_session,
        account=account,
        config={"message_template": "Check this out!", "buttons": buttons},
    )
    execution.conversation_open = True
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False))
    executor = SendDMExecutor(delivery_manager=manager)

    await executor.execute(WorkflowContext(execution=execution), step)

    assert len(graph_client.sent_messages) == 1
    assert graph_client.sent_messages[0]["buttons"] == buttons


async def test_no_buttons_config_sends_none(db_session):
    """No `buttons` key at all (today's existing config shape, unchanged)
    must still pass `buttons=None` through, not an empty list or omit the
    kwarg entirely.
    """
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(
        db_session, account=account, config={"message_template": "hi"}
    )
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False))
    executor = SendDMExecutor(delivery_manager=manager)

    await executor.execute(WorkflowContext(execution=execution), step)

    assert graph_client.sent_dms[0]["buttons"] is None


async def test_more_than_three_buttons_raises(db_session):
    account = await _make_account(db_session)
    buttons = [{"type": "postback", "title": f"Option {i}", "payload": f"opt_{i}"} for i in range(4)]
    execution, step = await _make_execution_with_step(
        db_session, account=account, config={"message_template": "Pick one", "buttons": buttons}
    )
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False))
    executor = SendDMExecutor(delivery_manager=manager)

    with pytest.raises(ValueError, match="at most 3"):
        await executor.execute(WorkflowContext(execution=execution), step)

    assert graph_client.sent_dms == []


async def test_unsupported_button_type_raises(db_session):
    account = await _make_account(db_session)
    buttons = [{"type": "phone_number", "title": "Call Us", "payload": "+15551234567"}]
    execution, step = await _make_execution_with_step(
        db_session, account=account, config={"message_template": "Call us!", "buttons": buttons}
    )
    graph_client = FakeInstagramGraphClient()
    manager = _manager(db_session, graph_client=graph_client, rate_limiter=StubRateLimiter(limited=False))
    executor = SendDMExecutor(delivery_manager=manager)

    with pytest.raises(ValueError, match="unsupported button type"):
        await executor.execute(WorkflowContext(execution=execution), step)

    assert graph_client.sent_dms == []
