"""GMB-11F migration `a7c2e5d91b34`: data-bearing upgrade, downgrade and
re-upgrade. Same posture as the other migration tests — Alembic runs in a
subprocess against a DISPOSABLE database (its `gmb` schema is DROPPED and
recreated), so it is skipped unless one is provided:

    createdb sendlo_migration_it
    SENDLO_TEST_MIGRATION_DB_URL=postgresql+asyncpg://sendlo:sendlo@127.0.0.1:55432/sendlo_migration_it \\
        pytest tests/test_gmb_occurrence_block_reason_migration.py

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
_PREV, _HEAD = "f3b9d27a6c15", "a7c2e5d91b34"
_O = "gmb_post_series_occurrences"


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


async def _has_column() -> bool:
    return bool(await _q(
        "select 1 from information_schema.columns where table_schema='gmb' and table_name=:t "
        "and column_name='generation_block_reason'", t=_O,
    ))


async def test_additive_upgrade_keeps_existing_occurrences_and_downgrade_is_exact():
    await _q("drop schema if exists gmb cascade")
    await _q("create schema gmb")
    _alembic("upgrade", _PREV)
    assert not await _has_column()

    account_id, location_id, series_id, occ_id = (str(uuid.uuid4()) for _ in range(4))
    await _q("insert into gmb.gmb_accounts (id, user_id, google_user_id, access_token, connected) "
             "values (:i, :u, :g, 'x', true)", i=account_id, u=str(uuid.uuid4()), g=f"g-{account_id}")
    await _q("insert into gmb.gmb_locations (id, gmb_account_id, enabled) values (:i, :a, true)",
             i=location_id, a=account_id)
    await _q(
        "insert into gmb.gmb_post_series (id, gmb_location_id, created_by_user_id, status, frequency_unit, "
        "interval_count, local_time, time_zone, start_date, topic_mode) values (:i, :l, :u, 'ACTIVE', 'DAY', 1, "
        "'09:00', 'UTC', current_date, 'AUTO')", i=series_id, l=location_id, u=str(uuid.uuid4()),
    )
    await _q(
        f"insert into gmb.{_O} (id, series_id, gmb_location_id, occurrence_date, scheduled_local, scheduled_for, "
        "time_zone, status, failure_reason, failure_message) values (:i, :s, :l, current_date, '09:00', now(), "
        "'UTC', 'PENDING_GENERATION', 'GENERATION_RETRY', 'Draft generation failed (ValidationException)')",
        i=occ_id, s=series_id, l=location_id,
    )

    _alembic("upgrade", _HEAD)
    assert await _has_column()
    [row] = await _q(f"select failure_reason, failure_message, generation_block_reason from gmb.{_O} where id=:i",
                     i=occ_id)
    assert tuple(row) == ("GENERATION_RETRY", "Draft generation failed (ValidationException)", None)  # untouched

    _alembic("downgrade", _PREV)
    assert not await _has_column()
    assert await _q(f"select 1 from gmb.{_O} where id=:i", i=occ_id)

    _alembic("upgrade", _HEAD)
    assert await _has_column()
