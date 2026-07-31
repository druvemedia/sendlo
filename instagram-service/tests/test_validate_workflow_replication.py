"""Tests for `validate_workflow_replication` against the real (migrated)
`instagram` schema, using the `db_session` rollback fixture directly (a
pure query function).

`validate_workflow_replication` scans the whole table, not just rows this
session inserted — so, same reasoning as `test_workflow_worker.py`'s
`_clean_workflow_tables`, real committed rows left behind by other test
files (e.g. `test_workflow_worker.py`/`test_workflow_interaction_consumer.py`,
which commit via `database.session_scope()` directly) must be cleared first,
or `test_no_executions_is_valid` becomes order-dependent on whatever ran
before it in the same suite run.
"""

import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.db.session import database
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.repositories.workflow_version_repository import WorkflowVersionRepository
from app.scripts.validate_workflow_replication import validate_workflow_replication

pytestmark = pytest.mark.asyncio

_NOW = datetime.now(timezone.utc)


@pytest_asyncio.fixture(autouse=True)
async def _clean_workflow_tables():
    async with database.session_scope() as session:
        await session.execute(text("DELETE FROM instagram.workflow_execution_steps"))
        await session.execute(text("DELETE FROM instagram.workflow_executions"))
        await session.execute(text("DELETE FROM instagram.workflow_versions"))
    yield
    await database.dispose()


async def _make_execution(db_session, *, workflow_id: uuid.UUID):
    repo = WorkflowExecutionRepository(db_session)
    return await repo.create_if_not_duplicate(
        event_id=f"evt-{uuid.uuid4().hex[:12]}",
        automation_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        instagram_account_id=uuid.uuid4(),
        workflow_id=workflow_id,
        workflow_version=1,
        recipient_id="fan-1",
        comment_id=f"comment-{uuid.uuid4().hex[:8]}",
        comment_created_at=_NOW,
        matched_keyword="guide",
    )


async def _make_replica(db_session, *, workflow_id: uuid.UUID):
    repo = WorkflowVersionRepository(db_session)
    return await repo.create_if_not_duplicate(
        workflow_id=workflow_id,
        automation_id=uuid.uuid4(),
        version=1,
        steps=[],
        content_hash="hash",
        published_at=_NOW,
    )


async def test_no_executions_is_valid(db_session):
    issues = await validate_workflow_replication(db_session)
    assert issues == []


async def test_execution_with_replicated_version_is_valid(db_session):
    workflow_id = uuid.uuid4()
    await _make_replica(db_session, workflow_id=workflow_id)
    await _make_execution(db_session, workflow_id=workflow_id)

    issues = await validate_workflow_replication(db_session)

    assert issues == []


async def test_execution_referencing_unreplicated_version_is_flagged(db_session):
    """Not reachable via automation_matched_consumer's normal logic (it
    refuses to create an execution without the replica already existing)
    — this simulates the state directly, as a safety-net audit would need to.
    """
    workflow_id = uuid.uuid4()
    await _make_execution(db_session, workflow_id=workflow_id)  # no matching replica created

    issues = await validate_workflow_replication(db_session)

    assert len(issues) == 1
    assert issues[0].workflow_id == str(workflow_id)
