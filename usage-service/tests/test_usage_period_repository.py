"""Usage & Limits Tracking, Phase 4 (scaffold): pins that the schema/models/
repositories actually work against the real, migrated `usage` schema —
period-rollover business rules are Phase 8's job, this only proves the
plumbing.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.usage_period import UsagePeriod
from app.repositories.usage_period_repository import UsagePeriodRepository

pytestmark = pytest.mark.asyncio


async def _make_period(db_session, *, user_id: uuid.UUID, is_current: bool = True) -> UsagePeriod:
    now = datetime.now(timezone.utc)
    period = UsagePeriod(
        user_id=user_id,
        subscription_id=uuid.uuid4(),
        period_start=now,
        period_end=now + timedelta(days=30),
        is_current=is_current,
    )
    return await UsagePeriodRepository(db_session).create(period)


async def test_create_and_get_current_for_user(db_session):
    user_id = uuid.uuid4()
    period = await _make_period(db_session, user_id=user_id)

    current = await UsagePeriodRepository(db_session).get_current_for_user(user_id)

    assert current is not None
    assert current.id == period.id
    assert current.is_current is True


async def test_get_current_for_user_returns_none_when_no_period_exists(db_session):
    result = await UsagePeriodRepository(db_session).get_current_for_user(uuid.uuid4())
    assert result is None


async def test_mark_superseded_flips_is_current_off(db_session):
    user_id = uuid.uuid4()
    old_period = await _make_period(db_session, user_id=user_id)
    repo = UsagePeriodRepository(db_session)

    await repo.mark_superseded(user_id)
    await db_session.refresh(old_period)

    assert old_period.is_current is False
    assert await repo.get_current_for_user(user_id) is None


async def test_two_users_can_each_have_their_own_current_period(db_session):
    """The partial unique index is scoped per-user, not global."""
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    await _make_period(db_session, user_id=user_a)
    await _make_period(db_session, user_id=user_b)
    repo = UsagePeriodRepository(db_session)

    assert (await repo.get_current_for_user(user_a)) is not None
    assert (await repo.get_current_for_user(user_b)) is not None
