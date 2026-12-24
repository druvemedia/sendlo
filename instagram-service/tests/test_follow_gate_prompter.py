"""Tests for `FollowGatePrompter` — button shape (including the
null-username fallback), template rendering (`{{creator_username}}` in
addition to the usual username/keyword/comment/link set), and quota
gating, run against a real `DeliveryManager`/`FakeInstagramGraphClient`
(no real Meta credentials in this environment), same pattern as
`test_send_dm_executor.py`.
"""

import json
import uuid
from datetime import datetime, timezone

import httpx
import pytest
import respx

from app.core.config import Settings
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.services.delivery_manager import DeliveryManager
from app.services.eligibility_checker import EligibilityChecker
from app.services.follow_gate_prompter import (
    DEFAULT_CONFIRM_BUTTON_TEXT,
    DEFAULT_IM_FOLLOWING_BUTTON_TEXT,
    DEFAULT_VISIT_PROFILE_BUTTON_TEXT,
    FOLLOW_GATE_CONFIRM_PAYLOAD,
    FOLLOW_GATE_VERIFY_PAYLOAD,
    FollowGatePrompter,
)
from app.services.follow_verification import FollowCheckResult
from app.services.graph_client import InstagramGraphClient
from app.services.workflow_engine import WorkflowEngine

from sendlo_shared.cache import WatermarkCacheEntry, WatermarkConfig
from sendlo_shared.enums import FollowCheckStatus
from tests.fake_event_publisher import FakeEventPublisher
from tests.fake_graph_client import FakeInstagramGraphClient

pytestmark = pytest.mark.asyncio


class _StubRateLimiter:
    async def is_rate_limited(self, *, instagram_account_id, user_id) -> bool:
        return False


class _NoWatermarkRedisStub:
    async def get_json(self, key: str):
        return WatermarkCacheEntry(subscription_active=True, watermark=WatermarkConfig(enabled=False)).model_dump()


def _settings(**overrides) -> Settings:
    defaults = dict(DELIVERY_MAX_ATTEMPTS=3)
    defaults.update(overrides)
    return Settings(**defaults)


async def _make_account(db_session, *, username: str | None = "a_creator"):
    repo = InstagramAccountRepository(db_session)
    account = await repo.upsert_by_instagram_user_id(
        user_id=uuid.uuid4(), instagram_user_id=f"ig-{uuid.uuid4().hex[:8]}", access_token="fake-ig-token"
    )
    account.username = username
    await repo.save(account)
    return account


async def _make_execution_with_step(db_session, *, account, config: dict):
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
        steps=[{"step_order": 0, "step_type": "FOLLOW_GATE", "config": config}],
    )
    return execution, steps[0]


def _prompter(db_session, *, graph_client, redis_client=None) -> FollowGatePrompter:
    manager = DeliveryManager(
        settings=_settings(),
        delivery_repo=MessageDeliveryRepository(db_session),
        account_repo=InstagramAccountRepository(db_session),
        eligibility_checker=EligibilityChecker(messaging_window_hours=24),
        rate_limiter=_StubRateLimiter(),
        graph_client=graph_client,
        event_publisher=FakeEventPublisher(),
        redis_client=_NoWatermarkRedisStub(),
    )
    return FollowGatePrompter(
        delivery_manager=manager, account_repo=InstagramAccountRepository(db_session), redis_client=redis_client
    )


_CONFIG = {
    "confirm_message_template": "Click below to get access!",
    "prompt_message_template": "Please follow @{{creator_username}} then tap the button!",
    "retry_message_template": "Still not following @{{creator_username}} - please follow and try again.",
    "unavailable_message_template": "We couldn't verify your follow right now. Please try again in a moment.",
}


async def test_send_confirm_sends_the_confirm_message_with_a_single_confirm_button(db_session):
    account = await _make_account(db_session, username="a_creator")
    execution, step = await _make_execution_with_step(db_session, account=account, config=_CONFIG)
    graph_client = FakeInstagramGraphClient()

    await _prompter(db_session, graph_client=graph_client).send_confirm(execution, step)

    assert len(graph_client.sent_dms) == 1
    assert graph_client.sent_dms[0]["message"] == "Click below to get access!"
    assert graph_client.sent_dms[0]["buttons"] == [
        {"type": "postback", "title": DEFAULT_CONFIRM_BUTTON_TEXT, "payload": FOLLOW_GATE_CONFIRM_PAYLOAD}
    ]


async def test_send_confirm_uses_default_button_text_when_not_configured(db_session):
    """`confirm_button_text` absent from config -> falls back to the fixed
    default, same as the assertion above but pinned explicitly against the
    "Confirm" literal rather than just the imported constant, so a future
    accidental default change is caught here too."""
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(db_session, account=account, config=_CONFIG)
    graph_client = FakeInstagramGraphClient()

    await _prompter(db_session, graph_client=graph_client).send_confirm(execution, step)

    assert graph_client.sent_dms[0]["buttons"][0]["title"] == "Confirm"


async def test_send_confirm_uses_a_creator_configured_custom_button_text(db_session):
    """The button label is fully creator-customizable — the message body
    (`confirm_message_template`) and the button label (`confirm_button_text`)
    are separate fields, never one encoded inside the other."""
    account = await _make_account(db_session)
    config = {**_CONFIG, "confirm_button_text": "Get Access"}
    execution, step = await _make_execution_with_step(db_session, account=account, config=config)
    graph_client = FakeInstagramGraphClient()

    await _prompter(db_session, graph_client=graph_client).send_confirm(execution, step)

    assert graph_client.sent_dms[0]["message"] == "Click below to get access!"  # message unaffected
    assert graph_client.sent_dms[0]["buttons"] == [
        {"type": "postback", "title": "Get Access", "payload": FOLLOW_GATE_CONFIRM_PAYLOAD}
    ]  # payload (the execution identity) is unaffected by the custom label


@pytest.mark.asyncio
@respx.mock
async def test_send_confirm_end_to_end_sends_a_real_interactive_button_template_not_plain_text(db_session):
    """Full chain, no test double above the real payload-construction code:
    `FollowGatePrompter.send_confirm` -> `DeliveryManager` -> the REAL
    `InstagramGraphClient` (mocked only at the HTTP transport, via `respx`,
    not swapped for `FakeInstagramGraphClient`) -> the actual JSON body
    Meta's `/messages` endpoint receives. Proves, at the wire level, that
    the Confirm message is a genuine Button Template attachment, never
    `{"text": ...}` plain text - the exact thing a test built only against
    `FakeInstagramGraphClient` (which stands in ABOVE `_build_message_body`)
    could never actually prove."""
    account = await _make_account(db_session, username="a_creator")
    execution, step = await _make_execution_with_step(db_session, account=account, config=_CONFIG)
    settings = Settings()
    real_graph_client = InstagramGraphClient(settings)
    respx.post(f"{settings.meta_graph_api_base_url}/{account.instagram_user_id}/messages").mock(
        return_value=httpx.Response(200, json={"message_id": "mid.real-confirm"})
    )

    await _prompter(db_session, graph_client=real_graph_client).send_confirm(execution, step)
    await real_graph_client.close()

    request = respx.calls.last.request
    body = json.loads(request.content)
    assert "text" not in body["message"]  # never plain text
    assert body["message"] == {
        "attachment": {
            "type": "template",
            "payload": {
                "template_type": "button",
                "text": "Click below to get access!",
                "buttons": [
                    {"type": "postback", "title": DEFAULT_CONFIRM_BUTTON_TEXT, "payload": FOLLOW_GATE_CONFIRM_PAYLOAD}
                ],
            },
        }
    }


async def test_send_prompt_renders_creator_username_and_includes_both_buttons(db_session):
    account = await _make_account(db_session, username="a_creator")
    execution, step = await _make_execution_with_step(db_session, account=account, config=_CONFIG)
    graph_client = FakeInstagramGraphClient()

    await _prompter(db_session, graph_client=graph_client).send_prompt(execution, step)

    assert len(graph_client.sent_dms) == 1
    assert graph_client.sent_dms[0]["message"] == "Please follow @a_creator then tap the button!"
    buttons = graph_client.sent_dms[0]["buttons"]
    assert buttons == [
        {"type": "web_url", "title": DEFAULT_VISIT_PROFILE_BUTTON_TEXT, "url": "https://instagram.com/a_creator"},
        {"type": "postback", "title": DEFAULT_IM_FOLLOWING_BUTTON_TEXT, "payload": FOLLOW_GATE_VERIFY_PAYLOAD},
    ]


async def test_send_prompt_omits_visit_profile_button_when_username_is_missing(db_session):
    account = await _make_account(db_session, username=None)
    execution, step = await _make_execution_with_step(db_session, account=account, config=_CONFIG)
    graph_client = FakeInstagramGraphClient()

    await _prompter(db_session, graph_client=graph_client).send_prompt(execution, step)

    buttons = graph_client.sent_dms[0]["buttons"]
    assert buttons == [
        {"type": "postback", "title": DEFAULT_IM_FOLLOWING_BUTTON_TEXT, "payload": FOLLOW_GATE_VERIFY_PAYLOAD}
    ]


async def test_send_retry_uses_the_retry_template_and_still_includes_buttons(db_session):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(db_session, account=account, config=_CONFIG)
    graph_client = FakeInstagramGraphClient()

    await _prompter(db_session, graph_client=graph_client).send_retry(execution, step)

    assert graph_client.sent_dms[0]["message"] == "Still not following @a_creator - please follow and try again."
    assert len(graph_client.sent_dms[0]["buttons"]) == 2


async def test_send_unavailable_sends_no_buttons(db_session):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(db_session, account=account, config=_CONFIG)
    graph_client = FakeInstagramGraphClient()

    await _prompter(db_session, graph_client=graph_client).send_unavailable(execution, step)

    assert graph_client.sent_dms[0]["buttons"] is None


async def test_send_prompt_uses_send_api_when_conversation_is_open(db_session):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(db_session, account=account, config=_CONFIG)
    execution.conversation_open = True
    graph_client = FakeInstagramGraphClient()

    await _prompter(db_session, graph_client=graph_client).send_prompt(execution, step)

    assert graph_client.sent_dms == []
    assert len(graph_client.sent_messages) == 1


class _FakeFollowVerificationService:
    def __init__(self, *, results: list | None = None, default_status=FollowCheckStatus.FOLLOWING) -> None:
        self.calls: list = []
        self._results = list(results) if results is not None else None
        self._default_status = default_status

    async def check(self, *, instagram_account_id, recipient_id):
        self.calls.append((instagram_account_id, recipient_id))
        status = self._results.pop(0) if self._results else self._default_status
        return FollowCheckResult(status=status, checked_at=datetime.now(timezone.utc))


def _engine(db_session, *, prompter: FollowGatePrompter, verification) -> WorkflowEngine:
    return WorkflowEngine(
        execution_repo=WorkflowExecutionRepository(db_session),
        registry={},
        event_publisher=FakeEventPublisher(),
        follow_verification=verification,
        follow_gate_prompter=prompter,
        follow_gate_rate_limiter=None,
        follow_gate_default_max_retries=5,
        follow_gate_default_timeout_hours=24,
    )


async def test_engine_plus_real_prompter_never_sends_a_second_private_reply_to_the_same_comment(db_session):
    """The regression this whole file exists to prove end-to-end: the
    Confirm tap resuming a not-yet-following FOLLOW_GATE step must NOT
    result in a second Private Reply against the same `comment_id`
    `send_confirm` already used - `WorkflowEngine.resume_follow_gate` must
    open the conversation BEFORE calling `FollowGatePrompter.send_prompt`,
    so the real `FollowGatePrompter._send()` routes through the Send API
    (`sent_messages`), never Private Reply (`sent_dms`), for that second
    message. Uses the REAL `FollowGatePrompter`/`DeliveryManager` (not a
    fake), so this actually exercises the `conversation_open` branch that
    caused the real production `OAuthException code 1` failure.
    """
    account = await _make_account(db_session, username="a_creator")
    execution, step = await _make_execution_with_step(db_session, account=account, config=_CONFIG)
    graph_client = FakeInstagramGraphClient()
    prompter = _prompter(db_session, graph_client=graph_client)
    verification = _FakeFollowVerificationService(default_status=FollowCheckStatus.NOT_FOLLOWING)
    engine = _engine(db_session, prompter=prompter, verification=verification)

    await engine.advance(execution)  # FOLLOW_GATE reached -> send_confirm -> Private Reply #1

    assert len(graph_client.sent_dms) == 1  # the one legitimate Private Reply
    assert execution.conversation_open is False  # not yet - no real interaction has happened

    await engine.resume_follow_gate(
        execution, step, resolved_by={"interaction_type": "POSTBACK", "payload": "follow_gate_confirm", "title": "Confirm"}
    )  # Confirm tap, not following -> send_prompt

    assert execution.conversation_open is True  # opened by the tap itself, before send_prompt ran
    assert len(graph_client.sent_dms) == 1  # UNCHANGED - no second Private Reply against the same comment_id
    assert len(graph_client.sent_messages) == 1  # the follow-gate prompt went through the Send API instead
