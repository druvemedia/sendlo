"""Unified Notifications Phase 1.1: is gmb's event outbox draining, and is `gmb-event-publisher` alive?

Read-only. Nothing here publishes, retries, replays, deletes or edits an outbox row, and nothing
here can stop the publisher: every monitoring step catches its own errors.

Two sources, no new table and no migration:

* The outbox itself (`GmbEventOutboxRepository.metrics`): PENDING count and oldest PENDING age,
  FAILED total and recent FAILED count, PUBLISHED count in the last hour, last publish time.
* The publisher's own status. The publisher keeps it in memory (`PublisherStatusTracker`, no I/O
  on its delivery path) and a side task writes it to Redis every
  `GMB_EVENT_PUBLISHER_STATUS_INTERVAL_SECONDS` under `PUBLISHER_STATUS_KEY`: timestamps, counters
  and exception class names only, never a message, payload, user id or connection detail.

Why both: an empty outbox looks the same whether the publisher is idle or dead. The status record
tells them apart (a running publisher completes a pass every couple of seconds), and the outbox
tells a PENDING backlog apart from FAILED rows.

Two readers:

* `GET /health` (public through nginx as `/gmb/health`) gets one boolean, `outbox_publishing`,
  cached for `GMB_EVENT_OUTBOX_HEALTH_CACHE_SECONDS` so polling it can't load the database.
* `GET /api/v1/internal/gmb/event-outbox/health` (internal service credential, no nginx location)
  gets the full counts-and-timestamps report from `OutboxHealthMonitor.report`.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from app.core.config import Settings
from app.repositories.gmb_event_outbox_repository import GmbEventOutboxRepository, OutboxMetrics
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.event_outbox_monitor")

PUBLISHER_STATUS_KEY = "gmb:event_publisher:status"
STATUS_SCHEMA_VERSION = 1
# Long enough to show "last reported N hours ago" after the publisher dies; short enough not to linger.
_STATUS_TTL_SECONDS = 7 * 86400
_REDIS_TIMEOUT_SECONDS = 2.0
_QUERY_TIMEOUT_SECONDS = 5.0
_PUBLISHED_WINDOW = timedelta(hours=1)

OUTCOME_PUBLISHED = "published"
OUTCOME_RETRY_SCHEDULED = "retry_scheduled"
OUTCOME_FAILED = "failed"  # publish error at the attempt limit
OUTCOME_INVALID = "invalid"  # unknown event name or undeserializable payload: FAILED without a publish

# Publisher states.
PUBLISHER_RUNNING = "running"
PUBLISHER_STALLED = "stalled"  # still reporting, but no pass has completed recently
PUBLISHER_NOT_REPORTING = "not_reporting"  # no status, or the last one is old: process down
PUBLISHER_UNKNOWN = "unknown"  # the status could not be read (Redis unavailable)

# Outbox states.
OUTBOX_EMPTY = "empty"
OUTBOX_DRAINING = "draining"
OUTBOX_BACKLOG = "backlog"

# Problems, as reported (stable names, used by the runbook).
PROBLEM_PUBLISHER_NOT_REPORTING = "publisher_not_reporting"
PROBLEM_PUBLISHER_STALLED = "publisher_stalled"
PROBLEM_PUBLISHER_STATUS_UNAVAILABLE = "publisher_status_unavailable"
PROBLEM_PUBLISH_ERRORS = "publish_errors"
PROBLEM_PENDING_BACKLOG = "pending_backlog"
PROBLEM_FAILED_ROWS = "failed_rows"
PROBLEM_OUTBOX_QUERY_FAILED = "outbox_query_failed"


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _age_seconds(now: datetime, then: datetime | None) -> float | None:
    return None if then is None else max(0.0, (now - then).total_seconds())


class PublisherStatusTracker:
    """What the running publisher knows about itself. Updated in memory by the delivery loop; no
    method does I/O or raises, so it can't slow down or break delivery."""

    def __init__(self, *, started_at: datetime) -> None:
        self.started_at = started_at
        self.last_successful_pass_at: datetime | None = None
        self.last_failed_pass_at: datetime | None = None
        self.last_failed_pass_error_type: str | None = None
        self.consecutive_failed_passes = 0
        self.last_publish_ok_at: datetime | None = None
        self.last_publish_error_at: datetime | None = None
        self.last_publish_error_type: str | None = None

    def record_outcome(self, outcome: str, *, at: datetime, error_type: str | None = None) -> None:
        with contextlib.suppress(Exception):
            if outcome == OUTCOME_PUBLISHED:
                self.last_publish_ok_at = at
            elif outcome in (OUTCOME_RETRY_SCHEDULED, OUTCOME_FAILED):
                self.last_publish_error_at = at
                self.last_publish_error_type = error_type

    def record_pass(self, *, at: datetime) -> None:
        with contextlib.suppress(Exception):
            self.last_successful_pass_at = at
            self.consecutive_failed_passes = 0

    def record_pass_error(self, exc: BaseException, *, at: datetime) -> None:
        with contextlib.suppress(Exception):
            self.last_failed_pass_at = at
            self.last_failed_pass_error_type = type(exc).__name__
            self.consecutive_failed_passes += 1

    def as_status(self, *, reported_at: datetime) -> dict[str, Any]:
        return {
            "schema_version": STATUS_SCHEMA_VERSION,
            "reported_at": _iso(reported_at),
            "started_at": _iso(self.started_at),
            "last_successful_pass_at": _iso(self.last_successful_pass_at),
            "last_failed_pass_at": _iso(self.last_failed_pass_at),
            "last_failed_pass_error_type": self.last_failed_pass_error_type,
            "consecutive_failed_passes": self.consecutive_failed_passes,
            "last_publish_ok_at": _iso(self.last_publish_ok_at),
            "last_publish_error_at": _iso(self.last_publish_error_at),
            "last_publish_error_type": self.last_publish_error_type,
        }


async def write_publisher_status(redis, tracker: PublisherStatusTracker, *, now: datetime) -> bool:
    """Best effort. Never raises: a Redis outage only means the status goes stale."""
    try:
        await asyncio.wait_for(
            redis.set_json(PUBLISHER_STATUS_KEY, tracker.as_status(reported_at=now), ttl_seconds=_STATUS_TTL_SECONDS),
            timeout=_REDIS_TIMEOUT_SECONDS,
        )
        return True
    except Exception as exc:  # noqa: BLE001 - monitoring must never break the publisher
        logger.warning("gmb_event_publisher.status_write_failed", extra={"error_type": type(exc).__name__})
        return False


async def run_status_reporter(
    redis, tracker: PublisherStatusTracker, *, interval_seconds: float, clock: Callable[[], datetime] = utcnow
) -> None:
    """Writes the tracker to Redis every `interval_seconds` until cancelled. Runs beside the
    delivery loop in a task of its own; a slow or failing write never holds delivery up."""
    while True:
        await write_publisher_status(redis, tracker, now=clock())
        await asyncio.sleep(interval_seconds)


async def read_publisher_status(redis) -> dict[str, Any] | None:
    """The last status the publisher wrote, or None if there is none. Raises if Redis can't be read."""
    status = await asyncio.wait_for(redis.get_json(PUBLISHER_STATUS_KEY), timeout=_REDIS_TIMEOUT_SECONDS)
    return status if isinstance(status, dict) else None


def _publisher_section(status: dict[str, Any] | None, *, readable: bool, now: datetime, settings: Settings) -> dict:
    stale = settings.gmb_event_publisher_stale_seconds
    section: dict[str, Any] = {
        "state": PUBLISHER_UNKNOWN,
        "last_reported_at": None,
        "started_at": None,
        "last_successful_pass_at": None,
        "last_failed_pass_at": None,
        "last_failed_pass_error_type": None,
        "consecutive_failed_passes": None,
        "last_publish_ok_at": None,
        "last_publish_error_at": None,
        "last_publish_error_type": None,
    }
    if not readable:
        return section
    if status is None:
        section["state"] = PUBLISHER_NOT_REPORTING
        return section

    times = {
        key: _parse(status.get(key))
        for key in (
            "reported_at", "started_at", "last_successful_pass_at", "last_failed_pass_at",
            "last_publish_ok_at", "last_publish_error_at",
        )
    }
    consecutive = status.get("consecutive_failed_passes")
    section.update(
        last_reported_at=_iso(times["reported_at"]),
        started_at=_iso(times["started_at"]),
        last_successful_pass_at=_iso(times["last_successful_pass_at"]),
        last_failed_pass_at=_iso(times["last_failed_pass_at"]),
        last_failed_pass_error_type=_error_type(status.get("last_failed_pass_error_type")),
        consecutive_failed_passes=consecutive if isinstance(consecutive, int) else None,
        last_publish_ok_at=_iso(times["last_publish_ok_at"]),
        last_publish_error_at=_iso(times["last_publish_error_at"]),
        last_publish_error_type=_error_type(status.get("last_publish_error_type")),
    )
    reported_age = _age_seconds(now, times["reported_at"])
    pass_age = _age_seconds(now, times["last_successful_pass_at"])
    if reported_age is None or reported_age >= stale:
        section["state"] = PUBLISHER_NOT_REPORTING
    elif pass_age is None or pass_age >= stale:
        section["state"] = PUBLISHER_STALLED
    else:
        section["state"] = PUBLISHER_RUNNING
    section["_publish_errors_latest"] = times["last_publish_error_at"] is not None and (
        times["last_publish_ok_at"] is None or times["last_publish_error_at"] > times["last_publish_ok_at"]
    )
    return section


def _error_type(value: Any) -> str | None:
    """An exception class name and nothing else (the status is written by our own code, but the
    report is checked again so it can never carry free text)."""
    if isinstance(value, str) and value.isidentifier() and len(value) <= 64:
        return value
    return None


def assess(
    *,
    metrics: OutboxMetrics | None,
    publisher_status: dict[str, Any] | None,
    publisher_status_readable: bool,
    now: datetime,
    settings: Settings,
) -> dict[str, Any]:
    """Pure: turns what was read into the report. `metrics` None means the outbox query failed."""
    problems: list[str] = []
    publisher = _publisher_section(publisher_status, readable=publisher_status_readable, now=now, settings=settings)
    publish_errors_latest = publisher.pop("_publish_errors_latest", False)

    if publisher["state"] == PUBLISHER_UNKNOWN:
        problems.append(PROBLEM_PUBLISHER_STATUS_UNAVAILABLE)
    elif publisher["state"] == PUBLISHER_NOT_REPORTING:
        problems.append(PROBLEM_PUBLISHER_NOT_REPORTING)
    elif publisher["state"] == PUBLISHER_STALLED:
        problems.append(PROBLEM_PUBLISHER_STALLED)

    if metrics is None:
        problems.append(PROBLEM_OUTBOX_QUERY_FAILED)
        outbox: dict[str, Any] = {
            "available": False,
            "state": None,
            "pending_count": None,
            "oldest_pending_age_seconds": None,
            "failed_count": None,
            "failed_recent_count": None,
            "published_last_hour_count": None,
            "last_published_at": None,
        }
    else:
        oldest_age = _age_seconds(now, metrics.oldest_pending_created_at)
        if metrics.pending_count == 0:
            state = OUTBOX_EMPTY
        elif oldest_age is not None and oldest_age >= settings.gmb_event_outbox_stale_pending_seconds:
            state = OUTBOX_BACKLOG
            problems.append(PROBLEM_PENDING_BACKLOG)
        else:
            state = OUTBOX_DRAINING
        # A retry is waiting and nothing has published since the error: the broker is likely refusing.
        if metrics.pending_count > 0 and publish_errors_latest:
            problems.append(PROBLEM_PUBLISH_ERRORS)
        if metrics.failed_recent_count >= settings.gmb_event_outbox_failed_alert_threshold:
            problems.append(PROBLEM_FAILED_ROWS)
        outbox = {
            "available": True,
            "state": state,
            "pending_count": metrics.pending_count,
            "oldest_pending_age_seconds": None if oldest_age is None else round(oldest_age, 1),
            "failed_count": metrics.failed_count,
            "failed_recent_count": metrics.failed_recent_count,
            "published_last_hour_count": metrics.published_recent_count,
            "last_published_at": _iso(metrics.last_published_at),
        }

    return {
        "status": "healthy" if not problems else "degraded",
        "problems": problems,
        "checked_at": _iso(now),
        "outbox": outbox,
        "publisher": publisher,
        "thresholds": {
            "stale_pending_seconds": settings.gmb_event_outbox_stale_pending_seconds,
            "failed_alert_threshold": settings.gmb_event_outbox_failed_alert_threshold,
            "failed_alert_window_seconds": settings.gmb_event_outbox_failed_alert_window_seconds,
            "publisher_stale_seconds": settings.gmb_event_publisher_stale_seconds,
        },
    }


class OutboxHealthMonitor:
    """Reads both sources and assesses them. `report` and `is_healthy` never raise."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_scope: Callable[[], Any],
        redis,
        clock: Callable[[], datetime] = utcnow,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._session_scope = session_scope
        self._redis = redis
        self._clock = clock
        self._monotonic = monotonic
        self._cached: tuple[float, bool] | None = None
        self._refresh_lock = asyncio.Lock()  # concurrent /health calls share one refresh

    async def _metrics(self, now: datetime) -> OutboxMetrics | None:
        async def read() -> OutboxMetrics:
            async with self._session_scope() as session:
                return await GmbEventOutboxRepository(session).metrics(
                    failed_since=now - timedelta(seconds=self._settings.gmb_event_outbox_failed_alert_window_seconds),
                    published_since=now - _PUBLISHED_WINDOW,
                )

        try:
            return await asyncio.wait_for(read(), timeout=_QUERY_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001 - a health check must never raise
            logger.warning("gmb_event_outbox.health_query_failed", extra={"error_type": type(exc).__name__})
            return None

    async def _publisher_status(self) -> tuple[dict[str, Any] | None, bool]:
        try:
            return await read_publisher_status(self._redis), True
        except Exception as exc:  # noqa: BLE001 - a health check must never raise
            logger.warning("gmb_event_publisher.status_read_failed", extra={"error_type": type(exc).__name__})
            return None, False

    async def report(self) -> dict[str, Any]:
        now = self._clock()
        try:
            metrics = await self._metrics(now)
            status, readable = await self._publisher_status()
            return assess(
                metrics=metrics,
                publisher_status=status,
                publisher_status_readable=readable,
                now=now,
                settings=self._settings,
            )
        except Exception as exc:  # noqa: BLE001 - defensive: assess is pure, but never raise from here
            logger.warning("gmb_event_outbox.health_assess_failed", extra={"error_type": type(exc).__name__})
            return {"status": "unknown", "problems": ["monitor_error"], "checked_at": _iso(now)}

    def _fresh(self) -> bool | None:
        ttl = self._settings.gmb_event_outbox_health_cache_seconds
        if self._cached is not None and ttl > 0 and self._monotonic() - self._cached[0] < ttl:
            return self._cached[1]
        return None

    async def is_healthy(self) -> bool:
        """For the public `/health`: one boolean, reused for `GMB_EVENT_OUTBOX_HEALTH_CACHE_SECONDS`,
        and refreshed by one caller at a time, so polling it can't multiply database reads."""
        cached = self._fresh()
        if cached is not None:
            return cached
        async with self._refresh_lock:
            cached = self._fresh()
            if cached is not None:
                return cached
            healthy = (await self.report()).get("status") == "healthy"
            self._cached = (self._monotonic(), healthy)
            return healthy
