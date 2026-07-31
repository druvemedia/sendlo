"""Integration tests for `WorkflowRepository`, against the real (migrated) `automation` schema."""

import uuid

import pytest

from app.models.enums import WorkflowStatus
from app.repositories.automation_repository import AutomationRepository
from app.repositories.workflow_repository import WorkflowRepository
from sendlo_shared.validators import normalize_keyword

pytestmark = pytest.mark.asyncio


async def _create_automation(db_session) -> uuid.UUID:
    repo = AutomationRepository(db_session)
    automation = await repo.create(
        user_id=uuid.uuid4(),
        instagram_account_id=uuid.uuid4(),
        keyword="guide",
        normalized_keyword=normalize_keyword("guide"),
        message_template="hi",
    )
    return automation.id


async def test_create_and_create_steps(db_session):
    repo = WorkflowRepository(db_session)
    automation_id = await _create_automation(db_session)

    workflow = await repo.create(automation_id=automation_id, version=1)
    steps = await repo.create_steps(
        workflow_id=workflow.id,
        steps=[
            {"step_order": 0, "step_type": "SEND_DM", "config": {"message": "hi"}},
        ],
    )

    assert workflow.status == WorkflowStatus.ACTIVE
    assert len(steps) == 1
    assert steps[0].workflow_id == workflow.id


async def test_get_active_for_automation_returns_none_when_never_published(db_session):
    repo = WorkflowRepository(db_session)
    automation_id = await _create_automation(db_session)

    assert await repo.get_active_for_automation(automation_id) is None


async def test_archive_then_create_new_version(db_session):
    repo = WorkflowRepository(db_session)
    automation_id = await _create_automation(db_session)

    v1 = await repo.create(automation_id=automation_id, version=1)
    await repo.archive(v1)
    v2 = await repo.create(automation_id=automation_id, version=2)

    assert await repo.get_active_for_automation(automation_id) == v2
    versions = await repo.list_versions_for_automation(automation_id)
    assert [v.version for v in versions] == [2, 1]  # newest first, v1 still present


async def test_only_one_active_version_per_automation_enforced_at_db_level(db_session):
    """The partial unique index, not application logic, is what actually
    guarantees this — a second ACTIVE row for the same automation must fail.
    """
    from sqlalchemy.exc import IntegrityError

    repo = WorkflowRepository(db_session)
    automation_id = await _create_automation(db_session)

    await repo.create(automation_id=automation_id, version=1)
    with pytest.raises(IntegrityError):
        await repo.create(automation_id=automation_id, version=2)


async def test_get_steps_for_workflow_orders_by_step_order(db_session):
    repo = WorkflowRepository(db_session)
    automation_id = await _create_automation(db_session)
    workflow = await repo.create(automation_id=automation_id, version=1)
    await repo.create_steps(
        workflow_id=workflow.id,
        steps=[
            {"step_order": 1, "step_type": "SEND_DM", "config": {}},
            {"step_order": 0, "step_type": "SEND_DM", "config": {}},
        ],
    )

    steps = await repo.get_steps_for_workflow(workflow.id)
    assert [s.step_order for s in steps] == [0, 1]
