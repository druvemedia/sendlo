"""`NotificationTemplateService` — create/publish/rollback/preview/
test-send orchestration (plan §6a/§11). `test_send` uses a fake
`EmailProvider` (no real SMTP call)."""

import uuid

import pytest

from app.models.enums import Channel, DeliveryStatus, PreferenceTier, TemplateCategory, TemplateVersionStatus
from app.providers.base import ProviderResult
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_template_repository import NotificationTemplateRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from app.services.notification_template_service import NotificationTemplateService
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException

pytestmark = pytest.mark.asyncio


class _FakeEmailProvider:
    def __init__(self, *, result: ProviderResult) -> None:
        self._result = result
        self.sent: list[dict] = []

    async def send(self, *, to, subject, html_body, text_body):
        self.sent.append({"to": to, "subject": subject})
        return self._result


def _service(db_session, *, email_provider=None) -> NotificationTemplateService:
    return NotificationTemplateService(
        template_repo=NotificationTemplateRepository(db_session),
        version_repo=NotificationTemplateVersionRepository(db_session),
        delivery_repo=NotificationDeliveryRepository(db_session),
        email_provider=email_provider or _FakeEmailProvider(result=ProviderResult(success=True)),
    )


async def test_create_template(db_session):
    service = _service(db_session)
    template = await service.create_template(
        notification_key="test_create", channel=Channel.EMAIL, name="Test", category=TemplateCategory.SYSTEM,
        preference_tier=PreferenceTier.OPTIONAL,
    )
    assert template.id is not None
    assert template.is_system is False


async def test_create_template_duplicate_key_channel_conflicts(db_session):
    service = _service(db_session)
    await service.create_template(
        notification_key="test_dup", channel=Channel.EMAIL, name="Test", category=TemplateCategory.SYSTEM,
        preference_tier=PreferenceTier.OPTIONAL,
    )
    with pytest.raises(ConflictException):
        await service.create_template(
            notification_key="test_dup", channel=Channel.EMAIL, name="Test 2", category=TemplateCategory.SYSTEM,
            preference_tier=PreferenceTier.OPTIONAL,
        )


async def test_create_version_rejects_unknown_variable(db_session):
    # NOT `notification_key="workflow_failed"` — Gate 5's migration seeds a
    # real `workflow_failed`/PUSH row, and this test's whole point is
    # exercising `create_version`'s variable-allowlist check on a fresh
    # key, not colliding with real seed data (same class of fix
    # `test_models.py`'s `_template()` helper already documents).
    service = _service(db_session)
    template = await service.create_template(
        notification_key="test_unknown_variable_key", channel=Channel.PUSH, name="Test",
        category=TemplateCategory.AUTOMATION, preference_tier=PreferenceTier.OPTIONAL,
    )
    with pytest.raises(ValidationException):
        await service.create_version(
            # `body` present (so this fails on the UNKNOWN VARIABLE this
            # test is actually about, not Gate 5's new PUSH content-shape
            # check for a missing 'body') — see `test_push_content_requires_
            # title_and_body` below for that separate concern.
            template_id=template.id, content={"title": "Hi {{user_name}}", "body": "b"}, created_by=uuid.uuid4()
        )


async def test_push_content_requires_title_and_body(db_session):
    service = _service(db_session)
    template = await service.create_template(
        notification_key="test_push_shape", channel=Channel.PUSH, name="Test", category=TemplateCategory.AUTOMATION,
        preference_tier=PreferenceTier.OPTIONAL,
    )
    with pytest.raises(ValidationException):
        await service.create_version(template_id=template.id, content={"title": "t"}, created_by=uuid.uuid4())


async def test_push_preview_renders_title_body_deep_link(db_session):
    service = _service(db_session)
    template = await service.create_template(
        notification_key="test_push_preview", channel=Channel.PUSH, name="Test",
        category=TemplateCategory.AUTOMATION, preference_tier=PreferenceTier.OPTIONAL,
    )
    v1 = await service.create_version(
        template_id=template.id, content={"title": "Hi there", "body": "b", "deep_link": None, "image_url": None},
        created_by=uuid.uuid4(),
    )
    await service.publish_version(template_id=template.id, version_id=v1.id)

    result = await service.preview(template_id=template.id, version_id=None, variables={})

    assert result["channel"] == "PUSH"
    assert result["title"] == "Hi there"
    assert result["body"] == "b"


async def test_publish_then_republish_archives_the_old_version(db_session):
    service = _service(db_session)
    template = await service.create_template(
        notification_key="test_publish", channel=Channel.EMAIL, name="Test", category=TemplateCategory.SYSTEM,
        preference_tier=PreferenceTier.OPTIONAL,
    )
    v1 = await service.create_version(template_id=template.id, content={"subject": "v1", "blocks": []}, created_by=uuid.uuid4())
    await service.publish_version(template_id=template.id, version_id=v1.id)
    v2 = await service.create_version(template_id=template.id, content={"subject": "v2", "blocks": []}, created_by=uuid.uuid4())

    await service.publish_version(template_id=template.id, version_id=v2.id)

    await db_session.refresh(v1)
    await db_session.refresh(v2)
    assert v1.status == TemplateVersionStatus.ARCHIVED
    assert v2.status == TemplateVersionStatus.PUBLISHED
    active = await NotificationTemplateVersionRepository(db_session).get_published_for_template(template.id)
    assert active.id == v2.id


async def test_rollback_creates_a_new_version_copying_old_content(db_session):
    service = _service(db_session)
    template = await service.create_template(
        notification_key="test_rollback", channel=Channel.EMAIL, name="Test", category=TemplateCategory.SYSTEM,
        preference_tier=PreferenceTier.OPTIONAL,
    )
    v1 = await service.create_version(template_id=template.id, content={"subject": "original", "blocks": []}, created_by=uuid.uuid4())
    await service.publish_version(template_id=template.id, version_id=v1.id)
    v2 = await service.create_version(template_id=template.id, content={"subject": "bad edit", "blocks": []}, created_by=uuid.uuid4())
    await service.publish_version(template_id=template.id, version_id=v2.id)

    rolled_back = await service.rollback_to_version(template_id=template.id, version_id=v1.id, created_by=uuid.uuid4())

    assert rolled_back.id != v1.id  # a NEW version, not the old row republished
    assert rolled_back.version_number == 3
    assert rolled_back.content == {"subject": "original", "blocks": []}
    assert rolled_back.status == TemplateVersionStatus.PUBLISHED
    await db_session.refresh(v1)
    assert v1.content == {"subject": "original", "blocks": []}  # history untouched


async def test_preview_uses_published_version_by_default(db_session):
    """Variable substitution itself is covered exhaustively in
    `test_email_renderer.py` — this test is only about version selection,
    so its content deliberately has no `{{token}}` (a fresh test-only
    `notification_key` has an empty variable allowlist, per
    `app/core/variable_allowlist.py`)."""
    service = _service(db_session)
    template = await service.create_template(
        notification_key="test_preview", channel=Channel.EMAIL, name="Test", category=TemplateCategory.SYSTEM,
        preference_tier=PreferenceTier.OPTIONAL,
    )
    v1 = await service.create_version(
        template_id=template.id, content={"subject": "Hi there", "blocks": []}, created_by=uuid.uuid4()
    )
    await service.publish_version(template_id=template.id, version_id=v1.id)

    result = await service.preview(template_id=template.id, version_id=None, variables={})
    assert result["subject"] == "Hi there"


async def test_preview_without_published_version_raises_not_found(db_session):
    service = _service(db_session)
    template = await service.create_template(
        notification_key="test_no_publish", channel=Channel.EMAIL, name="Test", category=TemplateCategory.SYSTEM,
        preference_tier=PreferenceTier.OPTIONAL,
    )
    with pytest.raises(NotFoundException):
        await service.preview(template_id=template.id, version_id=None, variables={})


async def test_test_send_writes_a_sent_delivery_row_on_success(db_session):
    provider = _FakeEmailProvider(result=ProviderResult(success=True))
    service = _service(db_session, email_provider=provider)
    template = await service.create_template(
        notification_key="test_send_ok", channel=Channel.EMAIL, name="Test", category=TemplateCategory.SYSTEM,
        preference_tier=PreferenceTier.OPTIONAL,
    )
    v1 = await service.create_version(template_id=template.id, content={"subject": "Hi", "blocks": []}, created_by=uuid.uuid4())
    await service.publish_version(template_id=template.id, version_id=v1.id)

    admin_id = uuid.uuid4()
    delivery = await service.test_send(
        template_id=template.id, admin_user_id=admin_id, to_email="admin@example.com", variables={}
    )

    assert delivery.status == DeliveryStatus.SENT
    assert delivery.recipient_admin_user_id == admin_id
    assert delivery.attempts == 1
    assert provider.sent[0]["to"] == "admin@example.com"


async def test_test_send_writes_a_failed_delivery_row_on_provider_failure(db_session):
    provider = _FakeEmailProvider(result=ProviderResult(success=False, error="rejected", retryable=False))
    service = _service(db_session, email_provider=provider)
    template = await service.create_template(
        notification_key="test_send_fail", channel=Channel.EMAIL, name="Test", category=TemplateCategory.SYSTEM,
        preference_tier=PreferenceTier.OPTIONAL,
    )
    v1 = await service.create_version(template_id=template.id, content={"subject": "Hi", "blocks": []}, created_by=uuid.uuid4())
    await service.publish_version(template_id=template.id, version_id=v1.id)

    delivery = await service.test_send(
        template_id=template.id, admin_user_id=uuid.uuid4(), to_email="admin@example.com", variables={}
    )

    assert delivery.status == DeliveryStatus.FAILED
    assert delivery.last_error == "rejected"
