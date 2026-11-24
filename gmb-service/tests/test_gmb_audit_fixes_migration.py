"""GMB-AUTOFIX-P2 migration `f7c2a9d4e1b6`: `gmb_audit_fixes` + `gmb_audit_fix_events`, their constraints
(one active fix per action, one EXECUTING fix per location, per-user idempotency keys), FK behaviour (location
delete cascades to fixes and events; action/audit delete -> SET NULL), existing rows untouched, and an EXACT
downgrade. Alembic runs in a subprocess against a DISPOSABLE database (its `gmb` schema is DROPPED and
recreated), so it is skipped unless provided:

    SENDLO_TEST_MIGRATION_DB_URL=postgresql+asyncpg://.../sendlo_migration_it \\
        pytest tests/test_gmb_audit_fixes_migration.py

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
_PREV, _HEAD = "e4d1b6c3a5f8", "f7c2a9d4e1b6"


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


async def _tables() -> set[str]:
    rows = await _q("select table_name from information_schema.tables where table_schema='gmb' "
                    "and table_name in ('gmb_audit_fixes','gmb_audit_fix_events')")
    return {r[0] for r in rows}


async def _indexes() -> set[str]:
    rows = await _q("select indexname from pg_indexes where schemaname='gmb' and tablename in "
                    "('gmb_audit_fixes','gmb_audit_fix_events')")
    return {r[0] for r in rows}


async def _schema_snapshot() -> list:
    return await _q("select table_name, column_name, data_type, is_nullable from information_schema.columns "
                    "where table_schema='gmb' order by table_name, column_name")


_FIX = ("insert into gmb.gmb_audit_fixes (id, user_id, gmb_location_id, action_id, source_audit_id, check_id, fix_kind, "
        "status, proposal_source, update_mask, content_expires_at, metadata_expires_at, idempotency_key) values "
        "(:i, :u, :l, :a, :au, 'PRF_002', 'DESCRIPTION', :s, 'AI', 'profile.description', now() + interval '30 days', "
        "now() + interval '365 days', :k)")
_ACTION = ("insert into gmb.gmb_audit_actions (id, user_id, gmb_location_id, check_id, rule_version, severity, impact_area, "
           "area, title, recommendation, last_outcome, first_audit_id, first_finding_id, first_detected_at, last_audit_id, "
           "last_finding_id, last_detected_at, last_checked_at, expires_at) values (:i, :u, :l, :c, '1', 'HIGH', 'PROFILE', "
           "'PROFILE', 't', 'r', 'FAIL', :a, 'F-001', now(), :a, 'F-001', now(), now(), now() + interval '30 days')")


async def test_fix_tables_constraints_and_exact_downgrade():
    await _q("drop schema if exists gmb cascade")
    await _q("create schema gmb")
    _alembic("upgrade", _PREV)
    before = await _schema_snapshot()
    acc, loc, user, audit = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    a1, a2 = str(uuid.uuid4()), str(uuid.uuid4())
    await _q("insert into gmb.gmb_accounts (id, user_id, google_user_id, access_token, connected) values (:a, :u, :g, 'x', true)",
             a=acc, u=user, g=f"g-{acc}")
    await _q("insert into gmb.gmb_locations (id, gmb_account_id, enabled) values (:l, :a, false)", l=loc, a=acc)
    await _q("insert into gmb.gmb_audits (id, user_id, gmb_location_id, status, engine_version, catalog_version, findings) "
             "values (:i, :u, :l, 'COMPLETED', '1', '1', '[]')", i=audit, u=user, l=loc)
    await _q(_ACTION, i=a1, u=user, l=loc, c="PRF_002", a=audit)
    await _q(_ACTION, i=a2, u=user, l=loc, c="PRF_003", a=audit)

    _alembic("upgrade", _HEAD)
    assert await _tables() == {"gmb_audit_fixes", "gmb_audit_fix_events"}
    assert {"uq_gmb_audit_fixes_active_action", "uq_gmb_audit_fixes_executing_location", "uq_gmb_audit_fixes_idempotency",
            "ix_gmb_audit_fixes_quota", "ix_gmb_audit_fixes_worker", "ix_gmb_audit_fix_events_fix"} <= await _indexes()
    assert (await _q("select count(*) from gmb.gmb_audit_actions"))[0][0] == 2  # existing rows untouched

    f1 = str(uuid.uuid4())
    await _q(_FIX, i=f1, u=user, l=loc, a=a1, au=audit, s="PROPOSED", k="k1")
    with pytest.raises(IntegrityError):  # a second ACTIVE fix for the same action
        await _q(_FIX, i=str(uuid.uuid4()), u=user, l=loc, a=a1, au=audit, s="APPROVED", k=None)
    await _q(_FIX, i=str(uuid.uuid4()), u=user, l=loc, a=a1, au=audit, s="REJECTED", k=None)  # terminal: allowed
    with pytest.raises(IntegrityError):  # the same idempotency key twice for one user
        await _q(_FIX, i=str(uuid.uuid4()), u=user, l=loc, a=a2, au=audit, s="REJECTED", k="k1")
    await _q("update gmb.gmb_audit_fixes set status='EXECUTING' where id=:i", i=f1)
    with pytest.raises(IntegrityError):  # a second EXECUTING fix on the same location
        await _q(_FIX, i=str(uuid.uuid4()), u=user, l=loc, a=a2, au=audit, s="EXECUTING", k=None)
    await _q("insert into gmb.gmb_audit_fix_events (id, fix_id, from_status, to_status, actor) values (:i, :f, null, 'PROPOSED', 'OWNER')",
             i=str(uuid.uuid4()), f=f1)

    await _q("delete from gmb.gmb_audit_actions where id=:i", i=a1)
    assert (await _q("select count(*) from gmb.gmb_audit_fixes where action_id is null"))[0][0] == 2  # SET NULL
    await _q("delete from gmb.gmb_audits where id=:i", i=audit)
    assert (await _q("select count(*) from gmb.gmb_audit_fixes where source_audit_id is null"))[0][0] == 2
    await _q("delete from gmb.gmb_locations where id=:l", l=loc)
    assert (await _q("select count(*) from gmb.gmb_audit_fixes"))[0][0] == 0  # cascade
    assert (await _q("select count(*) from gmb.gmb_audit_fix_events"))[0][0] == 0

    _alembic("downgrade", _PREV)
    assert await _tables() == set() and await _schema_snapshot() == before  # exact downgrade
    _alembic("upgrade", _HEAD)
    assert await _tables() == {"gmb_audit_fixes", "gmb_audit_fix_events"}
