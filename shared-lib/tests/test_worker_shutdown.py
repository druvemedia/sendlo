"""`run_worker`: every case runs a small worker in a process of its own, because the result is a process exit."""

import subprocess
import sys
import textwrap
import time

import pytest

from sendlo_shared.worker_shutdown import CLEANUP_SECONDS, GRACE_SECONDS, shutdown_requested, until_shutdown

_PRELUDE = """
import asyncio, signal, sys, time
from sendlo_shared.worker_shutdown import run_worker, shutdown_requested, shutdown_sleep, until_shutdown

def say(text): print(text, flush=True)
def stop_after(seconds, signum=signal.SIGTERM):
    asyncio.get_running_loop().call_later(seconds, signal.raise_signal, signum)
"""


def _run(body: str, *, timeout: float = 20) -> tuple[int, list[str], float]:
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, "-c", _PRELUDE + textwrap.dedent(body)], capture_output=True, text=True, timeout=timeout
    )
    assert "Traceback" not in result.stderr, result.stderr
    return result.returncode, result.stdout.split(), time.monotonic() - started


@pytest.mark.parametrize("signum", ["SIGTERM", "SIGINT"])
def test_idle_worker_stops_at_once_and_cleans_up(signum):
    code, out, seconds = _run(f"""
        async def main():
            stop_after(0.2, signal.{signum})
            try:
                while not shutdown_requested():
                    await shutdown_sleep(3600)
            finally:
                say("cleaned")
        run_worker(main)
    """)
    assert (code, out) == (0, ["cleaned"])
    assert seconds < 10


def test_active_item_finishes_and_the_next_one_is_not_started():
    code, out, _ = _run("""
        async def main():
            stop_after(0.2)
            while not shutdown_requested():
                for item in until_shutdown(["a", "b"]):
                    say(f"start-{item}")
                    await asyncio.sleep(0.6)
                    say(f"done-{item}")
        run_worker(main)
    """)
    assert (code, out) == (0, ["start-a", "done-a"])


def test_grace_expiry_cancels_the_work_and_still_cleans_up():
    code, out, _ = _run("""
        async def main():
            stop_after(0.1)
            try:
                shutdown_requested()
                await asyncio.sleep(3600)
                say("finished")
            finally:
                say("cleaned")
        run_worker(main, grace_seconds=0.3)
    """)
    assert (code, out) == (1, ["cleaned"])


def test_clean_up_that_hangs_is_ended_by_force():
    code, out, seconds = _run("""
        async def main():
            stop_after(0.1)
            try:
                await shutdown_sleep(3600)
            finally:
                say("cleaning")
                await asyncio.sleep(3600)
        run_worker(main, grace_seconds=0.3, cleanup_seconds=0.5)
    """)
    assert (code, out) == (1, ["cleaning"])
    assert seconds < 15


def test_blocked_event_loop_is_ended_by_force():
    code, out, seconds = _run("""
        async def main():
            shutdown_requested()
            signal.raise_signal(signal.SIGTERM)
            time.sleep(3600)
        run_worker(main, grace_seconds=0.3, cleanup_seconds=0.5)
    """)
    assert (code, out) == (1, [])
    assert seconds < 15


def test_signal_while_still_connecting_does_not_wait_for_the_grace_period():
    code, out, seconds = _run("""
        async def main():
            stop_after(0.2)
            await asyncio.sleep(3600)  # e.g. connecting to a broker that is away
        run_worker(main)
    """)
    assert (code, out) == (0, [])
    assert seconds < 10


def test_repeated_signals_do_not_cut_the_work_short():
    code, out, _ = _run("""
        async def main():
            stop_after(0.1); stop_after(0.2); stop_after(0.3, signal.SIGINT)
            shutdown_requested()
            await asyncio.sleep(0.8)
            say("done")
        run_worker(main)
    """)
    assert (code, out) == (0, ["done"])


def test_an_error_of_the_worker_still_ends_the_process_with_a_failure():
    result = subprocess.run(
        [sys.executable, "-c", _PRELUDE + "async def main(): raise RuntimeError('boom')\nrun_worker(main)"],
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 1
    assert "RuntimeError: boom" in result.stderr


def test_without_run_worker_no_shutdown_is_ever_requested():
    assert not shutdown_requested()
    assert list(until_shutdown([1, 2])) == [1, 2]


def test_docker_waits_longer_than_the_worker_needs():
    import re
    from pathlib import Path

    compose = (Path(__file__).resolve().parents[2] / "docker-compose.yml").read_text(encoding="utf-8")
    match = re.search(r"&worker-stop-grace-period (\d+)s", compose)
    assert match and int(match.group(1)) > GRACE_SECONDS + CLEANUP_SECONDS
    # Every worker started through `run_worker` has the setting.
    repo = Path(__file__).resolve().parents[2]
    blocks = re.split(r"(?m)^(?=  [a-z0-9-]+:$)", compose)
    missing = []
    for path in repo.glob("*-service/app/workers/*.py"):
        if "run_worker(run_forever)" not in path.read_text(encoding="utf-8"):
            continue
        block = [b for b in blocks if f'"app.workers.{path.stem}"]' in b]
        if len(block) != 1 or "stop_grace_period: *worker-stop-grace-period" not in block[0]:
            missing.append(path.stem)
    assert missing == []
