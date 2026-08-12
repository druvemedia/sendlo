"""Service-layer tests for `MessageTemplateService` — variable extraction/
validation and ownership checks — against the real (migrated) `automation`
schema.
"""

import uuid

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.models.enums import MessageTemplateType
from app.repositories.message_template_repository import MessageTemplateRepository
from app.services.message_template_service import MessageTemplateService
from sendlo_shared.cache import EntitlementCacheEntry, entitlement_cache_key
from sendlo_shared.exceptions import NotFoundException, UsageLimitExceededException, ValidationException
from sendlo_shared.redis import RedisClient

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(get_settings().redis_url)
    yield client
    await client.close()


def _make_service(db_session, redis_client) -> MessageTemplateService:
    return MessageTemplateService(template_repo=MessageTemplateRepository(db_session), redis_client=redis_client)


async def test_create_template_rejects_once_free_tier_limit_reached(db_session, redis_client):
    """Usage & Limits Tracking, Phase 5: FREE_TIER_LIMITS['message_templates'] = 10."""
    service = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    for i in range(10):
        await service.create_template(user_id=user_id, name=f"T{i}", content="hi")

    with pytest.raises(UsageLimitExceededException) as exc_info:
        await service.create_template(user_id=user_id, name="T11", content="hi")
    assert exc_info.value.metric == "message_templates"
    assert exc_info.value.limit == 10


async def test_create_template_respects_a_higher_entitlement_cache_limit(db_session, redis_client):
    service = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(subscription_active=True, limits={"message_templates": 1}).model_dump(mode="json"),
    )
    await service.create_template(user_id=user_id, name="Only one", content="hi")

    with pytest.raises(UsageLimitExceededException):
        await service.create_template(user_id=user_id, name="Second", content="hi")


async def test_create_extracts_variables_in_first_occurrence_order(db_session, redis_client):
    service = _make_service(db_session, redis_client)

    template = await service.create_template(
        user_id=uuid.uuid4(),
        name="Free PDF",
        content="Hi {{username}}, here's your {{keyword}} link: {{link}} - {{username}} again",
    )

    assert template.variables == ["username", "keyword", "link"]


async def test_create_rejects_unknown_variable(db_session, redis_client):
    service = _make_service(db_session, redis_client)

    with pytest.raises(ValidationException):
        await service.create_template(
            user_id=uuid.uuid4(), name="Bad", content="Hi {{first_name}}"
        )


async def test_create_rejects_empty_name(db_session, redis_client):
    service = _make_service(db_session, redis_client)

    with pytest.raises(ValidationException):
        await service.create_template(user_id=uuid.uuid4(), name="   ", content="hi")


async def test_create_with_explicit_type(db_session, redis_client):
    service = _make_service(db_session, redis_client)

    template = await service.create_template(
        user_id=uuid.uuid4(), name="Reply", content="Thanks!", type=MessageTemplateType.PUBLIC_REPLY
    )

    assert template.type == MessageTemplateType.PUBLIC_REPLY


async def test_get_template_rejects_other_users_template(db_session, redis_client):
    service = _make_service(db_session, redis_client)
    template = await service.create_template(user_id=uuid.uuid4(), name="T", content="hi")

    with pytest.raises(NotFoundException):
        await service.get_template(user_id=uuid.uuid4(), template_id=template.id)


async def test_update_template_recomputes_variables(db_session, redis_client):
    service = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    template = await service.create_template(user_id=user_id, name="T", content="Hi {{username}}")

    updated = await service.update_template(
        user_id=user_id, template_id=template.id, content="Link: {{link}}"
    )

    assert updated.variables == ["link"]


async def test_update_template_rejects_unknown_variable(db_session, redis_client):
    service = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    template = await service.create_template(user_id=user_id, name="T", content="hi")

    with pytest.raises(ValidationException):
        await service.update_template(
            user_id=user_id, template_id=template.id, content="{{not_a_real_variable}}"
        )


async def test_update_template_leaves_untouched_fields_alone(db_session, redis_client):
    service = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    template = await service.create_template(user_id=user_id, name="Original", content="hi")

    updated = await service.update_template(user_id=user_id, template_id=template.id, name="Renamed")

    assert updated.name == "Renamed"
    assert updated.content == "hi"


async def test_delete_template_is_soft_and_hides_from_get(db_session, redis_client):
    service = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    template = await service.create_template(user_id=user_id, name="T", content="hi")

    await service.delete_template(user_id=user_id, template_id=template.id)

    with pytest.raises(NotFoundException):
        await service.get_template(user_id=user_id, template_id=template.id)


async def test_list_templates_returns_only_own(db_session, redis_client):
    service = _make_service(db_session, redis_client)
    user_id = uuid.uuid4()
    await service.create_template(user_id=user_id, name="Mine", content="hi")
    await service.create_template(user_id=uuid.uuid4(), name="Not mine", content="hi")

    results = await service.list_templates(user_id=user_id)

    assert [t.name for t in results] == ["Mine"]
