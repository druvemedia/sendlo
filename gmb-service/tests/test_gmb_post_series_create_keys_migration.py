"""Migration `c6e2f9a4b8d1` (series-create idempotency keys): fresh-DB chain, data-bearing
upgrade, the scope's uniqueness and cascades, downgrade and re-upgrade. Alembic runs in a
subprocess against a DISPOSABLE database (the `gmb` schema in it is DROPPED and recreated), so
it is skipped unless one is provided — same posture as `test_gmb_post_series_migration.py`:

    createdb sendlo_migration_it
    SENDLO_TEST_MIGRATION_DB_URL=postgresql+asyncpg://sendlo:sendlo@127.0.0.1:55432/sendlo_migration_it \\
        pytest tests/test_gmb_post_series_create_keys_migration.py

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
from sqlalchemy.ext.asyncio import create_async_engine

_URL = os.environ.get("SENDLO_TEST_MIGRATION_DB_URL")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not _URL, reason="set SENDLO_TEST_MIGRATION_DB_URL to a DISPOSABLE database to run"),
]
_ROOT = Path(__file__).resolve().parents[1]
_PREV, _HEAD = "a9d4e2f7c1b3", "c6e2f9a4b8d1"
_T = "gmb.gmb_post_series_create_keys"


def _alembic(*args: str) -> str:
    env = {**os.environ, "DATABASE_URL": _URL, "POSTGRES_SCHEMA": "gmb"}
    done = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=_ROOT, env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout + done.stderr


async def _q(sql: str, **params):
    engine = create_async_engine(_URL)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return result.all() if result.returns_rows else []
    finally:
        await engine.dispose()


async def _has_table(name: str) -> bool:
    return bool(await _q("select 1 from information_schema.tables where table_schema='gmb' and table_name=:t", t=name))


async def _insert_key(key_id, user_id, location_id, series_id, key_hash="a" * 64):
    await _q(
        f"insert into {_T} (id, user_id, gmb_location_id, key_hash, request_fingerprint, series_id, response_status, response_body) "
        "values (:i, :u, :l, :h, 'v1:fp', :s, 200, cast(:b as jsonb))",
        i=key_id, u=user_id, l=location_id, h=key_hash, s=series_id, b='{"id": "x"}',
    )


async def test_fresh_chain_upgrade_constraints_downgrade_and_reupgrade():
    await _q("drop schema if exists gmb cascade")
    await _q("create schema gmb")

    _alembic("upgrade", _PREV)
    assert not await _has_table("gmb_post_series_create_keys")

    # data-bearing: a series created BEFORE this migration stays exactly as it was
    account_id, location_id, series_id, user_id = (str(uuid.uuid4()) for _ in range(4))
    await _q("insert into gmb.gmb_accounts (id, user_id, google_user_id, access_token, connected) values (:i, :u, :g, 'x', true)",
             i=account_id, u=user_id, g=f"g-{account_id}")
    await _q("insert into gmb.gmb_locations (id, gmb_account_id, enabled) values (:i, :a, true)", i=location_id, a=account_id)
    await _q(
        "insert into gmb.gmb_post_series (id, gmb_location_id, created_by_user_id, status, frequency_unit, interval_count, "
        "local_time, time_zone, start_date, topic_mode) values (:i, :l, :u, 'ACTIVE', 'DAY', 1, '09:00', 'UTC', current_date, 'AUTO')",
        i=series_id, l=location_id, u=user_id,
    )

    _alembic("upgrade", _HEAD)
    assert await _has_table("gmb_post_series_create_keys")
    assert (await _q("select version_num from gmb.alembic_version"))[0][0] == _HEAD
    assert (await _q("select status from gmb.gmb_post_series where id=:i", i=series_id))[0][0] == "ACTIVE"
    assert (await _q(f"select count(*) from {_T}"))[0][0] == 0  # existing series get no record

    # one key per (user, location, key hash) — enforced by the database
    await _insert_key(str(uuid.uuid4()), user_id, location_id, series_id)
    with pytest.raises(Exception, match="uq_gmb_post_series_create_keys_scope"):
        await _insert_key(str(uuid.uuid4()), user_id, location_id, series_id)
    # the same key hash for another user is a different scope
    await _insert_key(str(uuid.uuid4()), str(uuid.uuid4()), location_id, series_id)
    assert (await _q(f"select count(*) from {_T}"))[0][0] == 2
    # a record never outlives its series
    await _q("delete from gmb.gmb_post_series where id=:i", i=series_id)
    assert (await _q(f"select count(*) from {_T}"))[0][0] == 0

    _alembic("downgrade", _PREV)  # drops exactly what this revision added
    assert not await _has_table("gmb_post_series_create_keys")
    assert (await _q("select count(*) from gmb.gmb_locations where id=:i", i=location_id))[0][0] == 1

    _alembic("upgrade", _HEAD)  # and it re-applies cleanly
    assert await _has_table("gmb_post_series_create_keys")
