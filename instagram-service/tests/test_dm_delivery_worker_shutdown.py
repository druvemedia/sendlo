"""Stopping the DM worker in the middle of a batch: a DM that Meta accepted must not be sent again."""

import asyncio
import signal
import threading

import pytest

from app.models.enums import DeliveryStatus
from app.workers import dm_delivery_worker as worker
from sendlo_shared.worker_shutdown import _supervise
from tests.test_dm_delivery_worker import (  # noqa: F401 - the fixtures apply by being imported
    _clean_message_deliveries_table,
    _create_account,
    _create_committed_delivery,
    _fetch_by_event_id,
    _fresh_redis_client,
    _fresh_worker_connections,
    fake_graph_client,
)

pytestmark = pytest.mark.asyncio


async def _deliveries(count: int) -> list[str]:
    account_id, user_id = await _create_account()
    return [await _create_committed_delivery(instagram_account_id=account_id, user_id=user_id) for _ in range(count)]


async def _statuses(event_ids: list[str]) -> list[DeliveryStatus]:
    return [(await _fetch_by_event_id(event_id)).status for event_id in event_ids]


async def _run_once_supervised(*, grace_seconds: float) -> bool:
    async def main():
        await worker.run_once()

    async with asyncio.timeout(20):
        return await _supervise(main, grace_seconds=grace_seconds, signalled=threading.Event())


async def test_stop_between_two_dms_sends_no_more(fake_graph_client, monkeypatch):  # noqa: F811
    event_ids = await _deliveries(3)
    send = fake_graph_client.send_dm

    async def stop_during_send(**kwargs):
        signal.raise_signal(signal.SIGTERM)
        await asyncio.sleep(0.2)
        return await send(**kwargs)

    monkeypatch.setattr(fake_graph_client, "send_dm", stop_during_send)
    assert not await _run_once_supervised(grace_seconds=10)

    assert len(fake_graph_client.sent_dms) == 1
    assert await _statuses(event_ids) == [DeliveryStatus.SENT, DeliveryStatus.PENDING, DeliveryStatus.PENDING]


async def test_dm_sent_before_the_cut_off_one_stays_sent(fake_graph_client, monkeypatch):  # noqa: F811
    event_ids = await _deliveries(2)
    send = fake_graph_client.send_dm

    async def hang_on_the_second(**kwargs):
        if fake_graph_client.sent_dms:
            signal.raise_signal(signal.SIGTERM)
            await asyncio.sleep(3600)
        return await send(**kwargs)

    monkeypatch.setattr(fake_graph_client, "send_dm", hang_on_the_second)
    assert await _run_once_supervised(grace_seconds=0.3)

    assert await _statuses(event_ids) == [DeliveryStatus.SENT, DeliveryStatus.PENDING]


async def test_dm_accepted_by_meta_stays_sent_when_its_event_cannot_be_published(
    fake_graph_client, monkeypatch  # noqa: F811
):
    """RabbitMQ is away while the worker stops: publishing `dm.sent` hangs until the grace period is over."""
    event_ids = await _deliveries(1)

    async def hang(event):
        signal.raise_signal(signal.SIGTERM)
        await asyncio.sleep(3600)

    monkeypatch.setattr(worker.event_publisher, "publish", hang)
    assert await _run_once_supervised(grace_seconds=0.3)

    assert len(fake_graph_client.sent_dms) == 1
    assert await _statuses(event_ids) == [DeliveryStatus.SENT]
