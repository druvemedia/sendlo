"""GMB-3: graceful SIGTERM handling for `review_sync_worker.run_forever`.

Spawned as a genuine, separate OS process — the same way this worker
actually receives `SIGTERM` in production (`docker stop` signals the
*container's* process, never the API/test process) — and for the same
cross-loop-isolation reason `review-service`'s
`test_retention_worker.py::test_sigterm_causes_graceful_shutdown_not_a_kill`
documents at length: a real child process fully isolates the worker's
event loop, connection pool, and signal handling from pytest's own.

Deliberately its own file, separate from `test_review_sync_worker.py`
(which sets `pytestmark = pytest.mark.asyncio` module-wide for its many
async tests) — this test is synchronous.
"""

import signal
import subprocess
import sys
import time


def _require_reachable_rabbitmq_host() -> None:
    """The worker connects to the real broker on start. If RABBITMQ_URL names a host this environment cannot
    resolve (e.g. a local .env pointing at the compose-only `rabbitmq`), fail with that cause instead of the
    misleading "worker exited early". Not a skip: the test still needs a reachable broker."""
    import socket
    from urllib.parse import urlparse

    from app.core.config import get_settings

    url = urlparse(get_settings().rabbitmq_url)
    try:
        socket.getaddrinfo(url.hostname, url.port or 5672)
    except OSError as exc:
        raise AssertionError(
            f"RabbitMQ host {url.hostname!r} from RABBITMQ_URL is not resolvable here ({exc}); "
            "set RABBITMQ_URL to a reachable broker (CI does)"
        ) from exc


def test_sigterm_causes_graceful_shutdown_not_a_kill():
    _require_reachable_rabbitmq_host()
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.workers.review_sync_worker"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        # Generous margin for the process to import, connect to RabbitMQ,
        # declare the discovered-reviews queue, and reach
        # `loop.add_signal_handler` before being signalled.
        time.sleep(2.0)
        assert proc.poll() is None, f"worker exited early:\n{proc.stdout.read() if proc.stdout else ''}"

        proc.send_signal(signal.SIGTERM)

        try:
            returncode = proc.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)
            raise AssertionError(
                "review_sync_worker did not exit within 10s of SIGTERM "
                "(had to be killed) — shutdown was not graceful"
            )
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    output = proc.stdout.read() if proc.stdout else ""
    # Exit code 0 = `run_forever()` returned normally (its `finally:` —
    # heartbeat cancel, RabbitMQ/Redis/google_client close, `database
    # .dispose()` — ran to completion without raising), not the OS default
    # terminate action (which would show up as a negative/signal-killed
    # return code).
    assert returncode == 0, f"expected graceful exit (0), got {returncode}:\n{output}"
    assert "review_sync_worker.sigterm_received" in output, output
