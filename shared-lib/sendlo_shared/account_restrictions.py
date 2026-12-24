"""Account-restriction enforcement at outbound side-effect points (Sendlo
V1.1; docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md §5.7, fallback §5.7.8).

While a user's account-deletion request is PENDING, APPROVED or DELETING,
the seven gated services must not act on that user's behalf (DMs, WhatsApp
sends, Google replies and posts, review collection, notification campaigns,
new payments and mandates). This module is the ONE reader every one of them uses.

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
6. **An older snapshot never replaces a newer one** (audit AD-06), in memory
   or in the table: snapshots are ordered by auth-service's own clock
   (`source_time`), and a snapshot's age counts from BEFORE the request that
   fetched it, so a slow answer can't look fresher than it is.

Bounded windows (documented, alerted via `account_restriction.not_ready`):
- a just-restricted user may still be `ALLOW`ed for at most
  `refresh_after_seconds` (default 15 s) while auth-service is reachable, or
  for at most `max_staleness_seconds` (default 60 s) counted from the last
  successful refresh while it is not (measured locally: 15.3 s; UNKNOWN 60 s
  after the last refresh); a restriction already known is never lost;
- access JWTs keep their separate ≤15-minute API window (unchanged).

Enforcement is OFF unless `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED=true`
(then the gate always answers `ALLOW` without any call), so deploying this
code with account deletion still disabled changes no behaviour. It MUST be
switched on in all seven services, API and workers, before
`ACCOUNT_DELETION_ENABLED` is (`sendlo_shared.account_restriction_workers`).
"""

from __future__ import annotations

import asyncio
import enum
import time
import uuid
from datetime import datetime
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import httpx
from sqlalchemy import Column, DateTime, MetaData, SmallInteger, Table, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert

from sendlo_shared.exceptions import AppException, ForbiddenException
from sendlo_shared.logging import get_logger

logger = get_logger("sendlo_shared.account_restrictions")

TABLE_NAME = "account_restriction_snapshot"
SNAPSHOT_PATH = "/api/v1/internal/account-restrictions"

#: The answer fetched during a call may be this old when the call uses it (the fetch itself times out after 3 s), even
#: if `max_staleness_seconds` is shorter: 0 means "always ask", not "never trust". The margin the deletion saga adds to
#: its wait covers it.
_JUST_FETCHED_SECONDS = 5.0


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


class AccountRestrictedException(ForbiddenException):
    """HTTP-facing answer for `RESTRICTED` on a user-initiated route (H1,
    2026-11-24): 403 `ACCOUNT_RESTRICTED`. The account has an open deletion
    request, is locked by a manual admin hard delete, or was deleted within
    auth-service's tombstone window — so nothing new may be created or
    triggered for it. (gmb-service keeps its own subclass with a Google-specific
    message; the code and status are the same.)"""

    error_code = "ACCOUNT_RESTRICTED"

    def __init__(self, message: str = "This account is restricted, so this action isn't available.") -> None:
        super().__init__(message, errors=[{"code": "ACCOUNT_RESTRICTED", "message": message}])


async def require_unrestricted(gate: "AccountRestrictionGate", user_id) -> None:
    """API-side fail-closed check for routes that create user-owned records or
    trigger external actions (H1 / H-A, M-A): RESTRICTED -> 403
    `ACCOUNT_RESTRICTED`; UNKNOWN (no trusted snapshot) -> 503
    `TEMPORARILY_UNAVAILABLE`, never a silent ALLOW. With enforcement OFF the
    gate answers ALLOW without any call (that state is what the hard delete's
    and the deletion worker's preflight refuse to run under)."""
    try:
        await gate.require_allowed(user_id)
    except AccountRestricted:
        raise AccountRestrictedException() from None
    except RestrictionUnknown:
        raise RestrictionUnavailableException() from None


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


class _DedicatedSessions:
    """A small connection pool used ONLY by the gate (Sendlo V1.1 remediation,
    2026-11-07). Staging found that reading the snapshot through the service's
    request pool deadlocked under load: 40 concurrent public-page requests each
    held a request connection while waiting for a second one for the gate
    (`QueuePool limit ... reached`). With its own pool the gate can never wait
    on connections held by the very requests it is serving; a short
    `pool_timeout` turns exhaustion into UNKNOWN (fail closed), never a hang.
    One engine per event loop (asyncpg connections are loop-bound).

    Sized 1 + 1 per process (F1, 2026-11-07). The gate touches the database
    at most once per refresh window per process (the hot path is served from
    memory and refreshes are single-flight), so one connection is enough and
    the overflow covers a concurrent write-back. About 8–9 gated processes
    therefore add at most ~9 idle / ~18 peak connections when enforcement is
    ON (none while it is OFF: the engine is created on first use)."""

    POOL_SIZE = 1
    MAX_OVERFLOW = 1
    POOL_TIMEOUT_SECONDS = 3.0

    def __init__(
        self,
        database_url: str,
        *,
        pool_size: int = POOL_SIZE,
        max_overflow: int = MAX_OVERFLOW,
        pool_timeout: float = POOL_TIMEOUT_SECONDS,
    ):
        self._url = database_url
        self._kw = dict(
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_timeout=pool_timeout,
            pool_pre_ping=True,
            hide_parameters=True,
        )
        self._engines: dict[int, object] = {}

    @asynccontextmanager
    async def session(self):
        from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

        key = id(asyncio.get_running_loop())
        engine = self._engines.get(key)
        if engine is None:
            engine = self._engines[key] = create_async_engine(self._url, **self._kw)
        async with AsyncSession(engine, expire_on_commit=False) as s:
            yield s
            await s.commit()


def build_gate_from_settings(settings, *, table: Table, caller: str, session_factory: SessionFactory | None = None):
    """The standard wiring for a service (its `BaseServiceSettings`). Uses a
    dedicated gate pool unless a session factory is passed explicitly."""
    return AccountRestrictionGate(
        table=table,
        session_factory=session_factory or _DedicatedSessions(settings.database_url).session,
        fetch_snapshot=http_snapshot_fetcher(
            base_url=settings.account_restriction_auth_url, credential=settings.admin_service_credential, caller=caller
        ),
        enabled=settings.account_restriction_enforcement_enabled,
        refresh_after_seconds=settings.account_restriction_refresh_seconds,
        max_staleness_seconds=settings.account_restriction_max_staleness_seconds,
    )


class AccountRestrictionGate:
    """Snapshot sources, in order (each only within its freshness rule):
    1. this process's in-memory copy (hot path: no DB, no network);
    2. the service's durable snapshot table (survives restarts, shared by
       all processes of the service);
    3. a fresh authoritative fetch from auth-service, written back to both.
    Refreshes are single-flight per process. Every rule is fail-closed."""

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
        # (members, monotonic time it was synced, auth-service's clock when it was read)
        self._mem: tuple[frozenset[str], float, datetime] | None = None
        self._locks: dict[int, asyncio.Lock] = {}

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def refresh_after_seconds(self) -> float:
        """How old the in-memory copy may get before a refresh is attempted."""
        return self._refresh_after

    @property
    def max_staleness_seconds(self) -> float:
        """Longest a process may keep answering from a snapshot it can't refresh. The deletion saga waits this long,
        plus a margin, after locking an account (audit AD-06)."""
        return self._max_staleness

    # -- sources ---------------------------------------------------------
    def _mem_view(self) -> tuple[frozenset[str], float] | None:
        if self._mem is None:
            return None
        return self._mem[0], time.monotonic() - self._mem[1]

    def _remember(self, members, age: float, source_time: datetime) -> None:
        now = time.monotonic()
        synced = now - age
        # A copy that is still trusted is only replaced by a newer reading of the source, or by the same one synced
        # later. An expired copy is always replaced, so a step back of auth-service's clock heals by itself.
        if self._mem is not None and now - self._mem[1] <= self._max_staleness:
            if (source_time, synced) < (self._mem[2], self._mem[1]):
                return
        self._mem = (frozenset(members), synced, source_time)

    def _lock(self) -> asyncio.Lock:
        key = id(asyncio.get_running_loop())
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock

    async def _read(self) -> tuple[set[str], float, datetime] | None:
        t = self._table
        started = time.monotonic()
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(t.c.user_ids, func.extract("epoch", func.now() - t.c.synced_at), t.c.source_time)
                    .where(t.c.id == 1)
                )
            ).first()
        if row is None:
            return None
        return {str(u) for u in row[0]}, float(row[1]) + (time.monotonic() - started), row[2]

    async def _store(self, user_ids: list[str], source_time: datetime, *, requested_at: float) -> None:
        """Write the snapshot back for the service's other processes, unless one of them already stored a newer one
        (a conditional upsert: the database decides, whatever order the writes arrive in). As in `_remember`, an
        expired row is always replaced. `requested_at`: monotonic time the fetch started."""
        t = self._table

        def interval(seconds: float):
            return func.make_interval(0, 0, 0, 0, 0, 0, seconds)

        async with self._sessions() as session:
            await session.connection()  # wait for the connection first, so that wait counts towards the age
            synced_at = func.now() - interval(time.monotonic() - requested_at)
            stmt = pg_insert(t).values(id=1, user_ids=user_ids, source_time=source_time, synced_at=synced_at)
            await session.execute(stmt.on_conflict_do_update(
                index_elements=[t.c.id],
                set_={"user_ids": stmt.excluded.user_ids, "source_time": stmt.excluded.source_time,
                      "synced_at": stmt.excluded.synced_at},
                where=or_(t.c.source_time <= stmt.excluded.source_time,
                          t.c.synced_at < func.now() - interval(self._max_staleness)),
            ))

    async def _snapshot(self) -> tuple[frozenset[str], float] | None:
        """The freshest TRUSTED snapshot as (members, age), or None = UNKNOWN."""
        mem = self._mem_view()
        if mem is not None and mem[1] <= self._refresh_after:
            return mem
        async with self._lock():
            mem = self._mem_view()  # another task may have refreshed while we waited
            if mem is not None and mem[1] <= self._refresh_after:
                return mem
            try:
                table = await self._read()
            except Exception as exc:  # noqa: BLE001 — DB trouble must fail closed, not crash the caller
                table = None
                logger.warning("account_restriction.snapshot_unreadable", extra={"error_type": type(exc).__name__})
            if table is not None:
                self._remember(*table)
                mem = self._mem_view()
                if mem is not None and mem[1] <= self._refresh_after:
                    return mem
            requested_at = time.monotonic()
            try:
                fetched = await self._fetch()
                members = sorted({str(uuid.UUID(str(u))) for u in fetched["user_ids"]})
                source_time = datetime.fromisoformat(fetched["server_time"])
                if source_time.tzinfo is None:
                    raise ValueError("account-restriction snapshot without a timezone")
            except Exception as exc:  # noqa: BLE001
                best = self._mem_view()
                if best is not None and best[1] <= self._max_staleness:
                    return best
                logger.warning(
                    "account_restriction.not_ready",
                    extra={"reason": "refresh_failed", "error_type": type(exc).__name__},
                )
                return None
            # Kept even if the write-back below fails.
            self._remember(members, time.monotonic() - requested_at, source_time)
            try:
                await self._store(members, source_time, requested_at=requested_at)
            except Exception as exc:  # noqa: BLE001
                logger.warning("account_restriction.snapshot_store_failed", extra={"error_type": type(exc).__name__})
            best = self._mem_view()
            usable = max(self._max_staleness, _JUST_FETCHED_SECONDS)
            return best if best is not None and best[1] <= usable else None

    # -- public ------------------------------------------------------------
    async def state(self, user_id: uuid.UUID | str | None) -> RestrictionState:
        if not self._enabled:
            return RestrictionState.ALLOW
        if user_id is None:
            logger.warning("account_restriction.not_ready", extra={"reason": "no_user_id"})
            return RestrictionState.UNKNOWN
        snap = await self._snapshot()
        if snap is None:
            return RestrictionState.UNKNOWN
        return RestrictionState.RESTRICTED if str(user_id) in snap[0] else RestrictionState.ALLOW

    async def restricted_set(self) -> set[str] | None:
        """For batch workers that must EXCLUDE restricted owners inside
        their selection query (so restricted rows never occupy batch slots):
        the current trusted set, or `None` when the state is UNKNOWN (the
        caller must then skip its outbound work for this pass). Empty set
        when enforcement is disabled."""
        if not self._enabled:
            return set()
        snap = await self._snapshot()
        return None if snap is None else set(snap[0])

    async def require_allowed(self, user_id: uuid.UUID | str | None) -> None:
        """Convenience for call sites whose existing error path already
        retries/defers: raises `AccountRestricted` or `RestrictionUnknown`."""
        state = await self.state(user_id)
        if state is RestrictionState.RESTRICTED:
            raise AccountRestricted(str(user_id))
        if state is RestrictionState.UNKNOWN:
            raise RestrictionUnknown(str(user_id))
