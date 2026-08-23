"""Tests for the Phase M1 migration script, against real Postgres and real
RabbitMQ (it publishes `WorkflowPublishedEvent` via the real `event_publisher`
singleton). Deliberately does NOT use the `db_session` rollback fixture —
`migrate_automations()` opens its own session via `database.session_scope()`,
so test data must be genuinely committed to be visible to it, same
reasoning as `test_dm_delivery_worker.py`.
"""

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.core.config import get_settings
from app.core.rabbitmq import rabbitmq_client
from app.db.session import database
from app.repositories.automation_repository import AutomationRepository
from app.scripts import migrate_automations_to_workflows
from app.scripts.migrate_automations_to_workflows import migrate_automations
from sendlo_shared.redis import RedisClient
from sendlo_shared.validators import normalize_keyword


@pytest_asyncio.fixture(autouse=True)
async def _clean_automations_table():
    """The script processes *every* live, unmigrated automation table-wide
    — truncate before each test so other test files' committed rows (e.g.
    `test_automation_api.py`'s TestClient-based tests) don't leak in.
    """
    async with database.session_scope() as session:
        # automations.workflow_id -> workflows.id AND workflows.automation_id
        # -> automations.id -- a genuinely circular FK pair (see Workflow's
        # own docstring), so neither delete order works until the
        # automations->workflows link is broken first.
        await session.execute(text("UPDATE automation.automations SET workflow_id = NULL, workflow_version = NULL"))
        await session.execute(text("DELETE FROM automation.workflow_steps"))
        await session.execute(text("DELETE FROM automation.workflows"))
        await session.execute(text("DELETE FROM automation.automations"))
    yield
    await database.dispose()


@pytest_asyncio.fixture(autouse=True)
async def _fresh_rabbitmq_connection():
    await rabbitmq_client.connect()
    yield
    await rabbitmq_client.close()


@pytest_asyncio.fixture(autouse=True)
async def _fresh_redis_connection():
    """Same reasoning as `_fresh_rabbitmq_connection` above, for Redis:
    `migrate_automations()` uses the module-level `redis_client` singleton
    (via `WorkflowService`'s entitlement check), which — like every
    module-level async client in this codebase — is bound to whatever
    event loop is active when its connection is first actually used.
    pytest-asyncio gives each test function its own fresh event loop, so
    reusing the same already-connected singleton across tests intermittently
    fails with "Event loop is closed" (reproduced: deterministic on the
    second test in this file that touches Redis, self-heals after). Same
    fix as `workflow_worker.redis_client = RedisClient(...)` in
    instagram-service/tests/test_workflow_worker.py: give the module a
    fresh client, bound fresh to *this* test's loop, every time.
    """
    migrate_automations_to_workflows.redis_client = RedisClient(get_settings().redis_url)
    yield
    await migrate_automations_to_workflows.redis_client.close()


async def _create_committed_automation(*, message_template: str, deleted: bool = False) -> uuid.UUID:
    async with database.session_scope() as session:
        repo = AutomationRepository(session)
        automation = await repo.create(
            user_id=uuid.uuid4(),
            instagram_account_id=uuid.uuid4(),
            keyword=f"kw-{uuid.uuid4().hex[:8]}",
            normalized_keyword=normalize_keyword(f"kw-{uuid.uuid4().hex[:8]}"),
            message_template=message_template,
        )
        if deleted:
            await repo.soft_delete(automation)
        return automation.id


async def _fetch_automation(automation_id: uuid.UUID):
    async with database.session_scope() as session:
        return await AutomationRepository(session).get_by_id(automation_id, include_deleted=True)


@pytest.mark.asyncio
async def test_migrates_a_plain_text_automation():
    automation_id = await _create_committed_automation(message_template="Here's your guide!")

    result = await migrate_automations()

    assert str(automation_id) in result["migrated"]
    automation = await _fetch_automation(automation_id)
    assert automation.workflow_id is None  # activate=False -- populate, don't switch
    assert automation.workflow_version is None


@pytest.mark.asyncio
async def test_migrates_automation_using_only_supported_variables():
    """username/keyword/comment/link are all resolvable by instagram-service's
    VariableResolver (Milestone M1.5) -- safe to migrate as-is, tokens intact.
    """
    automation_id = await _create_committed_automation(
        message_template="Hi {{username}}, you said {{comment}} about {{keyword}}. Link: {{link}}"
    )

    result = await migrate_automations()

    assert str(automation_id) in result["migrated"]
    assert str(automation_id) not in result["skipped"]


@pytest.mark.asyncio
async def test_skips_automation_using_unsupported_variable():
    automation_id = await _create_committed_automation(
        message_template="Hi {{username}}, thanks - {{creator_name}}"
    )

    result = await migrate_automations()

    assert str(automation_id) in result["skipped"]
    assert str(automation_id) not in result["migrated"]


@pytest.mark.asyncio
async def test_skips_soft_deleted_automations():
    automation_id = await _create_committed_automation(message_template="hi", deleted=True)

    result = await migrate_automations()

    assert str(automation_id) not in result["migrated"]
    assert str(automation_id) not in result["skipped"]


@pytest.mark.asyncio
async def test_rerunning_is_idempotent_and_skips_already_migrated():
    automation_id = await _create_committed_automation(message_template="hi")

    first = await migrate_automations()
    second = await migrate_automations()

    assert str(automation_id) in first["migrated"]
    assert str(automation_id) not in second["migrated"]
    assert str(automation_id) not in second["skipped"]
