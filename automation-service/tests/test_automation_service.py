"""Tests for `AutomationService`, run against real Postgres and real Redis
(cooldown/trigger state) with a fake `EventPublisher` (see
`fake_event_publisher.py` for why the publish boundary itself is faked here).
"""

import uuid

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.models.enums import MatchType
from app.repositories.automation_repository import AutomationRepository
from app.repositories.message_template_repository import MessageTemplateRepository
from app.repositories.workflow_repository import WorkflowRepository
from app.services.action_executor import ActionExecutor
from app.services.automation_service import ANY_COMMENT_DEFAULT_LABEL, AutomationService
from app.services.cooldown_manager import CooldownManager
from app.services.exceptions import AutomationNotFound, CooldownActive, InvalidRegex, TriggerLimitExceeded
from app.services.matcher import AutomationMatcher
from app.services.message_template_service import MessageTemplateService
from app.services.trigger_counter import TriggerCounter
from app.services.workflow_service import WorkflowService
from sendlo_shared.cache import EntitlementCacheEntry, entitlement_cache_key
from sendlo_shared.event_bus import CommentReceivedEvent
from sendlo_shared.exceptions import ConflictException, UsageLimitExceededException, ValidationException
from sendlo_shared.redis import RedisClient
from sendlo_shared.templates import TemplateRenderer
from tests.fake_event_publisher import FailingEventPublisher, FakeEventPublisher

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(get_settings().redis_url)
    yield client
    await client.close()


def _make_service(db_session, redis_client, publisher=None) -> tuple[AutomationService, FakeEventPublisher]:
    repo = AutomationRepository(db_session)
    fake_publisher = publisher or FakeEventPublisher()
    service = AutomationService(
        automation_repo=repo,
        matcher=AutomationMatcher(repo),
        template_renderer=TemplateRenderer(),
        cooldown_manager=CooldownManager(redis_client),
        trigger_counter=TriggerCounter(redis_client),
        action_executor=ActionExecutor(fake_publisher),
        redis_client=redis_client,
    )
    return service, fake_publisher


def _comment_event(instagram_account_id: uuid.UUID, *, text: str, commenter_id: str | None = None) -> CommentReceivedEvent:
    return CommentReceivedEvent(
        instagram_account_id=str(instagram_account_id),
        media_id="media-1",
        comment_id=f"comment-{uuid.uuid4().hex[:8]}",
        commenter_instagram_id=commenter_id or f"user-{uuid.uuid4().hex[:8]}",
        comment_text=text,
        commenter_username="creator_fan",
    )


# ----------------------------------------------------------------------
# CRUD
# ----------------------------------------------------------------------

async def test_create_and_get_automation(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    account_id = uuid.uuid4()

    created = await service.create_automation(
        user_id=user_id,
        instagram_account_id=account_id,
        keyword="Link",
        match_type=MatchType.CONTAINS,
        message_template="hi {{username}}",
    )

    fetched = await service.get_automation(user_id=user_id, automation_id=created.id)
    assert fetched.id == created.id
    assert fetched.normalized_keyword == "link"


async def test_create_automation_rejects_once_free_tier_limit_reached(db_session, redis_client):
    """Usage & Limits Tracking, Phase 5: no entitlement cache entry -> falls
    back to FREE_TIER_LIMITS (`automations: 3`) - the 4th create must be
    rejected, not silently allowed."""
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    for i in range(3):
        await service.create_automation(
            user_id=user_id, instagram_account_id=uuid.uuid4(), keyword=f"kw{i}",
            match_type=MatchType.CONTAINS, message_template="hi",
        )

    with pytest.raises(UsageLimitExceededException) as exc_info:
        await service.create_automation(
            user_id=user_id, instagram_account_id=uuid.uuid4(), keyword="kw4",
            match_type=MatchType.CONTAINS, message_template="hi",
        )
    assert exc_info.value.metric == "automations"
    assert exc_info.value.limit == 3
    assert exc_info.value.current == 3


async def test_create_automation_respects_a_higher_entitlement_cache_limit(db_session, redis_client):
    """A real paid-plan limit (via the Redis entitlement cache Phase 2
    populates) overrides the Free-tier fallback - creating past 3 succeeds
    when the effective limit says 5."""
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(subscription_active=True, limits={"automations": 5}).model_dump(mode="json"),
    )

    for i in range(5):
        await service.create_automation(
            user_id=user_id, instagram_account_id=uuid.uuid4(), keyword=f"kw{i}",
            match_type=MatchType.CONTAINS, message_template="hi",
        )

    with pytest.raises(UsageLimitExceededException):
        await service.create_automation(
            user_id=user_id, instagram_account_id=uuid.uuid4(), keyword="kw6",
            match_type=MatchType.CONTAINS, message_template="hi",
        )


async def test_create_automation_unlimited_sentinel_allows_many(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(subscription_active=True, limits={"automations": -1}).model_dump(mode="json"),
    )

    for i in range(10):
        await service.create_automation(
            user_id=user_id, instagram_account_id=uuid.uuid4(), keyword=f"kw{i}",
            match_type=MatchType.CONTAINS, message_template="hi",
        )  # no raise, even well past the Free-tier default of 3


async def test_create_rejects_empty_keyword(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    with pytest.raises(ValidationException):
        await service.create_automation(
            user_id=uuid.uuid4(),
            instagram_account_id=uuid.uuid4(),
            keyword="   ",
            match_type=MatchType.CONTAINS,
            message_template="hi",
        )


async def test_create_rejects_keyword_too_long(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    with pytest.raises(ValidationException):
        await service.create_automation(
            user_id=uuid.uuid4(),
            instagram_account_id=uuid.uuid4(),
            keyword="x" * 101,
            match_type=MatchType.CONTAINS,
            message_template="hi",
        )


async def test_create_rejects_invalid_regex(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    with pytest.raises(InvalidRegex):
        await service.create_automation(
            user_id=uuid.uuid4(),
            instagram_account_id=uuid.uuid4(),
            keyword="(unclosed",
            match_type=MatchType.REGEX,
            message_template="hi",
        )


async def test_get_automation_wrong_owner_raises_not_found(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    owner_id = uuid.uuid4()
    automation = await service.create_automation(
        user_id=owner_id,
        instagram_account_id=uuid.uuid4(),
        keyword="link",
        match_type=MatchType.CONTAINS,
        message_template="hi",
    )

    with pytest.raises(AutomationNotFound):
        await service.get_automation(user_id=uuid.uuid4(), automation_id=automation.id)


async def test_update_partial_fields_only_changes_provided_ones(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation = await service.create_automation(
        user_id=user_id,
        instagram_account_id=uuid.uuid4(),
        keyword="link",
        match_type=MatchType.CONTAINS,
        message_template="original",
        priority=5,
    )

    updated = await service.update_automation(user_id=user_id, automation_id=automation.id, priority=50)

    assert updated.priority == 50
    assert updated.message_template == "original"  # untouched


async def test_update_can_explicitly_clear_link(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation = await service.create_automation(
        user_id=user_id,
        instagram_account_id=uuid.uuid4(),
        keyword="link",
        match_type=MatchType.CONTAINS,
        message_template="hi",
        link="https://example.com",
    )

    updated = await service.update_automation(user_id=user_id, automation_id=automation.id, link=None)
    assert updated.link is None


async def test_concurrent_update_raises_conflict(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation = await service.create_automation(
        user_id=user_id,
        instagram_account_id=uuid.uuid4(),
        keyword="link",
        match_type=MatchType.CONTAINS,
        message_template="hi",
    )

    from sqlalchemy import text

    await db_session.execute(
        text("UPDATE automation.automations SET version = version + 1 WHERE id = :id"), {"id": automation.id}
    )

    with pytest.raises(ConflictException):
        await service.update_automation(user_id=user_id, automation_id=automation.id, priority=99)


async def test_soft_delete_hides_from_list_and_get(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation = await service.create_automation(
        user_id=user_id,
        instagram_account_id=uuid.uuid4(),
        keyword="link",
        match_type=MatchType.CONTAINS,
        message_template="hi",
    )

    await service.delete_automation(user_id=user_id, automation_id=automation.id)

    with pytest.raises(AutomationNotFound):
        await service.get_automation(user_id=user_id, automation_id=automation.id)
    assert automation.id not in {a.id for a in await service.list_automations(user_id=user_id)}


# ----------------------------------------------------------------------
# Comment -> match -> action pipeline
# ----------------------------------------------------------------------

async def test_process_comment_event_no_match_returns_none(db_session, redis_client):
    service, publisher = _make_service(db_session, redis_client)
    event = _comment_event(uuid.uuid4(), text="unrelated comment")

    result = await service.process_comment_event(event)

    assert result is None
    assert publisher.published == []


async def test_process_comment_event_publishes_rendered_message(db_session, redis_client):
    service, publisher = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    account_id = uuid.uuid4()
    await service.create_automation(
        user_id=user_id,
        instagram_account_id=account_id,
        keyword="guide",
        match_type=MatchType.CONTAINS,
        message_template="Hi {{username}}, here is {{keyword}}: {{link}}",
        link="https://sendlo.app/x",
    )
    event = _comment_event(account_id, text="send me the guide")

    result = await service.process_comment_event(event)

    assert result is not None
    assert len(publisher.published) == 1
    assert publisher.published[0].message == "Hi creator_fan, here is guide: https://sendlo.app/x"
    assert publisher.published[0].dry_run is False


async def test_dry_run_does_not_publish(db_session, redis_client):
    service, publisher = _make_service(db_session, redis_client)
    account_id = uuid.uuid4()
    await service.create_automation(
        user_id=uuid.uuid4(),
        instagram_account_id=account_id,
        keyword="guide",
        match_type=MatchType.CONTAINS,
        message_template="hi",
        dry_run=True,
    )
    event = _comment_event(account_id, text="send guide")

    result = await service.process_comment_event(event)

    assert result is not None  # still returns what *would* have been sent
    assert result.dry_run is True
    assert publisher.published == []  # but never actually published


async def test_cooldown_blocks_repeat_trigger_from_same_user(db_session, redis_client):
    service, publisher = _make_service(db_session, redis_client)
    account_id = uuid.uuid4()
    await service.create_automation(
        user_id=uuid.uuid4(),
        instagram_account_id=account_id,
        keyword="guide",
        match_type=MatchType.CONTAINS,
        message_template="hi",
        cooldown_seconds=60,
    )
    commenter_id = f"user-{uuid.uuid4().hex[:8]}"

    first = await service.process_comment_event(_comment_event(account_id, text="guide", commenter_id=commenter_id))
    assert first is not None
    assert len(publisher.published) == 1

    with pytest.raises(CooldownActive):
        await service.process_comment_event(_comment_event(account_id, text="guide", commenter_id=commenter_id))
    assert len(publisher.published) == 1  # not triggered again


async def test_trigger_limit_blocks_after_max(db_session, redis_client):
    service, publisher = _make_service(db_session, redis_client)
    account_id = uuid.uuid4()
    await service.create_automation(
        user_id=uuid.uuid4(),
        instagram_account_id=account_id,
        keyword="guide",
        match_type=MatchType.CONTAINS,
        message_template="hi",
        max_triggers_per_user=1,
    )
    commenter_id = f"user-{uuid.uuid4().hex[:8]}"

    await service.process_comment_event(_comment_event(account_id, text="guide", commenter_id=commenter_id))
    with pytest.raises(TriggerLimitExceeded):
        await service.process_comment_event(_comment_event(account_id, text="guide", commenter_id=commenter_id))
    assert len(publisher.published) == 1


async def test_failed_publish_does_not_claim_cooldown(db_session, redis_client):
    """If the action fails, cooldown/trigger must NOT be claimed — otherwise
    a legitimate consumer retry of the same comment would be silently
    skipped as "on cooldown" despite nothing ever having been sent.
    """
    service, _ = _make_service(db_session, redis_client, publisher=FailingEventPublisher())
    account_id = uuid.uuid4()
    await service.create_automation(
        user_id=uuid.uuid4(),
        instagram_account_id=account_id,
        keyword="guide",
        match_type=MatchType.CONTAINS,
        message_template="hi",
        cooldown_seconds=60,
    )
    commenter_id = f"user-{uuid.uuid4().hex[:8]}"
    event = _comment_event(account_id, text="guide", commenter_id=commenter_id)

    with pytest.raises(ConnectionError):
        await service.process_comment_event(event)

    cooldown_manager = CooldownManager(redis_client)
    automations = await AutomationRepository(db_session).list_enabled_for_account(account_id, media_id="media-1")
    assert (
        await cooldown_manager.is_on_cooldown(automation_id=automations[0].id, instagram_user_id=commenter_id)
        is False
    )


# ----------------------------------------------------------------------
# Usage & Limits Tracking, Phase 7: automation_runs flow limit
# ----------------------------------------------------------------------


async def test_process_comment_event_rejected_once_entitlement_cache_automation_runs_limit_reached(
    db_session, redis_client
):
    service, publisher = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    account_id = uuid.uuid4()
    await service.create_automation(
        user_id=user_id, instagram_account_id=account_id, keyword="guide",
        match_type=MatchType.CONTAINS, message_template="hi",
    )
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(subscription_active=True, limits={"automation_runs": 1}).model_dump(mode="json"),
    )

    first = await service.process_comment_event(
        _comment_event(account_id, text="guide", commenter_id="fan-1")
    )
    assert first is not None
    assert len(publisher.published) == 1

    with pytest.raises(UsageLimitExceededException) as exc_info:
        await service.process_comment_event(_comment_event(account_id, text="guide", commenter_id="fan-2"))
    assert exc_info.value.metric == "automation_runs"
    assert exc_info.value.limit == 1
    assert len(publisher.published) == 1  # rejected before ever publishing


async def test_dry_run_never_counts_against_or_is_blocked_by_automation_runs_limit(db_session, redis_client):
    service, publisher = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    account_id = uuid.uuid4()
    await service.create_automation(
        user_id=user_id, instagram_account_id=account_id, keyword="guide",
        match_type=MatchType.CONTAINS, message_template="hi", dry_run=True,
    )
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(subscription_active=True, limits={"automation_runs": 0}).model_dump(mode="json"),
    )

    result = await service.process_comment_event(_comment_event(account_id, text="guide", commenter_id="fan-1"))

    assert result is not None  # not rejected, despite a 0 (disabled) limit
    assert publisher.published == []  # still a dry run - never actually published


async def test_unlimited_sentinel_allows_many_automation_runs(db_session, redis_client):
    service, publisher = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    account_id = uuid.uuid4()
    await service.create_automation(
        user_id=user_id, instagram_account_id=account_id, keyword="guide",
        match_type=MatchType.CONTAINS, message_template="hi",
    )
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(subscription_active=True, limits={"automation_runs": -1}).model_dump(mode="json"),
    )

    for i in range(5):
        await service.process_comment_event(_comment_event(account_id, text="guide", commenter_id=f"fan-{i}"))
    assert len(publisher.published) == 5


async def test_a_failed_publish_releases_the_automation_runs_reservation(db_session, redis_client):
    """Mirrors test_failed_publish_does_not_claim_cooldown: a publish that
    never actually went out must not have cost quota either - a legitimate
    consumer retry of the same comment must see the same limit-of-1 quota
    it saw the first time, not a pre-consumed one."""
    user_id = uuid.uuid4()
    account_id = uuid.uuid4()
    failing_service, _ = _make_service(db_session, redis_client, publisher=FailingEventPublisher())
    await failing_service.create_automation(
        user_id=user_id, instagram_account_id=account_id, keyword="guide",
        match_type=MatchType.CONTAINS, message_template="hi",
    )
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(subscription_active=True, limits={"automation_runs": 1}).model_dump(mode="json"),
    )

    with pytest.raises(ConnectionError):
        await failing_service.process_comment_event(_comment_event(account_id, text="guide", commenter_id="fan-1"))

    # released - the same limit-of-1 quota is available again on retry
    working_service, publisher = _make_service(db_session, redis_client)
    result = await working_service.process_comment_event(
        _comment_event(account_id, text="guide", commenter_id="fan-1")
    )
    assert result is not None
    assert len(publisher.published) == 1


# ----------------------------------------------------------------------
# Media-scoped automations
# ----------------------------------------------------------------------

async def test_create_with_instagram_media_id_sets_specific_media_scope(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    automation = await service.create_automation(
        user_id=uuid.uuid4(),
        instagram_account_id=uuid.uuid4(),
        keyword="guide",
        match_type=MatchType.CONTAINS,
        message_template="hi",
        instagram_media_id="media-A",
    )

    assert automation.instagram_media_id == "media-A"
    assert automation.media_scope == "SPECIFIC_MEDIA"


async def test_create_without_instagram_media_id_defaults_to_all_media(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    automation = await service.create_automation(
        user_id=uuid.uuid4(),
        instagram_account_id=uuid.uuid4(),
        keyword="guide",
        match_type=MatchType.CONTAINS,
        message_template="hi",
    )

    assert automation.instagram_media_id is None
    assert automation.media_scope == "ALL_MEDIA"


async def test_update_can_attach_and_clear_instagram_media_id(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation = await service.create_automation(
        user_id=user_id,
        instagram_account_id=uuid.uuid4(),
        keyword="guide",
        match_type=MatchType.CONTAINS,
        message_template="hi",
    )

    attached = await service.update_automation(
        user_id=user_id, automation_id=automation.id, instagram_media_id="media-A"
    )
    assert attached.instagram_media_id == "media-A"
    assert attached.media_scope == "SPECIFIC_MEDIA"

    cleared = await service.update_automation(user_id=user_id, automation_id=automation.id, instagram_media_id=None)
    assert cleared.instagram_media_id is None
    assert cleared.media_scope == "ALL_MEDIA"


async def test_list_automations_filters_by_instagram_media_id(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    await service.create_automation(
        user_id=user_id,
        instagram_account_id=uuid.uuid4(),
        keyword="all",
        match_type=MatchType.CONTAINS,
        message_template="hi",
    )
    scoped = await service.create_automation(
        user_id=user_id,
        instagram_account_id=uuid.uuid4(),
        keyword="scoped",
        match_type=MatchType.CONTAINS,
        message_template="hi",
        instagram_media_id="media-A",
    )

    results = await service.list_automations(user_id=user_id, instagram_media_id="media-A")
    assert [a.id for a in results] == [scoped.id]


async def test_get_media_status_reports_only_media_with_automations(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    scoped = await service.create_automation(
        user_id=user_id,
        instagram_account_id=uuid.uuid4(),
        keyword="scoped",
        match_type=MatchType.CONTAINS,
        message_template="hi",
        instagram_media_id="media-A",
    )

    status = await service.get_media_status(user_id=user_id, instagram_media_ids=["media-A", "media-B"])

    assert status.keys() == {"media-A"}
    assert status["media-A"].id == scoped.id


async def test_specific_media_automation_does_not_match_other_media_comments(db_session, redis_client):
    service, publisher = _make_service(db_session, redis_client)
    account_id = uuid.uuid4()
    await service.create_automation(
        user_id=uuid.uuid4(),
        instagram_account_id=account_id,
        keyword="guide",
        match_type=MatchType.CONTAINS,
        message_template="hi",
        instagram_media_id="media-A",
    )

    event = CommentReceivedEvent(
        instagram_account_id=str(account_id),
        media_id="media-B",
        comment_id=f"comment-{uuid.uuid4().hex[:8]}",
        commenter_instagram_id=f"user-{uuid.uuid4().hex[:8]}",
        comment_text="send guide",
    )

    result = await service.process_comment_event(event)

    assert result is None
    assert publisher.published == []


# ----------------------------------------------------------------------
# Workflow reference wiring
# ----------------------------------------------------------------------

async def test_matched_event_carries_workflow_reference_once_published(db_session, redis_client):
    """The comment-matching pipeline must actually read back
    `Automation.workflow_id`/`workflow_version` once a workflow has been
    published for it — populating those columns alone (e.g. via a future
    migration script) has no effect unless this wiring exists.
    """
    service, publisher = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    account_id = uuid.uuid4()
    automation = await service.create_automation(
        user_id=user_id,
        instagram_account_id=account_id,
        keyword="guide",
        match_type=MatchType.CONTAINS,
        message_template="hi",
    )

    workflow_service = WorkflowService(
        workflow_repo=WorkflowRepository(db_session),
        automation_repo=AutomationRepository(db_session),
        template_service=MessageTemplateService(template_repo=MessageTemplateRepository(db_session), redis_client=redis_client),
        event_publisher=publisher,
        redis_client=redis_client,
    )
    workflow, _ = await workflow_service.publish_workflow(
        user_id=user_id,
        automation_id=automation.id,
        steps=[{"step_order": 0, "step_type": "SEND_DM", "config": {"message_template": "hi"}}],
    )
    publisher.published.clear()  # discard the WorkflowPublishedEvent, only care about the match below

    event = _comment_event(account_id, text="send guide")
    result = await service.process_comment_event(event)

    assert result is not None
    assert result.workflow_id == str(workflow.id)
    assert result.workflow_version == 1
    assert publisher.published[0].workflow_id == str(workflow.id)


async def test_matched_event_has_no_workflow_reference_for_legacy_automation(db_session, redis_client):
    service, publisher = _make_service(db_session, redis_client)
    account_id = uuid.uuid4()
    await service.create_automation(
        user_id=uuid.uuid4(),
        instagram_account_id=account_id,
        keyword="guide",
        match_type=MatchType.CONTAINS,
        message_template="hi",
    )

    event = _comment_event(account_id, text="send guide")
    result = await service.process_comment_event(event)

    assert result.workflow_id is None
    assert result.workflow_version is None


# ----------------------------------------------------------------------
# ANY_COMMENT — matches every valid comment, no keyword required
# ----------------------------------------------------------------------


async def test_create_any_comment_without_keyword_defaults_to_label(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    automation = await service.create_automation(
        user_id=uuid.uuid4(),
        instagram_account_id=uuid.uuid4(),
        keyword=None,
        match_type=MatchType.ANY_COMMENT,
        message_template="hi",
    )

    assert automation.keyword == ANY_COMMENT_DEFAULT_LABEL


async def test_create_any_comment_with_custom_keyword_label_is_preserved(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    automation = await service.create_automation(
        user_id=uuid.uuid4(),
        instagram_account_id=uuid.uuid4(),
        keyword="Catch all comments",
        match_type=MatchType.ANY_COMMENT,
        message_template="hi",
    )

    assert automation.keyword == "Catch all comments"


async def test_create_second_any_comment_with_default_label_conflicts(db_session, redis_client):
    """Reuses the existing normalized_keyword uniqueness index unmodified -
    two simultaneously-active ANY_COMMENT automations on the same account/
    media scope with the same (default) label collide exactly like two
    identical-keyword CONTAINS automations would today."""
    from sqlalchemy.exc import IntegrityError

    service, _ = _make_service(db_session, redis_client)
    account_id = uuid.uuid4()
    await service.create_automation(
        user_id=uuid.uuid4(), instagram_account_id=account_id, keyword=None,
        match_type=MatchType.ANY_COMMENT, message_template="hi",
    )

    with pytest.raises(IntegrityError):
        await service.create_automation(
            user_id=uuid.uuid4(), instagram_account_id=account_id, keyword=None,
            match_type=MatchType.ANY_COMMENT, message_template="hi",
        )


async def test_create_second_any_comment_with_distinct_custom_label_succeeds(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    account_id = uuid.uuid4()
    await service.create_automation(
        user_id=uuid.uuid4(), instagram_account_id=account_id, keyword=None,
        match_type=MatchType.ANY_COMMENT, message_template="hi",
    )

    second = await service.create_automation(
        user_id=uuid.uuid4(), instagram_account_id=account_id, keyword="Catch all comments",
        match_type=MatchType.ANY_COMMENT, message_template="hi",
    )
    assert second.keyword == "Catch all comments"


async def test_update_keyword_automation_to_any_comment_preserves_existing_keyword_as_label(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation = await service.create_automation(
        user_id=user_id, instagram_account_id=uuid.uuid4(), keyword="price",
        match_type=MatchType.CONTAINS, message_template="hi",
    )

    updated = await service.update_automation(user_id=user_id, automation_id=automation.id, match_type=MatchType.ANY_COMMENT)

    assert updated.keyword == "price"
    assert updated.match_type == MatchType.ANY_COMMENT


async def test_update_any_comment_back_to_keyword_type_requires_real_keyword(db_session, redis_client):
    service, _ = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    automation = await service.create_automation(
        user_id=user_id, instagram_account_id=uuid.uuid4(), keyword=None,
        match_type=MatchType.ANY_COMMENT, message_template="hi",
    )

    updated = await service.update_automation(
        user_id=user_id, automation_id=automation.id, match_type=MatchType.CONTAINS, keyword="price"
    )
    assert updated.keyword == "price"
    assert updated.match_type == MatchType.CONTAINS


async def test_process_comment_event_any_comment_matches_and_publishes(db_session, redis_client):
    service, publisher = _make_service(db_session, redis_client)
    account_id = uuid.uuid4()
    await service.create_automation(
        user_id=uuid.uuid4(), instagram_account_id=account_id, keyword=None,
        match_type=MatchType.ANY_COMMENT, message_template="Hi {{username}}, thanks for {{keyword}}!",
    )
    event = _comment_event(account_id, text="🔥")

    result = await service.process_comment_event(event)

    assert result is not None
    assert len(publisher.published) == 1
    assert publisher.published[0].matched_keyword == ANY_COMMENT_DEFAULT_LABEL
    assert publisher.published[0].message == f"Hi creator_fan, thanks for {ANY_COMMENT_DEFAULT_LABEL}!"


async def test_any_comment_respects_cooldown(db_session, redis_client):
    service, publisher = _make_service(db_session, redis_client)
    account_id = uuid.uuid4()
    await service.create_automation(
        user_id=uuid.uuid4(), instagram_account_id=account_id, keyword=None,
        match_type=MatchType.ANY_COMMENT, message_template="hi", cooldown_seconds=60,
    )
    commenter_id = f"user-{uuid.uuid4().hex[:8]}"

    first = await service.process_comment_event(_comment_event(account_id, text="hello", commenter_id=commenter_id))
    assert first is not None

    with pytest.raises(CooldownActive):
        await service.process_comment_event(_comment_event(account_id, text="anything else", commenter_id=commenter_id))
    assert len(publisher.published) == 1


async def test_any_comment_respects_trigger_limit(db_session, redis_client):
    service, publisher = _make_service(db_session, redis_client)
    account_id = uuid.uuid4()
    await service.create_automation(
        user_id=uuid.uuid4(), instagram_account_id=account_id, keyword=None,
        match_type=MatchType.ANY_COMMENT, message_template="hi", max_triggers_per_user=1,
    )
    commenter_id = f"user-{uuid.uuid4().hex[:8]}"

    await service.process_comment_event(_comment_event(account_id, text="hello", commenter_id=commenter_id))
    with pytest.raises(TriggerLimitExceeded):
        await service.process_comment_event(_comment_event(account_id, text="hi again", commenter_id=commenter_id))
    assert len(publisher.published) == 1


async def test_any_comment_respects_automation_runs_limit(db_session, redis_client):
    service, publisher = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    account_id = uuid.uuid4()
    await service.create_automation(
        user_id=user_id, instagram_account_id=account_id, keyword=None,
        match_type=MatchType.ANY_COMMENT, message_template="hi",
    )
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(subscription_active=True, limits={"automation_runs": 1}).model_dump(mode="json"),
    )

    first = await service.process_comment_event(_comment_event(account_id, text="hello", commenter_id="fan-1"))
    assert first is not None

    with pytest.raises(UsageLimitExceededException) as exc_info:
        await service.process_comment_event(_comment_event(account_id, text="hi", commenter_id="fan-2"))
    assert exc_info.value.metric == "automation_runs"
    assert len(publisher.published) == 1


async def test_any_comment_dry_run_does_not_publish(db_session, redis_client):
    service, publisher = _make_service(db_session, redis_client)
    account_id = uuid.uuid4()
    await service.create_automation(
        user_id=uuid.uuid4(), instagram_account_id=account_id, keyword=None,
        match_type=MatchType.ANY_COMMENT, message_template="hi", dry_run=True,
    )
    event = _comment_event(account_id, text="😍😍")

    result = await service.process_comment_event(event)

    assert result is not None
    assert result.dry_run is True
    assert publisher.published == []
