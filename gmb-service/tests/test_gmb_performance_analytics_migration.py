"""Task 16 migration `d7b4e2f9a1c6`: the three performance tables and Google's review totals on `gmb_locations`. Existing
rows stay as they are (the new columns are NULL = unknown, never 0), values are unique per location, metric and day,
deleting a location deletes its figures, and the downgrade is EXACT. Alembic runs in a subprocess against a DISPOSABLE
database (its `gmb` schema is DROPPED and recreated), so it is skipped unless provided:

    SENDLO_TEST_MIGRATION_DB_URL=postgresql+asyncpg://.../sendlo_migration_it \\
        pytest tests/test_gmb_performance_analytics_migration.py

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
_PREV, _HEAD = "b8d3f6a1c5e9", "d7b4e2f9a1c6"
_TABLES = {"gmb_performance_daily", "gmb_performance_keywords", "gmb_performance_sync"}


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


async def _schema_snapshot() -> list:
    return await _q("select table_name, column_name, data_type, is_nullable from information_schema.columns "
                    "where table_schema='gmb' order by table_name, column_name")


async def _new_tables() -> set[str]:
    rows = await _q("select table_name from information_schema.tables where table_schema='gmb'")
    return {r[0] for r in rows} & _TABLES


async def test_performance_tables_and_exact_downgrade():
    await _q("drop schema if exists gmb cascade")
    await _q("create schema gmb")
    _alembic("upgrade", _PREV)
    before = await _schema_snapshot()
    acc, loc = str(uuid.uuid4()), str(uuid.uuid4())
    await _q("insert into gmb.gmb_accounts (id, user_id, google_user_id, access_token, connected) "
             "values (:a, :u, 'g-1', 'x', true)", a=acc, u=str(uuid.uuid4()))
    await _q("insert into gmb.gmb_locations (id, gmb_account_id, enabled) values (:l, :a, true)", l=loc, a=acc)

    _alembic("upgrade", _HEAD)
    assert await _new_tables() == _TABLES
    assert await _q("select google_review_total, google_review_average, google_review_totals_at from gmb.gmb_locations"
                    ) == [(None, None, None)]

    daily = ("insert into gmb.gmb_performance_daily (gmb_location_id, metric, date, value, fetched_at, expires_at) "
             "values (:l, 'CALL_CLICKS', '2026-12-01', :v, now(), now() + interval '29 days')")
    await _q(daily, l=loc, v=None)  # a day Google left out is stored as unknown
    with pytest.raises(IntegrityError):  # one value per location, metric and day
        await _q(daily, l=loc, v=5)
    keyword = ("insert into gmb.gmb_performance_keywords (gmb_location_id, month, keyword, value, fetched_at, expires_at) "
               "values (:l, '2026-11-01', 'dentist', 40, now(), now() + interval '29 days')")
    await _q(keyword, l=loc)
    with pytest.raises(IntegrityError):
        await _q(keyword, l=loc)
    await _q("insert into gmb.gmb_performance_sync (gmb_location_id) values (:l)", l=loc)
    assert await _q("select status, failures from gmb.gmb_performance_sync") == [("PENDING", 0)]
    for column in ("fetched_at", "expires_at"):  # nothing from Google without an expiry
        nullable = await _q("select is_nullable from information_schema.columns where table_schema='gmb' and "
                            "table_name in ('gmb_performance_daily', 'gmb_performance_keywords') and column_name=:c", c=column)
        assert nullable == [("NO",), ("NO",)]

    await _q("delete from gmb.gmb_locations where id=:l", l=loc)
    for table in sorted(_TABLES):
        assert (await _q(f"select count(*) from gmb.{table}"))[0][0] == 0

    _alembic("downgrade", _PREV)
    assert await _new_tables() == set() and await _schema_snapshot() == before
    _alembic("upgrade", _HEAD)
    assert await _new_tables() == _TABLES
