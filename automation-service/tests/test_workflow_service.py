"""Tests for `WorkflowService` — versioning/archiving behavior and the
`WorkflowPublishedEvent` it publishes — against real Postgres, with a fake
`EventPublisher` (the wire protocol itself is covered by
`test_workflow_publish_e2e.py`).
"""

import uuid

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.repositories.automation_repository import AutomationRepository
from app.repositories.message_template_repository import MessageTemplateRepository
from app.repositories.workflow_repository import WorkflowRepository
from app.services.exceptions import AutomationNotFound, WorkflowNotFound
from app.services.message_template_service import MessageTemplateService
from app.services.workflow_service import WorkflowService
from sendlo_shared.cache import EntitlementCacheEntry, entitlement_cache_key
from sendlo_shared.exceptions import UsageLimitExceededException, ValidationException
from sendlo_shared.redis import RedisClient
from sendlo_shared.validators import normalize_keyword
from tests.fake_event_publisher import FakeEventPublisher

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(get_settings().redis_url)
    yield client
    await client.close()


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


def _make_service(db_session, redis_client, publisher=None) -> tuple[WorkflowService, FakeEventPublisher]:
    fake_publisher = publisher or FakeEventPublisher()
    service = WorkflowService(
        workflow_repo=WorkflowRepository(db_session),
        automation_repo=AutomationRepository(db_session),
        template_service=MessageTemplateService(template_repo=MessageTemplateRepository(db_session), redis_client=redis_client),
        event_publisher=fake_publisher,
        redis_client=redis_client,
    )
    return service, fake_publisher


_ONE_STEP = [{"step_order": 0, "step_type": "SEND_DM", "config": {"message_template": "hi"}}]


def _n_steps(n: int) -> list[dict]:
    return [{"step_order": i, "step_type": "SEND_DM", "config": {"message_template": "hi"}} for i in range(n)]


async def test_publish_rejects_once_free_tier_workflow_steps_limit_exceeded(db_session, redis_client):
    """Usage & Limits Tracking, Phase 5: FREE_TIER_LIMITS['workflow_steps'] = 5
    - caps a SINGLE workflow's size, checked regardless of `activate`."""
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)

    with pytest.raises(UsageLimitExceededException) as exc_info:
        await service.publish_workflow(user_id=user_id, automation_id=automation_id, steps=_n_steps(6))
    assert exc_info.value.metric == "workflow_steps"
    assert exc_info.value.limit == 5


async def test_publish_allows_exactly_the_free_tier_workflow_steps_limit(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)

    workflow, steps = await service.publish_workflow(user_id=user_id, automation_id=automation_id, steps=_n_steps(5))
    assert len(steps) == 5


async def test_publish_rejects_once_free_tier_active_workflows_limit_reached(db_session, redis_client):
    """FREE_TIER_LIMITS['active_workflows'] = 3 - each of these automations
    is getting its FIRST active workflow, so the count grows by one each
    time; the 4th distinct automation must be rejected."""
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    for _ in range(3):
        automation_id = await _make_automation(db_session, user_id=user_id)
        await service.publish_workflow(user_id=user_id, automation_id=automation_id, steps=_ONE_STEP)

    fourth_automation_id = await _make_automation(db_session, user_id=user_id)
    with pytest.raises(UsageLimitExceededException) as exc_info:
        await service.publish_workflow(user_id=user_id, automation_id=fourth_automation_id, steps=_ONE_STEP)
    assert exc_info.value.metric == "active_workflows"


async def test_republishing_the_same_automations_workflow_never_counts_against_active_workflows_limit(
    db_session, redis_client
):
    """Replacing an automation's ACTIVE workflow with a new version
    (archive old, activate new) leaves the active_workflows count
    unchanged - re-publishing the same 3 automations repeatedly must never
    trip the limit."""
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation_ids = []
    for _ in range(3):
        automation_id = await _make_automation(db_session, user_id=user_id)
        await service.publish_workflow(user_id=user_id, automation_id=automation_id, steps=_ONE_STEP)
        automation_ids.append(automation_id)

    for automation_id in automation_ids:
        await service.publish_workflow(user_id=user_id, automation_id=automation_id, steps=_ONE_STEP)  # v2, no raise


async def test_publish_respects_a_higher_entitlement_cache_limit(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(subscription_active=True, limits={"workflow_steps": -1, "active_workflows": -1}).model_dump(
            mode="json"
        ),
    )

    workflow, steps = await service.publish_workflow(user_id=user_id, automation_id=automation_id, steps=_n_steps(20))
    assert len(steps) == 20  # well past the Free-tier default of 5


async def test_publish_creates_version_1_and_publishes_event(db_session, redis_client):
    service, publisher = _make_service(db_session, redis_client)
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


async def test_publish_repoints_automation_workflow_reference(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)

    workflow, _ = await service.publish_workflow(
        user_id=user_id, automation_id=automation_id, steps=_ONE_STEP
    )

    automation = await AutomationRepository(db_session).get_by_id(automation_id)
    assert automation.workflow_id == workflow.id
    assert automation.workflow_version == 1


async def test_publish_with_activate_false_does_not_repoint_automation(db_session, redis_client):
    """Phase M1 of the migration: populate, don't switch."""
    service, publisher = _make_service(db_session, redis_client)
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


async def test_second_publish_archives_first_and_increments_version(db_session, redis_client):
    service, publisher = _make_service(db_session, redis_client)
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


async def test_publish_rejects_empty_steps(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)

    with pytest.raises(ValidationException):
        await service.publish_workflow(user_id=user_id, automation_id=automation_id, steps=[])


async def test_publish_rejects_duplicate_step_order(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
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


async def test_publish_rejects_other_users_automation(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    owner_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=owner_id)

    with pytest.raises(AutomationNotFound):
        await service.publish_workflow(
            user_id=uuid.uuid4(), automation_id=automation_id, steps=_ONE_STEP
        )


async def test_get_active_workflow_returns_current_version(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)
    published, _ = await service.publish_workflow(
        user_id=user_id, automation_id=automation_id, steps=_ONE_STEP
    )

    workflow, steps = await service.get_active_workflow(user_id=user_id, automation_id=automation_id)

    assert workflow.id == published.id
    assert len(steps) == 1


async def test_get_active_workflow_raises_when_never_published(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)

    with pytest.raises(WorkflowNotFound):
        await service.get_active_workflow(user_id=user_id, automation_id=automation_id)


# ----------------------------------------------------------------------
# Phase M2: cutover_to_existing_workflow
# ----------------------------------------------------------------------

async def test_cutover_repoints_automation_to_existing_active_workflow(db_session, redis_client):
    """Simulates Phase M1 (activate=False) followed by Phase M2 cutover —
    no new Workflow row, no new event, just the repoint.
    """
    service, publisher = _make_service(db_session, redis_client)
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


async def test_cutover_raises_when_automation_has_no_workflow(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    automation_id = await _make_automation(db_session)

    with pytest.raises(WorkflowNotFound):
        await service.cutover_to_existing_workflow(automation_id=automation_id)


async def test_cutover_raises_when_automation_does_not_exist(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)

    with pytest.raises(AutomationNotFound):
        await service.cutover_to_existing_workflow(automation_id=uuid.uuid4())


# ----------------------------------------------------------------------
# Template selection ("use existing template" vs. custom message)
# ----------------------------------------------------------------------


async def _make_template(db_session, redis_client, *, user_id: uuid.UUID, content: str = "Hi {{username}}!"):
    templates = MessageTemplateService(template_repo=MessageTemplateRepository(db_session), redis_client=redis_client)
    return await templates.create_template(user_id=user_id, name="Welcome", content=content)


async def test_publish_materializes_template_into_message_template(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)
    template = await _make_template(db_session, redis_client, user_id=user_id)

    _, steps = await service.publish_workflow(
        user_id=user_id,
        automation_id=automation_id,
        steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {"template_id": str(template.id)}}],
    )

    assert steps[0].config["message_template"] == "Hi {{username}}!"
    assert steps[0].config["template_id"] == str(template.id)


async def test_publish_rejects_nonexistent_template(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)

    with pytest.raises(ValidationException):
        await service.publish_workflow(
            user_id=user_id,
            automation_id=automation_id,
            steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {"template_id": str(uuid.uuid4())}}],
        )


async def test_publish_rejects_another_users_template(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    owner_id = uuid.uuid4()
    other_user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=other_user_id)
    template = await _make_template(db_session, redis_client, user_id=owner_id)

    with pytest.raises(ValidationException):
        await service.publish_workflow(
            user_id=other_user_id,
            automation_id=automation_id,
            steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {"template_id": str(template.id)}}],
        )


async def test_published_version_is_immutable_after_template_is_edited(db_session, redis_client):
    """Publishing v1 with a template freezes that template's *current*
    content into v1's own `WorkflowStep` row. Editing the template
    afterward must not change what v1 already published — same guarantee
    as a custom-typed message."""
    service, _ = _make_service(db_session, redis_client)
    templates = MessageTemplateService(template_repo=MessageTemplateRepository(db_session), redis_client=redis_client)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)
    template = await _make_template(db_session, redis_client, user_id=user_id, content="v1 content")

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


async def test_republish_picks_up_latest_template_content(db_session, redis_client):
    """A *new* publish action explicitly re-resolves the template — unlike
    an already-published version (frozen forever), a fresh publish is a
    live, creator-initiated action, so it should reflect the template as
    it is right now."""
    service, _ = _make_service(db_session, redis_client)
    templates = MessageTemplateService(template_repo=MessageTemplateRepository(db_session), redis_client=redis_client)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)
    template = await _make_template(db_session, redis_client, user_id=user_id, content="v1 content")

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


async def test_publish_rejects_template_with_workflow_unsupported_variable(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)
    template = await _make_template(db_session, redis_client, user_id=user_id, content="Hi from {{creator_name}}")

    with pytest.raises(ValidationException):
        await service.publish_workflow(
            user_id=user_id,
            automation_id=automation_id,
            steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {"template_id": str(template.id)}}],
        )


async def test_custom_message_workflow_still_publishes_unchanged(db_session, redis_client):
    """Backward-compatibility guard: a plain custom `message_template`
    step (no `template_id` at all) must publish exactly as it always has."""
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)

    _, steps = await service.publish_workflow(
        user_id=user_id,
        automation_id=automation_id,
        steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {"message_template": "Hello {{username}}"}}],
    )

    assert steps[0].config == {"message_template": "Hello {{username}}"}


# ----------------------------------------------------------------------
# Follow to Get Link — Automation.follow_gate_enabled denormalization
# ----------------------------------------------------------------------

from app.repositories.automation_repository import AutomationRepository as _AutomationRepository  # noqa: E402
from sendlo_shared.cache import EntitlementCacheEntry, entitlement_cache_key  # noqa: E402

_FOLLOW_GATE_STEP = {
    "step_order": 0,
    "step_type": "FOLLOW_GATE",
    "config": {
        "confirm_message_template": "Click below to get access!",
        "prompt_message_template": "Please follow!",
        "retry_message_template": "Still not following.",
        "unavailable_message_template": "Can't verify right now.",
    },
}


_GENEROUS_LIMITS = {"workflow_steps": 20, "active_workflows": 10}


async def _seed_follow_gate_entitled(redis_client, user_id) -> None:
    # limits must be seeded too, not just features - an entitlement cache
    # entry that EXISTS is authoritative (unlike a missing entry, which
    # falls back to FREE_TIER_LIMITS); leaving `limits={}` here would make
    # publish_workflow's own resource-limit checks (workflow_steps,
    # active_workflows) see a real entitled 0-limit plan and reject the
    # publish for an unrelated reason.
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(
            subscription_active=True, limits=_GENEROUS_LIMITS, features={"workflow": {"follow_gate": True}}
        ).model_dump(mode="json"),
    )


async def test_publishing_a_follow_gate_step_sets_follow_gate_enabled(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    await _seed_follow_gate_entitled(redis_client, user_id)
    automation_id = await _make_automation(db_session, user_id=user_id)

    await service.publish_workflow(user_id=user_id, automation_id=automation_id, steps=[_FOLLOW_GATE_STEP])

    automation = await _AutomationRepository(db_session).get_by_id(automation_id)
    assert automation.follow_gate_enabled is True


async def test_publishing_without_a_follow_gate_step_leaves_it_false(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)

    await service.publish_workflow(user_id=user_id, automation_id=automation_id, steps=_ONE_STEP)

    automation = await _AutomationRepository(db_session).get_by_id(automation_id)
    assert automation.follow_gate_enabled is False


async def test_republishing_without_a_follow_gate_step_turns_it_back_off(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    await _seed_follow_gate_entitled(redis_client, user_id)
    automation_id = await _make_automation(db_session, user_id=user_id)
    await service.publish_workflow(user_id=user_id, automation_id=automation_id, steps=[_FOLLOW_GATE_STEP])

    await service.publish_workflow(user_id=user_id, automation_id=automation_id, steps=_ONE_STEP)

    automation = await _AutomationRepository(db_session).get_by_id(automation_id)
    assert automation.follow_gate_enabled is False


async def test_draft_publish_does_not_set_follow_gate_enabled(db_session, redis_client):
    """activate=False (the migration-script-only draft path) must not flip
    the flag on for a workflow that isn't actually live yet — same guard
    workflow_id/workflow_version's own repoint already uses."""
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    await _seed_follow_gate_entitled(redis_client, user_id)
    automation_id = await _make_automation(db_session, user_id=user_id)

    await service.publish_workflow(
        user_id=user_id, automation_id=automation_id, steps=[_FOLLOW_GATE_STEP], activate=False
    )

    automation = await _AutomationRepository(db_session).get_by_id(automation_id)
    assert automation.follow_gate_enabled is False


# Scenario D/E: upgrade/downgrade reflected on the very next publish attempt,
# no manual intervention - entitlement is re-read live from Redis every call.
async def test_upgrade_then_publish_succeeds_after_entitlement_cache_updates(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation_id = await _make_automation(db_session, user_id=user_id)

    with pytest.raises(ValidationException):
        await service.publish_workflow(user_id=user_id, automation_id=automation_id, steps=[_FOLLOW_GATE_STEP])

    await _seed_follow_gate_entitled(redis_client, user_id)  # simulates the upgrade's EntitlementChangedEvent landing

    await service.publish_workflow(user_id=user_id, automation_id=automation_id, steps=[_FOLLOW_GATE_STEP])
    automation = await _AutomationRepository(db_session).get_by_id(automation_id)
    assert automation.follow_gate_enabled is True


async def test_downgrade_blocks_new_follow_gate_publishes_but_does_not_touch_existing_automation(
    db_session, redis_client
):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    await _seed_follow_gate_entitled(redis_client, user_id)
    automation_id = await _make_automation(db_session, user_id=user_id)
    await service.publish_workflow(user_id=user_id, automation_id=automation_id, steps=[_FOLLOW_GATE_STEP])
    automation = await _AutomationRepository(db_session).get_by_id(automation_id)
    assert automation.follow_gate_enabled is True

    # Simulate a downgrade's EntitlementChangedEvent landing - follow_gate flips false.
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(
            subscription_active=True, limits=_GENEROUS_LIMITS, features={"workflow": {"follow_gate": False}}
        ).model_dump(mode="json"),
    )

    # The already-published automation/step config is untouched by the cache change alone.
    automation = await _AutomationRepository(db_session).get_by_id(automation_id)
    assert automation.follow_gate_enabled is True

    # But a *new* publish attempt with a FOLLOW_GATE step is rejected.
    with pytest.raises(ValidationException):
        await service.publish_workflow(user_id=user_id, automation_id=automation_id, steps=[_FOLLOW_GATE_STEP])
