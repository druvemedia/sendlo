"""Usage & Limits Tracking, Phase 8: `get_or_create_current_period`'s
lazy-rollover behavior — no explicit trigger, just "does the last-known
current row match `current_usage_period()` right now."
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.usage_period import UsagePeriod
from app.repositories.usage_period_repository import UsagePeriodRepository
from app.services.usage_period_service import get_or_create_current_period
from sendlo_shared.usage import current_usage_period

pytestmark = pytest.mark.asyncio


async def test_creates_a_fresh_period_for_a_brand_new_user(db_session):
    repo = UsagePeriodRepository(db_session)
    user_id = uuid.uuid4()

    period = await get_or_create_current_period(repo, user_id)

    expected_start, expected_end = current_usage_period()
    assert period.user_id == user_id
    assert period.period_start == expected_start
    assert period.period_end == expected_end
    assert period.is_current is True


async def test_returns_the_same_row_when_still_in_the_current_month(db_session):
    repo = UsagePeriodRepository(db_session)
    user_id = uuid.uuid4()

    first = await get_or_create_current_period(repo, user_id)
    second = await get_or_create_current_period(repo, user_id)

    assert second.id == first.id


async def test_supersedes_a_stale_period_and_creates_a_new_current_one(db_session):
    """Simulates a user whose last-known 'current' row is from an earlier
    calendar month (as if this is the first event processed for them since
    the month rolled over) - no explicit rollover trigger needed, this is
    detected and fixed the next time any event lands for that user."""
    repo = UsagePeriodRepository(db_session)
    user_id = uuid.uuid4()
    stale_start = datetime(2020, 1, 1, tzinfo=timezone.utc)
    stale = await repo.create(
        UsagePeriod(
            user_id=user_id, period_start=stale_start, period_end=stale_start + timedelta(days=31), is_current=True
        )
    )

    current = await get_or_create_current_period(repo, user_id)

    assert current.id != stale.id
    expected_start, _ = current_usage_period()
    assert current.period_start == expected_start
    assert current.is_current is True

    await db_session.refresh(stale)
    assert stale.is_current is False
