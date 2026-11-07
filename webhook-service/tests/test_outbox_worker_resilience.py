"""Sendlo V1.1 remediation — the webhook outbox worker must not restart-loop.

Before: a broker that was not up at start (`connect_robust` raising) or any
exception from one pass propagated out of `run_forever`, the process exited,
and Compose's `restart: unless-stopped` produced a restart loop. Now the
startup connect retries with capped backoff and a failed pass is logged and
backed off. Pure unit tests (sleep and the broker are stubbed)."""

import pytest

from app.workers import outbox_worker

pytestmark = pytest.mark.asyncio


@pytest.fixture
def sleeps(monkeypatch):
    recorded: list[float] = []

    async def fake_sleep(seconds):
        recorded.append(seconds)

    monkeypatch.setattr(outbox_worker.asyncio, "sleep", fake_sleep)
    return recorded


async def test_a_failed_pass_is_survived_and_backed_off(monkeypatch, sleeps):
    async def broken_run_once(*, settings):
        raise ConnectionError("database restarting")

    monkeypatch.setattr(outbox_worker, "run_once", broken_run_once)
    processed, failures = await outbox_worker.run_pass_safely(settings=None, consecutive_failures=0)
    assert (processed, failures) == (0, 1) and sleeps == [5]
    processed, failures = await outbox_worker.run_pass_safely(settings=None, consecutive_failures=failures)
    assert failures == 2 and sleeps[-1] == 10  # capped exponential


async def test_a_successful_pass_resets_the_failure_count(monkeypatch, sleeps):
    async def ok_run_once(*, settings):
        return 3

    monkeypatch.setattr(outbox_worker, "run_once", ok_run_once)
    assert await outbox_worker.run_pass_safely(settings=None, consecutive_failures=4) == (3, 0)
    assert sleeps == []


async def test_startup_connect_retries_until_the_broker_is_up(monkeypatch, sleeps):
    calls = {"n": 0}

    async def flaky_connect():
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionRefusedError("rabbitmq not ready")

    monkeypatch.setattr(outbox_worker.rabbitmq_client, "connect", flaky_connect)
    await outbox_worker._connect_with_retry()
    assert calls["n"] == 3 and sleeps == [2, 4]


def test_backoff_bounds_are_capped():
    from sendlo_shared.utils import capped_exponential_backoff_seconds

    assert capped_exponential_backoff_seconds(50, base_seconds=outbox_worker._PASS_BACKOFF_BASE,
                                              max_seconds=outbox_worker._PASS_BACKOFF_MAX) == 120
