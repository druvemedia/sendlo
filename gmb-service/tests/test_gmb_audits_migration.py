"""GMB-AUDIT-1 migration `e1a4c7b9d2f0`: new `gmb_audits` table, one running
audit per location (partial unique index), FK cascade from locations, and an
exact downgrade. Alembic runs in a subprocess against a DISPOSABLE database
(its `gmb` schema is DROPPED and recreated), so it is skipped unless provided:

    SENDLO_TEST_MIGRATION_DB_URL=postgresql+asyncpg://.../sendlo_migration_it \\
        pytest tests/test_gmb_audits_migration.py

Never point this at a shared or production database.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

_URL = os.environ.get("SENDLO_TEST_MIGRATION_DB_URL")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not _URL, reason="set SENDLO_TEST_MIGRATION_DB_URL to a DISPOSABLE database to run"),
]

_ROOT = Path(__file__).resolve().parents[1]
_PREV, _HEAD = "c3f9a7e2b815", "e1a4c7b9d2f0"


def _alembic(*args: str) -> None:
    env = {**os.environ, "DATABASE_URL": _URL, "POSTGRES_SCHEMA": "gmb"}
    done = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=_ROOT, env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr


async def _q(sql: str, **params):
    engine = create_async_engine(_URL)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return result.all() if result.returns_rows else []
    finally:
        await engine.dispose()


async def _has_table() -> bool:
    return bool(await _q("select 1 from information_schema.tables where table_schema='gmb' and table_name='gmb_audits'"))


async def _seed_location() -> str:
    acc, loc = str(uuid.uuid4()), str(uuid.uuid4())
    await _q("insert into gmb.gmb_accounts (id, user_id, google_user_id, access_token, connected) values (:a, :u, :g, 'x', true)",
             a=acc, u=str(uuid.uuid4()), g=f"g-{acc}")
    await _q("insert into gmb.gmb_locations (id, gmb_account_id, enabled) values (:l, :a, false)", l=loc, a=acc)
    return loc


async def _audit(loc: str, status: str) -> None:
    await _q("insert into gmb.gmb_audits (id, user_id, gmb_location_id, status, engine_version, catalog_version) "
             "values (:i, :u, :l, :s, '1', '1')", i=str(uuid.uuid4()), u=str(uuid.uuid4()), l=loc, s=status)


async def test_audits_table_constraints_cascade_and_exact_downgrade():
    await _q("drop schema if exists gmb cascade")
    await _q("create schema gmb")
    _alembic("upgrade", _PREV)
    assert not await _has_table()
    _alembic("upgrade", _HEAD)
    assert await _has_table()

    loc = await _seed_location()
    await _audit(loc, "QUEUED")
    with pytest.raises(IntegrityError):
        await _audit(loc, "COLLECTING")  # second RUNNING audit for the location
    await _q("update gmb.gmb_audits set status='COMPLETED' where gmb_location_id=:l", l=loc)
    await _audit(loc, "QUEUED")  # slot freed once the first finished
    await _audit(loc, "FAILED")  # terminal rows never conflict

    await _q("delete from gmb.gmb_locations where id=:l", l=loc)
    assert (await _q("select count(*) from gmb.gmb_audits"))[0][0] == 0  # cascade

    _alembic("downgrade", _PREV)
    assert not await _has_table()
    _alembic("upgrade", _HEAD)
    assert await _has_table()
