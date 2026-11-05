"""Sendlo V1.1 — analytics late-event guard (release-readiness §8).

After the account-deletion purge, events naming the deleted user must not
recreate their personal data: late broker events, DLQ replays and client
events are all refused, while other users' events still land. Includes a
real two-connection race between a purge and an ingest. Real Postgres."""

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import get_settings
from app.models.purged_subject import PurgedSubject
from app.models.raw_event import RawEvent
from app.repositories.raw_event_repository import RawEventRepository
from app.services.admin_purge_service import AdminPurgeService
from app.services.event_mapper import EventDimensions, map_event
from app.services.purged_subjects import subject_hash
from sendlo_shared.event_bus import UserRegisteredEvent

pytestmark = pytest.mark.asyncio


def _dims(**overrides) -> EventDimensions:
    defaults = dict(source="auth-service", actor_type="USER", product_area="auth")
    defaults.update(overrides)
    return EventDimensions(**defaults)


async def _linked(db, uid: str) -> int:
    return await db.scalar(
        select(func.count()).select_from(RawEvent).where(
            or_(RawEvent.workspace_id == uid, RawEvent.actor_id == uid, RawEvent.properties["user_id"].astext == uid)
        )
    )


async def test_late_and_replayed_events_for_a_purged_user_are_refused(db_session):
    uid, other = str(uuid.uuid4()), str(uuid.uuid4())
    repo = RawEventRepository(db_session)
    before = UserRegisteredEvent(user_id=uid, email="late@example.com")
    assert await repo.record(before, map_event(before)) is True

    result = await AdminPurgeService(session=db_session).purge_user(uuid.UUID(uid))
    assert result["retained"]["purged_subject_tombstone"]["new"] is True
    assert "D1" in result["retained"]["purged_subject_tombstone"]["retention_period"]
    assert await _linked(db_session, uid) == 0

    late = UserRegisteredEvent(user_id=uid, email="late@example.com")  # arrives after the purge
    assert await repo.record(late, map_event(late)) is False
    assert await repo.record(before, _dims(actor_id=uid)) is False  # DLQ replay of an already-seen event
    payload_only = UserRegisteredEvent(user_id=uid, email="x@example.com")
    assert await repo.record(payload_only, _dims()) is False  # named only inside the payload
    assert await repo.record_client_event(
        event_id=str(uuid.uuid4()), event_name="screen_viewed", occurred_at=datetime.now(timezone.utc),
        workspace_id=uid, actor_id=uid, properties={}, platform="web",
    ) is False
    assert await _linked(db_session, uid) == 0  # nothing recreated

    bystander = UserRegisteredEvent(user_id=other, email="other@example.com")
    assert await repo.record(bystander, map_event(bystander)) is True  # other users unaffected

    again = await AdminPurgeService(session=db_session).purge_user(uuid.UUID(uid))  # idempotent
    assert again["retained"]["purged_subject_tombstone"]["new"] is False


async def test_tombstone_holds_only_a_one_way_hash(db_session):
    uid = uuid.uuid4()
    await AdminPurgeService(session=db_session).purge_user(uid)
    rows = list(await db_session.scalars(select(PurgedSubject.subject_hash).where(
        PurgedSubject.subject_hash == subject_hash(str(uid)))))
    assert rows == [subject_hash(str(uid))] and str(uid) not in rows[0] and len(rows[0]) == 64
    assert subject_hash("not-a-uuid") is None and subject_hash(str(uid).upper()) == subject_hash(str(uid))


async def test_an_ingest_racing_the_purge_never_survives_it():
    """tx A (purge) holds the subject's exclusive lock and has not committed;
    tx B (ingest) must wait, then see the tombstone and refuse the event."""
    engine = create_async_engine(get_settings().database_url, pool_size=4)
    uid = uuid.uuid4()
    event = UserRegisteredEvent(user_id=str(uid), email="race@example.com")
    try:
        async with AsyncSession(engine, expire_on_commit=False) as purge_session:
            await AdminPurgeService(session=purge_session).purge_user(uid)  # lock held, not committed

            async def ingest() -> bool:
                async with AsyncSession(engine) as ingest_session:
                    inserted = await RawEventRepository(ingest_session).record(event, map_event(event))
                    await ingest_session.commit()
                    return inserted

            pending = asyncio.create_task(ingest())
            await asyncio.sleep(0.5)
            assert not pending.done()  # blocked on the purge's lock
            await purge_session.commit()
            assert await asyncio.wait_for(pending, timeout=10) is False
        async with AsyncSession(engine) as check:
            assert await _linked(check, str(uid)) == 0
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM analytics.purged_subjects WHERE subject_hash = :h"),
                               {"h": subject_hash(str(uid))})
            await conn.execute(text("DELETE FROM analytics.raw_events WHERE workspace_id = :u"), {"u": str(uid)})
        await engine.dispose()
