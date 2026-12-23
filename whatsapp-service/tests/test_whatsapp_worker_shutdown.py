"""Stopping the outbound worker in the middle of a send: never reported as sent, never sent again."""

import asyncio
import signal
import threading
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx
from sqlalchemy import update

import app.workers.whatsapp_outbound_worker as worker
from app.db.session import database
from app.models.enums import OutboundSendStatus
from app.models.whatsapp_outbound_send import WhatsAppOutboundSend
from sendlo_shared.worker_shutdown import _supervise
from tests.test_whatsapp_outbound_worker import (  # noqa: F401 - the fixtures apply by being imported
    _create_queued,
    _get,
    _isolate_outbound_sends_table_and_dispose_engine,
    _seed,
    _send_url,
    _use_real_client_with_known_base_url,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    async def no_heartbeat(**kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "run_heartbeat", no_heartbeat)
    monkeypatch.setattr(worker, "configure_logging", lambda *args, **kwargs: None)


async def _run_worker(*, grace_seconds: float) -> bool:
    async with asyncio.timeout(20):
        return await _supervise(worker.run_forever, grace_seconds=grace_seconds, signalled=threading.Event())


def _meta(phone_number_id: str, *, seconds: float) -> list:
    """Meta takes `seconds` to answer, and the stop arrives while it does. Returns the requests Meta received (respx
    itself does not count one that was cut off)."""
    received = []

    async def answer(request):
        received.append(request)
        signal.raise_signal(signal.SIGTERM)
        await asyncio.sleep(seconds)
        return httpx.Response(200, json={"messages": [{"id": f"wamid.{phone_number_id}"}]})

    respx.post(_send_url(phone_number_id)).mock(side_effect=answer)
    return received


@respx.mock
async def test_send_in_progress_is_finished_and_the_next_one_stays_queued():
    user_id, conversation_id, phone_number_id = await _seed()
    received = _meta(phone_number_id, seconds=0.5)
    first = await _create_queued(user_id, conversation_id)
    second = await _create_queued(user_id, conversation_id)

    assert not await _run_worker(grace_seconds=10)

    assert len(received) == 1
    assert (await _get(first)).status == OutboundSendStatus.SENT
    assert (await _get(second)).status == OutboundSendStatus.QUEUED


@respx.mock
async def test_send_cut_off_by_the_grace_period_becomes_unknown_and_is_never_repeated():
    user_id, conversation_id, phone_number_id = await _seed()
    received = _meta(phone_number_id, seconds=3600)
    send_id = await _create_queued(user_id, conversation_id)

    assert await _run_worker(grace_seconds=0.3)

    row = await _get(send_id)
    assert row.status == OutboundSendStatus.SENDING  # Meta may or may not have it: not SENT, not FAILED
    assert row.wa_message_id is None

    # The next worker process, right away and after the claim counts as abandoned.
    await worker.run_once()
    assert (await _get(send_id)).status == OutboundSendStatus.SENDING
    async with database.session_scope() as session:
        await session.execute(
            update(WhatsAppOutboundSend)
            .where(WhatsAppOutboundSend.id == send_id)
            .values(claimed_at=datetime.now(timezone.utc) - timedelta(days=1))
        )
    await worker.run_once()
    await worker.run_once()
    assert (await _get(send_id)).status == OutboundSendStatus.UNKNOWN
    assert len(received) == 1
