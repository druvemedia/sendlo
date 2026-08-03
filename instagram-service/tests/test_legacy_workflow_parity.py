"""Milestone M1.5's acceptance gate before any Phase M2 cutover: for a
representative `message_template` using every variable the migration
script now treats as safe to migrate (username/keyword/comment/link), the
workflow path's rendered+sent message must be byte-for-byte identical to
what the legacy path renders for the same underlying match data.

Both paths render through the exact same shared `TemplateRenderer`
(automation-service's `AutomationService.process_comment_event` and this
service's `SendDMExecutor` both import it from `sendlo_shared.templates`)
— so what this test actually proves is that `VariableResolver` builds an
equivalent variables dict from `WorkflowExecution`/step data as
automation-service builds from `CommentReceivedEvent`/`Automation`, not
merely that the renderer itself happens to be shared code.
"""

import uuid
from datetime import datetime, timezone

import pytest

from app.core.config import Settings
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.services.delivery_manager import DeliveryManager
from app.services.eligibility_checker import EligibilityChecker
from app.services.executors.send_dm_executor import SendDMExecutor
from app.services.workflow_context import WorkflowContext
from sendlo_shared.cache import WatermarkCacheEntry, WatermarkConfig
from sendlo_shared.templates import TemplateRenderer

from tests.fake_event_publisher import FakeEventPublisher
from tests.fake_graph_client import FakeInstagramGraphClient

pytestmark = pytest.mark.asyncio

_MESSAGE_TEMPLATE = (
    "Hi {{username}}, thanks for saying {{comment}} about {{keyword}}! Here's your link: {{link}}"
)


class _StubRateLimiter:
    async def is_rate_limited(self, *, instagram_account_id, user_id) -> bool:
        return False


class _NoWatermarkRedisStub:
    """This test is about template-rendering parity, not watermarking —
    stubs out the Redis dependency `_apply_watermark` reads so the
    byte-for-byte content comparison isn't affected by the free-tier-
    default-enabled fallback (see `test_send_dm_executor.py`'s identical
    stub for the same reasoning)."""

    async def get_json(self, key: str):
        return WatermarkCacheEntry(subscription_active=True, watermark=WatermarkConfig(enabled=False)).model_dump()


async def test_workflow_path_renders_identically_to_legacy_path(db_session):
    # The exact same underlying match data both paths would see for one comment.
    commenter_username = "a_real_fan"
    comment_text = "send me the guide please"
    matched_keyword = "guide"
    link = "https://sendlo.app/guide"

    # --- Legacy path's expected output. This mirrors
    # AutomationService.process_comment_event's variables dict exactly
    # (username/comment/keyword/link from CommentReceivedEvent + Automation),
    # rendered through the same shared TemplateRenderer used below.
    legacy_message = TemplateRenderer().render(
        _MESSAGE_TEMPLATE,
        {
            "username": commenter_username,
            "comment": comment_text,
            "keyword": matched_keyword,
            "link": link,
        },
    )

    # --- Workflow path: a real WorkflowExecution + WorkflowExecutionStep,
    # run through the real SendDMExecutor (real DeliveryManager, faked Meta).
    account_repo = InstagramAccountRepository(db_session)
    account = await account_repo.upsert_by_instagram_user_id(
        user_id=uuid.uuid4(), instagram_user_id=f"ig-{uuid.uuid4().hex[:8]}", access_token="fake-ig-token"
    )

    execution_repo = WorkflowExecutionRepository(db_session)
    execution = await execution_repo.create_if_not_duplicate(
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
    steps = await execution_repo.create_steps(
        workflow_execution_id=execution.id,
        steps=[
            {
                "step_order": 0,
                "step_type": "SEND_DM",
                "config": {"message_template": _MESSAGE_TEMPLATE, "link": link},
            }
        ],
    )

    graph_client = FakeInstagramGraphClient()
    delivery_manager = DeliveryManager(
        settings=Settings(DELIVERY_MAX_ATTEMPTS=3),
        delivery_repo=MessageDeliveryRepository(db_session),
        account_repo=account_repo,
        eligibility_checker=EligibilityChecker(messaging_window_hours=24),
        rate_limiter=_StubRateLimiter(),
        graph_client=graph_client,
        event_publisher=FakeEventPublisher(),
        redis_client=_NoWatermarkRedisStub(),
    )
    executor = SendDMExecutor(delivery_manager=delivery_manager)

    await executor.execute(WorkflowContext(execution=execution), steps[0])

    workflow_message = graph_client.sent_dms[0]["message"]

    assert workflow_message == legacy_message
    assert workflow_message == (
        "Hi a_real_fan, thanks for saying send me the guide please about guide! "
        "Here's your link: https://sendlo.app/guide"
    )
