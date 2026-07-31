"""Integration tests for `WorkflowVersionRepository`, against the real
(migrated) `instagram` schema. Insert-only behavior is the whole point of
this table — see the module docstring on `workflow_definition_consumer.py`.
"""

import uuid
from datetime import datetime, timezone

import pytest

from app.repositories.workflow_version_repository import WorkflowVersionRepository

pytestmark = pytest.mark.asyncio

_NOW = datetime.now(timezone.utc)


async def test_create_if_not_duplicate_inserts_a_new_row(db_session):
    repo = WorkflowVersionRepository(db_session)
    workflow_id = uuid.uuid4()
    automation_id = uuid.uuid4()

    row = await repo.create_if_not_duplicate(
        workflow_id=workflow_id,
        automation_id=automation_id,
        version=1,
        steps=[{"step_order": 0, "step_type": "SEND_DM"}],
        content_hash="hash-a",
        published_at=_NOW,
    )

    assert row is not None
    assert row.workflow_id == workflow_id
    assert row.version == 1


async def test_duplicate_workflow_id_returns_none_and_leaves_row_unchanged(db_session):
    repo = WorkflowVersionRepository(db_session)
    workflow_id = uuid.uuid4()
    automation_id = uuid.uuid4()

    await repo.create_if_not_duplicate(
        workflow_id=workflow_id,
        automation_id=automation_id,
        version=1,
        steps=[{"step_order": 0}],
        content_hash="hash-a",
        published_at=_NOW,
    )

    result = await repo.create_if_not_duplicate(
        workflow_id=workflow_id,
        automation_id=automation_id,
        version=1,
        steps=[{"step_order": 0, "different": "content"}],  # would-be overwrite attempt
        content_hash="hash-b",
        published_at=_NOW,
    )

    assert result is None
    stored = await repo.get_by_workflow_id(workflow_id)
    assert stored.content_hash == "hash-a"  # untouched by the second attempt
    assert stored.steps == [{"step_order": 0}]


async def test_different_versions_of_same_automation_both_stored(db_session):
    """Two versions of the same automation's workflow (each with its own
    `workflow_id`, per automation-service's model) coexist as independent rows.
    """
    repo = WorkflowVersionRepository(db_session)
    automation_id = uuid.uuid4()

    v1 = await repo.create_if_not_duplicate(
        workflow_id=uuid.uuid4(),
        automation_id=automation_id,
        version=1,
        steps=[{"step_order": 0}],
        content_hash="hash-v1",
        published_at=_NOW,
    )
    v2 = await repo.create_if_not_duplicate(
        workflow_id=uuid.uuid4(),
        automation_id=automation_id,
        version=2,
        steps=[{"step_order": 0}],
        content_hash="hash-v2",
        published_at=_NOW,
    )

    versions = await repo.list_for_automation(automation_id)
    assert [v.id for v in versions] == [v2.id, v1.id]  # newest first, both present


async def test_out_of_order_arrival_v2_then_v1_both_land_independently(db_session):
    """Replication doesn't care about delivery order — each workflow_id is
    its own independent row, so v2 arriving before v1 is unremarkable.
    """
    repo = WorkflowVersionRepository(db_session)
    automation_id = uuid.uuid4()

    v2_id = uuid.uuid4()
    v1_id = uuid.uuid4()

    await repo.create_if_not_duplicate(
        workflow_id=v2_id, automation_id=automation_id, version=2,
        steps=[], content_hash="hash-v2", published_at=_NOW,
    )
    await repo.create_if_not_duplicate(
        workflow_id=v1_id, automation_id=automation_id, version=1,
        steps=[], content_hash="hash-v1", published_at=_NOW,
    )

    assert await repo.get_by_workflow_id(v1_id) is not None
    assert await repo.get_by_workflow_id(v2_id) is not None


async def test_get_by_workflow_id_returns_none_when_absent(db_session):
    repo = WorkflowVersionRepository(db_session)
    assert await repo.get_by_workflow_id(uuid.uuid4()) is None
