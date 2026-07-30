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
from pathlib import Path

DEFAULT_HEARTBEAT_PATH = "/tmp/worker_healthy"
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 15.0


async def run_heartbeat(
    *, path: str = DEFAULT_HEARTBEAT_PATH, interval_seconds: float = DEFAULT_HEARTBEAT_INTERVAL_SECONDS
) -> None:
    """Touches `path`'s mtime every `interval_seconds`, forever.

    Meant to be run as a concurrent `asyncio.create_task` alongside a
    worker's real work loop, and cancelled in that worker's `finally` block
    on shutdown.
    """
    heartbeat_file = Path(path)
    while True:
        heartbeat_file.touch()
        await asyncio.sleep(interval_seconds)
