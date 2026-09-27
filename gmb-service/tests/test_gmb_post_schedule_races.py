"""GMB-10F race conditions — REAL concurrency: every contender runs in its own
committed database session/connection (via the shared `database` engine), so
the outcome is decided by Postgres row locking + the conditional UPDATEs, not
by mocks. Each scenario is repeated to exercise different interleavings; the
assertions are the INVARIANTS (exactly one winner, never both, honest loser),
not a particular winner."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.redis import redis_client
from app.db.session import database
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_schedule import GmbPostSchedule
from app.repositories.gmb_post_schedule_repository import GmbPostScheduleRepository
from sendlo_shared.exceptions import ConflictException
from tests.conftest import safe_close_redis_client
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.image_test_utils import make_store
from tests.schedule_test_utils import Seeded, cleanup, graph, insert_schedule, local_in, schedule_settings, seed_post

pytestmark = pytest.mark.asyncio

ROUNDS = 8
GRACE = timedelta(minutes=15)


@pytest_asyncio.fixture(autouse=True)
async def _isolate():
    """Committed data + module-level pools: dispose between tests (one loop per
    test) and delete everything the test seeded."""
    created: list[Seeded] = []
    yield created
    async with database.session_scope() as session:
        await cleanup(session, *created)
    await database.dispose()
    await safe_close_redis_client(redis_client)


@pytest.fixture
def created(_isolate):
    return _isolate


async def _seed(created, *, due=True, **kw):
    """A committed approved post + a committed schedule (due unless `due=False`)."""
    store, _fake = make_store(schedule_settings())
    async with database.session_scope() as session:
        s = await seed_post(session, store=store, **kw)
        row = await insert_schedule(session, s, minutes_ago=1 if due else -60)
        ids = (row.id, row.version)
    created.append(s)
    return s, ids[0], store


async def _both(a, b):
    """Start two coroutine factories at the same instant."""
    barrier = asyncio.Barrier(2)

    async def run(fn):
        await barrier.wait()
        return await fn()

    return await asyncio.gather(run(a), run(b))


async def _row(schedule_id) -> GmbPostSchedule:
    async with database.session_scope() as session:
        return await GmbPostScheduleRepository(session).get_by_id(schedule_id)


async def _post(post_id) -> GmbPostGenerationAttempt:
    async with database.session_scope() as session:
        return await session.scalar(select(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == post_id))


async def _claim(schedule_id):
    async with database.session_scope() as session:
        return await GmbPostScheduleRepository(session).claim(schedule_id, grace=GRACE)


async def test_two_workers_one_schedule_exactly_one_claim_wins(created):
    for _ in range(ROUNDS):
        _s, sid, _store = await _seed(created)
        a, b = await _both(lambda: _claim(sid), lambda: _claim(sid))
        assert [a is not None, b is not None].count(True) == 1
        row = await _row(sid)
        assert row.status == "PUBLISHING" and row.attempt_count == 1 and row.version == 2
        assert row.claim_token == (a or b).claim_token


async def test_many_workers_one_schedule_still_one_claim(created):
    _s, sid, _store = await _seed(created)
    barrier = asyncio.Barrier(6)

    async def run():
        await barrier.wait()
        return await _claim(sid)

    results = await asyncio.gather(*(run() for _ in range(6)))
    assert sum(r is not None for r in results) == 1


async def test_cancel_vs_claim_has_exactly_one_winner_and_an_honest_loser(created):
    async def cancel(s):
        async with database.session_scope() as session:
            try:
                await graph(session).cancel(user_id=s.owner_id, post_id=s.post_id)
                return "cancelled"
            except ConflictException:
                return "conflict"

    outcomes = set()
    for _ in range(ROUNDS):
        s, sid, _store = await _seed(created)
        c, claimed = await _both(lambda: cancel(s), lambda: _claim(sid))
        row = await _row(sid)
        if c == "cancelled":
            assert claimed is None and row.status == "CANCELLED"  # the worker never got it
        else:
            assert c == "conflict" and claimed is not None and row.status == "PUBLISHING"  # never pretended
        outcomes.add(c)
    assert outcomes <= {"cancelled", "conflict"}


async def test_reschedule_vs_claim(created):
    async def reschedule(s, version):
        async with database.session_scope() as session:
            try:
                await graph(session).reschedule(
                    user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(3), time_zone="UTC", version=version
                )
                return "rescheduled"
            except ConflictException:
                return "conflict"

    for _ in range(ROUNDS):
        s, sid, _store = await _seed(created)
        row0 = await _row(sid)
        r, claimed = await _both(lambda: reschedule(s, row0.version), lambda: _claim(sid))
        row = await _row(sid)
        if r == "rescheduled":
            assert claimed is None and row.status == "SCHEDULED" and row.version == row0.version + 1
        else:
            assert claimed is not None and row.status == "PUBLISHING"


async def test_edit_vs_claim(created):
    async def edit(s):
        async with database.session_scope() as session:
            try:
                await graph(session)._publishing.edit(user_id=s.owner_id, post_id=s.post_id, title=None, body="Racing edit.", cta_text=None)
                return "edited"
            except ConflictException:
                return "conflict"

    for _ in range(ROUNDS):
        s, sid, _store = await _seed(created)
        e, claimed = await _both(lambda: edit(s), lambda: _claim(sid))
        row, post = await _row(sid), await _post(s.post_id)
        if e == "edited":
            assert claimed is None and row.status == "CANCELLED" and row.failure_reason == "POST_EDITED"
            assert post.workflow_status == "EDITED" and post.edited_body == "Racing edit."
        else:
            assert claimed is not None and row.status == "PUBLISHING"
            assert post.workflow_status == "APPROVED" and post.edited_body is None  # content untouched


async def test_publish_now_vs_claim_never_publishes_twice(created):
    for _ in range(ROUNDS):
        client = FakeGoogleBusinessProfileClient()
        s, sid, store = await _seed(created)

        async def publish_now():
            async with database.session_scope() as session:
                try:
                    await graph(session, client=client, store=store)._publishing.publish(user_id=s.owner_id, post_id=s.post_id)
                    return "published"
                except ConflictException:
                    return "conflict"

        p, claimed = await _both(publish_now, lambda: _claim(sid))
        row = await _row(sid)
        if p == "published":
            assert claimed is None and row.status == "CANCELLED" and row.failure_reason == "SUPERSEDED"
            assert client.create_local_post_calls == 1
        else:
            assert claimed is not None and row.status == "PUBLISHING"
            assert client.create_local_post_calls == 0  # the loser did not touch Google


async def test_two_reschedules_with_the_same_version_only_one_applies(created):
    s, sid, _store = await _seed(created, due=False)
    row0 = await _row(sid)

    async def reschedule(hours):
        async with database.session_scope() as session:
            try:
                await graph(session).reschedule(
                    user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(hours), time_zone="UTC", version=row0.version
                )
                return "ok"
            except ConflictException:
                return "stale"

    a, b = await _both(lambda: reschedule(5), lambda: reschedule(7))
    assert sorted([a, b]) == ["ok", "stale"]
    assert (await _row(sid)).version == row0.version + 1


async def test_concurrent_creates_produce_a_single_active_schedule(created):
    for _ in range(ROUNDS):
        store, _fake = make_store(schedule_settings())
        async with database.session_scope() as session:
            s = await seed_post(session, store=store)
        created.append(s)

        async def create(hours):
            async with database.session_scope() as session:
                try:
                    await graph(session, store=store).create(
                        user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(hours), time_zone="UTC"
                    )
                    return "ok"
                except ConflictException:
                    return "conflict"

        a, b = await _both(lambda: create(2), lambda: create(3))
        assert sorted([a, b]) == ["conflict", "ok"]
        async with database.session_scope() as session:
            active = list(await session.scalars(select(GmbPostSchedule).where(GmbPostSchedule.post_id == s.post_id, GmbPostSchedule.status.in_(("SCHEDULED", "PUBLISHING")))))
        assert len(active) == 1


async def test_create_vs_edit_never_leaves_a_schedule_on_an_unapproved_post(created):
    for _ in range(ROUNDS):
        store, _fake = make_store(schedule_settings())
        async with database.session_scope() as session:
            s = await seed_post(session, store=store)
        created.append(s)

        async def create():
            async with database.session_scope() as session:
                try:
                    await graph(session, store=store).create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
                    return "ok"
                except ConflictException:
                    return "conflict"

        async def edit():
            async with database.session_scope() as session:
                try:
                    await graph(session, store=store)._publishing.edit(user_id=s.owner_id, post_id=s.post_id, title=None, body="This is an edited post body.", cta_text=None)
                    return "ok"
                except ConflictException:
                    return "conflict"

        await _both(create, edit)
        post = await _post(s.post_id)
        async with database.session_scope() as session:
            active = list(await session.scalars(select(GmbPostSchedule).where(GmbPostSchedule.post_id == s.post_id, GmbPostSchedule.status.in_(("SCHEDULED", "PUBLISHING")))))
        # INVARIANT: an active schedule only ever sits on an APPROVED post.
        assert not (active and post.workflow_status != "APPROVED")


async def test_publishing_in_flight_blocks_cancel_edit_reschedule_and_publish_now(created):
    """Once the claim is won, every owner mutation is refused (deterministic)."""
    client = FakeGoogleBusinessProfileClient()
    s, sid, store = await _seed(created)
    assert await _claim(sid) is not None
    row = await _row(sid)

    async with database.session_scope() as session:
        svc = graph(session, client=client, store=store)
        with pytest.raises(ConflictException):
            await svc.cancel(user_id=s.owner_id, post_id=s.post_id)
        with pytest.raises(ConflictException):
            await svc.reschedule(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(3), time_zone="UTC", version=row.version)
        with pytest.raises(ConflictException):
            await svc._publishing.edit(user_id=s.owner_id, post_id=s.post_id, title=None, body="This edit must be refused.", cta_text=None)
        with pytest.raises(ConflictException):
            await svc._publishing.publish(user_id=s.owner_id, post_id=s.post_id)
    assert client.create_local_post_calls == 0
    assert (await _row(sid)).status == "PUBLISHING" and (await _post(s.post_id)).workflow_status == "APPROVED"
