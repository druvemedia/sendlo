"""GMB-11E migration `f3b9d27a6c15`: data-bearing upgrade, downgrade and
re-upgrade. Same posture as `test_gmb_post_series_migration.py` — Alembic runs
in a subprocess against a DISPOSABLE database (its `gmb` schema is DROPPED and
recreated), so it is skipped unless one is provided:

    createdb sendlo_migration_it
    SENDLO_TEST_MIGRATION_DB_URL=postgresql+asyncpg://sendlo:sendlo@127.0.0.1:55432/sendlo_migration_it \\
        pytest tests/test_gmb_post_attempt_rejection_reason_migration.py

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
_PREV, _HEAD = "e8a3c6d1f924", "f3b9d27a6c15"
_A = "gmb_post_generation_attempts"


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


async def _columns() -> set[str]:
    rows = await _q(
        "select column_name from information_schema.columns where table_schema='gmb' and table_name=:t", t=_A
    )
    return {r[0] for r in rows}


async def test_additive_upgrade_keeps_existing_rows_and_downgrade_is_exact():
    await _q("drop schema if exists gmb cascade")
    await _q("create schema gmb")
    _alembic("upgrade", _PREV)
    assert not {"rejection_reason", "finish_reason"} & await _columns()

    account_id, location_id, post_id = (str(uuid.uuid4()) for _ in range(3))
    await _q("insert into gmb.gmb_accounts (id, user_id, google_user_id, access_token, connected) "
             "values (:i, :u, :g, 'x', true)", i=account_id, u=str(uuid.uuid4()), g=f"g-{account_id}")
    await _q("insert into gmb.gmb_locations (id, gmb_account_id, enabled) values (:i, :a, true)",
             i=location_id, a=account_id)
    await _q(f"insert into gmb.{_A} (id, gmb_location_id, post_type, status, error_kind) "
             "values (:i, :l, 'UPDATE', 'FAILED', 'VALIDATION_ERROR')", i=post_id, l=location_id)

    _alembic("upgrade", _HEAD)
    assert {"rejection_reason", "finish_reason"} <= await _columns()
    [row] = await _q(f"select error_kind, rejection_reason, finish_reason from gmb.{_A} where id = :i", i=post_id)
    assert tuple(row) == ("VALIDATION_ERROR", None, None)  # existing data untouched, new columns NULL
    await _q(f"update gmb.{_A} set rejection_reason = 'invalid_cta', finish_reason = 'stop' where id = :i", i=post_id)

    _alembic("downgrade", _PREV)
    assert not {"rejection_reason", "finish_reason"} & await _columns()
    assert await _q(f"select 1 from gmb.{_A} where id = :i", i=post_id)  # row survives the downgrade

    _alembic("upgrade", _HEAD)
    assert {"rejection_reason", "finish_reason"} <= await _columns()
