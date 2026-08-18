"""Integration tests for `NotificationCampaignRepository` (Gate 7)."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.enums import CampaignStatus
from app.models.notification_campaign import NotificationCampaign
from app.repositories.notification_campaign_repository import NotificationCampaignRepository

pytestmark = pytest.mark.asyncio


def _campaign(**overrides) -> NotificationCampaign:
    defaults = dict(
        name="Test Campaign", created_by=uuid.uuid4(), notification_key="test_campaign_key",
        segment_filter={}, channels=["EMAIL"], idempotency_key=f"idem-{uuid.uuid4()}",
    )
    defaults.update(overrides)
    return NotificationCampaign(**defaults)


async def test_create_and_get_by_id(db_session):
    repo = NotificationCampaignRepository(db_session)
    campaign = await repo.create(_campaign())
    fetched = await repo.get_by_id(campaign.id)
    assert fetched is not None
    assert fetched.status == CampaignStatus.DRAFT
    assert fetched.next_batch_offset == 0


async def test_get_by_idempotency_key(db_session):
    repo = NotificationCampaignRepository(db_session)
    key = f"idem-{uuid.uuid4()}"
    created = await repo.create(_campaign(idempotency_key=key))

    fetched = await repo.get_by_idempotency_key(key)
    assert fetched is not None
    assert fetched.id == created.id
    assert await repo.get_by_idempotency_key("does-not-exist") is None


async def test_idempotency_key_unique_enforced(db_session):
    from sqlalchemy.exc import IntegrityError

    repo = NotificationCampaignRepository(db_session)
    key = f"idem-{uuid.uuid4()}"
    await repo.create(_campaign(idempotency_key=key))

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(_campaign(idempotency_key=key))
            await db_session.flush()


async def test_list_due_scheduled_matches_only_past_due_scheduled_campaigns(db_session):
    repo = NotificationCampaignRepository(db_session)
    now = datetime.now(timezone.utc)
    due = await repo.create(
        _campaign(status=CampaignStatus.SCHEDULED, scheduled_for=now - timedelta(minutes=1))
    )
    not_due = await repo.create(
        _campaign(status=CampaignStatus.SCHEDULED, scheduled_for=now + timedelta(days=1))
    )
    draft = await repo.create(_campaign(status=CampaignStatus.DRAFT, scheduled_for=now - timedelta(minutes=1)))

    hits = await repo.list_due_scheduled(now=now)
    hit_ids = {c.id for c in hits}

    assert due.id in hit_ids
    assert not_due.id not in hit_ids
    assert draft.id not in hit_ids


async def test_list_sending_only_returns_sending_status(db_session):
    repo = NotificationCampaignRepository(db_session)
    sending = await repo.create(_campaign(status=CampaignStatus.SENDING))
    completed = await repo.create(_campaign(status=CampaignStatus.COMPLETED))

    hits = await repo.list_sending()
    hit_ids = {c.id for c in hits}

    assert sending.id in hit_ids
    assert completed.id not in hit_ids


async def test_list_page_filters_by_status(db_session):
    repo = NotificationCampaignRepository(db_session)
    await repo.create(_campaign(status=CampaignStatus.DRAFT))
    await repo.create(_campaign(status=CampaignStatus.COMPLETED))

    items, total = await repo.list_page(offset=0, limit=100, status=CampaignStatus.COMPLETED)
    assert all(c.status == CampaignStatus.COMPLETED for c in items)
    assert total >= 1


async def test_save_persists_status_change(db_session):
    repo = NotificationCampaignRepository(db_session)
    campaign = await repo.create(_campaign())
    campaign.status = CampaignStatus.CANCELLED
    campaign.cancelled_at = datetime.now(timezone.utc)

    saved = await repo.save(campaign)

    assert saved.status == CampaignStatus.CANCELLED
    assert saved.cancelled_at is not None
