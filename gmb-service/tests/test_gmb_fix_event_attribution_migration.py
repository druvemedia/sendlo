"""GMB-AUTOFIX M3 follow-up migration `a7e2c9d4b3f1`: `gmb_audit_fix_events.related_fix_id` (gate attribution).

Additive and forward-only: one nullable column and one partial index; existing rows keep NULL (nothing inferred); the
append-only event triggers of `d8a3f5c2e917` are untouched and still refuse UPDATE / DELETE / TRUNCATE; a downgrade
is REFUSED unless explicitly authorised (it destroys the attribution).

Runs Alembic in a subprocess against a DISPOSABLE database whose `gmb` schema it DROPS and recreates — skipped unless
`SENDLO_TEST_MIGRATION_DB_URL` points at one (the existing migration-test convention). Never a shared, persistent or
production database.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy.exc import DBAPIError

from tests.test_gmb_fix_resolution_migration import _event, _triggers, _w5_variants
from tests.test_gmb_fix_resource_key_migration import _URL, _fix, _location, _q, needs_db

_ROOT = Path(__file__).resolve().parents[1]
_PREV, _HEAD = "d8a3f5c2e917", "a7e2c9d4b3f1"


def _alembic(*args: str, allow_destructive: bool = False) -> subprocess.CompletedProcess:
    env = {**os.environ, "DATABASE_URL": _URL or "", "POSTGRES_SCHEMA": "gmb"}
    env.pop("SENDLO_ALLOW_DESTRUCTIVE_DOWNGRADE", None)
    if allow_destructive:
        env["SENDLO_ALLOW_DESTRUCTIVE_DOWNGRADE"] = _HEAD
    return subprocess.run([sys.executable, "-m", "alembic", *args], cwd=_ROOT, env=env, capture_output=True, text=True)


def _ok(*args: str, **kw) -> None:
    done = _alembic(*args, **kw)
    assert done.returncode == 0, done.stdout + done.stderr


async def _fresh(revision: str) -> None:
    await _q("drop schema if exists gmb cascade")
    await _q("create schema gmb")
    _ok("upgrade", revision)


async def _event_columns() -> dict[str, tuple]:
    rows = await _q("select column_name, data_type, is_nullable, column_default from information_schema.columns "
                    "where table_schema='gmb' and table_name='gmb_audit_fix_events'")
    return {r[0]: tuple(r[1:]) for r in rows}


async def _event_indexes() -> dict[str, str]:
    rows = await _q("select indexname, indexdef from pg_indexes where schemaname='gmb' "
                    "and tablename='gmb_audit_fix_events'")
    return {name: definition for name, definition in rows}


async def _event_rows() -> list[tuple]:
    return [tuple(r) for r in await _q(
        "select id, fix_id, from_status, to_status, actor, code, created_at from gmb.gmb_audit_fix_events order by id")]


async def _seeded() -> dict[str, str]:
    """A protected fix (unresolved W5, with history), an ordinary one, and events on both — at `_PREV`."""
    user, loc = await _location()
    fixes = await _w5_variants(user, loc)
    ordinary = await _fix(user, loc, "APPLIED", google_request_started_at=datetime.now(timezone.utc) - timedelta(days=1))
    await _event(ordinary, "EXECUTING", "APPLIED", "readback_matches")
    await _event(fixes["cancelled_from_unknown"], "CANCELLED", "CANCELLED", "pending_gate_cleared")  # a legacy gate event
    return {"protected": fixes["cancelled_from_unknown"], "ordinary": ordinary}


@needs_db
async def test_upgrade_adds_a_nullable_attribution_column_and_keeps_every_row_unattributed():
    await _fresh(_PREV)
    fixes = await _seeded()
    before_rows, before_triggers = await _event_rows(), await _triggers()
    before_columns, before_indexes = await _event_columns(), await _event_indexes()
    assert "related_fix_id" not in before_columns
    _ok("upgrade", _HEAD)
    assert await _event_rows() == before_rows  # every existing row, unchanged
    assert (await _q("select count(*) from gmb.gmb_audit_fix_events where related_fix_id is not null"))[0][0] == 0
    columns = await _event_columns()
    assert columns["related_fix_id"] == ("uuid", "YES", None)  # nullable, no default, nothing backfilled
    assert {k: v for k, v in columns.items() if k != "related_fix_id"} == before_columns
    indexes = await _event_indexes()
    assert set(indexes) - set(before_indexes) == {"ix_gmb_audit_fix_events_related"}
    assert "(related_fix_id, fix_id)" in indexes["ix_gmb_audit_fix_events_related"]
    assert "WHERE (related_fix_id IS NOT NULL)" in indexes["ix_gmb_audit_fix_events_related"]
    assert await _triggers() == before_triggers  # the append-only protections are untouched
    assert (await _q("select count(*) from gmb.gmb_audit_fix_events where fix_id = :f",
                     f=fixes["protected"]))[0][0] == 2


@needs_db
async def test_after_the_upgrade_events_stay_append_only_and_new_attributed_events_can_be_inserted():
    await _fresh(_PREV)
    fixes = await _seeded()
    _ok("upgrade", _HEAD)
    waiting = str(uuid.uuid4())
    await _q("insert into gmb.gmb_audit_fix_events (id, fix_id, from_status, to_status, actor, code, related_fix_id) "
             "values (:i, :f, 'CANCELLED', 'CANCELLED', 'SYSTEM', 'pending_gate_reopened', :r)",
             i=str(uuid.uuid4()), f=fixes["protected"], r=waiting)  # INSERT stays allowed
    assert (await _q("select count(*) from gmb.gmb_audit_fix_events where related_fix_id = :r", r=waiting))[0][0] == 1
    for statement in (  # attribution can't be added, changed or removed afterwards on a protected fix
            "update gmb.gmb_audit_fix_events set related_fix_id = :r where fix_id = :f and related_fix_id is null",
            "update gmb.gmb_audit_fix_events set related_fix_id = null where fix_id = :f and related_fix_id = :r",
            "delete from gmb.gmb_audit_fix_events where fix_id = :f and related_fix_id = :r"):
        with pytest.raises(DBAPIError, match="append-only"):
            await _q(statement, f=fixes["protected"], r=waiting)
    with pytest.raises(DBAPIError, match="can't be truncated"):
        await _q("truncate gmb.gmb_audit_fix_events")
    assert (await _q("select count(*) from gmb.gmb_audit_fix_events where fix_id = :f",
                     f=fixes["protected"]))[0][0] == 3


@needs_db
async def test_the_downgrade_is_refused_unless_explicitly_authorised():
    await _fresh(_HEAD)
    fixes = await _seeded()
    refused = _alembic("downgrade", _PREV)
    assert refused.returncode != 0 and "Refusing to downgrade a7e2c9d4b3f1" in refused.stdout + refused.stderr
    assert "related_fix_id" in await _event_columns()  # nothing dropped
    _ok("downgrade", _PREV, allow_destructive=True)
    assert "related_fix_id" not in await _event_columns()
    assert "ix_gmb_audit_fix_events_related" not in await _event_indexes()
    assert (await _q("select count(*) from gmb.gmb_audit_fix_events where fix_id = :f",
                     f=fixes["protected"]))[0][0] == 2  # the rows themselves survive
    _ok("upgrade", _HEAD)
    assert (await _event_columns())["related_fix_id"] == ("uuid", "YES", None)
