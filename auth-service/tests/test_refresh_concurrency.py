"""Refreshes of one session at the same moment as each other, as a revocation, and as an old-style writer.

Real commits on separate Postgres connections, stopped at fixed points (the rollback-scoped `db_session` can't show
this). "Waiting" is read from Postgres itself, never assumed after a delay. Each test makes and deletes its own user.

No test here runs the released auth-service: the old-style writer is a hand-made copy of what its rotation writes.
"""

import asyncio
import importlib.util
import pathlib
import random
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.models.session import Session
from app.repositories.session_repository import SessionRepository, hash_refresh_token
from app.repositories.user_repository import UserRepository
from app.services.admin_user_service import AdminUserService
from app.services.auth_service import AuthService
from sendlo_shared.exceptions import UnauthorizedException
from sendlo_shared.security import create_refresh_token

pytestmark = pytest.mark.asyncio

settings = get_settings()
MIGRATION = (pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions"
             / "d7a1f3c8e5b2_refresh_token_idempotency.py")


class Pause:
    def __init__(self) -> None:
        self.reached, self.resume = asyncio.Event(), asyncio.Event()

    def before_commit(self, session) -> None:
        """Stops at the session's first commit: everything is written and locked, nothing is visible yet."""
        real = session.commit

        async def commit():
            await session.flush()
            session.commit = real
            self.reached.set()
            await self.resume.wait()
            await real()

        session.commit = commit


class World:
    def __init__(self, factory, user_id, session_id, token) -> None:
        self.factory, self.user_id, self.session_id, self.token = factory, user_id, session_id, token

    @staticmethod
    def service(db) -> AuthService:
        return AuthService(
            settings=settings, user_repo=UserRepository(db), session_repo=SessionRepository(db),
            login_attempt_repo=None, otp_service=None, registration_sessions=None, email_sender=None,
            google_oauth_client=None, avatar_service=None, redis_client=None)

    async def refresh(self, token, operation_id=None, pause: Pause | None = None) -> str:
        async with self.factory() as db:
            if pause:
                pause.before_commit(db)
            answer = await self.service(db).refresh(raw_refresh_token=token, operation_id=operation_id)
            await db.commit()
            return answer.refresh_token

    async def end(self, how: str, pause: Pause | None = None) -> None:
        async with self.factory() as db:
            if pause:
                pause.before_commit(db)
            admin = AdminUserService(user_repo=UserRepository(db), session_repo=SessionRepository(db))
            if how == "logout":
                sessions = SessionRepository(db)
                await sessions.revoke(await sessions.get_by_id(self.session_id))
            elif how == "sign-out-everywhere":
                await SessionRepository(db).revoke_all_for_user(self.user_id)
            elif how == "suspension":
                await admin.set_active(user_id=self.user_id, is_active=False)
            elif how == "soft-delete":
                await admin.soft_delete(user_id=self.user_id, reason="test")
            elif how == "deletion-lock":
                await admin.lock_for_deletion(user_id=self.user_id)
            else:
                await admin.hard_delete(user_id=self.user_id)
            await db.commit()

    async def row(self):
        async with self.factory() as db:
            return await db.get(Session, self.session_id)

    async def until_blocked(self, task) -> None:
        """Until Postgres reports a connection of this database waiting for a lock."""
        async with self.factory() as db:
            for _ in range(500):
                assert not task.done(), "went ahead instead of waiting"
                if await db.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                                        "AND wait_event_type = 'Lock'")):
                    return
                await db.rollback()
                await asyncio.sleep(0.01)
        raise AssertionError("never waited for the lock")

    async def overlap(self, first, second) -> list:
        """`first(pause)` stops just before its commit, `second()` runs into its lock, then `first` goes on."""
        pause = Pause()
        leading = asyncio.create_task(first(pause))
        await asyncio.wait_for(pause.reached.wait(), 10)
        trailing = asyncio.create_task(second())
        try:
            await self.until_blocked(trailing)
        finally:
            pause.resume.set()
        return await asyncio.wait_for(asyncio.gather(leading, trailing, return_exceptions=True), 15)


@pytest_asyncio.fixture
async def world(monkeypatch):
    monkeypatch.setattr(settings, "refresh_replay_enabled", True)
    engine = create_async_engine(settings.database_url, pool_size=10)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    session_id = uuid.uuid4()
    async with factory() as db:
        user = await UserRepository(db).create_verified_user(
            name="Race", email=f"refresh-race-{uuid.uuid4().hex[:10]}@example.com")
        token = create_refresh_token(
            subject=str(user.id), session_id=str(session_id), secret_key=settings.jwt_secret_key,
            algorithm=settings.jwt_algorithm, issuer=settings.jwt_issuer, audience=settings.jwt_audience)
        await SessionRepository(db).create(
            session_id=session_id, user_id=user.id, refresh_token_hash=hash_refresh_token(token),
            expires_at=datetime.now(timezone.utc) + timedelta(days=30), login_method="PHONE_OTP")
        await db.commit()
    yield World(factory, user.id, session_id, token)
    async with engine.begin() as conn:
        for table, column in (("sessions", "user_id"), ("deleted_user_tombstones", "user_id"), ("users", "id")):
            await conn.execute(text(f"DELETE FROM auth.{table} WHERE {column} = :u"), {"u": user.id})
    await engine.dispose()


# --- two refreshes --------------------------------------------------------------------------------------------


async def test_same_operation_the_second_waits_and_gets_the_same_successor(world):
    operation = uuid.uuid4()
    first, second = await world.overlap(
        lambda pause: world.refresh(world.token, operation, pause), lambda: world.refresh(world.token, operation))
    assert first == second and isinstance(first, str)
    row = await world.row()
    assert row.refresh_token_hash == hash_refresh_token(first) and row.refresh_count == 1 and row.revoked_at is None


@pytest.mark.parametrize("other", [uuid.uuid4(), None], ids=["different-operation", "no-operation"])
async def test_another_operation_waits_and_is_then_taken_for_reuse(world, other):
    first, second = await world.overlap(
        lambda pause: world.refresh(world.token, uuid.uuid4(), pause), lambda: world.refresh(world.token, other))
    assert isinstance(first, str) and isinstance(second, UnauthorizedException)
    assert (await world.row()).revoked_at is not None
    with pytest.raises(UnauthorizedException):
        await world.refresh(first, uuid.uuid4())


async def test_a_refresh_that_rolls_back_leaves_the_token_for_the_one_waiting(world):
    operation = uuid.uuid4()

    class Crash(Exception):
        pass

    async def crashing(pause):
        async with world.factory() as db:
            sessions = SessionRepository(db)
            row = await sessions.get_locked_by_id(world.session_id)
            row.last_seen_at = datetime.now(timezone.utc)
            await db.flush()
            pause.reached.set()
            await pause.resume.wait()
            raise Crash

    first, second = await world.overlap(crashing, lambda: world.refresh(world.token, operation))
    assert isinstance(first, Crash) and isinstance(second, str)
    assert (await world.row()).refresh_count == 1


async def _assert_open_with(world, token, count) -> None:
    row = await world.row()
    assert (row.refresh_token_hash, row.refresh_count, row.revoked_at) == (hash_refresh_token(token), count, None)


async def test_a_replay_that_waited_for_its_successors_rotation_is_refused(world):
    operation = uuid.uuid4()
    t1 = await world.refresh(world.token, operation)
    t2, replayed = await world.overlap(
        lambda pause: world.refresh(t1, uuid.uuid4(), pause), lambda: world.refresh(world.token, operation))
    assert isinstance(t2, str) and isinstance(replayed, UnauthorizedException)
    assert (await world.row()).revoked_at is not None  # t1 was used: this is reuse, and t2 ends with the session
    with pytest.raises(UnauthorizedException):
        await world.refresh(t2, uuid.uuid4())


async def test_a_successors_rotation_that_waited_for_a_replay_goes_on(world):
    operation = uuid.uuid4()
    t1 = await world.refresh(world.token, operation)
    replayed, t2 = await world.overlap(
        lambda pause: world.refresh(world.token, operation, pause), lambda: world.refresh(t1, uuid.uuid4()))
    assert replayed == t1 and isinstance(t2, str) and t2 != t1
    await _assert_open_with(world, t2, 2)


@pytest.mark.parametrize("committed", [False, True], ids=["before-it-is-sent", "before-it-is-confirmed"])
async def test_a_refresh_cancelled_at_its_commit_can_be_repeated(world, committed):
    operation, pause = uuid.uuid4(), Pause()

    async def cancelled():
        async with world.factory() as db:
            real = db.commit

            async def commit():
                await db.flush()
                if committed:
                    await real()
                pause.reached.set()
                await pause.resume.wait()  # never set: only the cancellation ends this

            db.commit = commit
            await world.service(db).refresh(raw_refresh_token=world.token, operation_id=operation)

    task = asyncio.create_task(cancelled())
    await asyncio.wait_for(pause.reached.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    row = await world.row()
    assert (row.refresh_count, row.refresh_token_hash != hash_refresh_token(world.token)) == (committed, committed)
    successor = await world.refresh(world.token, operation)
    if committed:
        assert row.refresh_token_hash == hash_refresh_token(successor)
    await _assert_open_with(world, successor, 1)


async def test_a_refresh_cancelled_while_postgres_commits_can_be_repeated(world):
    """Whether Postgres still committed is left to chance; the retry has to settle it either way."""
    current = world.token
    for count in range(1, 61):
        operation, pause = uuid.uuid4(), Pause()
        task = asyncio.create_task(world.refresh(current, operation, pause))
        await asyncio.wait_for(pause.reached.wait(), 10)
        pause.resume.set()
        for _ in range(random.randint(1, 5)):
            await asyncio.sleep(0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        current = await world.refresh(current, operation)
        await _assert_open_with(world, current, count)


async def test_unpaused_races_never_leave_two_valid_successors(world):
    current = world.token
    for count in range(1, 21):
        operation = uuid.uuid4()
        answers = await asyncio.gather(*[world.refresh(current, operation) for _ in range(5)])
        assert len(set(answers)) == 1
        current = answers[0]
        assert (await world.row()).refresh_count == count
    results = await asyncio.gather(*[world.refresh(current, uuid.uuid4()) for _ in range(5)], return_exceptions=True)
    assert sum(isinstance(r, str) for r in results) == 1
    assert (await world.row()).revoked_at is not None


# --- a refresh and the end of the session ---------------------------------------------------------------------

ENDINGS = ["logout", "sign-out-everywhere", "suspension", "soft-delete", "deletion-lock", "hard-delete"]


@pytest.mark.parametrize("how", ENDINGS)
@pytest.mark.parametrize("replay", [False, True], ids=["rotation", "replay"])
async def test_an_ending_that_came_first_refuses_the_waiting_refresh(world, how, replay):
    operation = uuid.uuid4()
    if replay:
        await world.refresh(world.token, operation)
    ended, refreshed = await world.overlap(
        lambda pause: world.end(how, pause), lambda: world.refresh(world.token, operation))
    assert ended is None and isinstance(refreshed, UnauthorizedException)


@pytest.mark.parametrize("how", ENDINGS)
@pytest.mark.parametrize("replay", [False, True], ids=["rotation", "replay"])
async def test_an_ending_that_waited_for_a_refresh_ends_its_successor_too(world, how, replay):
    operation = uuid.uuid4()
    if replay:
        await world.refresh(world.token, operation)
    successor, ended = await world.overlap(
        lambda pause: world.refresh(world.token, operation, pause), lambda: world.end(how))
    assert isinstance(successor, str) and ended is None
    for token, op in ((world.token, operation), (successor, uuid.uuid4())):
        with pytest.raises(UnauthorizedException):
            await world.refresh(token, op)
    row = await world.row()
    assert row is None if how == "hard-delete" else row.revoked_at is not None


# --- an old-style writer on the same database -----------------------------------------------------------------
#
# These check the trigger, and the new code next to it, against writes shaped like those of the auth-service released
# before migration d7a1f3c8e5b2. The two functions below are a copy made by hand, on the current model: they are not
# that release, and nothing here fails if the copy is wrong. Its token checks and its reuse handling aren't covered.


async def _copied_old_read(db, session_id) -> Session:
    return await db.get(Session, session_id)  # no lock


async def _copied_old_write(db, record: Session, new_hash: str) -> None:
    """Copied from `SessionRepository.rotate` at 40492ad, without its optional `ip_address`. The commit came after
    the answer there."""
    record.refresh_token_hash = new_hash
    record.expires_at = datetime.now(timezone.utc) + timedelta(days=30)
    record.last_seen_at = datetime.now(timezone.utc)
    record.refresh_count += 1
    await db.flush()


def _stale(error) -> bool:
    return isinstance(error, DBAPIError) and getattr(error.orig, "sqlstate", None) == "40001"


async def test_an_old_style_writer_that_read_before_a_new_rotation_is_refused(world):
    operation = uuid.uuid4()
    async with world.factory() as old:
        record = await _copied_old_read(old, world.session_id)
        successor = await world.refresh(world.token, operation)
        with pytest.raises(DBAPIError) as refused:
            await _copied_old_write(old, record, uuid.uuid4().hex * 2)
        assert _stale(refused.value)
        await old.rollback()
    assert (await world.row()).refresh_token_hash == hash_refresh_token(successor)
    assert await world.refresh(world.token, operation) == successor
    assert isinstance(await world.refresh(successor, uuid.uuid4()), str)


async def test_an_old_style_writer_waiting_for_a_new_rotation_is_refused_once_it_commits(world):
    async def old_writer():
        async with world.factory() as old:
            record = await _copied_old_read(old, world.session_id)
            await _copied_old_write(old, record, uuid.uuid4().hex * 2)

    successor, refused = await world.overlap(
        lambda pause: world.refresh(world.token, uuid.uuid4(), pause), old_writer)
    assert _stale(refused)
    assert (await world.row()).refresh_token_hash == hash_refresh_token(successor)


async def test_a_new_refresh_waiting_for_an_old_style_rotation_does_not_make_a_second_branch(world):
    old_hash = uuid.uuid4().hex * 2

    async def old_writer(pause):
        async with world.factory() as old:
            await _copied_old_write(old, await _copied_old_read(old, world.session_id), old_hash)
            pause.reached.set()
            await pause.resume.wait()
            await old.commit()

    written, refreshed = await world.overlap(old_writer, lambda: world.refresh(world.token, uuid.uuid4()))
    assert written is None and isinstance(refreshed, UnauthorizedException)
    row = await world.row()
    assert row.refresh_token_hash == old_hash and row.revoked_at is not None


async def test_two_old_style_writers_cannot_both_rotate(world):
    async with world.factory() as one, world.factory() as two:
        first, second = await _copied_old_read(one, world.session_id), await _copied_old_read(two, world.session_id)
        await _copied_old_write(one, first, "a" * 64)
        await one.commit()
        with pytest.raises(DBAPIError) as refused:
            await _copied_old_write(two, second, "b" * 64)
        assert _stale(refused.value)


async def test_an_ordinary_old_style_rotation_works_and_closes_the_replay_before_it(world):
    """It leaves the four columns describing the rotation before its own: nothing may be rebuilt from them."""
    operation = uuid.uuid4()
    await world.refresh(world.token, operation)
    async with world.factory() as old:
        await _copied_old_write(old, await _copied_old_read(old, world.session_id), "c" * 64)
        await old.commit()
    with pytest.raises(UnauthorizedException):
        await world.refresh(world.token, operation)
    assert (await world.row()).revoked_at is not None


# --- the migration --------------------------------------------------------------------------------------------


def _migration():
    spec = importlib.util.spec_from_file_location("refresh_migration_d7a1f3c8e5b2", MIGRATION)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


@pytest.mark.parametrize("step", ["upgrade", "downgrade"])
async def test_the_migration_gives_up_instead_of_waiting_for_the_table(world, monkeypatch, step):
    """The step's first statement needs the table lock, so `upgrade` gets no further here than on a schema without
    the columns. Rolled back either way, so the test database keeps its schema."""
    migration = _migration()
    assert migration.LOCK_TIMEOUT == "SET LOCAL lock_timeout = '5s'"
    monkeypatch.setattr(migration, "LOCK_TIMEOUT", "SET LOCAL lock_timeout = '300ms'")

    def run(conn):
        with Operations.context(MigrationContext.configure(conn)):
            getattr(migration, step)()

    async with world.factory() as reader, world.factory() as db:
        await reader.execute(text("SELECT count(*) FROM auth.sessions"))  # its transaction stays open
        conn = await db.connection()
        with pytest.raises(DBAPIError) as refused:
            await asyncio.wait_for(conn.run_sync(run), 10)
        assert refused.value.orig.sqlstate == "55P03"  # lock_not_available
        await db.rollback()
        assert await db.scalar(text("SHOW lock_timeout")) == "0"  # it doesn't outlive the migration
    assert isinstance(await world.refresh(world.token, uuid.uuid4()), str)


async def test_the_migration_downgrades_and_upgrades_and_plain_rotations_work_on_both(world):
    """In one transaction that is rolled back, so the test database keeps its schema."""
    migration = _migration()
    new_columns = {"rotated_from_hash", "rotation_operation_hash", "rotation_token_jti", "rotation_issued_at"}
    await world.refresh(world.token, uuid.uuid4())

    def steps(conn):
        def objects():
            columns = conn.execute(text("SELECT column_name FROM information_schema.columns WHERE table_schema = 'auth' "
                                        "AND table_name = 'sessions'")).scalars()
            triggers = conn.scalar(text("SELECT count(*) FROM pg_trigger WHERE tgname = 'sessions_refuse_stale_rotation'"))
            functions = conn.scalar(text("SELECT count(*) FROM pg_proc WHERE proname = 'sessions_refuse_stale_rotation'"))
            return new_columns & set(columns), triggers, functions

        def rotate(new_hash, count):
            conn.execute(text("UPDATE auth.sessions SET refresh_token_hash = :h, refresh_count = :c WHERE id = :s"),
                         {"h": new_hash, "c": count, "s": world.session_id})

        assert objects() == (new_columns, 1, 1)
        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
            assert objects() == (set(), 0, 0)
            rotate("d" * 64, 2)
            migration.upgrade()
            assert objects() == (new_columns, 1, 1)
        # The session survived both, with nothing to replay, and is guarded again.
        assert conn.execute(text("SELECT refresh_count, rotated_from_hash FROM auth.sessions WHERE id = :s"),
                            {"s": world.session_id}).one() == (2, None)
        rotate("e" * 64, 3)
        with pytest.raises(DBAPIError) as refused:
            with conn.begin_nested():
                rotate("f" * 64, 3)
        assert _stale(refused.value)
        conn.execute(text("UPDATE auth.sessions SET revoked_at = now() WHERE id = :s"), {"s": world.session_id})

    async with world.factory() as db:
        conn = await db.connection()
        await conn.run_sync(steps)
        await db.rollback()
