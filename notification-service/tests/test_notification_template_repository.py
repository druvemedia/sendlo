"""Integration test for `NotificationTemplateRepository.count_by_channel`
(Gate 8 dashboard — templates-per-channel breakdown)."""

import uuid

import pytest

from app.models.enums import Channel, PreferenceTier, TemplateCategory
from app.models.notification_template import NotificationTemplate
from app.repositories.notification_template_repository import NotificationTemplateRepository

pytestmark = pytest.mark.asyncio


def _template(**overrides) -> NotificationTemplate:
    key = f"gate8-template-{uuid.uuid4().hex[:8]}"
    defaults = dict(
        notification_key=key, channel=Channel.EMAIL, name="Test", category=TemplateCategory.PRODUCT,
        preference_tier=PreferenceTier.OPTIONAL,
    )
    defaults.update(overrides)
    return NotificationTemplate(**defaults)


async def test_count_by_channel_includes_every_enum_value_and_reflects_created_rows(db_session):
    """Delta-asserted — table-wide, shared dev DB, same convention as
    `SubscriptionRepository.count_by_status`'s own test."""
    repo = NotificationTemplateRepository(db_session)

    before = await repo.count_by_channel()
    assert set(before.keys()) == {c.value for c in Channel}

    key = f"gate8-template-{uuid.uuid4().hex[:8]}"
    await repo.create(_template(notification_key=key, channel=Channel.EMAIL))
    await repo.create(_template(notification_key=key, channel=Channel.PUSH))
    await repo.create(_template(notification_key=f"{key}-2", channel=Channel.PUSH))

    after = await repo.count_by_channel()
    assert after["EMAIL"] - before["EMAIL"] == 1
    assert after["PUSH"] - before["PUSH"] == 2
