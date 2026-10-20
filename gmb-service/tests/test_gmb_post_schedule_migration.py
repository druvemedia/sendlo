"""GMB-10F migration `d5f2a8c1e703`: fresh-DB chain, data-bearing upgrade, downgrade
and re-upgrade. Alembic runs in a subprocess against a DISPOSABLE database (the
`gmb` schema in it is DROPPED and recreated), so it is skipped unless one is
provided:

    createdb sendlo_migration_it
    SENDLO_TEST_MIGRATION_DB_URL=postgresql+asyncpg://sendlo:sendlo@127.0.0.1:55432/sendlo_migration_it \\
        pytest tests/test_gmb_post_schedule_migration.py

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
_PREV, _HEAD = "c6e1b8d40a35", "d5f2a8c1e703"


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


async def _has_table() -> bool:
    return bool(await _q("select 1 from information_schema.tables where table_schema='gmb' and table_name='gmb_post_schedules'"))


async def _has_context_column() -> bool:
    return bool(await _q("select 1 from information_schema.columns where table_schema='gmb' and table_name='gmb_business_context' and column_name='time_zone'"))


async def test_fresh_chain_data_bearing_upgrade_downgrade_and_reupgrade():
    await _q("drop schema if exists gmb cascade")
    await _q("create schema gmb")

    _alembic("upgrade", _PREV)  # everything before 10F
    assert not await _has_table() and not await _has_context_column()

    # data-bearing: rows in tables 10F touches or references, created BEFORE the migration
    account_id, location_id, post_id, ctx_id = (str(uuid.uuid4()) for _ in range(4))
    now = datetime.now(timezone.utc)
    await _q(
        "insert into gmb.gmb_accounts (id, user_id, google_user_id, access_token, connected) "
        "values (:i, :u, :g, 'x', true)", i=account_id, u=str(uuid.uuid4()), g=f"g-{account_id}",
    )
    await _q(
        "insert into gmb.gmb_locations (id, gmb_account_id, enabled) values (:i, :a, true)", i=location_id, a=account_id
    )
    await _q(
        "insert into gmb.gmb_post_generation_attempts (id, gmb_location_id, post_type, status, workflow_status) "
        "values (:i, :l, 'UPDATE', 'SUCCEEDED', 'APPROVED')", i=post_id, l=location_id,
    )
    await _q("insert into gmb.gmb_business_context (id, gmb_location_id, language) values (:i, :l, 'en')", i=ctx_id, l=location_id)

    # Exactly this migration — not "head": later migrations were added on top of 10F,
    # so "head" no longer means `d5f2a8c1e703` (and the downgrade below must undo 10F
    # alone). `test_alembic_migration_graph` checks the pin is a real adjacent edge.
    _alembic("upgrade", _HEAD)
    assert await _has_table() and await _has_context_column()
    assert (await _q("select version_num from gmb.alembic_version"))[0][0] == _HEAD
    # existing data is intact and the new column defaults to NULL
    assert (await _q("select workflow_status from gmb.gmb_post_generation_attempts where id=:i", i=post_id))[0][0] == "APPROVED"
    assert (await _q("select time_zone from gmb.gmb_business_context where id=:i", i=ctx_id))[0][0] is None

    # the new table works, including the partial unique index
    sched = (
        "insert into gmb.gmb_post_schedules (id, post_id, gmb_location_id, created_by_user_id, scheduled_for, time_zone, "
        "scheduled_for_local, status) values (:i, :p, :l, :u, :t, 'UTC', '2030-01-01T00:00', :s)"
    )
    common = dict(p=post_id, l=location_id, u=str(uuid.uuid4()), t=now)
    await _q(sched, i=str(uuid.uuid4()), s="SCHEDULED", **common)
    await _q(sched, i=str(uuid.uuid4()), s="CANCELLED", **common)  # terminal rows coexist
    with pytest.raises(Exception, match="uq_gmb_post_schedules_active_per_post"):
        await _q(sched, i=str(uuid.uuid4()), s="SCHEDULED", **common)

    _alembic("downgrade", _PREV)  # drops exactly what 10F added
    assert not await _has_table() and not await _has_context_column()
    assert (await _q("select workflow_status from gmb.gmb_post_generation_attempts where id=:i", i=post_id))[0][0] == "APPROVED"
    assert (await _q("select language from gmb.gmb_business_context where id=:i", i=ctx_id))[0][0] == "en"

    _alembic("upgrade", _HEAD)  # and back again
    assert await _has_table() and await _has_context_column()
    assert (await _q("select version_num from gmb.alembic_version"))[0][0] == _HEAD
