"""GMB-10G migration `e8a3c6d1f924`: fresh-DB chain, data-bearing upgrade, downgrade
and re-upgrade. Alembic runs in a subprocess against a DISPOSABLE database (the
`gmb` schema in it is DROPPED and recreated), so it is skipped unless one is
provided:

    createdb sendlo_migration_it
    SENDLO_TEST_MIGRATION_DB_URL=postgresql+asyncpg://sendlo:sendlo@127.0.0.1:55432/sendlo_migration_it \\
        pytest tests/test_gmb_post_series_migration.py

Never point this at a shared or production database.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone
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
_PREV, _HEAD = "d5f2a8c1e703", "e8a3c6d1f924"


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


async def _has_column(table: str, column: str) -> bool:
    return bool(await _q(
        "select 1 from information_schema.columns where table_schema='gmb' and table_name=:t and column_name=:c",
        t=table, c=column,
    ))


async def test_fresh_chain_data_bearing_upgrade_downgrade_and_reupgrade():
    await _q("drop schema if exists gmb cascade")
    await _q("create schema gmb")

    _alembic("upgrade", _PREV)  # everything before 10G
    assert not await _has_table("gmb_post_series") and not await _has_table("gmb_post_series_occurrences")
    assert not await _has_column("gmb_post_generation_attempts", "series_occurrence_id")

    # data-bearing: a post attempt and a 10F schedule created BEFORE this migration
    account_id, location_id, post_id, schedule_id = (str(uuid.uuid4()) for _ in range(4))
    now = datetime.now(timezone.utc)
    await _q("insert into gmb.gmb_accounts (id, user_id, google_user_id, access_token, connected) values (:i, :u, :g, 'x', true)",
             i=account_id, u=str(uuid.uuid4()), g=f"g-{account_id}")
    await _q("insert into gmb.gmb_locations (id, gmb_account_id, enabled) values (:i, :a, true)", i=location_id, a=account_id)
    await _q(
        "insert into gmb.gmb_post_generation_attempts (id, gmb_location_id, post_type, status, workflow_status) "
        "values (:i, :l, 'UPDATE', 'SUCCEEDED', 'APPROVED')", i=post_id, l=location_id,
    )
    await _q(
        "insert into gmb.gmb_post_schedules (id, post_id, gmb_location_id, created_by_user_id, scheduled_for, time_zone, "
        "scheduled_for_local, status) values (:i, :p, :l, :u, :t, 'UTC', '2030-01-01T00:00', 'SCHEDULED')",
        i=schedule_id, p=post_id, l=location_id, u=str(uuid.uuid4()), t=now,
    )

    _alembic("upgrade", "head")
    assert await _has_table("gmb_post_series") and await _has_table("gmb_post_series_occurrences")
    assert await _has_column("gmb_post_generation_attempts", "series_occurrence_id")
    assert (await _q("select version_num from gmb.alembic_version"))[0][0] == _HEAD
    # existing 10F/attempt data is intact; the new column defaults to NULL
    assert (await _q("select workflow_status from gmb.gmb_post_generation_attempts where id=:i", i=post_id))[0][0] == "APPROVED"
    assert (await _q("select status from gmb.gmb_post_schedules where id=:i", i=schedule_id))[0][0] == "SCHEDULED"
    assert (await _q("select series_occurrence_id from gmb.gmb_post_generation_attempts where id=:i", i=post_id))[0][0] is None

    # the new tables work end-to-end, including the FK chain and unique identity
    series_id, occ_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _q(
        "insert into gmb.gmb_post_series (id, gmb_location_id, created_by_user_id, status, frequency_unit, interval_count, "
        "local_time, time_zone, start_date, topic_mode) values (:i, :l, :u, 'ACTIVE', 'DAY', 1, '09:00', 'UTC', current_date, 'AUTO')",
        i=series_id, l=location_id, u=str(uuid.uuid4()),
    )
    await _q(
        "insert into gmb.gmb_post_series_occurrences (id, series_id, gmb_location_id, occurrence_date, scheduled_local, "
        "scheduled_for, time_zone, status, post_id, schedule_id) values (:i, :s, :l, current_date, '09:00', :t, 'UTC', "
        "'SCHEDULED', :p, :sch)",
        i=occ_id, s=series_id, l=location_id, t=now, p=post_id, sch=schedule_id,
    )
    # linking the attempt to its occurrence works, and the partial unique index accepts one SUCCEEDED draft
    await _q("update gmb.gmb_post_generation_attempts set series_occurrence_id=:o where id=:i", o=occ_id, i=post_id)
    assert (await _q("select series_occurrence_id from gmb.gmb_post_generation_attempts where id=:i", i=post_id))[0][0] == uuid.UUID(occ_id)
    # the (series_id, occurrence_date) identity is unique
    with pytest.raises(Exception, match="uq_gmb_post_series_occurrences_series_date"):
        await _q(
            "insert into gmb.gmb_post_series_occurrences (id, series_id, gmb_location_id, occurrence_date, scheduled_local, "
            "scheduled_for, time_zone, status) values (:i, :s, :l, current_date, '09:00', :t, 'UTC', 'PENDING_GENERATION')",
            i=str(uuid.uuid4()), s=series_id, l=location_id, t=now,
        )
    # deleting the occurrence sets the attempt's link to NULL rather than failing/cascading into the post
    await _q("delete from gmb.gmb_post_series_occurrences where id=:i", i=occ_id)
    assert (await _q("select series_occurrence_id from gmb.gmb_post_generation_attempts where id=:i", i=post_id))[0][0] is None
    assert (await _q("select workflow_status from gmb.gmb_post_generation_attempts where id=:i", i=post_id))[0][0] == "APPROVED"  # post itself untouched

    _alembic("downgrade", _PREV)  # drops exactly what 10G added
    assert not await _has_table("gmb_post_series") and not await _has_table("gmb_post_series_occurrences")
    assert not await _has_column("gmb_post_generation_attempts", "series_occurrence_id")
    # everything from before 10G (and 10F) is still intact
    assert (await _q("select workflow_status from gmb.gmb_post_generation_attempts where id=:i", i=post_id))[0][0] == "APPROVED"
    assert (await _q("select status from gmb.gmb_post_schedules where id=:i", i=schedule_id))[0][0] == "SCHEDULED"

    _alembic("upgrade", "head")  # and back again
    assert await _has_table("gmb_post_series") and await _has_table("gmb_post_series_occurrences")
    assert (await _q("select version_num from gmb.alembic_version"))[0][0] == _HEAD
