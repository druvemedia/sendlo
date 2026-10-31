"""Migration `d8b3f1a6c2e4` (business photos): fresh-DB chain, data-bearing upgrade, the
uniqueness and cascade rules, downgrade and re-upgrade. Alembic runs in a subprocess
against a DISPOSABLE database (the `gmb` schema in it is DROPPED and recreated), so it is
skipped unless one is provided — same posture as `test_gmb_post_series_create_keys_migration.py`:

    createdb sendlo_migration_it
    SENDLO_TEST_MIGRATION_DB_URL=postgresql+asyncpg://sendlo:sendlo@127.0.0.1:55432/sendlo_migration_it \\
        pytest tests/test_gmb_location_photos_migration.py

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
_PREV, _HEAD = "c6e2f9a4b8d1", "d8b3f1a6c2e4"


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


async def _photo(location_id, user_id, sha, batch_id=None) -> str:
    pid = str(uuid.uuid4())
    await _q(
        "insert into gmb.gmb_location_photos (id, gmb_location_id, batch_id, uploaded_by_user_id, category, status, "
        "content_sha256, width, height, size_bytes) values (:i, :l, :b, :u, 'ADDITIONAL', 'QUEUED', :s, 800, 600, 20000)",
        i=pid, l=location_id, b=batch_id, u=user_id, s=sha,
    )
    return pid


async def test_fresh_chain_upgrade_constraints_downgrade_and_reupgrade():
    await _q("drop schema if exists gmb cascade")
    await _q("create schema gmb")

    _alembic("upgrade", _PREV)
    assert not await _has_table("gmb_location_photos")

    account_id, location_id, user_id = (str(uuid.uuid4()) for _ in range(3))
    await _q("insert into gmb.gmb_accounts (id, user_id, google_user_id, access_token, connected) values (:i, :u, :g, 'x', true)",
             i=account_id, u=user_id, g=f"g-{account_id}")
    await _q("insert into gmb.gmb_locations (id, gmb_account_id, enabled) values (:i, :a, true)", i=location_id, a=account_id)

    _alembic("upgrade", _HEAD)
    assert await _has_table("gmb_location_photos") and await _has_table("gmb_location_photo_batches")
    assert (await _q("select version_num from gmb.alembic_version"))[0][0] == _HEAD
    assert (await _q("select enabled from gmb.gmb_locations where id=:i", i=location_id))[0][0] is True

    # one row per (location, sha256)
    await _photo(location_id, user_id, "a" * 64)
    with pytest.raises(Exception, match="uq_gmb_location_photos_location_sha256"):
        await _photo(location_id, user_id, "a" * 64)

    # idempotency keys: unique per (user, location, key hash); unkeyed batches never collide
    batch_sql = ("insert into gmb.gmb_location_photo_batches (id, gmb_location_id, created_by_user_id, category, "
                 "file_count, idempotency_key_hash) values (:i, :l, :u, 'ADDITIONAL', 1, :k)")
    batch_id = str(uuid.uuid4())
    await _q(batch_sql, i=batch_id, l=location_id, u=user_id, k="k" * 64)
    with pytest.raises(Exception, match="uq_gmb_location_photo_batches_idempotency"):
        await _q(batch_sql, i=str(uuid.uuid4()), l=location_id, u=user_id, k="k" * 64)
    for _ in range(2):
        await _q(batch_sql, i=str(uuid.uuid4()), l=location_id, u=user_id, k=None)
    assert (await _q("select rejected from gmb.gmb_location_photo_batches where id=:i", i=batch_id))[0][0] == []

    # deleting a batch keeps its photos; deleting the location removes everything
    pid = await _photo(location_id, user_id, "b" * 64, batch_id=batch_id)
    await _q("delete from gmb.gmb_location_photo_batches where id=:i", i=batch_id)
    assert (await _q("select batch_id from gmb.gmb_location_photos where id=:i", i=pid))[0][0] is None
    await _q("delete from gmb.gmb_locations where id=:i", i=location_id)
    assert (await _q("select count(*) from gmb.gmb_location_photos"))[0][0] == 0
    assert (await _q("select count(*) from gmb.gmb_location_photo_batches"))[0][0] == 0

    _alembic("downgrade", _PREV)  # drops exactly what this revision added
    assert not await _has_table("gmb_location_photos") and not await _has_table("gmb_location_photo_batches")
    assert (await _q("select count(*) from gmb.gmb_accounts where id=:i", i=account_id))[0][0] == 1

    _alembic("upgrade", _HEAD)  # and it re-applies cleanly
    assert await _has_table("gmb_location_photos")
