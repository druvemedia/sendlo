"""GMB-10F worker tests — `post_schedule_worker.run_once` against real Postgres +
real Redis with committed rows (same posture as `test_reply_automation_worker`:
`run_once` opens its own sessions on the shared `database` engine, so data is
seeded through `database.session_scope()` and cleaned up explicitly). Google is
the fake client, storage the in-memory fake — injected through `run_once`'s
keyword dependencies, so the worker's real service graph is what runs."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.core.redis import redis_client
from app.db.session import database
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_schedule import GmbPostSchedule
from app.workers import post_schedule_worker
from tests.conftest import safe_close_redis_client
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.image_test_utils import make_store
from tests.schedule_test_utils import Seeded, cleanup, insert_schedule, schedule_settings, seed_post

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def created():
    rows: list[Seeded] = []
    yield rows
    async with database.session_scope() as session:
        await cleanup(session, *rows)
    await database.dispose()
    await safe_close_redis_client(redis_client)


async def _seed(created, store, *, minutes_ago=1, location_id=None, with_image=False, **kw) -> tuple[Seeded, uuid.UUID]:
    async with database.session_scope() as session:
        s = await seed_post(session, store=store, with_image=with_image, location_id=location_id, **kw)
        row = await insert_schedule(
            session, s, minutes_ago=minutes_ago, expects_image=with_image,
            image_object_key=store.key_for(s.post_id) if with_image else None,
        )
        sid = row.id
    if location_id is None:
        created.append(s)
    return s, sid


async def _status(schedule_id) -> GmbPostSchedule:
    async with database.session_scope() as session:
        return await session.scalar(select(GmbPostSchedule).where(GmbPostSchedule.id == schedule_id))


def _run(settings, client, store):
    return post_schedule_worker.run_once(settings=settings, google=client, store=store)


async def test_empty_scan_is_a_clean_no_op(created):
    store, _ = make_store(schedule_settings())
    assert await _run(schedule_settings(), FakeGoogleBusinessProfileClient(), store) == 0


async def test_due_schedule_publishes_and_future_schedule_is_ignored(created):
    store, _ = make_store(schedule_settings())
    client = FakeGoogleBusinessProfileClient()
    due, due_id = await _seed(created, store, minutes_ago=1)
    future, future_id = await _seed(created, store, minutes_ago=-60)

    assert await _run(schedule_settings(), client, store) == 1

    assert (await _status(due_id)).status == "PUBLISHED" and (await _status(future_id)).status == "SCHEDULED"
    assert client.create_local_post_calls == 1 and client.create_local_post_call_log[0][0] == due.location_resource


async def test_due_schedules_are_processed_oldest_first(created):
    store, _ = make_store(schedule_settings())
    client = FakeGoogleBusinessProfileClient()
    newest, _ = await _seed(created, store, minutes_ago=2)
    oldest, _ = await _seed(created, store, minutes_ago=12)
    middle, _ = await _seed(created, store, minutes_ago=6)

    await _run(schedule_settings(gmb_post_schedule_concurrency=1), client, store)

    order = [loc for loc, _payload in client.create_local_post_call_log]
    assert order == [oldest.location_resource, middle.location_resource, newest.location_resource]


async def test_batch_size_bounds_one_pass(created):
    store, _ = make_store(schedule_settings())
    client = FakeGoogleBusinessProfileClient()
    ids = [(await _seed(created, store, minutes_ago=1 + i))[1] for i in range(5)]

    assert await _run(schedule_settings(gmb_post_schedule_batch_size=2), client, store) == 2
    statuses = [(await _status(i)).status for i in ids]
    assert statuses.count("PUBLISHED") == 2 and statuses.count("SCHEDULED") == 3
    # the next pass picks up the rest
    assert await _run(schedule_settings(gmb_post_schedule_batch_size=10), client, store) == 3


async def test_one_locations_backlog_cannot_starve_another(created):
    store, _ = make_store(schedule_settings())
    client = FakeGoogleBusinessProfileClient()
    a, a1 = await _seed(created, store, minutes_ago=14)
    _, a2 = await _seed(created, store, minutes_ago=13, location_id=a.location_id)
    _, a3 = await _seed(created, store, minutes_ago=12, location_id=a.location_id)
    b, b1 = await _seed(created, store, minutes_ago=1)  # newer, but a DIFFERENT location

    processed = await _run(schedule_settings(gmb_post_schedule_per_location_max_per_cycle=1, gmb_post_schedule_batch_size=10), client, store)

    assert processed == 2  # one per location this pass
    assert (await _status(a1)).status == "PUBLISHED" and (await _status(b1)).status == "PUBLISHED"
    assert (await _status(a2)).status == "SCHEDULED" and (await _status(a3)).status == "SCHEDULED"


async def test_global_concurrency_is_capped(created):
    class _Slow(FakeGoogleBusinessProfileClient):
        def __init__(self):
            super().__init__()
            self.inflight = self.peak = 0

        async def create_local_post(self, **kwargs):
            self.inflight += 1
            self.peak = max(self.peak, self.inflight)
            await asyncio.sleep(0.15)
            try:
                return await super().create_local_post(**kwargs)
            finally:
                self.inflight -= 1

    store, _ = make_store(schedule_settings())
    client = _Slow()
    for i in range(6):
        await _seed(created, store, minutes_ago=1 + i)
    await _run(schedule_settings(gmb_post_schedule_concurrency=2, gmb_post_schedule_batch_size=10), client, store)
    assert client.create_local_post_calls == 6 and client.peak == 2


async def test_overdue_schedule_becomes_missed_and_is_never_published_late(created):
    store, _ = make_store(schedule_settings())
    client = FakeGoogleBusinessProfileClient()
    s, sid = await _seed(created, store, minutes_ago=20)
    assert await _run(schedule_settings(), client, store) == 0  # nothing to execute
    row = await _status(sid)
    assert row.status == "MISSED" and row.failure_reason == "OVERDUE" and client.create_local_post_calls == 0


async def test_two_worker_passes_at_once_create_one_google_post(created):
    store, _ = make_store(schedule_settings())
    client = FakeGoogleBusinessProfileClient()
    _s, sid = await _seed(created, store)
    await asyncio.gather(_run(schedule_settings(), client, store), _run(schedule_settings(), client, store))
    assert client.create_local_post_calls == 1 and (await _status(sid)).status == "PUBLISHED"


async def test_ambiguous_google_outcome_is_unknown_and_blocks_any_later_retry(created):
    store, _ = make_store(schedule_settings())
    client = FakeGoogleBusinessProfileClient()
    s, sid = await _seed(created, store)
    from sendlo_shared.exceptions import ExternalServiceException

    client.create_local_post_queue[s.location_resource] = [ExternalServiceException("timed out")]
    await _run(schedule_settings(), client, store)
    assert (await _status(sid)).status == "UNKNOWN"
    await _run(schedule_settings(), client, store)
    await _run(schedule_settings(), client, store)
    assert client.create_local_post_calls == 1


async def test_a_worker_that_dies_after_google_accepted_is_recovered_as_unknown_not_recreated(created):
    class _DiesAfterAccept(FakeGoogleBusinessProfileClient):
        async def create_local_post(self, **kwargs):
            await super().create_local_post(**kwargs)
            raise RuntimeError("process crashed before recording the outcome")

    store, _ = make_store(schedule_settings())
    client = _DiesAfterAccept()
    s, sid = await _seed(created, store)
    await _run(schedule_settings(), client, store)
    row = await _status(sid)
    assert row.status == "PUBLISHING" and client.create_local_post_calls == 1  # left for recovery, not guessed

    # ... the claim goes stale, a later pass recovers it from the post's 10E marker
    async with database.session_scope() as session:
        await session.execute(update(GmbPostSchedule).where(GmbPostSchedule.id == sid).values(claimed_at=datetime.now(timezone.utc) - timedelta(minutes=30)))
    await _run(schedule_settings(), client, store)

    assert (await _status(sid)).status == "UNKNOWN" and client.create_local_post_calls == 1
    async with database.session_scope() as session:
        post = await session.scalar(select(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == s.post_id))
    assert post.workflow_status == "PUBLISH_UNKNOWN"


async def test_a_worker_that_dies_before_google_is_recovered_and_publishes(created):
    store, _ = make_store(schedule_settings())
    client = FakeGoogleBusinessProfileClient()
    s, sid = await _seed(created, store, minutes_ago=1)
    async with database.session_scope() as session:  # a dead worker's claim: PUBLISHING, old, no Google marker
        await session.execute(update(GmbPostSchedule).where(GmbPostSchedule.id == sid).values(
            status="PUBLISHING", claim_token=uuid.uuid4(), attempt_count=1, claimed_at=datetime.now(timezone.utc) - timedelta(minutes=30)))
    await _run(schedule_settings(), client, store)  # pass 1: recovery re-queues it
    assert (await _status(sid)).status == "SCHEDULED" and client.create_local_post_calls == 0
    await _run(schedule_settings(), client, store)  # pass 2: normal due execution
    assert (await _status(sid)).status == "PUBLISHED" and client.create_local_post_calls == 1


async def test_a_bug_in_one_schedule_does_not_stop_the_others(created):
    class _Explodes(FakeGoogleBusinessProfileClient):
        async def create_local_post(self, *, access_token, location_resource, post):
            if location_resource == self.bad:
                raise RuntimeError("boom")
            return await super().create_local_post(access_token=access_token, location_resource=location_resource, post=post)

    store, _ = make_store(schedule_settings())
    client = _Explodes()
    bad, bad_id = await _seed(created, store, minutes_ago=5)
    good, good_id = await _seed(created, store, minutes_ago=3)
    client.bad = bad.location_resource
    await _run(schedule_settings(), client, store)
    assert (await _status(good_id)).status == "PUBLISHED" and (await _status(bad_id)).status == "PUBLISHING"


async def test_worker_module_wiring_is_the_documented_one():
    import inspect

    src = inspect.getsource(post_schedule_worker)
    assert "aio_pika" not in src and "app.core.rabbitmq" not in src  # a DB-scan worker, no RabbitMQ
    assert "publish_scheduled" not in src and "create_local_post" not in src  # no publishing logic here
