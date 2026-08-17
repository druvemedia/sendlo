"""Integration tests for `NotificationTemplateVersionRepository`."""

import uuid

import pytest

from app.models.enums import Channel, PreferenceTier, TemplateCategory, TemplateVersionStatus
from app.models.notification_template import NotificationTemplate
from app.models.notification_template_version import NotificationTemplateVersion
from app.repositories.notification_template_repository import NotificationTemplateRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository

pytestmark = pytest.mark.asyncio


async def _make_template(db_session, **overrides) -> NotificationTemplate:
    defaults = dict(
        notification_key=f"key-{uuid.uuid4().hex[:8]}", channel=Channel.EMAIL, name="Test",
        category=TemplateCategory.SYSTEM, preference_tier=PreferenceTier.OPTIONAL,
    )
    defaults.update(overrides)
    return await NotificationTemplateRepository(db_session).create(NotificationTemplate(**defaults))


async def test_next_version_number_starts_at_one(db_session):
    template = await _make_template(db_session)
    repo = NotificationTemplateVersionRepository(db_session)
    assert await repo.next_version_number(template.id) == 1


async def test_next_version_number_increments(db_session):
    template = await _make_template(db_session)
    repo = NotificationTemplateVersionRepository(db_session)
    await repo.create(
        NotificationTemplateVersion(
            template_id=template.id, version_number=1, status=TemplateVersionStatus.DRAFT,
            content={"subject": "a"}, created_by=uuid.uuid4(),
        )
    )
    assert await repo.next_version_number(template.id) == 2


async def test_get_published_for_template_returns_none_when_no_published_version(db_session):
    template = await _make_template(db_session)
    repo = NotificationTemplateVersionRepository(db_session)
    await repo.create(
        NotificationTemplateVersion(
            template_id=template.id, version_number=1, status=TemplateVersionStatus.DRAFT,
            content={"subject": "a"}, created_by=uuid.uuid4(),
        )
    )
    assert await repo.get_published_for_template(template.id) is None


async def test_get_published_for_template_returns_the_published_version(db_session):
    template = await _make_template(db_session)
    repo = NotificationTemplateVersionRepository(db_session)
    await repo.create(
        NotificationTemplateVersion(
            template_id=template.id, version_number=1, status=TemplateVersionStatus.ARCHIVED,
            content={"subject": "old"}, created_by=uuid.uuid4(),
        )
    )
    published = await repo.create(
        NotificationTemplateVersion(
            template_id=template.id, version_number=2, status=TemplateVersionStatus.PUBLISHED,
            content={"subject": "new"}, created_by=uuid.uuid4(),
        )
    )

    found = await repo.get_published_for_template(template.id)
    assert found is not None
    assert found.id == published.id
