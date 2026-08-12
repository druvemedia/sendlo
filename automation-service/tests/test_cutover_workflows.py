"""Tests for the Phase M2 cutover script, against real Postgres. Deliberately
does NOT use the `db_session` rollback fixture — `cutover_workflows()` opens
its own session via `database.session_scope()`, so test data must be
genuinely committed to be visible to it, same reasoning as
`test_migrate_automations_to_workflows.py`.
"""

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.core.config import get_settings
from app.core.rabbitmq import rabbitmq_client
from app.db.session import database
from app.repositories.automation_repository import AutomationRepository
from app.repositories.message_template_repository import MessageTemplateRepository
from app.repositories.workflow_repository import WorkflowRepository
from app.scripts.cutover_workflows import cutover_workflows
from app.services.message_template_service import MessageTemplateService
from app.services.workflow_service import WorkflowService
from sendlo_shared.redis import RedisClient
from sendlo_shared.validators import normalize_keyword
from tests.fake_event_publisher import FakeEventPublisher


@pytest_asyncio.fixture(autouse=True)
async def _clean_automations_and_workflows():
    async with database.session_scope() as session:
        # Same circular-FK-break reasoning as test_migrate_automations_to_workflows.py.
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


@pytest_asyncio.fixture
async def redis_client():
    """A fresh, per-test client — not the shared `app.core.redis` singleton,
    which isn't lifecycle-managed per test in this file and hits the
    documented cross-event-loop pool issue once a code path (Usage & Limits
    Tracking, Phase 5) actually starts using it here."""
    client = RedisClient(get_settings().redis_url)
    yield client
    await client.close()


async def _create_migrated_automation(redis_client, *, message_template: str = "hi") -> uuid.UUID:
    """Phase M1: an automation with a published-but-not-activated workflow."""
    async with database.session_scope() as session:
        automation_repo = AutomationRepository(session)
        automation = await automation_repo.create(
            user_id=uuid.uuid4(),
            instagram_account_id=uuid.uuid4(),
            keyword=f"kw-{uuid.uuid4().hex[:8]}",
            normalized_keyword=normalize_keyword(f"kw-{uuid.uuid4().hex[:8]}"),
            message_template=message_template,
        )
        workflow_service = WorkflowService(
            workflow_repo=WorkflowRepository(session),
            automation_repo=automation_repo,
            template_service=MessageTemplateService(template_repo=MessageTemplateRepository(session), redis_client=redis_client),
            event_publisher=FakeEventPublisher(),
            redis_client=redis_client,
        )
        await workflow_service.publish_workflow(
            user_id=automation.user_id,
            automation_id=automation.id,
            steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {"message_template": message_template}}],
            activate=False,
        )
        return automation.id


async def _create_unmigrated_automation() -> uuid.UUID:
    async with database.session_scope() as session:
        automation = await AutomationRepository(session).create(
            user_id=uuid.uuid4(),
            instagram_account_id=uuid.uuid4(),
            keyword=f"kw-{uuid.uuid4().hex[:8]}",
            normalized_keyword=normalize_keyword(f"kw-{uuid.uuid4().hex[:8]}"),
            message_template="hi",
        )
        return automation.id


async def _fetch_automation(automation_id: uuid.UUID):
    async with database.session_scope() as session:
        return await AutomationRepository(session).get_by_id(automation_id)


@pytest.mark.asyncio
async def test_cuts_over_a_migrated_automation(redis_client):
    automation_id = await _create_migrated_automation(redis_client)

    result = await cutover_workflows()

    assert str(automation_id) in result["cutover"]
    automation = await _fetch_automation(automation_id)
    assert automation.workflow_id is not None
    assert automation.workflow_version == 1


@pytest.mark.asyncio
async def test_skips_automation_with_no_migrated_workflow():
    automation_id = await _create_unmigrated_automation()

    result = await cutover_workflows()

    assert str(automation_id) in result["skipped_no_workflow"]
    assert str(automation_id) not in result["cutover"]
    automation = await _fetch_automation(automation_id)
    assert automation.workflow_id is None


@pytest.mark.asyncio
async def test_limit_caps_batch_size(redis_client):
    ids = [await _create_migrated_automation(redis_client) for _ in range(3)]

    result = await cutover_workflows(limit=2)

    assert len(result["cutover"]) == 2
    remaining = [str(i) for i in ids if str(i) not in result["cutover"]]
    assert len(remaining) == 1
    automation = await _fetch_automation(uuid.UUID(remaining[0]))
    assert automation.workflow_id is None  # not yet cut over -- next batch's job


@pytest.mark.asyncio
async def test_second_batch_picks_up_where_first_left_off(redis_client):
    ids = [await _create_migrated_automation(redis_client) for _ in range(3)]

    first = await cutover_workflows(limit=2)
    second = await cutover_workflows(limit=2)

    all_cutover = set(first["cutover"]) | set(second["cutover"])
    assert all_cutover == {str(i) for i in ids}
    assert len(second["cutover"]) == 1  # only the one batch-1 left behind


@pytest.mark.asyncio
async def test_rerunning_does_not_retouch_already_cutover_automations(redis_client):
    automation_id = await _create_migrated_automation(redis_client)

    await cutover_workflows()
    second = await cutover_workflows()

    assert str(automation_id) not in second["cutover"]
    assert str(automation_id) not in second["skipped_no_workflow"]
