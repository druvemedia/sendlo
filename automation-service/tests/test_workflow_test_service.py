"""Tests for `WorkflowTestService.simulate` — real Postgres (via
`db_session`), real `AutomationMatcher`/`TemplateRenderer`, no Redis (no
cooldown/trigger checks — simulation must never touch that shared state),
no RabbitMQ (nothing is published).
"""

import uuid

import pytest

from app.models.enums import MatchType
from app.repositories.automation_repository import AutomationRepository
from app.repositories.workflow_repository import WorkflowRepository
from app.services.matcher import AutomationMatcher
from app.services.workflow_test_service import WorkflowTestService
from sendlo_shared.validators import normalize_keyword

pytestmark = pytest.mark.asyncio


def _make_service(db_session) -> WorkflowTestService:
    repo = AutomationRepository(db_session)
    return WorkflowTestService(matcher=AutomationMatcher(repo), workflow_repo=WorkflowRepository(db_session))


async def _publish(db_session, *, automation_id: uuid.UUID, steps: list[dict], version: int = 1):
    """Links a `Workflow` to its `Automation` the same way
    `WorkflowService.publish_workflow` does — `WorkflowTestService` only
    ever looks at an automation via `automation.workflow_id`, so a test
    that creates a `Workflow` row directly (bypassing that service) must
    still wire this up, or the simulation sees "no published workflow".
    """
    workflow_repo = WorkflowRepository(db_session)
    workflow = await workflow_repo.create(automation_id=automation_id, version=version)
    await workflow_repo.create_steps(workflow_id=workflow.id, steps=steps)

    automation_repo = AutomationRepository(db_session)
    automation = await automation_repo.get_by_id(automation_id)
    automation.workflow_id = workflow.id
    automation.workflow_version = version
    await db_session.flush()
    return workflow


async def _make_automation(db_session, *, keyword: str = "guide") -> tuple[uuid.UUID, uuid.UUID]:
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    automation = await repo.create(
        user_id=uuid.uuid4(),
        instagram_account_id=account_id,
        keyword=keyword,
        normalized_keyword=normalize_keyword(keyword),
        message_template="legacy",
        match_type=MatchType.CONTAINS,
    )
    return automation.id, account_id


async def test_no_match_returns_matched_false(db_session):
    service = _make_service(db_session)

    result = await service.simulate(
        instagram_account_id=uuid.uuid4(), comment_text="nothing relevant here"
    )

    assert result == {"matched": False, "automation_id": None, "workflow_id": None, "steps": []}


async def test_match_with_no_published_workflow(db_session):
    automation_id, account_id = await _make_automation(db_session, keyword="guide")

    service = _make_service(db_session)
    result = await service.simulate(instagram_account_id=account_id, comment_text="send guide")

    assert result["matched"] is True
    assert result["automation_id"] == str(automation_id)
    assert result["workflow_id"] is None
    assert result["steps"] == []


async def test_match_with_workflow_renders_steps(db_session):
    automation_id, account_id = await _make_automation(db_session, keyword="guide")
    workflow = await _publish(
        db_session,
        automation_id=automation_id,
        steps=[
            {
                "step_order": 0,
                "step_type": "PUBLIC_REPLY",
                "config": {"message_template": "Thanks {{username}}!"},
            },
            {
                "step_order": 1,
                "step_type": "WAIT_FOR_MESSAGE",
                "config": {"timeout_hours": 24, "interaction_types": ["MESSAGE", "POSTBACK"]},
            },
            {
                "step_order": 2,
                "step_type": "SEND_DM",
                "config": {
                    "message_template": "Here's your {{keyword}}: {{link}}",
                    "link": "https://sendlo.app/guide",
                    "buttons": [{"type": "postback", "title": "Got it", "payload": "ack"}],
                },
            },
            {"step_order": 3, "step_type": "HIDE_COMMENT", "config": {}},
        ],
    )

    service = _make_service(db_session)
    result = await service.simulate(
        instagram_account_id=account_id, comment_text="send guide", commenter_username="a_real_fan"
    )

    assert result["matched"] is True
    assert result["automation_id"] == str(automation_id)
    assert result["workflow_id"] == str(workflow.id)
    assert result["workflow_version"] == 1
    steps = result["steps"]
    assert len(steps) == 4

    assert steps[0]["step_type"] == "PUBLIC_REPLY"
    assert steps[0]["rendered_message"] == "Thanks a_real_fan!"

    assert steps[1]["step_type"] == "WAIT_FOR_MESSAGE"
    assert steps[1]["timeout_hours"] == 24
    assert steps[1]["interaction_types"] == ["MESSAGE", "POSTBACK"]

    assert steps[2]["step_type"] == "SEND_DM"
    assert steps[2]["rendered_message"] == "Here's your guide: https://sendlo.app/guide"
    assert steps[2]["buttons"] == [{"type": "postback", "title": "Got it", "payload": "ack"}]

    assert steps[3]["step_type"] == "HIDE_COMMENT"
    assert "note" in steps[3]


async def test_inactive_steps_are_excluded_from_simulation(db_session):
    automation_id, account_id = await _make_automation(db_session, keyword="guide")
    await _publish(
        db_session,
        automation_id=automation_id,
        steps=[
            {"step_order": 0, "step_type": "SEND_DM", "config": {"message_template": "hi"}, "is_active": False},
            {"step_order": 1, "step_type": "SEND_DM", "config": {"message_template": "the real one"}},
        ],
    )

    service = _make_service(db_session)
    result = await service.simulate(instagram_account_id=account_id, comment_text="send guide")

    assert len(result["steps"]) == 1
    assert result["steps"][0]["rendered_message"] == "the real one"


async def test_unknown_template_variable_is_left_literal(db_session):
    automation_id, account_id = await _make_automation(db_session, keyword="guide")
    await _publish(
        db_session,
        automation_id=automation_id,
        steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {"message_template": "Hi {{creator_name}}"}}],
    )

    service = _make_service(db_session)
    result = await service.simulate(instagram_account_id=account_id, comment_text="send guide")

    assert result["steps"][0]["rendered_message"] == "Hi {{creator_name}}"
