"""Audit AD-10: a deletion request and the manual hard delete's lock for the same user at the same moment.

Real commits on separate connections (the rollback-scoped `db_session` can't show this). Each test creates and deletes
its own user. Before the fix both sides read without a lock and both could succeed: the user then held a request they
could still cancel while other services' data was already being deleted.
"""

import asyncio
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.models.enums import DeletionRequestChannel
from app.repositories.account_deletion_request_repository import AccountDeletionRequestRepository
from app.repositories.session_repository import SessionRepository
from app.repositories.user_repository import UserRepository
from app.services.account_deletion_service import AccountDeletionService
from app.services.admin_user_service import AdminUserService
from sendlo_shared.exceptions import ConflictException

pytestmark = pytest.mark.asyncio


class _PausingRequests(AccountDeletionRequestRepository):
    """Stops right after looking for an open request: the point where the old code had decided but not written."""

    def __init__(self, session, reached: asyncio.Event, resume: asyncio.Event) -> None:
        super().__init__(session)
        self._reached, self._resume = reached, resume

    async def get_open_for_user(self, user_id):
        found = await super().get_open_for_user(user_id)
        self._reached.set()
        await self._resume.wait()
        return found


@pytest_asyncio.fixture
async def race():
    engine = create_async_engine(get_settings().database_url, pool_size=10)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with factory() as session:
        user = await UserRepository(session).create_verified_user(
            name="Race", email=f"del-race-{uuid.uuid4().hex[:10]}@example.com")
        await session.commit()
    yield factory, user
    async with engine.begin() as conn:
        for table in ("account_deletion_requests", "sessions"):
            await conn.execute(text(f"DELETE FROM auth.{table} WHERE user_id = :u"), {"u": user.id})
        await conn.execute(text("DELETE FROM auth.users WHERE id = :u"), {"u": user.id})
    await engine.dispose()


async def _request(factory, user, requests=AccountDeletionRequestRepository):
    async with factory() as session:
        service = AccountDeletionService(
            request_repo=requests(session), user_repo=UserRepository(session), session_repo=SessionRepository(session),
            otp_service=None, deletion_sessions=None,
        )
        await service._create(user=user, channel=DeletionRequestChannel.WEB, reason=None)
        await session.commit()


async def _lock(factory, user, requests=AccountDeletionRequestRepository):
    async with factory() as session:
        service = AdminUserService(user_repo=UserRepository(session), session_repo=SessionRepository(session),
                                   deletion_request_repo=requests(session))
        await service.lock_for_deletion(user_id=user.id)
        await session.commit()


async def _state(factory, user) -> tuple[int, bool]:
    """(open requests, restricted)"""
    async with factory() as session:
        found = await session.execute(text(
            "SELECT (SELECT count(*) FROM auth.account_deletion_requests r WHERE r.user_id = u.id AND "
            "r.status IN ('PENDING', 'APPROVED', 'DELETING')), u.deletion_requested_at IS NOT NULL "
            "FROM auth.users u WHERE u.id = :u"), {"u": user.id})
        return tuple(found.one())


async def _overlap(first, second, factory, user):
    """Start `first`, pause it after its check, start `second`, then let `first` go on. Returns both outcomes."""
    reached, resume = asyncio.Event(), asyncio.Event()
    leading = asyncio.create_task(first(factory, user, lambda s: _PausingRequests(s, reached, resume)))
    await asyncio.wait_for(reached.wait(), timeout=10)
    trailing = asyncio.create_task(second(factory, user))
    await asyncio.sleep(0.3)
    assert not trailing.done(), "the second operation went ahead instead of waiting for the first"
    resume.set()
    return await asyncio.wait_for(asyncio.gather(leading, trailing, return_exceptions=True), timeout=15)


async def test_once_the_manual_lock_has_begun_no_cancellable_request_can_appear(race):
    factory, user = race
    lock, request = await _overlap(_lock, _request, factory, user)
    assert lock is None and isinstance(request, ConflictException)
    assert await _state(factory, user) == (0, True)  # locked, and nothing the user could cancel


async def test_once_a_request_has_begun_the_manual_lock_is_refused(race):
    factory, user = race
    request, lock = await _overlap(_request, _lock, factory, user)
    assert request is None and isinstance(lock, ConflictException)
    assert await _state(factory, user) == (1, True)  # the request owns the deletion; the saga never starts cleanup


async def test_exactly_one_wins_however_they_interleave(race):
    factory, user = race
    for _ in range(25):
        results = await asyncio.gather(_request(factory, user), _lock(factory, user), return_exceptions=True)
        assert sorted(type(r).__name__ for r in results) == ["ConflictException", "NoneType"], results
        open_requests, restricted = await _state(factory, user)
        assert restricted and open_requests == (1 if results[0] is None else 0)
        async with factory() as session:
            await session.execute(text("DELETE FROM auth.account_deletion_requests WHERE user_id = :u"), {"u": user.id})
            await session.execute(text("UPDATE auth.users SET deletion_requested_at = NULL WHERE id = :u"), {"u": user.id})
            await session.commit()
