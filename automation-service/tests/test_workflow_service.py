"""Tests for `WorkflowService` — versioning/archiving behavior and the
`WorkflowPublishedEvent` it publishes — against real Postgres, with a fake
`EventPublisher` (the wire protocol itself is covered by
`test_workflow_publish_e2e.py`).
"""

import uuid

import pytest

from app.repositories.automation_repository import AutomationRepository
from app.repositories.message_template_repository import MessageTemplateRepository
from app.repositories.workflow_repository import WorkflowRepository
from app.services.exceptions import AutomationNotFound, WorkflowNotFound
from app.services.message_template_service import MessageTemplateService
from app.services.workflow_service import WorkflowService
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.validators import normalize_keyword
from tests.fake_event_publisher import FakeEventPublisher

pytestmark = pytest.mark.asyncio


async def _make_automation(db_session, *, user_id: uuid.UUID | None = None) -> uuid.UUID:
    repo = AutomationRepository(db_session)
    automation = await repo.create(
        user_id=user_id or uuid.uuid4(),
        instagram_account_id=uuid.uuid4(),
        keyword="guide",
        normalized_keyword=normalize_keyword("guide"),
        message_template="hi",
    )
    return automation.id


def _make_service(db_session, publisher=None) -> tuple[WorkflowService, FakeEventPublisher]:
    fake_publisher = publisher or FakeEventPublisher()
    service = WorkflowService(
        workflow_repo=WorkflowRepository(db_session),
        automation_repo=AutomationRepository(db_session),
        template_service=MessageTemplateService(template_repo=MessageTemplateRepository(db_session)),
        event_publisher=fake_publisher,
    )
    return service, fake_publisher


_ONE_STEP = [{"step_order": 0, "step_type": "SEND_DM", "config": {"message_template": "hi"}}]


async def test_publish_creates_version_1_and_publishes_event(db_session):
    service, publisher = _make_service(db_session)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)

    workflow, steps = await service.publish_workflow(
        user_id=user_id, automation_id=automation_id, steps=_ONE_STEP
    )

    assert workflow.version == 1
    assert workflow.status == "ACTIVE"
    assert len(steps) == 1

    assert len(publisher.published) == 1
    event = publisher.published[0]
    assert event.event_name == "workflow.published"
    assert event.automation_id == str(automation_id)
    assert event.workflow_id == str(workflow.id)
    assert event.version == 1
    assert event.steps[0].step_type == "SEND_DM"


async def test_publish_repoints_automation_workflow_reference(db_session):
    service, _ = _make_service(db_session)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)

    workflow, _ = await service.publish_workflow(
        user_id=user_id, automation_id=automation_id, steps=_ONE_STEP
    )

    automation = await AutomationRepository(db_session).get_by_id(automation_id)
    assert automation.workflow_id == workflow.id
    assert automation.workflow_version == 1


async def test_publish_with_activate_false_does_not_repoint_automation(db_session):
    """Phase M1 of the migration: populate, don't switch."""
    service, publisher = _make_service(db_session)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)

    workflow, steps = await service.publish_workflow(
        user_id=user_id, automation_id=automation_id, steps=_ONE_STEP, activate=False
    )

    assert workflow.version == 1
    assert len(steps) == 1
    automation = await AutomationRepository(db_session).get_by_id(automation_id)
    assert automation.workflow_id is None
    assert automation.workflow_version is None
    # Still published -- instagram-service replicates it right away, ahead
    # of any future cutover, so the "not yet replicated" retry race never
    # applies to migrated automations.
    assert len(publisher.published) == 1
    assert publisher.published[0].event_name == "workflow.published"


async def test_second_publish_archives_first_and_increments_version(db_session):
    service, publisher = _make_service(db_session)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)

    v1, _ = await service.publish_workflow(user_id=user_id, automation_id=automation_id, steps=_ONE_STEP)
    v2, _ = await service.publish_workflow(user_id=user_id, automation_id=automation_id, steps=_ONE_STEP)

    assert v2.version == 2
    assert v1.id != v2.id  # a brand new row, not an in-place edit

    workflow_repo = WorkflowRepository(db_session)
    reloaded_v1 = await workflow_repo.get_by_id(v1.id)
    assert reloaded_v1.status == "ARCHIVED"  # historical row preserved, just archived
    assert await workflow_repo.get_active_for_automation(automation_id) == v2

    versions = await workflow_repo.list_versions_for_automation(automation_id)
    assert [v.version for v in versions] == [2, 1]

    assert len(publisher.published) == 2
    # Same steps content both times, but `version` is part of the hashed
    # payload, so even an unchanged step list still hashes differently.
    assert publisher.published[0].content_hash != publisher.published[1].content_hash
    assert publisher.published[0].workflow_id != publisher.published[1].workflow_id


async def test_publish_rejects_empty_steps(db_session):
    service, _ = _make_service(db_session)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)

    with pytest.raises(ValidationException):
        await service.publish_workflow(user_id=user_id, automation_id=automation_id, steps=[])


async def test_publish_rejects_duplicate_step_order(db_session):
    service, _ = _make_service(db_session)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)

    with pytest.raises(ValidationException):
        await service.publish_workflow(
            user_id=user_id,
            automation_id=automation_id,
            steps=[
                {"step_order": 0, "step_type": "SEND_DM", "config": {}},
                {"step_order": 0, "step_type": "SEND_DM", "config": {}},
            ],
        )


async def test_publish_rejects_other_users_automation(db_session):
    service, _ = _make_service(db_session)
    owner_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=owner_id)

    with pytest.raises(AutomationNotFound):
        await service.publish_workflow(
            user_id=uuid.uuid4(), automation_id=automation_id, steps=_ONE_STEP
        )


async def test_get_active_workflow_returns_current_version(db_session):
    service, _ = _make_service(db_session)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)
    published, _ = await service.publish_workflow(
        user_id=user_id, automation_id=automation_id, steps=_ONE_STEP
    )

    workflow, steps = await service.get_active_workflow(user_id=user_id, automation_id=automation_id)

    assert workflow.id == published.id
    assert len(steps) == 1


async def test_get_active_workflow_raises_when_never_published(db_session):
    service, _ = _make_service(db_session)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)

    with pytest.raises(WorkflowNotFound):
        await service.get_active_workflow(user_id=user_id, automation_id=automation_id)


# ----------------------------------------------------------------------
# Phase M2: cutover_to_existing_workflow
# ----------------------------------------------------------------------

async def test_cutover_repoints_automation_to_existing_active_workflow(db_session):
    """Simulates Phase M1 (activate=False) followed by Phase M2 cutover —
    no new Workflow row, no new event, just the repoint.
    """
    service, publisher = _make_service(db_session)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)
    workflow, _ = await service.publish_workflow(
        user_id=user_id, automation_id=automation_id, steps=_ONE_STEP, activate=False
    )
    publisher.published.clear()

    automation = await service.cutover_to_existing_workflow(automation_id=automation_id)

    assert automation.workflow_id == workflow.id
    assert automation.workflow_version == workflow.version
    assert publisher.published == []  # no new event -- nothing new was published


async def test_cutover_raises_when_automation_has_no_workflow(db_session):
    service, _ = _make_service(db_session)
    automation_id = await _make_automation(db_session)

    with pytest.raises(WorkflowNotFound):
        await service.cutover_to_existing_workflow(automation_id=automation_id)


async def test_cutover_raises_when_automation_does_not_exist(db_session):
    service, _ = _make_service(db_session)

    with pytest.raises(AutomationNotFound):
        await service.cutover_to_existing_workflow(automation_id=uuid.uuid4())


# ----------------------------------------------------------------------
# Template selection ("use existing template" vs. custom message)
# ----------------------------------------------------------------------


async def _make_template(db_session, *, user_id: uuid.UUID, content: str = "Hi {{username}}!"):
    templates = MessageTemplateService(template_repo=MessageTemplateRepository(db_session))
    return await templates.create_template(user_id=user_id, name="Welcome", content=content)


async def test_publish_materializes_template_into_message_template(db_session):
    service, _ = _make_service(db_session)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)
    template = await _make_template(db_session, user_id=user_id)

    _, steps = await service.publish_workflow(
        user_id=user_id,
        automation_id=automation_id,
        steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {"template_id": str(template.id)}}],
    )

    assert steps[0].config["message_template"] == "Hi {{username}}!"
    assert steps[0].config["template_id"] == str(template.id)


async def test_publish_rejects_nonexistent_template(db_session):
    service, _ = _make_service(db_session)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)

    with pytest.raises(ValidationException):
        await service.publish_workflow(
            user_id=user_id,
            automation_id=automation_id,
            steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {"template_id": str(uuid.uuid4())}}],
        )


async def test_publish_rejects_another_users_template(db_session):
    service, _ = _make_service(db_session)
    owner_id = uuid.uuid4()
    other_user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=other_user_id)
    template = await _make_template(db_session, user_id=owner_id)

    with pytest.raises(ValidationException):
        await service.publish_workflow(
            user_id=other_user_id,
            automation_id=automation_id,
            steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {"template_id": str(template.id)}}],
        )


async def test_published_version_is_immutable_after_template_is_edited(db_session):
    """Publishing v1 with a template freezes that template's *current*
    content into v1's own `WorkflowStep` row. Editing the template
    afterward must not change what v1 already published — same guarantee
    as a custom-typed message."""
    service, _ = _make_service(db_session)
    templates = MessageTemplateService(template_repo=MessageTemplateRepository(db_session))
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)
    template = await _make_template(db_session, user_id=user_id, content="v1 content")

    v1, v1_steps = await service.publish_workflow(
        user_id=user_id,
        automation_id=automation_id,
        steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {"template_id": str(template.id)}}],
    )
    assert v1_steps[0].config["message_template"] == "v1 content"

    await templates.update_template(user_id=user_id, template_id=template.id, content="v2 content")

    workflow_repo = WorkflowRepository(db_session)
    reloaded_v1_steps = await workflow_repo.get_steps_for_workflow(v1.id)
    assert reloaded_v1_steps[0].config["message_template"] == "v1 content"


async def test_republish_picks_up_latest_template_content(db_session):
    """A *new* publish action explicitly re-resolves the template — unlike
    an already-published version (frozen forever), a fresh publish is a
    live, creator-initiated action, so it should reflect the template as
    it is right now."""
    service, _ = _make_service(db_session)
    templates = MessageTemplateService(template_repo=MessageTemplateRepository(db_session))
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)
    template = await _make_template(db_session, user_id=user_id, content="v1 content")

    await service.publish_workflow(
        user_id=user_id,
        automation_id=automation_id,
        steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {"template_id": str(template.id)}}],
    )
    await templates.update_template(user_id=user_id, template_id=template.id, content="v2 content")

    v2, v2_steps = await service.publish_workflow(
        user_id=user_id,
        automation_id=automation_id,
        steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {"template_id": str(template.id)}}],
    )

    assert v2.version == 2
    assert v2_steps[0].config["message_template"] == "v2 content"


async def test_publish_rejects_template_with_workflow_unsupported_variable(db_session):
    service, _ = _make_service(db_session)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)
    template = await _make_template(db_session, user_id=user_id, content="Hi from {{creator_name}}")

    with pytest.raises(ValidationException):
        await service.publish_workflow(
            user_id=user_id,
            automation_id=automation_id,
            steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {"template_id": str(template.id)}}],
        )


async def test_custom_message_workflow_still_publishes_unchanged(db_session):
    """Backward-compatibility guard: a plain custom `message_template`
    step (no `template_id` at all) must publish exactly as it always has."""
    service, _ = _make_service(db_session)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)

    _, steps = await service.publish_workflow(
        user_id=user_id,
        automation_id=automation_id,
        steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {"message_template": "Hello {{username}}"}}],
    )

    assert steps[0].config == {"message_template": "Hello {{username}}"}
