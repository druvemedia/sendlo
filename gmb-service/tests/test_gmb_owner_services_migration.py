"""GMB-11G migration `c5e8a2f71d09`: new table, unique case-insensitive name per
location, FK cascade, downgrade and re-upgrade. Same posture as the other migration tests — Alembic runs in a
subprocess against a DISPOSABLE database (its `gmb` schema is DROPPED and
recreated), so it is skipped unless one is provided:

    createdb sendlo_migration_it
    SENDLO_TEST_MIGRATION_DB_URL=postgresql+asyncpg://sendlo:sendlo@127.0.0.1:55432/sendlo_migration_it \\
        pytest tests/test_gmb_owner_services_migration.py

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
_PREV, _HEAD = "a7c2e5d91b34", "c5e8a2f71d09"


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
    return bool(await _q("select 1 from information_schema.tables where table_schema='gmb' and table_name='gmb_owner_services'"))


async def test_owner_services_table_constraints_cascade_and_exact_downgrade():
    await _q("drop schema if exists gmb cascade")
    await _q("create schema gmb")
    _alembic("upgrade", _PREV)
    assert not await _has_table()

    account_id, location_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _q("insert into gmb.gmb_accounts (id, user_id, google_user_id, access_token, connected) "
             "values (:i, :u, :g, 'x', true)", i=account_id, u=str(uuid.uuid4()), g=f"g-{account_id}")
    await _q("insert into gmb.gmb_locations (id, gmb_account_id, enabled) values (:i, :a, true)",
             i=location_id, a=account_id)

    _alembic("upgrade", _HEAD)
    assert await _has_table()
    await _q("insert into gmb.gmb_owner_services (id, gmb_location_id, name) values (:i, :l, 'Hair Coloring')",
             i=str(uuid.uuid4()), l=location_id)
    [row] = await _q("select active, description from gmb.gmb_owner_services")
    assert tuple(row) == (True, None)  # defaults
    with pytest.raises(IntegrityError):  # unique per location, case-insensitive
        await _q("insert into gmb.gmb_owner_services (id, gmb_location_id, name) values (:i, :l, 'HAIR COLORING')",
                 i=str(uuid.uuid4()), l=location_id)
    await _q("insert into gmb.gmb_owner_services (id, gmb_location_id, name) values (:i, :l, 'Hair Colour')",
             i=str(uuid.uuid4()), l=location_id)  # a spelling variant is a different service
    await _q("delete from gmb.gmb_locations where id = :l", l=location_id)
    assert await _q("select count(*) from gmb.gmb_owner_services") == [(0,)]  # ON DELETE CASCADE

    _alembic("downgrade", _PREV)
    assert not await _has_table()
    _alembic("upgrade", _HEAD)
    assert await _has_table()
