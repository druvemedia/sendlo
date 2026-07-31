"""Tests for `WorkflowService` — versioning/archiving behavior and the
`WorkflowPublishedEvent` it publishes — against real Postgres, with a fake
`EventPublisher` (the wire protocol itself is covered by
`test_workflow_publish_e2e.py`).
"""

import uuid

import pytest

from app.repositories.automation_repository import AutomationRepository
from app.repositories.workflow_repository import WorkflowRepository
from app.services.exceptions import AutomationNotFound, WorkflowNotFound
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
