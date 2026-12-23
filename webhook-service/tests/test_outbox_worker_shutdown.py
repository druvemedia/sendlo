"""Stopping the outbox worker in the middle of a batch: published events stay published, the others stay due."""

import asyncio
import signal
import threading
import uuid

import pytest

from app.models.enums import ProcessingStatus
from app.workers import outbox_worker as worker
from sendlo_shared.worker_shutdown import _supervise
from tests.test_outbox_worker import (  # noqa: F401 - the fixtures apply by being imported
    _clean_events_table,
    _create_committed_event,
    _fetch_by_comment_id,
    _fresh_worker_connections,
    _seed_cache,
)

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(("hangs", "grace_seconds"), [(False, 10), (True, 0.3)])
async def test_stop_during_the_second_event(monkeypatch, hangs, grace_seconds):
    """`hangs`: RabbitMQ does not answer any more, so the grace period cuts the second event off."""
    instagram_user_id = f"ig-user-{uuid.uuid4().hex[:8]}"
    await _seed_cache(instagram_user_id, user_id=str(uuid.uuid4()), instagram_account_id=str(uuid.uuid4()))
    comment_ids = [
        await _create_committed_event(
            meta_field="comments",
            payload={"raw": "payload"},
            payload_fingerprint=uuid.uuid4().hex + uuid.uuid4().hex,
            instagram_user_id=instagram_user_id,
            comment_id=f"comment-{uuid.uuid4().hex[:8]}",
            media_id="media-1",
        )
        for _ in range(3)
    ]
    published = []

    async def publish(event):
        if published:
            signal.raise_signal(signal.SIGTERM)
            await asyncio.sleep(3600 if hangs else 0.2)
        published.append(event.comment_id)

    monkeypatch.setattr(worker.event_publisher, "publish", publish)

    async def main():
        await worker.run_once()

    async with asyncio.timeout(20):
        cut_off = await _supervise(main, grace_seconds=grace_seconds, signalled=threading.Event())

    done = 1 if hangs else 2
    assert cut_off is hangs
    assert published == comment_ids[:done]
    statuses = [(await _fetch_by_comment_id(comment_id)).processing_status for comment_id in comment_ids]
    assert statuses == [ProcessingStatus.PUBLISHED] * done + [ProcessingStatus.PENDING] * (3 - done)
