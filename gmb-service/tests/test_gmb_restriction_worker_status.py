"""Audit AD-03 on real Postgres: what gmb-service's workers write about their own enforcement, how the status route
reports it, and that the route fails closed. The rule that judges the answer, and the other services' worker lists:
shared-lib `tests/test_account_restriction_workers.py`.
"""

import asyncio
from contextlib import asynccontextmanager

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, text, update

from app.core import account_restriction
from app.core.config import get_settings
from app.db.session import database
from app.models.account_restriction_snapshot import account_restriction_worker_status as table
from sendlo_shared import health
from sendlo_shared.account_restriction_workers import (
    ENFORCEMENT_VERSION,
    REQUIRED_WORKERS,
    WorkerEnforcementReporter,
    enforcement_problem,
    read_worker_statuses,
)

pytestmark = pytest.mark.asyncio
SERVICE = "gmb-service"
WORKERS = REQUIRED_WORKERS[SERVICE]


class Gate:
    max_staleness_seconds = 60.0

    def __init__(self, enabled=True, ready=True):
        self.enabled, self.ready = enabled, ready

    async def restricted_set(self):
        return set() if self.ready else None


async def _wipe():
    async with database.session_scope() as session:
        await session.execute(delete(table))


@pytest_asyncio.fixture(autouse=True)
async def _clean():
    await _wipe()
    yield
    await _wipe()
    await database.dispose()


def _reporter(worker: str, *, gate=None, host="host-1", interval=15.0, sessions=None) -> WorkerEnforcementReporter:
    return WorkerEnforcementReporter(gate=gate or Gate(), table=table, session_factory=sessions or database.session_scope,
                                     worker=worker, service_version="1.0", hostname=host, interval_seconds=interval)


async def _all_healthy() -> dict[str, WorkerEnforcementReporter]:
    reporters = {w: _reporter(w, host=f"host-{w}") for w in WORKERS}
    for reporter in reporters.values():
        await reporter.beat()
    return reporters


async def _read() -> dict[str, dict]:
    entries = await read_worker_statuses(service=SERVICE, table=table, session_factory=database.session_scope)
    return {e["worker"]: e for e in entries}


async def _problem():
    """The caller's verdict when the API process itself is healthy."""
    return enforcement_problem(SERVICE, {"service": SERVICE, "enabled": True, "ready": True,
                                         "enforcement_version": ENFORCEMENT_VERSION,
                                         "workers": list((await _read()).values())})


async def _set(worker: str, **values) -> None:
    async with database.session_scope() as session:
        await session.execute(update(table).where(table.c.worker == worker).values(**values))


async def _age(worker: str, seconds: int) -> None:
    async with database.session_scope() as session:
        await session.execute(text("UPDATE gmb.account_restriction_worker_status SET heartbeat_at = now() - "
                                   "make_interval(secs => :s) WHERE worker = :w"), {"s": seconds, "w": worker})


async def test_healthy_workers_are_confirmed():
    await _all_healthy()
    entries = await _read()
    assert set(entries) == set(WORKERS) and {e["state"] for e in entries.values()} == {"ok"}
    entry = entries["gmb_fix_worker"]
    assert entry["instances"] == 1 and entry["heartbeat_age_seconds"] < 10
    assert entry["enforcement_version"] == ENFORCEMENT_VERSION and entry["max_staleness_seconds"] == 60.0
    assert await _problem() is None


async def test_no_worker_rows_at_all_means_every_worker_is_missing():
    assert {e["state"] for e in (await _read()).values()} == {"missing"}
    assert await _problem() is not None


@pytest.mark.parametrize("worker", WORKERS)
async def test_one_missing_worker_blocks(worker):
    reporters = await _all_healthy()
    await reporters[worker].retire()  # a clean stop removes the row
    entries = await _read()
    assert entries[worker] == {"worker": worker, "state": "missing", "instances": 0}
    problem = await _problem()
    assert problem is not None and f"{worker}=missing" in problem.message


async def test_one_disabled_worker_blocks_although_the_others_enforce():
    await _all_healthy()
    await _reporter("review_sync_worker", gate=Gate(enabled=False), host="host-review_sync_worker").beat()
    assert (await _read())["review_sync_worker"]["state"] == "disabled"
    problem = await _problem()
    assert problem.disabled and "review_sync_worker=disabled" in problem.message


async def test_a_worker_whose_heartbeat_stopped_is_stale_and_recovers_with_the_next_beat():
    reporters = await _all_healthy()
    await _age("post_schedule_worker", 59)
    assert (await _read())["post_schedule_worker"]["state"] == "ok"
    await _age("post_schedule_worker", 61)
    assert (await _read())["post_schedule_worker"]["state"] == "stale" and await _problem() is not None
    await reporters["post_schedule_worker"].beat()
    assert await _problem() is None


async def test_a_worker_without_a_trusted_snapshot_or_on_older_code_blocks():
    await _all_healthy()
    await _reporter("gmb_audit_worker", gate=Gate(ready=False), host="host-gmb_audit_worker").beat()
    await _set("gmb_fix_worker", enforcement_version=ENFORCEMENT_VERSION - 1)
    entries = await _read()
    assert entries["gmb_audit_worker"]["state"] == "not_ready" and entries["gmb_fix_worker"]["state"] == "outdated"
    assert not (await _problem()).disabled


async def test_the_worst_replica_decides():
    await _all_healthy()
    await _reporter("gmb_fix_worker", gate=Gate(enabled=False), host="second-replica").beat()
    entry = (await _read())["gmb_fix_worker"]
    assert entry["instances"] == 2 and entry["state"] == "disabled"


async def test_a_restarted_container_replaces_its_own_row_and_leaves_other_replicas_alone():
    await _all_healthy()
    await _reporter("gmb_fix_worker", gate=Gate(enabled=False), host="second-replica").beat()
    await _reporter("gmb_fix_worker", host="second-replica").beat()  # killed, then started again on the same host
    entry = (await _read())["gmb_fix_worker"]
    assert entry["instances"] == 2 and entry["state"] == "ok"


async def test_a_killed_replica_blocks_until_it_is_forgotten():
    reporters = await _all_healthy()
    await _reporter("gmb_fix_worker", host="killed").beat()
    for seconds, instances, state in ((120, 2, "stale"), (901, 1, "ok")):
        async with database.session_scope() as session:
            await session.execute(text(
                "UPDATE gmb.account_restriction_worker_status SET heartbeat_at = now() - make_interval(secs => :s) "
                "WHERE instance_id LIKE 'killed:%'"), {"s": seconds})
        await reporters["gmb_fix_worker"].beat()
        entry = (await _read())["gmb_fix_worker"]
        assert (entry["instances"], entry["state"]) == (instances, state)


async def test_an_unreadable_status_table_is_unavailable_not_healthy():
    @asynccontextmanager
    async def broken():
        raise ConnectionError("database down")
        yield  # pragma: no cover

    entries = await read_worker_statuses(service=SERVICE, table=table, session_factory=broken)
    assert {e["state"] for e in entries} == {"unavailable"} and len(entries) == len(WORKERS)


async def _rows() -> list:
    async with database.session_scope() as session:
        return list((await session.execute(select(table))).mappings())


async def test_the_shipped_hook_reports_from_a_worker_s_own_heartbeat(monkeypatch, tmp_path):
    """The whole path a worker container uses: `run_heartbeat` → the hook registered by
    `app/core/account_restriction.py` → this process's row, removed again on a clean stop."""
    monkeypatch.setattr("sendlo_shared.account_restriction_workers.current_worker_name", lambda: "gmb_fix_worker")
    heartbeat = asyncio.create_task(health.run_heartbeat(path=str(tmp_path / "hb")))
    try:
        for _ in range(100):
            if rows := await _rows():
                break
            await asyncio.sleep(0.05)
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)
    assert [r["worker"] for r in rows] == ["gmb_fix_worker"]
    assert rows[0]["enforcement_enabled"] is account_restriction.restriction_gate.enabled is False
    assert rows[0]["service_version"] == get_settings().version
    assert await _rows() == []


async def test_a_failing_status_write_never_stops_the_worker_s_heartbeat():
    calls = {"n": 0}

    @asynccontextmanager
    async def broken():
        calls["n"] += 1
        raise ConnectionError("database down")
        yield  # pragma: no cover

    running = asyncio.create_task(_reporter("gmb_fix_worker", sessions=broken, interval=0.01).run())
    await asyncio.sleep(0.2)
    assert not running.done() and calls["n"] > 1
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)


# -------------------------------------------------------------------------------------------------------- the route
PATH = "/api/v1/internal/account-restrictions/status"


def _get(headers: dict | None = None):
    from app.main import app

    with TestClient(app) as client:
        return client.get(PATH, headers=headers or {})


async def test_the_route_reports_the_workers_to_a_service_with_the_internal_credential():
    """auth-service asks without an admin actor; before AD-05 only admin-service could read this."""
    await _all_healthy()
    await _age("review_sync_worker", 300)
    await database.dispose()
    response = await asyncio.to_thread(_get, {"Authorization": f"Bearer {get_settings().admin_service_credential}",
                                              "X-Service-Caller": "auth-service"})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["enabled"] is False and data["enforcement_version"] == ENFORCEMENT_VERSION  # this API isn't enforcing
    states = {w["worker"]: w["state"] for w in data["workers"]}
    assert states.pop("review_sync_worker") == "stale" and set(states.values()) == {"ok"}
    assert enforcement_problem(SERVICE, data).disabled  # healthy workers don't make up for the API either


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}])
async def test_the_route_refuses_anyone_else(headers):
    assert (await asyncio.to_thread(_get, headers)).status_code == 401
