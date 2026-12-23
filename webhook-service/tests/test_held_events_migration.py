"""The WA-3 migrations of `webhook.events` must not stop webhooks (Instagram's included) from being stored.

Each test runs Alembic in a subprocess against its own temporary database, on the server from DATABASE_URL.
"""

import asyncio
import os
import sys
import time
import uuid
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy.engine import make_url

from app.core.config import get_settings

pytestmark = pytest.mark.asyncio

_ROOT = Path(__file__).resolve().parents[1]
_BEFORE_WA3, _BEFORE_INDEX, _HEAD = "b7f2a5c8e913", "d4e9b7f2a6c8", "e6a1c9d4f3b7"
_INSERT = (
    "insert into webhook.events (id, meta_field, payload, payload_fingerprint, processing_status) "
    "values ($1, 'comments', '{}', $2, $3)"
)


class Database:
    def __init__(self, name: str) -> None:
        self.url = make_url(get_settings().database_url).set(database=name)

    async def connect(self) -> asyncpg.Connection:
        # Any statement that has to queue for a lock fails after 1 s instead of hanging the test.
        return await asyncpg.connect(
            self.url.set(drivername="postgresql").render_as_string(hide_password=False),
            server_settings={"lock_timeout": "1000"},
        )

    async def alembic(self, *args: str) -> tuple[int, str]:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "alembic", *args, cwd=_ROOT,
            env={**os.environ, "DATABASE_URL": self.url.render_as_string(hide_password=False)},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), 60)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        return process.returncode, output.decode(errors="replace")

    async def upgrade(self, revision: str) -> None:
        code, output = await self.alembic("upgrade", revision)
        assert code == 0, output


@pytest_asyncio.fixture
async def temporary():
    name = f"webhook_migration_{uuid.uuid4().hex[:12]}"
    server = await asyncpg.connect(
        make_url(get_settings().database_url).set(drivername="postgresql").render_as_string(hide_password=False)
    )
    await server.execute(f'create database "{name}"')
    try:
        database = Database(name)
        connection = await database.connect()
        await connection.execute("create schema webhook")
        await connection.close()
        yield database
    finally:
        await server.execute(f'drop database "{name}" with (force)')
        await server.close()


async def _insert(connection: asyncpg.Connection, status: str = "PUBLISHED") -> uuid.UUID:
    event_id = uuid.uuid4()
    await connection.execute(_INSERT, event_id, uuid.uuid4().hex, status)
    return event_id


async def _revision(connection: asyncpg.Connection) -> str:
    return await connection.fetchval("select version_num from webhook.alembic_version")


async def _index_is_valid(connection: asyncpg.Connection) -> bool | None:
    return await connection.fetchval(
        "select indisvalid from pg_index where indexrelid = to_regclass('webhook.ix_events_held_for_account_id')"
    )


async def _index_builder(connection: asyncpg.Connection) -> int:
    """Process id of the index build, once it waits for the transactions that are older than it."""
    async with asyncio.timeout(30):
        while True:
            pid = await connection.fetchval(
                "select pid from pg_stat_activity where datname = current_database() "
                "and query like 'CREATE INDEX%ix_events_held_for_account_id%' and wait_event_type = 'Lock'"
            )
            if pid:
                return pid
            await asyncio.sleep(0.05)


async def test_upgrade_downgrade_and_upgrade_again_keep_every_event(temporary):
    await temporary.upgrade(_BEFORE_WA3)
    connection = await temporary.connect()
    published = await _insert(connection)

    await temporary.upgrade("head")
    assert (await _revision(connection), await _index_is_valid(connection)) == (_HEAD, True)
    code, output = await temporary.alembic("check")
    assert code == 0, output
    held, expired = await _insert(connection, "HELD"), await _insert(connection, "EXPIRED")

    code, output = await temporary.alembic("downgrade", _BEFORE_WA3)
    assert code == 0, output
    assert await _index_is_valid(connection) is None
    rows = await connection.fetch("select id, processing_status::text from webhook.events")
    assert {row[0]: row[1] for row in rows} == {published: "PUBLISHED", held: "FAILED", expired: "EXPIRED"}

    await temporary.upgrade("head")
    assert (await _revision(connection), await _index_is_valid(connection)) == (_HEAD, True)
    await connection.close()


async def test_events_are_read_and_stored_while_the_index_is_built(temporary):
    await temporary.upgrade(_BEFORE_INDEX)
    connection, open_writer = await temporary.connect(), await temporary.connect()
    assert await _index_is_valid(connection) is None  # the revisions that lock the table build no index
    transaction = open_writer.transaction()
    await transaction.start()
    await _insert(open_writer)  # keeps the build waiting, so the next lines certainly run during it

    upgrade = asyncio.create_task(temporary.upgrade("head"))
    await _index_builder(connection)
    await _insert(connection)
    assert await connection.fetchval("select count(*) from webhook.events") == 1

    await transaction.commit()
    await upgrade
    assert (await _revision(connection), await _index_is_valid(connection)) == (_HEAD, True)
    await open_writer.close()
    await connection.close()


async def test_an_interrupted_index_build_is_repaired_by_running_the_upgrade_again(temporary):
    await temporary.upgrade(_BEFORE_INDEX)
    connection, open_writer = await temporary.connect(), await temporary.connect()
    transaction = open_writer.transaction()
    await transaction.start()
    await _insert(open_writer)

    upgrade = asyncio.create_task(temporary.alembic("upgrade", "head"))
    await connection.fetchval("select pg_terminate_backend($1)", await _index_builder(connection))
    code, _ = await upgrade
    assert code != 0
    assert (await _revision(connection), await _index_is_valid(connection)) == (_BEFORE_INDEX, False)

    await transaction.commit()
    await temporary.upgrade("head")
    assert (await _revision(connection), await _index_is_valid(connection)) == (_HEAD, True)
    await open_writer.close()
    await connection.close()


async def test_the_migration_gives_up_instead_of_queueing_webhooks_behind_a_long_transaction(temporary):
    await temporary.upgrade(_BEFORE_WA3)
    connection, open_reader = await temporary.connect(), await temporary.connect()
    transaction = open_reader.transaction()
    await transaction.start()
    await open_reader.fetch("select id from webhook.events")

    started = time.monotonic()
    code, output = await temporary.alembic("upgrade", "head")
    assert code != 0 and "lock timeout" in output
    assert time.monotonic() - started < 30  # 5 s of waiting plus starting Alembic
    assert await _revision(connection) == _BEFORE_WA3
    await _insert(connection)

    await transaction.commit()
    await temporary.upgrade("head")
    assert (await _revision(connection), await _index_is_valid(connection)) == (_HEAD, True)
    await open_reader.close()
    await connection.close()
