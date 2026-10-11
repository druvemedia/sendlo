"""GMB-AUDIT-5 migration `a9d4e2f7c1b3`: schedules + actions tables, three nullable audit columns, the
uniqueness rules (one live schedule per location, one live action per user/location/check, one audit per
schedule slot), FK behaviour (location delete cascades; audit/schedule delete -> SET NULL), existing audit rows
untouched, and an exact downgrade. Alembic runs in a subprocess against a DISPOSABLE database (its `gmb` schema
is DROPPED and recreated), so it is skipped unless provided:

    SENDLO_TEST_MIGRATION_DB_URL=postgresql+asyncpg://.../sendlo_migration_it \\
        pytest tests/test_gmb_audit_center_migration.py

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
_PREV, _HEAD = "e1a4c7b9d2f0", "a9d4e2f7c1b3"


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
                    "and table_name in ('gmb_audit_actions','gmb_audit_schedules')")
    return {r[0] for r in rows}


async def _audit_columns() -> set[str]:
    rows = await _q("select column_name from information_schema.columns where table_schema='gmb' and table_name='gmb_audits'")
    return {r[0] for r in rows}


_SCHEDULE = ("insert into gmb.gmb_audit_schedules (id, user_id, gmb_location_id, status, interval_weeks, weekday, "
             "local_time, time_zone, anchor_date) values (:i, :u, :l, :s, 1, 0, '09:00', 'UTC', '2026-10-12')")
_ACTION = ("insert into gmb.gmb_audit_actions (id, user_id, gmb_location_id, check_id, rule_version, severity, impact_area, "
           "area, title, recommendation, last_outcome, first_audit_id, first_finding_id, first_detected_at, last_audit_id, "
           "last_finding_id, last_detected_at, last_checked_at, verification, expires_at) values (:i, :u, :l, 'PRF_001', '1', "
           "'HIGH', 'PROFILE', 'PROFILE', 't', 'r', 'FAIL', :a, 'F-001', now(), :a, 'F-001', now(), now(), :v, now() + interval '30 days')")


async def test_audit_center_tables_constraints_and_exact_downgrade():
    await _q("drop schema if exists gmb cascade")
    await _q("create schema gmb")
    _alembic("upgrade", _PREV)
    acc, loc, user, old_audit = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    await _q("insert into gmb.gmb_accounts (id, user_id, google_user_id, access_token, connected) values (:a, :u, :g, 'x', true)",
             a=acc, u=user, g=f"g-{acc}")
    await _q("insert into gmb.gmb_locations (id, gmb_account_id, enabled) values (:l, :a, false)", l=loc, a=acc)
    await _q("insert into gmb.gmb_audits (id, user_id, gmb_location_id, status, engine_version, catalog_version, findings) "
             "values (:i, :u, :l, 'COMPLETED', '1', '1', '[]')", i=old_audit, u=user, l=loc)

    _alembic("upgrade", _HEAD)
    assert await _tables() == {"gmb_audit_actions", "gmb_audit_schedules"}
    assert {"schedule_id", "scheduled_for", "followup_at"} <= await _audit_columns()
    # Existing audit row untouched; its follow-up is pending (seeds the Action Center after deploy).
    row = (await _q("select status, schedule_id, scheduled_for, followup_at from gmb.gmb_audits where id=:i", i=old_audit))[0]
    assert tuple(row) == ("COMPLETED", None, None, None)

    sched = str(uuid.uuid4())
    await _q(_SCHEDULE, i=sched, u=user, l=loc, s="ACTIVE")
    with pytest.raises(IntegrityError):
        await _q(_SCHEDULE, i=str(uuid.uuid4()), u=user, l=loc, s="PAUSED")  # second live schedule
    await _q("update gmb.gmb_audit_schedules set status='CANCELLED' where id=:i", i=sched)
    await _q(_SCHEDULE, i=str(uuid.uuid4()), u=user, l=loc, s="ACTIVE")  # allowed once the first is cancelled

    slot = ("insert into gmb.gmb_audits (id, user_id, gmb_location_id, status, engine_version, catalog_version, schedule_id, "
            "scheduled_for) values (:i, :u, :l, 'COMPLETED', '1', '1', :s, '2026-10-12T03:30:00Z')")
    await _q(slot, i=str(uuid.uuid4()), u=user, l=loc, s=sched)
    with pytest.raises(IntegrityError):
        await _q(slot, i=str(uuid.uuid4()), u=user, l=loc, s=sched)  # same schedule slot twice

    await _q(_ACTION, i=str(uuid.uuid4()), u=user, l=loc, a=old_audit, v="PENDING")
    with pytest.raises(IntegrityError):
        await _q(_ACTION, i=str(uuid.uuid4()), u=user, l=loc, a=old_audit, v="STILL_DETECTED")  # second live episode
    await _q("update gmb.gmb_audit_actions set verification='VERIFIED_FIXED'")
    await _q(_ACTION, i=str(uuid.uuid4()), u=user, l=loc, a=old_audit, v="PENDING")  # a new episode after the fix

    await _q("delete from gmb.gmb_audits where id=:i", i=old_audit)
    assert (await _q("select count(*) from gmb.gmb_audit_actions where first_audit_id is null"))[0][0] == 2  # SET NULL
    await _q("delete from gmb.gmb_audit_schedules where id=:i", i=sched)
    assert (await _q("select count(*) from gmb.gmb_audits where schedule_id is null and scheduled_for is not null"))[0][0] == 1
    await _q("delete from gmb.gmb_locations where id=:l", l=loc)
    assert (await _q("select count(*) from gmb.gmb_audit_actions"))[0][0] == 0  # cascade
    assert (await _q("select count(*) from gmb.gmb_audit_schedules"))[0][0] == 0

    _alembic("downgrade", _PREV)
    assert await _tables() == set()
    assert not ({"schedule_id", "scheduled_for", "followup_at"} & await _audit_columns())
    _alembic("upgrade", _HEAD)
    assert await _tables() == {"gmb_audit_actions", "gmb_audit_schedules"}
