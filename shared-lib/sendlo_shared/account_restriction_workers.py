"""Worker-side proof of account-restriction enforcement (audit AD-03, 2026-12-16).

Every gated service runs its workers in containers of their own. Each one reads
`ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED` at its own start, so the API answering
"enabled" says nothing about them: after a partial restart a worker can still be
posting, replying or sending for a restricted account.

So every gated worker process writes one row to its own service's database every
15 seconds (`account_restriction_worker_status`): whether ITS gate is enforcing
and ready, the enforcement version of the code it runs, and how stale ITS
snapshot may get. The service's status probe
(`sendlo_shared.account_restriction_status`) reports those rows, and the callers
that depend on enforcement (admin-service before a deletion, auth-service before
it accepts a request) judge the answer with `enforcement_problem`.

Fail closed: a worker that is disabled, stale, missing, not ready, running older
code, or whose rows can't be read stops the deletion. Postgres is used, not
Redis, for the reason given in `sendlo_shared.account_restrictions`.

A worker needs no code of its own: `register_worker_reporter` (called once in
the service's `app/core/account_restriction.py`) attaches to the heartbeat every
worker already runs (`sendlo_shared.health.run_heartbeat`).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import socket
import sys
import uuid
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass

from sqlalchemy import Boolean, Column, DateTime, Float, Integer, MetaData, String, Table, and_, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from sendlo_shared.health import add_heartbeat_companion
from sendlo_shared.logging import get_logger

logger = get_logger("sendlo_shared.account_restriction_workers")

TABLE_NAME = "account_restriction_worker_status"

#: Version of the enforcement rules a process runs. Raise it when a change to the gate must be live in every worker
#: before a deletion may run; workers still on an older version then read as `outdated`.
ENFORCEMENT_VERSION = 1

HEARTBEAT_SECONDS = 15.0
#: A row older than this (four missed heartbeats) no longer proves anything.
STALE_AFTER_SECONDS = 60.0
#: A row this old belongs to a process that was killed without a clean stop. A running worker of the same kind then
#: removes it; until that happens it blocks deletions.
FORGET_AFTER_SECONDS = 900.0
_BEAT_TIMEOUT_SECONDS = 10.0

#: The seven services that refuse outbound actions for a restricted account, and the settings attribute holding each
#: one's base URL in the services that ask them.
RESTRICTION_GATED_SERVICES: dict[str, str] = {
    "automation-service": "automation_service_url",
    "instagram-service": "instagram_service_url",
    "notification-service": "notification_service_url",
    "review-service": "review_service_url",
    "whatsapp-service": "whatsapp_service_url",
    "gmb-service": "gmb_service_url",
    "payment-service": "payment_service_url",
}

#: Per gated service, the worker modules (`app.workers.<name>`) whose work depends on the gate. A test compares this
#: with docker-compose.yml, so a new worker can't be added without deciding whether it belongs here.
REQUIRED_WORKERS: dict[str, tuple[str, ...]] = {
    "automation-service": ("comment_consumer",),
    "instagram-service": (
        "dm_delivery_worker", "media_url_refresh_worker", "profile_refresh_worker", "token_refresh_worker",
        "workflow_interaction_consumer", "workflow_worker",
    ),
    "notification-service": ("notification_dispatch_worker",),
    "review-service": (),  # its gate guards the public page and the console, both served by the API process
    "whatsapp-service": ("whatsapp_outbound_worker",),
    "gmb-service": (
        "gmb_audit_worker", "gmb_fix_worker", "location_photo_worker", "performance_sync_worker", "post_schedule_worker",
        "post_series_worker", "reply_automation_worker", "review_sync_worker",
    ),
    "payment-service": ("payment_outbox_worker", "subscription_worker"),
}

OK = "ok"
DISABLED = "disabled"
MISSING = "missing"
STALE = "stale"
OUTDATED = "outdated"
NOT_READY = "not_ready"
UNAVAILABLE = "unavailable"

SessionFactory = Callable[[], AbstractAsyncContextManager]


def restriction_worker_status_table(metadata: MetaData) -> Table:
    """One row per running worker process, in the service's own schema."""
    return Table(
        TABLE_NAME,
        metadata,
        Column("worker", String(100), primary_key=True),
        Column("instance_id", String(200), primary_key=True),
        Column("enforcement_enabled", Boolean, nullable=False),
        Column("ready", Boolean, nullable=False),
        Column("enforcement_version", Integer, nullable=False),
        Column("service_version", String(50), nullable=False),
        Column("max_staleness_seconds", Float, nullable=False),
        Column("started_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
        Column("heartbeat_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    )


def _seconds(value: float):
    return func.make_interval(0, 0, 0, 0, 0, 0, value)


# ---------------------------------------------------------------------------------------------------------------------
# Writing: inside the worker process
# ---------------------------------------------------------------------------------------------------------------------
def current_worker_name() -> str | None:
    """`comment_consumer` in a process started as `python -m app.workers.comment_consumer`; None anywhere else
    (the API, scripts, tests)."""
    spec = getattr(sys.modules.get("__main__"), "__spec__", None)
    match = re.fullmatch(r"app\.workers\.(\w+)", getattr(spec, "name", None) or "")
    return match.group(1) if match else None


class WorkerEnforcementReporter:
    """Keeps this process's row current for as long as the worker's heartbeat runs. A failed write is logged and tried
    again at the next beat: it can never disturb the worker, and the row goes stale meanwhile (= blocks deletions)."""

    def __init__(
        self, *, gate, table: Table, session_factory: SessionFactory, worker: str, service_version: str,
        hostname: str | None = None, interval_seconds: float = HEARTBEAT_SECONDS,
    ) -> None:
        self._gate = gate
        self._table = table
        self._sessions = session_factory
        self._worker = worker
        self._service_version = service_version[:50]
        self._host = (hostname or socket.gethostname())[:100]
        self.instance_id = f"{self._host}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self._interval = interval_seconds
        self._started = False

    async def beat(self) -> None:
        enabled = bool(self._gate.enabled)
        # `restricted_set()` is the gate's own freshness rule: None = it would refuse to act right now.
        ready = enabled and (await self._gate.restricted_set()) is not None
        t = self._table
        values = {
            "enforcement_enabled": enabled, "ready": ready, "enforcement_version": ENFORCEMENT_VERSION,
            "service_version": self._service_version, "max_staleness_seconds": float(self._gate.max_staleness_seconds),
            "heartbeat_at": func.now(),
        }
        gone = t.c.heartbeat_at < func.now() - _seconds(FORGET_AFTER_SECONDS)
        if not self._started:
            # A container restart keeps its hostname, so an earlier row from this host is the process we replaced.
            gone = or_(gone, t.c.instance_id.startswith(f"{self._host}:", autoescape=True))
        async with self._sessions() as session:
            await session.execute(delete(t).where(t.c.worker == self._worker, t.c.instance_id != self.instance_id, gone))
            await session.execute(
                pg_insert(t).values(worker=self._worker, instance_id=self.instance_id, **values)
                .on_conflict_do_update(index_elements=[t.c.worker, t.c.instance_id], set_=values)
            )
        self._started = True

    async def retire(self) -> None:
        """Clean stop: remove our row, so a replaced container doesn't block deletions until it ages out."""
        t = self._table
        async with self._sessions() as session:
            await session.execute(
                delete(t).where(and_(t.c.worker == self._worker, t.c.instance_id == self.instance_id)))

    async def run(self) -> None:
        try:
            while True:
                try:
                    await asyncio.wait_for(self.beat(), timeout=_BEAT_TIMEOUT_SECONDS)
                except Exception as exc:  # noqa: BLE001 - includes the timeout; the row simply goes stale
                    logger.warning("account_restriction.worker_status_not_written",
                                   extra={"worker": self._worker, "error_type": type(exc).__name__})
                await asyncio.sleep(self._interval)
        finally:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.retire(), timeout=3.0)


def register_worker_reporter(*, gate, table: Table, session_factory: SessionFactory, service_version: str) -> None:
    """Called once by a gated service. Does nothing unless the process is one of the service's workers."""

    async def report() -> None:
        worker = current_worker_name()
        if worker is not None:
            await WorkerEnforcementReporter(gate=gate, table=table, session_factory=session_factory, worker=worker,
                                            service_version=service_version).run()

    add_heartbeat_companion(report)


# ---------------------------------------------------------------------------------------------------------------------
# Reading: the service's status probe
# ---------------------------------------------------------------------------------------------------------------------
def _judge(row: Mapping) -> str:
    if row["age_seconds"] > STALE_AFTER_SECONDS:
        return STALE
    if not row["enforcement_enabled"]:
        return DISABLED
    if row["enforcement_version"] < ENFORCEMENT_VERSION:
        return OUTDATED
    return OK if row["ready"] else NOT_READY


async def read_worker_statuses(*, service: str, table: Table, session_factory: SessionFactory) -> list[dict]:
    """One entry per required worker. With several replicas the worst one decides: a single replica that doesn't
    enforce is enough to act for a restricted account."""
    required = REQUIRED_WORKERS[service]
    if not required:
        return []
    t = table
    try:
        async with session_factory() as session:
            rows = (await session.execute(
                select(t, func.extract("epoch", func.clock_timestamp() - t.c.heartbeat_at).label("age_seconds"))
                .where(t.c.worker.in_(required))
            )).mappings().all()
    except Exception as exc:  # noqa: BLE001 - e.g. the table isn't migrated yet: fail closed, not a 500
        logger.warning("account_restriction.worker_status_unreadable", extra={"error_type": type(exc).__name__})
        return [{"worker": w, "state": UNAVAILABLE, "instances": 0} for w in required]
    result = []
    for worker in required:
        mine = [r for r in rows if r["worker"] == worker]
        states = [_judge(r) for r in mine] or [MISSING]
        entry = {"worker": worker, "state": next((s for s in states if s == DISABLED), None)
                 or next((s for s in states if s != OK), OK), "instances": len(mine)}
        if mine:
            entry["heartbeat_age_seconds"] = round(float(max(r["age_seconds"] for r in mine)), 1)
            entry["enforcement_version"] = min(r["enforcement_version"] for r in mine)
            entry["max_staleness_seconds"] = max(r["max_staleness_seconds"] for r in mine)
        result.append(entry)
    return result


# ---------------------------------------------------------------------------------------------------------------------
# Judging: admin-service and auth-service
# ---------------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class EnforcementProblem:
    """Why one service can't be relied on. `disabled`: someone must switch enforcement on; otherwise retrying can
    help. `message` names the service and worker: for operators and logs, never for an end user."""

    disabled: bool
    message: str


def enforcement_problem(service: str, data: Mapping) -> EnforcementProblem | None:
    """The one rule for "this service enforces restrictions": the API process AND every required worker. Checked
    against this caller's own `REQUIRED_WORKERS`, so a service that doesn't mention a worker can't pass. `service` in the
    answer must be exactly the service that was asked: otherwise a wrong `*_SERVICE_URL` lets another one vouch for it
    (Task 8C, D1)."""
    if data.get("enabled") is not True:
        return EnforcementProblem(True, f"Account-restriction enforcement is not enabled in {service} "
                                        "(ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED)")
    if data.get("ready") is not True:
        return EnforcementProblem(False, f"{service}'s account-restriction state is unknown right now")
    if data.get("service") != service:  # exact on purpose: no trimming, no case folding
        return EnforcementProblem(False, f"the answer for {service} does not identify itself as {service}; "
                                         f"check {RESTRICTION_GATED_SERVICES[service].upper()}")
    reported = data.get("workers")
    if not isinstance(reported, list) or not (data.get("enforcement_version") or 0) >= ENFORCEMENT_VERSION:
        return EnforcementProblem(False, f"{service} runs code that does not report the enforcement state of its workers")
    states = {w.get("worker"): w.get("state") for w in reported if isinstance(w, Mapping)}
    bad = {w: states.get(w) or MISSING for w in REQUIRED_WORKERS[service] if states.get(w) != OK}
    if not bad:
        return None
    listed = ", ".join(f"{worker}={state}" for worker, state in sorted(bad.items()))
    return EnforcementProblem(DISABLED in bad.values(),
                              f"{service} has workers that do not confirm account-restriction enforcement ({listed})")


def longest_staleness_seconds(statuses: Iterable[Mapping]) -> float | None:
    """The longest any API process or worker may keep acting on a snapshot taken before a restriction. None when one
    of them doesn't say (the caller then can't know how long to wait)."""
    values = []
    for data in statuses:
        for source in (data, *data["workers"]):
            value = source.get("max_staleness_seconds")
            if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
                return None
            values.append(float(value))
    return max(values, default=None)
