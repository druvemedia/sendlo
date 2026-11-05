"""Real concurrency tests for the account-deletion state machine
(docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md §4.8 R2–R5).

Unlike the lifecycle tests, these use COMMITTED rows and two independent
database connections, so Postgres' actual row locking and READ COMMITTED
re-evaluation decide the outcome — no mocks, no in-process locks.

Pattern: transaction A performs its conditional UPDATE (taking the row lock)
but does not commit; transaction B's conditional UPDATE is started and
genuinely blocks on that lock; A commits; B then re-evaluates its WHERE
clause against A's committed row and either matches or updates zero rows.
Every race is run in both orders.

Every test creates its own user/request rows and deletes them afterwards.
"""

import asyncio
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import get_settings
from app.models.enums import DeletionRequestStatus
from app.repositories.account_deletion_request_repository import AccountDeletionRequestRepository
from app.repositories.user_repository import UserRepository

pytestmark = pytest.mark.asyncio

_BLOCK_PROBE_SECONDS = 0.4


class _TrackedEngine:
    """Delegates to the real `AsyncEngine` (which uses `__slots__`) while
    remembering which users a test committed, for cleanup."""

    def __init__(self, raw) -> None:
        self.raw = raw
        self.created_users: list[uuid.UUID] = []

    def __getattr__(self, name):
        return getattr(self.raw, name)


@pytest_asyncio.fixture
async def engine():
    tracked = _TrackedEngine(create_async_engine(get_settings().database_url, pool_size=5))
    yield tracked
    async with tracked.raw.begin() as conn:
        for user_id in tracked.created_users:
            # Requests first (their FK would otherwise SET NULL and orphan them).
            await conn.execute(text("DELETE FROM auth.account_deletion_requests WHERE user_id = :u"), {"u": user_id})
            await conn.execute(text("DELETE FROM auth.users WHERE id = :u"), {"u": user_id})
    await tracked.raw.dispose()


async def _committed_request(engine, *, status: str = "PENDING", requested_offset: str = "0 seconds"):
    """Commit a user + request, optionally moved in time / pre-approved."""
    async with AsyncSession(engine.raw, expire_on_commit=False) as session:
        user = await UserRepository(session).create_verified_user(
            name="Race", email=f"del-race-{uuid.uuid4().hex[:10]}@example.com"
        )
        engine.created_users.append(user.id)
        request = await AccountDeletionRequestRepository(session).create(
            user_id=user.id, channel="APP", user_reason=None, notify_email=None, notify_phone=None
        )
        await session.execute(
            text(
                "UPDATE auth.account_deletion_requests SET status = CAST(:s AS varchar), "
                "requested_at = now() + CAST(CAST(:o AS text) AS interval), "
                "cancel_until = now() + CAST(CAST(:o AS text) AS interval) + interval '7 days', "
                "deadline_at  = now() + CAST(CAST(:o AS text) AS interval) + interval '14 days', "
                "approved_at = CASE WHEN CAST(:s AS varchar) = 'APPROVED' THEN now() END WHERE id = :id"
            ),
            {"s": status, "o": requested_offset, "id": request.id},
        )
        await session.commit()
        return user.id, request.id


async def _status(engine, request_id) -> str:
    async with engine.connect() as conn:
        return (
            await conn.execute(text("SELECT status FROM auth.account_deletion_requests WHERE id = :id"), {"id": request_id})
        ).scalar_one()


async def _race(engine, first, second):
    """Run `first` in transaction A (uncommitted, holding the row lock),
    start `second` in transaction B and prove it is blocked, then commit A
    and let B finish. Returns (first_result, second_result)."""
    session_a = AsyncSession(engine.raw, expire_on_commit=False)
    session_b = AsyncSession(engine.raw, expire_on_commit=False)
    try:
        await session_a.execute(text("SELECT 1"))
        await session_b.execute(text("SELECT 1"))  # both transactions open
        result_a = await first(AccountDeletionRequestRepository(session_a))

        task_b = asyncio.create_task(second(AccountDeletionRequestRepository(session_b)))
        await asyncio.sleep(_BLOCK_PROBE_SECONDS)
        assert not task_b.done(), "transaction B should be blocked on A's row lock"

        await session_a.commit()
        result_b = await asyncio.wait_for(task_b, timeout=10)
        await session_b.commit()
        return result_a, result_b
    finally:
        await session_a.close()
        await session_b.close()


# ---------------------------------------------------------------------------
# Cancel vs deletion start — both orders, with the two transactions'
# now() values straddling cancel_until (the hardest case: each statement's
# own time condition is individually true).
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("cancel_first", [True, False], ids=["cancel-first", "start-first"])
async def test_cancel_vs_deletion_start_exactly_one_wins(engine, cancel_first):
    _, request_id = await _committed_request(engine, status="APPROVED")

    session_cancel = AsyncSession(engine.raw, expire_on_commit=False)
    session_start = AsyncSession(engine.raw, expire_on_commit=False)
    try:
        # Transaction "cancel" begins first: its now() is earlier.
        t_cancel = (await session_cancel.execute(text("SELECT now()"))).scalar_one()
        await asyncio.sleep(0.05)
        t_start = (await session_start.execute(text("SELECT now()"))).scalar_one()
        assert t_cancel < t_start

        # Commit (from a third connection) a cancel_until strictly between
        # them: cancel's now() < cancel_until <= start's now().
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE auth.account_deletion_requests SET "
                    "requested_at = CAST(:mid AS timestamptz) - interval '7 days', "
                    "cancel_until = CAST(:mid AS timestamptz), "
                    "deadline_at  = CAST(:mid AS timestamptz) + interval '7 days' WHERE id = :id"
                ),
                {"mid": t_cancel + (t_start - t_cancel) / 2, "id": request_id},
            )

        repo_cancel = AccountDeletionRequestRepository(session_cancel)
        repo_start = AccountDeletionRequestRepository(session_start)
        first, second = (
            (lambda: repo_cancel.cancel(request_id), lambda: repo_start.mark_deleting(request_id))
            if cancel_first
            else (lambda: repo_start.mark_deleting(request_id), lambda: repo_cancel.cancel(request_id))
        )
        first_session, second_session = (
            (session_cancel, session_start) if cancel_first else (session_start, session_cancel)
        )

        first_result = await first()
        assert first_result is not None  # each condition is individually satisfiable
        task = asyncio.create_task(second())
        await asyncio.sleep(_BLOCK_PROBE_SECONDS)
        assert not task.done()
        await first_session.commit()
        second_result = await asyncio.wait_for(task, timeout=10)
        await second_session.commit()
    finally:
        await session_cancel.close()
        await session_start.close()

    assert second_result is None  # the loser updated zero rows
    expected = DeletionRequestStatus.CANCELLED if cancel_first else DeletionRequestStatus.DELETING
    assert await _status(engine, request_id) == expected


# ---------------------------------------------------------------------------
# Approve vs cancel; reject vs cancel — both orders
# ---------------------------------------------------------------------------
async def test_cancel_then_approve_approve_loses(engine):
    _, request_id = await _committed_request(engine)
    cancelled, approved = await _race(
        engine, lambda r: r.cancel(request_id), lambda r: r.approve(request_id, admin_id="sa-1")
    )
    assert cancelled is not None and approved is None
    assert await _status(engine, request_id) == DeletionRequestStatus.CANCELLED


async def test_approve_then_cancel_user_still_wins_within_window(engine):
    """R4: an approval never shortens the window — a cancel serialized
    after it still succeeds (APPROVED → CANCELLED)."""
    _, request_id = await _committed_request(engine)
    approved, cancelled = await _race(
        engine, lambda r: r.approve(request_id, admin_id="sa-1"), lambda r: r.cancel(request_id)
    )
    assert approved is not None and cancelled is not None
    assert await _status(engine, request_id) == DeletionRequestStatus.CANCELLED


async def test_reject_then_cancel_cancel_loses(engine):
    _, request_id = await _committed_request(engine)
    rejected, cancelled = await _race(
        engine,
        lambda r: r.reject(request_id, admin_id="sa-1", reason_code="LEGAL_HOLD", note=None),
        lambda r: r.cancel(request_id),
    )
    assert rejected is not None and cancelled is None
    assert await _status(engine, request_id) == DeletionRequestStatus.REJECTED


async def test_cancel_then_reject_reject_loses(engine):
    _, request_id = await _committed_request(engine)
    cancelled, rejected = await _race(
        engine,
        lambda r: r.cancel(request_id),
        lambda r: r.reject(request_id, admin_id="sa-1", reason_code="LEGAL_HOLD", note=None),
    )
    assert cancelled is not None and rejected is None
    assert await _status(engine, request_id) == DeletionRequestStatus.CANCELLED


async def test_two_admins_approving_concurrently_only_one_records_the_decision(engine):
    _, request_id = await _committed_request(engine)
    first, second = await _race(
        engine, lambda r: r.approve(request_id, admin_id="sa-1"), lambda r: r.approve(request_id, admin_id="sa-2")
    )
    assert first is not None and second is None
    async with engine.connect() as conn:
        decided_by = (
            await conn.execute(
                text("SELECT decided_by_admin_id FROM auth.account_deletion_requests WHERE id = :id"), {"id": request_id}
            )
        ).scalar_one()
    assert decided_by == "sa-1"


# ---------------------------------------------------------------------------
# Duplicate submissions and duplicate sweepers
# ---------------------------------------------------------------------------
async def test_concurrent_duplicate_submissions_create_exactly_one_request(engine):
    async with AsyncSession(engine.raw, expire_on_commit=False) as session:
        user = await UserRepository(session).create_verified_user(
            name="Dup", email=f"del-dup-{uuid.uuid4().hex[:10]}@example.com"
        )
        engine.created_users.append(user.id)
        await session.commit()

    kwargs = dict(user_id=user.id, channel="APP", user_reason=None, notify_email=None, notify_phone=None)
    first, second = await _race(engine, lambda r: r.create(**kwargs), lambda r: r.create(**kwargs))
    assert first is not None and second is None  # unique index decided, B blocked then lost
    async with engine.connect() as conn:
        count = (
            await conn.execute(
                text("SELECT count(*) FROM auth.account_deletion_requests WHERE user_id = :u"), {"u": user.id}
            )
        ).scalar_one()
    assert count == 1


async def test_two_concurrent_auto_approval_sweeps_never_double_process(engine):
    """Duplicate worker execution: sweeper A holds the due row; sweeper B
    runs at the same time and SKIP LOCKED makes it skip (not block on, not
    re-approve) that row."""
    _, request_id = await _committed_request(engine, requested_offset="-15 days")
    session_a = AsyncSession(engine.raw, expire_on_commit=False)
    session_b = AsyncSession(engine.raw, expire_on_commit=False)
    try:
        approved_a = await AccountDeletionRequestRepository(session_a).auto_approve_due(limit=1000)
        assert request_id in {r.id for r in approved_a}
        # B is not blocked — SKIP LOCKED returns immediately.
        approved_b = await asyncio.wait_for(
            AccountDeletionRequestRepository(session_b).auto_approve_due(limit=1000), timeout=5
        )
        assert request_id not in {r.id for r in approved_b}
        await session_a.commit()
        await session_b.commit()
    finally:
        await session_a.close()
        await session_b.close()

    # A later sweep finds nothing left to do for this row.
    async with AsyncSession(engine.raw, expire_on_commit=False) as session_c:
        again = await AccountDeletionRequestRepository(session_c).auto_approve_due(limit=1000)
        await session_c.commit()
    assert request_id not in {r.id for r in again}
    assert await _status(engine, request_id) == DeletionRequestStatus.APPROVED


async def test_two_workers_starting_the_same_deletion_only_one_starts_it(engine):
    _, request_id = await _committed_request(engine, status="APPROVED", requested_offset="-8 days")
    first, second = await _race(engine, lambda r: r.mark_deleting(request_id), lambda r: r.mark_deleting(request_id))
    assert first is not None and second is None
    assert await _status(engine, request_id) == DeletionRequestStatus.DELETING


async def test_two_concurrent_start_sweeps_start_each_request_exactly_once(engine):
    """Two deletion workers sweeping at the same moment: SKIP LOCKED means
    the second neither blocks on nor re-starts the row the first holds."""
    _, request_id = await _committed_request(engine, status="APPROVED", requested_offset="-8 days")
    session_a = AsyncSession(engine.raw, expire_on_commit=False)
    session_b = AsyncSession(engine.raw, expire_on_commit=False)
    try:
        started_a = await AccountDeletionRequestRepository(session_a).start_due(limit=1000)
        started_b = await asyncio.wait_for(AccountDeletionRequestRepository(session_b).start_due(limit=1000), timeout=5)
        await session_a.commit()
        await session_b.commit()
    finally:
        await session_a.close()
        await session_b.close()
    assert request_id in {r.id for r in started_a}
    assert request_id not in {r.id for r in started_b}
    assert await _status(engine, request_id) == DeletionRequestStatus.DELETING


async def test_cancel_holding_the_row_makes_the_start_sweep_skip_it(engine):
    """A user cancel in flight (row locked) vs the start sweep: the sweep
    skips it; once the cancel commits, deletion never starts."""
    _, request_id = await _committed_request(engine, status="APPROVED", requested_offset="-6 days")
    session_cancel = AsyncSession(engine.raw, expire_on_commit=False)
    session_sweep = AsyncSession(engine.raw, expire_on_commit=False)
    try:
        assert await AccountDeletionRequestRepository(session_cancel).cancel(request_id) is not None
        swept = await asyncio.wait_for(AccountDeletionRequestRepository(session_sweep).start_due(limit=1000), timeout=5)
        await session_cancel.commit()
        await session_sweep.commit()
    finally:
        await session_cancel.close()
        await session_sweep.close()
    assert request_id not in {r.id for r in swept}
    assert await _status(engine, request_id) == DeletionRequestStatus.CANCELLED
