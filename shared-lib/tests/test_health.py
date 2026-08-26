"""Tests for `run_heartbeat`'s Phase 0C Stage 2 additions: `is_healthy`
(gates whether the file is touched, so a dropped RabbitMQ connection is
visible through the same Docker healthcheck instead of only "is the event
loop alive") and `dlq_check` (a lighter-cadence periodic callback for
reporting dead-letter-queue depth). Both are purely additive/optional —
existing callers that pass neither keep the original unconditional-touch
behavior, covered here too.

No real filesystem/RabbitMQ dependency needed: `path` points at a pytest
tmp_path file, and `is_healthy`/`dlq_check` are plain fake async callables.
"""

import asyncio
from pathlib import Path

import pytest

from sendlo_shared.health import run_heartbeat


async def _run_briefly(coro_task, *, ticks: float = 3.5, interval: float) -> None:
    """Lets `run_heartbeat` run for about `ticks` iterations, then cancels it."""
    await asyncio.sleep(interval * ticks)
    coro_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await coro_task


@pytest.mark.asyncio
async def test_touches_heartbeat_file_by_default_with_no_checks(tmp_path: Path) -> None:
    heartbeat_file = tmp_path / "worker_healthy"
    task = asyncio.create_task(run_heartbeat(path=str(heartbeat_file), interval_seconds=0.01))

    await _run_briefly(task, interval=0.01)

    assert heartbeat_file.exists()


@pytest.mark.asyncio
async def test_skips_touch_when_is_healthy_returns_false(tmp_path: Path) -> None:
    heartbeat_file = tmp_path / "worker_healthy"

    async def _never_healthy() -> bool:
        return False

    task = asyncio.create_task(
        run_heartbeat(path=str(heartbeat_file), interval_seconds=0.01, is_healthy=_never_healthy)
    )

    await _run_briefly(task, interval=0.01)

    assert not heartbeat_file.exists()


@pytest.mark.asyncio
async def test_a_raising_is_healthy_check_neither_touches_the_file_nor_crashes_the_loop(
    tmp_path: Path,
) -> None:
    heartbeat_file = tmp_path / "worker_healthy"
    call_count = 0

    async def _flaky() -> bool:
        nonlocal call_count
        call_count += 1
        raise RuntimeError("connection check exploded")

    task = asyncio.create_task(
        run_heartbeat(path=str(heartbeat_file), interval_seconds=0.01, is_healthy=_flaky)
    )

    await _run_briefly(task, interval=0.01)

    assert not heartbeat_file.exists()
    # A single failing tick doesn't stop the loop from trying again — it
    # would only ever be called once if the exception propagated and killed
    # the task instead of being caught per-tick.
    assert call_count >= 2


@pytest.mark.asyncio
async def test_recovers_and_resumes_touching_once_is_healthy_returns_true_again(
    tmp_path: Path,
) -> None:
    """Proves a transient connectivity blip only delays being marked
    healthy again — it never permanently sidelines the worker."""
    heartbeat_file = tmp_path / "worker_healthy"
    call_count = 0

    async def _recovers_after_two_calls() -> bool:
        nonlocal call_count
        call_count += 1
        return call_count > 2

    task = asyncio.create_task(
        run_heartbeat(path=str(heartbeat_file), interval_seconds=0.01, is_healthy=_recovers_after_two_calls)
    )

    await _run_briefly(task, interval=0.01, ticks=6)

    assert heartbeat_file.exists()


@pytest.mark.asyncio
async def test_dlq_check_is_invoked_at_the_configured_cadence(tmp_path: Path) -> None:
    heartbeat_file = tmp_path / "worker_healthy"
    calls: list[int] = []

    async def _record_call() -> None:
        calls.append(1)

    task = asyncio.create_task(
        run_heartbeat(
            path=str(heartbeat_file),
            interval_seconds=0.01,
            dlq_check=_record_call,
            dlq_check_every=1,
        )
    )

    await _run_briefly(task, interval=0.01)

    assert len(calls) >= 2


@pytest.mark.asyncio
async def test_dlq_check_is_not_invoked_between_configured_ticks(tmp_path: Path) -> None:
    heartbeat_file = tmp_path / "worker_healthy"
    calls: list[int] = []

    async def _record_call() -> None:
        calls.append(1)

    task = asyncio.create_task(
        run_heartbeat(
            path=str(heartbeat_file),
            interval_seconds=0.01,
            dlq_check=_record_call,
            dlq_check_every=100,
        )
    )

    # Only tick 0 falls on a multiple of 100 within this short a run.
    await _run_briefly(task, interval=0.01, ticks=5)

    assert calls == [1]


@pytest.mark.asyncio
async def test_a_raising_dlq_check_does_not_crash_the_loop_or_block_the_heartbeat(
    tmp_path: Path,
) -> None:
    heartbeat_file = tmp_path / "worker_healthy"

    async def _always_fails() -> None:
        raise RuntimeError("declare_queue exploded")

    task = asyncio.create_task(
        run_heartbeat(
            path=str(heartbeat_file),
            interval_seconds=0.01,
            dlq_check=_always_fails,
            dlq_check_every=1,
        )
    )

    await _run_briefly(task, interval=0.01)

    # The heartbeat itself (an independent concern from the DLQ signal)
    # must still succeed even though every dlq_check call raised.
    assert heartbeat_file.exists()


@pytest.mark.asyncio
async def test_cancellation_propagates_and_is_not_swallowed(tmp_path: Path) -> None:
    """Shutdown must still work: cancelling the heartbeat task must raise
    `CancelledError` out of it, exactly like the pre-Stage-2 implementation —
    the new try/except blocks around `is_healthy`/`dlq_check` must only
    catch `Exception`, never `BaseException`."""
    heartbeat_file = tmp_path / "worker_healthy"

    async def _healthy() -> bool:
        return True

    task = asyncio.create_task(
        run_heartbeat(path=str(heartbeat_file), interval_seconds=0.01, is_healthy=_healthy)
    )
    await asyncio.sleep(0.03)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert task.cancelled()
