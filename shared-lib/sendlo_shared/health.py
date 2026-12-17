"""Filesystem heartbeat used by background worker processes to report
liveness to Docker's healthcheck.

Workers (outbox pollers, RabbitMQ push-consumers) have no HTTP port to
answer a `curl` probe against — that's an API-service concept their shared
Dockerfile happens to bake in regardless, since workers reuse their API
sibling's image with only `command:` overridden (`command:` replaces the
running process, not the image's `HEALTHCHECK`). This is the worker
equivalent: a background task touches a file on a fixed cadence for as
long as the worker's event loop is alive and scheduling tasks, independent
of how often the worker's own business logic actually runs (a poll
interval as short as 2s or as long as an hour, or a push-consumer that may
go quiet for a long time between messages) — so it reflects "is this event
loop wedged or dead," not "did the container merely start."
"""

import asyncio
import logging
from pathlib import Path
from typing import Awaitable, Callable

logger = logging.getLogger(__name__)

DEFAULT_HEARTBEAT_PATH = "/tmp/worker_healthy"
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 15.0
DEFAULT_DLQ_CHECK_EVERY_N_TICKS = 4

_companions: list[Callable[[], Awaitable[None]]] = []


def add_heartbeat_companion(run: Callable[[], Awaitable[None]]) -> None:
    """Register a coroutine function to run beside `run_heartbeat` for as long as it runs, in a task of its own (a
    slow or failing one can't hold up the liveness file). It is cancelled with the heartbeat, and gets to finish its
    own clean-up before the worker closes its database. Used by `sendlo_shared.account_restriction_workers`."""
    _companions.append(run)


async def run_heartbeat(
    *,
    path: str = DEFAULT_HEARTBEAT_PATH,
    interval_seconds: float = DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    is_healthy: Callable[[], Awaitable[bool]] | None = None,
    dlq_check: Callable[[], Awaitable[None]] | None = None,
    dlq_check_every: int = DEFAULT_DLQ_CHECK_EVERY_N_TICKS,
) -> None:
    """Touches `path`'s mtime every `interval_seconds`, forever.

    Meant to be run as a concurrent `asyncio.create_task` alongside a
    worker's real work loop, and cancelled in that worker's `finally` block
    on shutdown.

    `is_healthy`, if given, is awaited on every tick (e.g. a RabbitMQ-backed
    worker passes its own `rabbitmq_client.check_connection`) — the file is
    only touched while it returns True, so a dropped connection is now
    visible through the same Docker healthcheck instead of only "the event
    loop is still scheduling tasks." A single failed/raising check never
    stops the loop — it just skips that tick's touch and tries again next
    interval, so a transient blip can't crash the worker, only delay it
    being marked healthy again once the connection recovers.

    `dlq_check`, if given, is awaited every `dlq_check_every` ticks (default
    every 4th tick, i.e. ~60s at the default 15s interval) — a lighter
    cadence than the liveness/connectivity check above since it's a
    reporting signal, not a health gate. Any exception it raises is
    swallowed the same way, for the same reason.
    """
    heartbeat_file = Path(path)
    companions = [asyncio.ensure_future(run()) for run in _companions]
    tick = 0
    try:
        while True:
            healthy = True
            if is_healthy is not None:
                try:
                    healthy = await is_healthy()
                except Exception:
                    healthy = False
            if healthy:
                heartbeat_file.touch()

            if dlq_check is not None and tick % dlq_check_every == 0:
                try:
                    await dlq_check()
                except Exception:
                    logger.exception("heartbeat.dlq_check_failed")

            tick += 1
            await asyncio.sleep(interval_seconds)
    finally:
        for task in companions:
            task.cancel()
        await asyncio.gather(*companions, return_exceptions=True)
