"""Tests for `resolve_step_templates` — materializing `config["template_id"]`
into `config["message_template"]` before workflow validation/publish, ownership-
scoped via the same `MessageTemplateService` the `/message-templates` API uses.
"""

import uuid

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.repositories.message_template_repository import MessageTemplateRepository
from app.services.message_template_service import MessageTemplateService
from app.services.workflow_template_resolver import resolve_step_templates
from sendlo_shared.redis import RedisClient

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(get_settings().redis_url)
    yield client
    await client.close()


def _make_template_service(db_session, redis_client) -> MessageTemplateService:
    return MessageTemplateService(template_repo=MessageTemplateRepository(db_session), redis_client=redis_client)


def _step(step_order: int, step_type: str, config: dict) -> dict:
    return {"step_order": step_order, "step_type": step_type, "config": config}


async def test_resolves_template_id_into_message_template(db_session, redis_client):
    templates = _make_template_service(db_session, redis_client)
    user_id = uuid.uuid4()
    template = await templates.create_template(user_id=user_id, name="Welcome", content="Hi {{username}}!")

    steps = [_step(0, "SEND_DM", {"template_id": str(template.id)})]
    errors = await resolve_step_templates(steps, user_id=user_id, template_service=templates)

    assert errors == []
    assert steps[0]["config"]["message_template"] == "Hi {{username}}!"
    assert steps[0]["config"]["template_id"] == str(template.id)


async def test_public_reply_also_resolves(db_session, redis_client):
    templates = _make_template_service(db_session, redis_client)
    user_id = uuid.uuid4()
    template = await templates.create_template(user_id=user_id, name="Thanks", content="Thanks {{username}}!")

    steps = [_step(0, "PUBLIC_REPLY", {"template_id": str(template.id)})]
    errors = await resolve_step_templates(steps, user_id=user_id, template_service=templates)

    assert errors == []
    assert steps[0]["config"]["message_template"] == "Thanks {{username}}!"


async def test_steps_without_template_id_are_left_untouched(db_session, redis_client):
    templates = _make_template_service(db_session, redis_client)
    user_id = uuid.uuid4()

    steps = [_step(0, "SEND_DM", {"message_template": "Custom text"})]
    errors = await resolve_step_templates(steps, user_id=user_id, template_service=templates)

    assert errors == []
    assert steps[0]["config"] == {"message_template": "Custom text"}


async def test_non_message_step_types_are_ignored(db_session, redis_client):
    templates = _make_template_service(db_session, redis_client)
    user_id = uuid.uuid4()

    steps = [_step(0, "HIDE_COMMENT", {"template_id": str(uuid.uuid4())})]
    errors = await resolve_step_templates(steps, user_id=user_id, template_service=templates)

    assert errors == []
    assert "message_template" not in steps[0]["config"]


async def test_rejects_nonexistent_template(db_session, redis_client):
    templates = _make_template_service(db_session, redis_client)
    user_id = uuid.uuid4()

    steps = [_step(0, "SEND_DM", {"template_id": str(uuid.uuid4())})]
    errors = await resolve_step_templates(steps, user_id=user_id, template_service=templates)

    assert errors == [{"step": 0, "field": "template_id", "message": "Template not found"}]


async def test_rejects_another_users_template(db_session, redis_client):
    templates = _make_template_service(db_session, redis_client)
    owner_id = uuid.uuid4()
    template = await templates.create_template(user_id=owner_id, name="Mine", content="hi")

    steps = [_step(0, "SEND_DM", {"template_id": str(template.id)})]
    errors = await resolve_step_templates(steps, user_id=uuid.uuid4(), template_service=templates)

    assert errors == [{"step": 0, "field": "template_id", "message": "Template not found"}]


async def test_rejects_deleted_template(db_session, redis_client):
    templates = _make_template_service(db_session, redis_client)
    user_id = uuid.uuid4()
    template = await templates.create_template(user_id=user_id, name="Gone", content="hi")
    await templates.delete_template(user_id=user_id, template_id=template.id)

    steps = [_step(0, "SEND_DM", {"template_id": str(template.id)})]
    errors = await resolve_step_templates(steps, user_id=user_id, template_service=templates)

    assert errors == [{"step": 0, "field": "template_id", "message": "Template not found"}]


async def test_rejects_malformed_template_id(db_session, redis_client):
    templates = _make_template_service(db_session, redis_client)
    user_id = uuid.uuid4()

    steps = [_step(0, "SEND_DM", {"template_id": "not-a-uuid"})]
    errors = await resolve_step_templates(steps, user_id=user_id, template_service=templates)

    assert errors == [{"step": 0, "field": "template_id", "message": "template_id must be a valid UUID"}]


async def test_rejects_template_using_workflow_unsupported_variable(db_session, redis_client):
    """`{{creator_name}}` is valid on a `MessageTemplate` (5-token vocabulary)
    but isn't in `WORKFLOW_SUPPORTED_VARIABLES` (4-token) — selecting such a
    template for a workflow step must fail clearly rather than silently
    rendering the literal `{{creator_name}}` to a real fan."""
    templates = _make_template_service(db_session, redis_client)
    user_id = uuid.uuid4()
    template = await templates.create_template(user_id=user_id, name="Bio", content="Hi from {{creator_name}}")

    steps = [_step(0, "SEND_DM", {"template_id": str(template.id)})]
    errors = await resolve_step_templates(steps, user_id=user_id, template_service=templates)

    assert len(errors) == 1
    assert errors[0]["field"] == "template_id"
    assert "creator_name" in errors[0]["message"]
    assert "message_template" not in steps[0]["config"]


async def test_collects_errors_across_multiple_steps_not_fail_fast(db_session, redis_client):
    templates = _make_template_service(db_session, redis_client)
    user_id = uuid.uuid4()

    steps = [
        _step(0, "SEND_DM", {"template_id": str(uuid.uuid4())}),
        _step(1, "PUBLIC_REPLY", {"template_id": "also-not-a-uuid"}),
    ]
    errors = await resolve_step_templates(steps, user_id=user_id, template_service=templates)

    assert {e["step"] for e in errors} == {0, 1}


async def test_republish_pulls_latest_template_content(db_session, redis_client):
    """Each resolution reads the template's *current* content — the
    creator is bound to it live until whatever moment they actually
    publish, at which point the result is what gets frozen."""
    templates = _make_template_service(db_session, redis_client)
    user_id = uuid.uuid4()
    template = await templates.create_template(user_id=user_id, name="Promo", content="v1 text")

    steps = [_step(0, "SEND_DM", {"template_id": str(template.id)})]
    await resolve_step_templates(steps, user_id=user_id, template_service=templates)
    assert steps[0]["config"]["message_template"] == "v1 text"

    await templates.update_template(user_id=user_id, template_id=template.id, content="v2 text")

    steps_again = [_step(0, "SEND_DM", {"template_id": str(template.id)})]
    await resolve_step_templates(steps_again, user_id=user_id, template_service=templates)
    assert steps_again[0]["config"]["message_template"] == "v2 text"
