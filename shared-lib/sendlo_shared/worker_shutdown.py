"""Graceful stop for background worker processes.

A worker is PID 1 in its container, and Linux ignores a signal PID 1 has no handler for: without this module
`docker stop` waits its full timeout and then kills the worker in the middle of whatever it is doing.

What happens on SIGTERM or SIGINT, in a worker started with `run_worker(run_forever)`:

1. The worker takes no new work. Polling loops see it through `shutdown_requested` / `until_shutdown` /
   `shutdown_sleep`; a queue consumer waits in `serve_until_shutdown`, which stops deliveries.
2. Work already started gets up to `GRACE_SECONDS` to finish.
3. What has not finished by then is cancelled. Nothing is reported as done: a cancelled message goes back to its
   queue or to its dead-letter queue (see `EventConsumer.consume`), and a cancelled database transaction rolls back.
4. The worker's own `finally` closes its connections. If that is not over `CLEANUP_SECONDS` later, the process is
   ended by force, so a dead broker or a blocked thread can't hang the shutdown.

Docker must wait longer than `GRACE_SECONDS + CLEANUP_SECONDS`: `stop_grace_period` in docker-compose.yml.

The helpers also work without `run_worker` (tests drive `run_forever` directly): then no shutdown is ever requested.
"""

import asyncio
import logging
import os
import signal
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Iterator
from typing import TypeVar

from sendlo_shared.rabbitmq import RabbitMQClient

logger = logging.getLogger("sendlo.worker_shutdown")

T = TypeVar("T")

#: Longer than one call to Meta, Google or Razorpay normally takes (their clients give up after 15 s without data).
GRACE_SECONDS = 25.0
CLEANUP_SECONDS = 10.0

_SIGNALS = (signal.SIGTERM, signal.SIGINT)


class _Shutdown:
    def __init__(self, grace_seconds: float) -> None:
        self.requested = asyncio.Event()
        self.grace_seconds = grace_seconds
        self.deadline: float | None = None
        #: False until the worker first asks about shutdown. Before that it is still connecting, so there is nothing
        #: to finish and it can be cancelled at once.
        self.accepting_work = False

    def remaining_grace(self) -> float:
        return self.grace_seconds if self.deadline is None else max(0.0, self.deadline - time.monotonic())


_current: _Shutdown | None = None


def shutdown_requested() -> bool:
    """True once the worker was told to stop. Check it before starting another piece of work."""
    if _current is None:
        return False
    _current.accepting_work = True
    return _current.requested.is_set()


def until_shutdown(items: Iterable[T]) -> Iterator[T]:
    """Yields `items` one by one, ending early once a stop was requested. The rest stay due and are picked up after
    the restart, so use it only where the worker finds its work by polling."""
    for item in items:
        if shutdown_requested():
            return
        yield item


async def shutdown_sleep(seconds: float) -> None:
    """`asyncio.sleep` that ends as soon as a stop is requested."""
    if _current is None:
        await asyncio.sleep(seconds)
        return
    _current.accepting_work = True
    try:
        await asyncio.wait_for(_current.requested.wait(), timeout=seconds)
    except TimeoutError:
        pass


async def serve_until_shutdown(rabbitmq_client: RabbitMQClient) -> None:
    """For a queue consumer: keeps the process alive until a stop is requested, then stops taking messages and waits
    for the ones being handled. Call it before cancelling whatever the handlers still need."""
    if _current is None:
        await asyncio.Event().wait()
        return
    _current.accepting_work = True
    await _current.requested.wait()
    await rabbitmq_client.stop_consuming(timeout=_current.remaining_grace())


def run_worker(
    main: Callable[[], Awaitable[None]],
    *,
    grace_seconds: float = GRACE_SECONDS,
    cleanup_seconds: float = CLEANUP_SECONDS,
) -> None:
    """Runs a worker's `run_forever` until it returns, with the shutdown behaviour described above. Exits with
    status 1 when unfinished work had to be cut off; an error raised by `main` propagates as before."""
    signalled = threading.Event()
    finished = threading.Event()

    def _force_exit() -> None:
        # Its own thread, because the event loop itself may be what is stuck.
        signalled.wait()
        if not finished.wait(grace_seconds + cleanup_seconds):
            logger.critical("worker.shutdown_forced", extra={"after_seconds": grace_seconds + cleanup_seconds})
            os._exit(1)

    threading.Thread(target=_force_exit, name="shutdown-watchdog", daemon=True).start()
    try:
        cut_off = asyncio.run(_supervise(main, grace_seconds=grace_seconds, signalled=signalled))
    finally:
        finished.set()
        signalled.set()
    if cut_off:
        raise SystemExit(1)


async def _supervise(
    main: Callable[[], Awaitable[None]], *, grace_seconds: float, signalled: threading.Event
) -> bool:
    global _current
    state = _current = _Shutdown(grace_seconds)
    loop = asyncio.get_running_loop()
    task = asyncio.ensure_future(main())
    cut_off = False

    def _expire() -> None:
        nonlocal cut_off
        if not task.done():
            cut_off = True
            logger.error("worker.shutdown_grace_expired", extra={"grace_seconds": grace_seconds})
            task.cancel()

    def _begin(signal_name: str) -> None:
        logger.info("worker.shutdown_requested", extra={"signal": signal_name, "grace_seconds": grace_seconds})
        state.deadline = time.monotonic() + grace_seconds
        state.requested.set()
        if state.accepting_work:
            loop.call_later(grace_seconds, _expire)
        else:
            task.cancel()

    seen = False

    def _on_signal(signum: int, _frame: object) -> None:
        # `signal.signal` rather than `loop.add_signal_handler`: it also starts the watchdog while the loop is
        # blocked, and exists on Windows. Repeated signals change nothing.
        nonlocal seen
        if seen:
            return
        seen = True
        signalled.set()
        loop.call_soon_threadsafe(_begin, signal.Signals(signum).name)

    previous = {signum: signal.signal(signum, _on_signal) for signum in _SIGNALS}
    try:
        await task
    except asyncio.CancelledError:
        if not state.requested.is_set():
            raise
    finally:
        _current = None
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    if state.requested.is_set():
        logger.info("worker.shutdown_complete", extra={"cut_off": cut_off})
    return cut_off
