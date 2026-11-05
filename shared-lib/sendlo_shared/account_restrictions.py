"""Account-restriction enforcement at outbound side-effect points (Sendlo
V1.1; docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md §5.7, fallback §5.7.8).

While a user's account-deletion request is PENDING, APPROVED or DELETING,
the six outbound-action services must not act on that user's behalf (DMs,
WhatsApp sends, Google replies and posts, review collection, notification
campaigns). This module is the ONE reader every one of them uses.

Why not Redis: production Redis was found publicly published without
authentication (2026-11-05), so a Redis restriction set could be erased or
forged by anyone (§5.7.7). This implements the §5.7.8 fallback's durable
part instead: each service keeps a per-service table holding the latest
authoritative snapshot of restricted user ids, refreshed from auth-service
(`GET /api/v1/internal/account-restrictions`, a database read). The
RabbitMQ push channel of Option A is NOT built; the snapshot pull already
gives the replay/rebuild guarantee, and the only cost is a bounded
propagation delay (`refresh_after_seconds`). See the release-readiness
document for that deviation.

Guarantees (unit- and integration-tested):
1. **The database is the source of truth.** The snapshot is a full copy of
   auth-service's restricted set, never an incremental patch, so nothing
   can be "lost" from it between refreshes.
2. **A missing entry never means "unrestricted" on its own.** Membership is
   only trusted while the snapshot is younger than `max_staleness_seconds`.
   With no snapshot, an older snapshot, or auth-service unreachable, the
   answer is `UNKNOWN`.
3. **`UNKNOWN` never becomes `ALLOW`.** Callers defer or refuse the action.
4. **Separate from the capability cache:** own table, own reader, own
   source endpoint; it never reads `capability:*` or any Redis key.
5. **No TTL deletes anything.** Staleness only degrades the answer to
   `UNKNOWN`; it never drops a restriction.

Bounded windows (documented, alerted via `account_restriction.not_ready`):
- a just-restricted user may still be `ALLOW`ed for at most
  `refresh_after_seconds` (default 15 s), plus at most
  `max_staleness_seconds` (default 60 s) if auth-service is down right then;
- access JWTs keep their separate ≤15-minute API window (unchanged).

Enforcement is OFF unless `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED=true`
(then the gate always answers `ALLOW` without any call), so deploying this
code with account deletion still disabled changes no behaviour. It MUST be
switched on in all six services before `ACCOUNT_DELETION_ENABLED` is.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager

import httpx
from sqlalchemy import Column, DateTime, MetaData, SmallInteger, Table, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert

from sendlo_shared.exceptions import AppException
from sendlo_shared.logging import get_logger

logger = get_logger("sendlo_shared.account_restrictions")

TABLE_NAME = "account_restriction_snapshot"
SNAPSHOT_PATH = "/api/v1/internal/account-restrictions"


class RestrictionState(str, enum.Enum):
    RESTRICTED = "RESTRICTED"  # skip/refuse the action; make no external call
    ALLOW = "ALLOW"
    UNKNOWN = "UNKNOWN"  # defer or refuse; never treat as ALLOW


class RestrictionUnknown(Exception):
    """Raised by `require_allowed` when restriction state can't be
    established — callers' existing retry/defer machinery handles it."""


class AccountRestricted(Exception):
    """Raised by `require_allowed` for a restricted account."""


class RestrictionUnavailableException(AppException):
    """HTTP-facing fail-closed answer for `UNKNOWN` (e.g. the public review
    collector): 503, retry later — never a silent ALLOW."""

    status_code = 503
    error_code = "TEMPORARILY_UNAVAILABLE"

    def __init__(self, message: str = "This page is temporarily unavailable. Please try again shortly.", **kwargs) -> None:
        super().__init__(message, **kwargs)


def restriction_snapshot_table(metadata: MetaData) -> Table:
    """The per-service snapshot table, declared in the service's OWN
    metadata (and schema) so its Alembic history and `alembic check` own it.
    Exactly one row (`id = 1`)."""
    return Table(
        TABLE_NAME,
        metadata,
        Column("id", SmallInteger, primary_key=True, autoincrement=False),
        Column("user_ids", JSONB, nullable=False),
        Column("source_time", DateTime(timezone=True), nullable=False),
        Column("synced_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    )


SnapshotFetcher = Callable[[], Awaitable[dict]]
SessionFactory = Callable[[], AbstractAsyncContextManager]


def http_snapshot_fetcher(*, base_url: str, credential: str, caller: str, timeout_seconds: float = 3.0) -> SnapshotFetcher:
    """Fetch the authoritative set from auth-service with the platform's
    shared internal-service credential (`build_service_auth_dependency`).
    Raises on any failure, including a malformed body."""

    async def fetch() -> dict:
        async with httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout_seconds) as client:
            response = await client.get(
                SNAPSHOT_PATH, headers={"Authorization": f"Bearer {credential}", "X-Service-Caller": caller}
            )
        response.raise_for_status()
        data = response.json()["data"]
        if not isinstance(data.get("user_ids"), list) or not data.get("server_time"):
            raise ValueError("malformed account-restriction snapshot")
        return data

    return fetch


def build_gate_from_settings(settings, *, table: Table, session_factory: SessionFactory, caller: str):
    """The standard wiring for a service (its `BaseServiceSettings`)."""
    return AccountRestrictionGate(
        table=table,
        session_factory=session_factory,
        fetch_snapshot=http_snapshot_fetcher(
            base_url=settings.account_restriction_auth_url, credential=settings.admin_service_credential, caller=caller
        ),
        enabled=settings.account_restriction_enforcement_enabled,
        refresh_after_seconds=settings.account_restriction_refresh_seconds,
        max_staleness_seconds=settings.account_restriction_max_staleness_seconds,
    )


class AccountRestrictionGate:
    def __init__(
        self,
        *,
        table: Table,
        session_factory: SessionFactory,
        fetch_snapshot: SnapshotFetcher,
        enabled: bool,
        refresh_after_seconds: float = 15.0,
        max_staleness_seconds: float = 60.0,
    ) -> None:
        if max_staleness_seconds < refresh_after_seconds:
            raise ValueError("max_staleness_seconds must be >= refresh_after_seconds")
        self._table = table
        self._sessions = session_factory
        self._fetch = fetch_snapshot
        self._enabled = enabled
        self._refresh_after = refresh_after_seconds
        self._max_staleness = max_staleness_seconds

    @property
    def enabled(self) -> bool:
        return self._enabled

    async def _read(self) -> tuple[set[str], float] | None:
        t = self._table
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(t.c.user_ids, func.extract("epoch", func.now() - t.c.synced_at)).where(t.c.id == 1)
                )
            ).first()
        if row is None:
            return None
        return {str(u) for u in row[0]}, float(row[1])

    async def _store(self, snapshot: dict) -> set[str]:
        user_ids = sorted({str(uuid.UUID(str(u))) for u in snapshot["user_ids"]})
        source_time = snapshot["server_time"]
        if isinstance(source_time, str):
            source_time = datetime.fromisoformat(source_time)
        t = self._table
        stmt = pg_insert(t).values(id=1, user_ids=user_ids, source_time=source_time, synced_at=func.now())
        stmt = stmt.on_conflict_do_update(
            index_elements=[t.c.id],
            set_={"user_ids": stmt.excluded.user_ids, "source_time": stmt.excluded.source_time, "synced_at": func.now()},
        )
        async with self._sessions() as session:
            await session.execute(stmt)
        return set(user_ids)

    async def state(self, user_id: uuid.UUID | str | None) -> RestrictionState:
        if not self._enabled:
            return RestrictionState.ALLOW
        if user_id is None:
            logger.warning("account_restriction.not_ready", extra={"reason": "no_user_id"})
            return RestrictionState.UNKNOWN
        uid = str(user_id)
        try:
            cached = await self._read()
        except Exception:  # noqa: BLE001 — DB trouble must fail closed, not crash the caller
            logger.warning("account_restriction.not_ready", extra={"reason": "snapshot_unreadable"})
            return RestrictionState.UNKNOWN
        if cached is not None and cached[1] <= self._refresh_after:
            return RestrictionState.RESTRICTED if uid in cached[0] else RestrictionState.ALLOW
        try:
            members = await self._store(await self._fetch())
        except Exception as exc:  # noqa: BLE001
            if cached is not None and cached[1] <= self._max_staleness:
                return RestrictionState.RESTRICTED if uid in cached[0] else RestrictionState.ALLOW
            logger.warning(
                "account_restriction.not_ready",
                extra={"reason": "refresh_failed", "error_type": type(exc).__name__},
            )
            return RestrictionState.UNKNOWN
        return RestrictionState.RESTRICTED if uid in members else RestrictionState.ALLOW

    async def restricted_set(self) -> set[str] | None:
        """For batch workers that must EXCLUDE restricted owners inside
        their selection query (so restricted rows never occupy batch slots):
        the current trusted set, or `None` when the state is UNKNOWN (the
        caller must then skip its outbound work for this pass). Empty set
        when enforcement is disabled."""
        if not self._enabled:
            return set()
        probe = uuid.UUID(int=0)  # never a real user; forces the same freshness rules as `state`
        if await self.state(probe) is RestrictionState.UNKNOWN:
            return None
        cached = await self._read()
        return cached[0] if cached is not None else None

    async def require_allowed(self, user_id: uuid.UUID | str | None) -> None:
        """Convenience for call sites whose existing error path already
        retries/defers: raises `AccountRestricted` or `RestrictionUnknown`."""
        state = await self.state(user_id)
        if state is RestrictionState.RESTRICTED:
            raise AccountRestricted(str(user_id))
        if state is RestrictionState.UNKNOWN:
            raise RestrictionUnknown(str(user_id))
