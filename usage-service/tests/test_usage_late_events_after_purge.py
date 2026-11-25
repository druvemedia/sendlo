"""H1 / L-1 (2026-11-25): after the account deletion's `usage-service` step has
purged a user, no event — delivered late, retried, or replayed from the
dead-letter queue — recreates a usage period or ledger row for them.

`usage.purged_subjects` (`sendlo_shared.purged_subjects`) holds a one-way hash
of the purged user id, written in the purge's transaction under the subject's
exclusive advisory lock; `handle_event` checks it under a shared lock in the
same transaction as its writes. Real Postgres; events are handed to
`handle_event` directly, exactly as `EventConsumer` (and a DLQ replay) does.
"""

import asyncio
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.db.session import database
from app.models.purged_subject import PurgedSubject
from app.models.usage_ledger import UsageLedger
from app.models.usage_period import UsagePeriod
from app.services.admin_purge_service import AdminPurgeService
from app.workers.usage_event_consumer import handle_event
from sendlo_shared.event_bus import AutomationMatchedEvent, DMSentEvent, PublicReplySentEvent
from sendlo_shared.purged_subjects import subject_hash
from sendlo_shared.redis import RedisClient
from sendlo_shared.usage import current_usage_period, resolve_consumption_keys
from app.core.config import get_settings

pytestmark = pytest.mark.asyncio


#: Ledger rows one event of each kind writes (a metric can consume more than one key).
DM_ROWS = len(resolve_consumption_keys("monthly_dm"))
ALL_KINDS_ROWS = DM_ROWS + len(resolve_consumption_keys("automation_runs")) + len(resolve_consumption_keys("monthly_comments"))


def _dm(user_id: uuid.UUID) -> DMSentEvent:
    return DMSentEvent(automation_id=str(uuid.uuid4()), user_id=str(user_id), instagram_account_id=str(uuid.uuid4()),
                       recipient_id="fan-1", delivery_id=str(uuid.uuid4()), success=True)


def _every_kind(user_id: uuid.UUID) -> list:
    return [
        _dm(user_id),
        AutomationMatchedEvent(automation_id=str(uuid.uuid4()), user_id=str(user_id),
                               instagram_account_id=str(uuid.uuid4()), comment_id="c-1", recipient_id="fan-1",
                               matched_keyword="guide", message="hi", dry_run=False,
                               comment_created_at=current_usage_period()[0]),
        PublicReplySentEvent(automation_id=str(uuid.uuid4()), user_id=str(user_id),
                             instagram_account_id=str(uuid.uuid4()), comment_id="c-2", reply_comment_id="r-1", success=True),
    ]


async def _rows(user_id: uuid.UUID) -> tuple[int, int]:
    async with database.session_scope() as session:
        periods = await session.scalar(select(func.count()).select_from(UsagePeriod).where(UsagePeriod.user_id == user_id))
        ledger = await session.scalar(select(func.count()).select_from(UsageLedger).where(UsageLedger.user_id == user_id))
        return periods, ledger


async def _purge(user_id: uuid.UUID) -> dict:
    redis = RedisClient(get_settings().redis_url)
    try:
        async with database.session_scope() as session:
            return await AdminPurgeService(session=session, redis_client=redis).purge_user(user_id)
    finally:
        await redis.close()


@pytest_asyncio.fixture(autouse=True)
async def _dispose():
    yield
    await database.dispose()


async def test_an_event_delivered_after_the_purge_recreates_nothing():
    user_id = uuid.uuid4()
    await handle_event(_dm(user_id))
    assert await _rows(user_id) == (1, DM_ROWS)
    late = _dm(user_id)  # published before the deletion, consumed after it

    result = await _purge(user_id)
    await handle_event(late)

    assert result["purged_subject_tombstone_new"] == 1
    assert await _rows(user_id) == (0, 0)


async def test_every_event_kind_is_dropped_for_a_purged_user():
    user_id = uuid.uuid4()
    await _purge(user_id)  # purged before it ever had usage (e.g. a retry of the step)

    for event in _every_kind(user_id):
        await handle_event(event)

    assert await _rows(user_id) == (0, 0)


async def test_a_dead_letter_replay_of_an_already_recorded_event_does_not_bring_it_back():
    user_id = uuid.uuid4()
    event = _dm(user_id)
    await handle_event(event)
    await handle_event(event)  # an ordinary redelivery before deletion stays idempotent
    assert await _rows(user_id) == (1, DM_ROWS)

    await _purge(user_id)
    for _ in range(3):  # replayed from the DLQ, possibly several times
        await handle_event(event)

    assert await _rows(user_id) == (0, 0)


async def test_active_users_and_a_re_registered_identity_are_unaffected():
    purged, active, re_registered = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()  # a new account always gets a new id
    await _purge(purged)

    for event in _every_kind(active) + _every_kind(re_registered):
        await handle_event(event)

    assert await _rows(active) == (1, ALL_KINDS_ROWS)
    assert await _rows(re_registered) == (1, ALL_KINDS_ROWS)
    assert subject_hash(purged) != subject_hash(re_registered)


async def test_an_event_racing_the_purge_never_survives_it():
    """Either the write commits before the purge takes the subject's lock (and the purge deletes it), or it waits
    and then sees the tombstone — whichever wins, nothing is left."""
    for _ in range(5):
        user_id = uuid.uuid4()
        await handle_event(_dm(user_id))
        await asyncio.gather(_purge(user_id), *(handle_event(_dm(user_id)) for _ in range(3)))
        assert await _rows(user_id) == (0, 0)


async def test_the_tombstone_holds_only_a_one_way_hash():
    user_id = uuid.uuid4()
    await _purge(user_id)
    async with database.session_scope() as session:
        stored = list(await session.scalars(select(PurgedSubject.subject_hash).where(
            PurgedSubject.subject_hash == subject_hash(user_id))))
    assert stored == [subject_hash(user_id)] and str(user_id) not in stored[0] and len(stored[0]) == 64
