"""Unified Notifications Phase 0: notification retention worker.

Deletes, in bounded batches with one transaction per batch:

  1. in-app notifications that are READ and older than
     `NOTIFICATION_RETENTION_READ_IN_APP_DAYS` (default 180), or UNREAD and
     older than `NOTIFICATION_RETENTION_UNREAD_IN_APP_DAYS` (default 365);
  2. delivery records in a terminal status older than
     `NOTIFICATION_RETENTION_DELIVERY_DAYS` (default 90). PENDING/SENDING rows
     are never deleted.

Safety:
- `NOTIFICATION_RETENTION_ENABLED` defaults to false: the worker only idles.
- `NOTIFICATION_RETENTION_DRY_RUN` defaults to true: when enabled, it only
  COUNTS what is eligible and deletes nothing.
- Restart/resume: each batch commits on its own and the selection is
  idempotent, so a stopped sweep simply continues next time. A failing batch
  is logged and ends that pass for the tick.
- Logs carry counts, cutoffs and durations only: never notification text,
  links, user ids or delivery variables.

Manual one-shot (prints the counts as JSON; dry run unless `--delete`):
    python -m app.workers.notification_retention_worker --once
    python -m app.workers.notification_retention_worker --once --delete
`--delete` still requires `NOTIFICATION_RETENTION_ENABLED=true` and
`NOTIFICATION_RETENTION_DRY_RUN=false`.
"""

import argparse
import asyncio
import contextlib
import json
import signal
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone

from app.core.config import Settings, get_settings
from app.db.session import database
from app.repositories.retention_repository import NotificationRetentionRepository
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger

logger = get_logger("notification-service.notification_retention_worker")


@dataclass
class RetentionReport:
    dry_run: bool
    read_in_app_cutoff: str
    unread_in_app_cutoff: str
    delivery_cutoff: str
    eligible_read_in_app: int = 0
    eligible_unread_in_app: int = 0
    eligible_deliveries: int = 0
    deleted_in_app: int = 0
    deleted_deliveries: int = 0
    batches: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def deleted_total(self) -> int:
        return self.deleted_in_app + self.deleted_deliveries


def _cutoffs(settings: Settings, now: datetime) -> tuple[datetime, datetime, datetime]:
    return (
        now - timedelta(days=settings.notification_retention_read_in_app_days),
        now - timedelta(days=settings.notification_retention_unread_in_app_days),
        now - timedelta(days=settings.notification_retention_delivery_days),
    )


async def run_once(*, settings: Settings | None = None, dry_run: bool | None = None,
                   now: datetime | None = None) -> RetentionReport:
    """One sweep. `dry_run` None → `NOTIFICATION_RETENTION_DRY_RUN`. A real
    delete additionally requires `NOTIFICATION_RETENTION_ENABLED`."""
    settings = settings or get_settings()
    now = now or datetime.now(timezone.utc)
    effective_dry_run = settings.notification_retention_dry_run if dry_run is None else dry_run
    if not settings.notification_retention_enabled:
        effective_dry_run = True
    read_cutoff, unread_cutoff, delivery_cutoff = _cutoffs(settings, now)
    report = RetentionReport(
        dry_run=effective_dry_run, read_in_app_cutoff=read_cutoff.isoformat(),
        unread_in_app_cutoff=unread_cutoff.isoformat(), delivery_cutoff=delivery_cutoff.isoformat(),
    )
    started = datetime.now(timezone.utc)

    async with database.session_scope() as session:
        repo = NotificationRetentionRepository(session)
        in_app = await repo.count_in_app(read_cutoff=read_cutoff, unread_cutoff=unread_cutoff)
        report.eligible_read_in_app, report.eligible_unread_in_app = in_app["read"], in_app["unread"]
        report.eligible_deliveries = await repo.count_deliveries(cutoff=delivery_cutoff)

    if not effective_dry_run:
        batch_size = settings.notification_retention_batch_size
        # In-app rows first: none of them is needed by a delivery record, and the
        # SET NULL foreign key makes the order safe either way.
        passes = (
            ("in_app", lambda repo: repo.delete_in_app_batch(
                read_cutoff=read_cutoff, unread_cutoff=unread_cutoff, limit=batch_size)),
            ("deliveries", lambda repo: repo.delete_delivery_batch(cutoff=delivery_cutoff, limit=batch_size)),
        )
        for name, delete_batch in passes:
            for _ in range(settings.notification_retention_max_batches_per_tick):
                try:
                    async with database.session_scope() as session:
                        deleted = await delete_batch(NotificationRetentionRepository(session))
                except Exception as exc:  # noqa: BLE001 - isolate a bad batch; retried next sweep
                    report.errors.append(f"{name}:{type(exc).__name__}")
                    logger.error(
                        "notification_retention.batch_failed", extra={"pass": name, "error_type": type(exc).__name__}
                    )
                    break
                if deleted == 0:
                    break
                report.batches += 1
                if name == "in_app":
                    report.deleted_in_app += deleted
                else:
                    report.deleted_deliveries += deleted

    logger.info(
        "notification_retention.sweep_complete",
        extra={**{k: v for k, v in asdict(report).items() if k != "errors"},
               "error_count": len(report.errors),
               "duration_ms": int((datetime.now(timezone.utc) - started).total_seconds() * 1000)},
    )
    return report


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.notification_retention_worker", settings.log_level, protect_credentials=True)
    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=database.check_connection))
    logger.info(
        "notification_retention_worker.started",
        extra={
            "enabled": settings.notification_retention_enabled, "dry_run": settings.notification_retention_dry_run,
            "read_in_app_days": settings.notification_retention_read_in_app_days,
            "unread_in_app_days": settings.notification_retention_unread_in_app_days,
            "delivery_days": settings.notification_retention_delivery_days,
            "interval_seconds": settings.notification_retention_poll_interval_seconds,
        },
    )
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()
    with contextlib.suppress(NotImplementedError):  # no signal handlers on Windows event loops
        loop.add_signal_handler(signal.SIGTERM, shutdown.set)
    try:
        while not shutdown.is_set():
            if settings.notification_retention_enabled:
                try:
                    report = await run_once(settings=settings)
                except Exception as exc:  # noqa: BLE001 - a failed sweep must not kill the worker
                    logger.error("notification_retention.sweep_failed", extra={"error_type": type(exc).__name__})
                    report = None
                if report is not None and report.deleted_total and not report.errors:
                    continue  # more may be eligible: sweep again without waiting
            with contextlib.suppress(TimeoutError, asyncio.TimeoutError):  # noqa: UP041
                await asyncio.wait_for(shutdown.wait(), timeout=settings.notification_retention_poll_interval_seconds)
    finally:
        with contextlib.suppress(NotImplementedError):
            loop.remove_signal_handler(signal.SIGTERM)
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await database.dispose()


async def _main_once(delete: bool) -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.notification_retention_worker", settings.log_level, protect_credentials=True)
    try:
        report = await run_once(settings=settings, dry_run=not delete)
    finally:
        await database.dispose()
    print(json.dumps({**asdict(report), "deleted_total": report.deleted_total}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Notification retention sweep")
    parser.add_argument("--once", action="store_true", help="run one sweep, print counts, exit")
    parser.add_argument("--delete", action="store_true", help="with --once: delete (requires the flags)")
    args = parser.parse_args()
    if args.once:
        if args.delete and get_settings().notification_retention_dry_run:
            parser.error("--delete requires NOTIFICATION_RETENTION_DRY_RUN=false")
        asyncio.run(_main_once(args.delete))
    else:
        asyncio.run(run_forever())
