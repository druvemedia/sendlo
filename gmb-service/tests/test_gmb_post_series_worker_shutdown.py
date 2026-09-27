"""GMB-10G: graceful SIGTERM handling for `post_series_worker.run_forever`. A
genuine child process (same reasoning as the 10F/review-sync shutdown tests): a
real child fully isolates the worker's event loop, connection pool and signal
handling from pytest's own. No RabbitMQ needed — only Postgres and Redis."""

import os
import signal
import subprocess
import sys
import time


def test_sigterm_causes_graceful_shutdown_not_a_kill():
    env = {**os.environ, "GMB_POST_SERIES_POLL_INTERVAL_SECONDS": "30"}
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.workers.post_series_worker"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env,
    )
    try:
        time.sleep(3.0)  # import, first (empty) pass, then blocked in the poll wait
        assert proc.poll() is None, f"worker exited early:\n{proc.stdout.read() if proc.stdout else ''}"
        proc.send_signal(signal.SIGTERM)
        try:
            returncode = proc.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)
            raise AssertionError("post_series_worker did not exit within 10s of SIGTERM (had to be killed)")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
    output = proc.stdout.read() if proc.stdout else ""
    assert returncode == 0, f"expected graceful exit (0), got {returncode}:\n{output}"
    assert "post_series_worker.started" in output and "post_series_worker.sigterm_received" in output, output
