"""Tests for `validate_workflows` against the real (migrated) `automation`
schema, using the `db_session` rollback fixture directly (a pure query
function — no need for real commits/worker-style isolation).
"""

import uuid

import pytest

from app.repositories.automation_repository import AutomationRepository
from app.repositories.workflow_repository import WorkflowRepository
from app.scripts.validate_workflows import validate_workflows
from sendlo_shared.validators import normalize_keyword

pytestmark = pytest.mark.asyncio


async def _make_automation(db_session) -> uuid.UUID:
    repo = AutomationRepository(db_session)
    automation = await repo.create(
        user_id=uuid.uuid4(),
        instagram_account_id=uuid.uuid4(),
        keyword="guide",
        normalized_keyword=normalize_keyword("guide"),
        message_template="hi",
    )
    return automation.id


async def test_no_workflows_is_valid(db_session):
    issues = await validate_workflows(db_session)
    assert issues == []


async def test_well_formed_workflow_is_valid(db_session):
    workflow_repo = WorkflowRepository(db_session)
    automation_id = await _make_automation(db_session)
    workflow = await workflow_repo.create(automation_id=automation_id, version=1)
    await workflow_repo.create_steps(
        workflow_id=workflow.id,
        steps=[
            {"step_order": 0, "step_type": "SEND_DM", "config": {}},
            {"step_order": 1, "step_type": "SEND_DM", "config": {}},
        ],
    )

    issues = await validate_workflows(db_session)

    assert issues == []


async def test_flags_non_contiguous_step_order(db_session):
    workflow_repo = WorkflowRepository(db_session)
    automation_id = await _make_automation(db_session)
    workflow = await workflow_repo.create(automation_id=automation_id, version=1)
    await workflow_repo.create_steps(
        workflow_id=workflow.id,
        steps=[
            {"step_order": 0, "step_type": "SEND_DM", "config": {}},
            {"step_order": 2, "step_type": "SEND_DM", "config": {}},  # gap at 1
        ],
    )

    issues = await validate_workflows(db_session)

    assert len(issues) == 1
    assert "not contiguous" in issues[0].message


async def test_flags_workflow_with_zero_active_steps(db_session):
    workflow_repo = WorkflowRepository(db_session)
    automation_id = await _make_automation(db_session)
    workflow = await workflow_repo.create(automation_id=automation_id, version=1)
    await workflow_repo.create_steps(
        workflow_id=workflow.id,
        steps=[{"step_order": 0, "step_type": "SEND_DM", "is_active": False, "config": {}}],
    )

    issues = await validate_workflows(db_session)

    assert len(issues) == 1
    assert "no active steps" in issues[0].message


async def test_archived_workflow_with_zero_active_steps_is_not_flagged(db_session):
    """Only ACTIVE versions matter for the "no active steps" check — an
    ARCHIVED historical version isn't going to be executed again.
    """
    workflow_repo = WorkflowRepository(db_session)
    automation_id = await _make_automation(db_session)
    workflow = await workflow_repo.create(automation_id=automation_id, version=1)
    await workflow_repo.create_steps(
        workflow_id=workflow.id,
        steps=[{"step_order": 0, "step_type": "SEND_DM", "is_active": False, "config": {}}],
    )
    await workflow_repo.archive(workflow)

    issues = await validate_workflows(db_session)

    assert issues == []


# ----------------------------------------------------------------------
# Milestone M2: post-cutover integrity checks
# ----------------------------------------------------------------------

async def test_correctly_cutover_automation_is_valid(db_session):
    automation_repo = AutomationRepository(db_session)
    workflow_repo = WorkflowRepository(db_session)
    automation_id = await _make_automation(db_session)
    workflow = await workflow_repo.create(automation_id=automation_id, version=1)
    await workflow_repo.create_steps(
        workflow_id=workflow.id, steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {}}]
    )
    automation = await automation_repo.get_by_id(automation_id)
    automation.workflow_id = workflow.id
    automation.workflow_version = workflow.version
    await automation_repo.save(automation)

    issues = await validate_workflows(db_session)

    assert issues == []


async def test_flags_workflow_id_pointing_at_archived_version(db_session):
    """Simulates a cutover that was never re-pointed after a later edit
    archived the version it originally pointed at — direct DB manipulation,
    since no legitimate service call produces this state.
    """
    automation_repo = AutomationRepository(db_session)
    workflow_repo = WorkflowRepository(db_session)
    automation_id = await _make_automation(db_session)
    workflow = await workflow_repo.create(automation_id=automation_id, version=1)
    await workflow_repo.create_steps(
        workflow_id=workflow.id, steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {}}]
    )
    automation = await automation_repo.get_by_id(automation_id)
    automation.workflow_id = workflow.id
    automation.workflow_version = workflow.version
    await automation_repo.save(automation)
    await workflow_repo.archive(workflow)  # now automation.workflow_id points at an ARCHIVED row

    issues = await validate_workflows(db_session)

    assert len(issues) == 1
    assert "not the ACTIVE one" in issues[0].message


async def test_flags_workflow_version_mismatch(db_session):
    automation_repo = AutomationRepository(db_session)
    workflow_repo = WorkflowRepository(db_session)
    automation_id = await _make_automation(db_session)
    workflow = await workflow_repo.create(automation_id=automation_id, version=1)
    await workflow_repo.create_steps(
        workflow_id=workflow.id, steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {}}]
    )
    automation = await automation_repo.get_by_id(automation_id)
    automation.workflow_id = workflow.id
    automation.workflow_version = 99  # deliberately wrong
    await automation_repo.save(automation)

    issues = await validate_workflows(db_session)

    assert len(issues) == 1
    assert "version mismatch" in issues[0].message
