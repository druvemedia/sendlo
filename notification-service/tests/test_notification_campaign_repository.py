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


async def test_count_by_status_includes_every_enum_value_and_reflects_created_rows(db_session):
    """Gate 8 dashboard — table-wide, no scope possible, so asserted by
    delta (before/after) same convention as `SubscriptionRepository.
    count_by_status`'s own test, since other test runs share this DB."""
    repo = NotificationCampaignRepository(db_session)

    before = await repo.count_by_status()
    assert set(before.keys()) == {s.value for s in CampaignStatus}

    await repo.create(_campaign(status=CampaignStatus.DRAFT))
    await repo.create(_campaign(status=CampaignStatus.DRAFT))
    await repo.create(_campaign(status=CampaignStatus.COMPLETED))

    after = await repo.count_by_status()
    assert after["DRAFT"] - before["DRAFT"] == 2
    assert after["COMPLETED"] - before["COMPLETED"] == 1


async def test_count_overdue_scheduled_only_counts_past_the_grace_window(db_session):
    """Gate 8 worker-health signal — delta-asserted, same shared-dev-DB
    reasoning as the `count_by_status` test above."""
    repo = NotificationCampaignRepository(db_session)
    now = datetime.now(timezone.utc)

    before = await repo.count_overdue_scheduled(now=now, overdue_after_seconds=60)
    await repo.create(_campaign(status=CampaignStatus.SCHEDULED, scheduled_for=now - timedelta(minutes=10)))
    await repo.create(_campaign(status=CampaignStatus.SCHEDULED, scheduled_for=now - timedelta(seconds=5)))
    await repo.create(_campaign(status=CampaignStatus.DRAFT, scheduled_for=now - timedelta(minutes=10)))
    after = await repo.count_overdue_scheduled(now=now, overdue_after_seconds=60)

    # Only the first (SCHEDULED, 10min past due) clears the 60s grace
    # window — the second is due but not yet overdue, the third isn't
    # SCHEDULED at all.
    assert after - before == 1


async def test_remove_recipient_for_user_strips_the_id_but_keeps_the_campaign(db_session):
    """Gate 9 hard-delete saga step — the campaign definition itself is
    shared/global and must survive; only this one user's reference in the
    frozen audience snapshot is removed."""
    repo = NotificationCampaignRepository(db_session)
    target, other_a, other_b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    campaign = await repo.create(
        _campaign(resolved_recipient_ids=[str(other_a), str(target), str(other_b)], next_batch_offset=0)
    )

    updated = await repo.remove_recipient_for_user(target)

    assert updated == 1
    fetched = await repo.get_by_id(campaign.id)
    assert fetched is not None  # campaign itself survives
    assert str(target) not in fetched.resolved_recipient_ids
    assert set(fetched.resolved_recipient_ids) == {str(other_a), str(other_b)}


async def test_remove_recipient_for_user_decrements_offset_when_removed_entry_was_already_processed(db_session):
    """Removing an entry BEFORE `next_batch_offset` (already processed by
    the batch worker) must decrement the offset by one, or the cursor would
    silently skip whoever now sits at the old offset position."""
    repo = NotificationCampaignRepository(db_session)
    target, second, third = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    # target is index 0 (already processed — offset is 2, past both target and second).
    campaign = await repo.create(
        _campaign(resolved_recipient_ids=[str(target), str(second), str(third)], next_batch_offset=2)
    )

    await repo.remove_recipient_for_user(target)

    fetched = await repo.get_by_id(campaign.id)
    assert fetched.resolved_recipient_ids == [str(second), str(third)]
    assert fetched.next_batch_offset == 1  # decremented — "1 of the remaining 2 already processed"


async def test_remove_recipient_for_user_leaves_offset_unchanged_when_entry_was_not_yet_processed(db_session):
    """Removing an entry AT-OR-AFTER `next_batch_offset` (not yet reached
    by the batch worker) must NOT change the offset — the cursor still
    correctly points at "next unprocessed" once the list shifts left."""
    repo = NotificationCampaignRepository(db_session)
    first, target, third = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    # first is already processed (offset 1); target (index 1) and third are not.
    campaign = await repo.create(
        _campaign(resolved_recipient_ids=[str(first), str(target), str(third)], next_batch_offset=1)
    )

    await repo.remove_recipient_for_user(target)

    fetched = await repo.get_by_id(campaign.id)
    assert fetched.resolved_recipient_ids == [str(first), str(third)]
    assert fetched.next_batch_offset == 1  # unchanged — third correctly slides into the "next" position


async def test_remove_recipient_for_user_is_a_safe_no_op_when_not_a_recipient_anywhere(db_session):
    repo = NotificationCampaignRepository(db_session)
    await repo.create(_campaign(resolved_recipient_ids=[str(uuid.uuid4())]))

    assert await repo.remove_recipient_for_user(uuid.uuid4()) == 0


async def test_remove_recipient_for_user_ignores_campaigns_with_no_resolved_recipients(db_session):
    """DRAFT campaigns (no audience committed yet) have `resolved_recipient_
    ids=None` — must not error on the containment check against NULL."""
    repo = NotificationCampaignRepository(db_session)
    await repo.create(_campaign())  # resolved_recipient_ids defaults to None

    assert await repo.remove_recipient_for_user(uuid.uuid4()) == 0
