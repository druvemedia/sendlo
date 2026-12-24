"""Every process of automation-service that logs has the privacy filter on before its
first connection, so that no database error can be written in full.

Each one is started for real, as its own process, and stopped at its first
attempt to connect. No connection is made.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
PROCESSES = {
    "app.main": [],
    "app.workers.comment_consumer": [],
    "app.workers.capability_cache_consumer": [],
    "app.scripts.cutover_workflows": [],
    "app.scripts.migrate_automations_to_workflows": [],
    "app.scripts.validate_workflows": [],
}
# Developers' scripts without logging, tied to one test automation or account.
NOT_COVERED = {
    "app.scripts.create_live_wait_test_automation",
    "app.scripts.create_second_wait_test_automation",
    "app.scripts.diagnose_workflow_id_wiring",
    "app.scripts.republish_button_workflow",
    "app.scripts.republish_live_wait_test_workflow",
}

# argv: module, arguments
_START_AND_STOP_AT_THE_FIRST_CONNECTION = """
import asyncio, logging, os, runpy, sys
from asyncpg.exceptions import UniqueViolationError

async def log_a_database_error(*args, **kwargs):
    error = UniqueViolationError("duplicate key value")
    error.detail = "Key (body)=(Meera is late) already exists."
    logging.getLogger("probe").error("probe", exc_info=error, extra={"contact": "+919876543210"})
    sys.stdout.flush()
    os._exit(0)

asyncio.BaseEventLoop.create_connection = log_a_database_error
if sys.platform == "win32":  # has no signal handlers
    asyncio.BaseEventLoop.add_signal_handler = lambda *args: None
del sys.argv[0]
if sys.argv[0] == "app.main":
    import app.main
else:
    runpy.run_module(sys.argv[0], run_name="__main__", alter_sys=False)
asyncio.run(log_a_database_error())
"""


@pytest.mark.parametrize("module", PROCESSES)
def test_the_process_is_protected_before_it_connects(module):
    result = subprocess.run(
        [sys.executable, "-c", _START_AND_STOP_AT_THE_FIRST_CONNECTION, module, *PROCESSES[module]],
        cwd=APP.parent, capture_output=True, text=True, encoding="utf-8", timeout=120,
    )

    assert result.returncode == 0, result.stderr
    [line] = [json.loads(line) for line in result.stdout.splitlines() if '"probe"' in line]
    assert "sqlstate=23505" in line["exc_info"]
    assert "Meera" not in result.stdout + result.stderr and "9876543210" not in result.stdout + result.stderr


def test_no_process_is_missing_here():
    """A new worker or script has to be added above."""
    found = {
        ".".join(path.relative_to(APP.parent).with_suffix("").parts)
        for path in APP.rglob("*.py")
        if path == APP / "main.py" or 'if __name__ == "__main__"' in path.read_text(encoding="utf-8")
    }
    assert found == {*PROCESSES, *NOT_COVERED}
