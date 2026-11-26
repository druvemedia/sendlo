"""GMB-AUTOFIX M2.2 migration `4bb17dfc6184`: resource keys + manual-resolution metadata on `gmb_audit_fixes`.

Additive and forward-only: existing rows are untouched (no backfill, NULL keys), one EXECUTING fix per stored resource
key, a lookup index, CHECK constraints for the key format / version and the two-person manual-resolution record, and
a downgrade that is REFUSED unless explicitly authorised (it destroys data).

The database tests run Alembic in a subprocess against a DISPOSABLE database whose `gmb` schema they DROP and
recreate, so they are skipped unless provided (the existing migration-test convention):

    SENDLO_TEST_MIGRATION_DB_URL=postgresql+asyncpg://.../sendlo_migration_it \\
        pytest tests/test_gmb_fix_resource_key_migration.py

Never point this at a shared, persistent or production database. The API test (no field exposure) runs on the
normal test database, which must be at this migration's head.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from app.models.gmb_audit_fix import _M2_CHECKS, GmbAuditFix

_URL = os.environ.get("SENDLO_TEST_MIGRATION_DB_URL")
_skip_without_db = pytest.mark.skipif(not _URL, reason="set SENDLO_TEST_MIGRATION_DB_URL to a DISPOSABLE database to run")


def needs_db(test):
    """An async test on the disposable migration database (skipped without one)."""
    return _skip_without_db(pytest.mark.asyncio(test))

_ROOT = Path(__file__).resolve().parents[1]
_PREV, _HEAD = "f7c2a9d4e1b6", "4bb17dfc6184"
_NEW_COLUMNS = {"resource_key", "resource_key_version", "manual_resolution", "manual_resolved_at",
                "manual_requested_by", "manual_approved_by", "manual_evidence_ref", "manual_observed_at",
                "manual_reason"}
_NEW_INDEXES = {"uq_gmb_audit_fixes_executing_resource", "ix_gmb_audit_fixes_resource"}
_KEY_A, _KEY_B = "a" * 64, "0123456789abcdef" * 4


def _migration_module():
    path = _ROOT / "alembic" / "versions" / f"{_HEAD}_gmb_audit_fix_resource_keys.py"
    spec = importlib.util.spec_from_file_location("m22_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _alembic(*args: str, allow_destructive: bool = False) -> subprocess.CompletedProcess:
    env = {**os.environ, "DATABASE_URL": _URL, "POSTGRES_SCHEMA": "gmb"}
    env.pop("SENDLO_ALLOW_DESTRUCTIVE_DOWNGRADE", None)
    if allow_destructive:
        env["SENDLO_ALLOW_DESTRUCTIVE_DOWNGRADE"] = _HEAD
    return subprocess.run([sys.executable, "-m", "alembic", *args], cwd=_ROOT, env=env, capture_output=True,
                          text=True)


def _ok(*args: str, **kw) -> None:
    done = _alembic(*args, **kw)
    assert done.returncode == 0, done.stdout + done.stderr


async def _q(sql: str, **params):
    engine = create_async_engine(_URL)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return result.all() if result.returns_rows else []
    finally:
        await engine.dispose()


async def _fresh(revision: str) -> None:
    await _q("drop schema if exists gmb cascade")
    await _q("create schema gmb")
    _ok("upgrade", revision)


async def _columns() -> list:
    return await _q("select column_name, data_type, character_maximum_length, is_nullable from "
                    "information_schema.columns where table_schema='gmb' and table_name='gmb_audit_fixes' "
                    "order by column_name")


async def _indexdefs() -> dict[str, str]:
    rows = await _q("select indexname, indexdef from pg_indexes where schemaname='gmb' and tablename='gmb_audit_fixes'")
    return {name: definition for name, definition in rows}


async def _check_names() -> set[str]:
    rows = await _q("select conname from pg_constraint c join pg_class t on t.oid = c.conrelid "
                    "join pg_namespace n on n.oid = t.relnamespace where n.nspname='gmb' "
                    "and t.relname='gmb_audit_fixes' and c.contype='c'")
    return {r[0] for r in rows}


async def _location() -> tuple[str, str]:
    acc, loc, user = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    await _q("insert into gmb.gmb_accounts (id, user_id, google_user_id, access_token, connected) "
             "values (:a, :u, :g, 'x', true)", a=acc, u=user, g=f"g-{acc}")
    await _q("insert into gmb.gmb_locations (id, gmb_account_id, enabled) values (:l, :a, false)", l=loc, a=acc)
    return user, loc


async def _fix(user: str, loc: str, status: str = "PROPOSED", **columns) -> str:
    fix_id = str(uuid.uuid4())
    names = ["id", "user_id", "gmb_location_id", "check_id", "fix_kind", "status", "proposal_source",
             "update_mask", "content_expires_at", "metadata_expires_at", *columns]
    values = [":id", ":user_id", ":loc", "'PRF_002'", "'DESCRIPTION'", ":status", "'OWNER'",
              "'profile.description'", "now() + interval '30 days'", "now() + interval '365 days'",
              *(f":{c}" for c in columns)]
    await _q(f"insert into gmb.gmb_audit_fixes ({', '.join(names)}) values ({', '.join(values)})",
             id=fix_id, user_id=user, loc=loc, status=status, **columns)
    return fix_id


def _manual(**over) -> dict:
    now = datetime.now(timezone.utc)
    record = dict(manual_resolution="not_applied", manual_resolved_at=now, manual_requested_by=str(uuid.uuid4()),
                  manual_approved_by=str(uuid.uuid4()), manual_evidence_ref="SUP-12345",
                  manual_observed_at=now - timedelta(hours=1), manual_reason="owner_confirmed_not_applied")
    record.update(over)
    return record


# =========================================================================================== upgrade
@needs_db
async def test_the_upgrade_is_additive_and_leaves_existing_rows_exactly_as_they_were():
    await _fresh(_PREV)
    before_columns = await _columns()
    before_indexes = await _indexdefs()
    user, loc = await _location()
    _, loc2 = await _location()
    ids = [await _fix(user, loc, "APPLIED", before_hash="b" * 64, google_request_started_at=datetime.now(timezone.utc)),
           await _fix(user, loc, "EXECUTING"), await _fix(user, loc2, "UNKNOWN"), await _fix(user, loc2, "FAILED")]
    rows_before = await _q("select * from gmb.gmb_audit_fixes order by id")

    _ok("upgrade", _HEAD)

    after = {c[0]: c for c in await _columns()}
    assert {c[0] for c in before_columns} | _NEW_COLUMNS == set(after)  # only new columns ...
    assert all(after[c[0]] == c for c in before_columns)  # ... and every existing one unchanged
    assert all(after[c][3] == "YES" for c in _NEW_COLUMNS)  # all nullable
    assert after["resource_key"][1:3] == ("character", 64) and after["resource_key_version"][1] == "smallint"
    indexes = await _indexdefs()
    assert set(indexes) == set(before_indexes) | _NEW_INDEXES  # existing indexes kept ...
    assert all(indexes[name] == definition for name, definition in before_indexes.items())  # ... unchanged
    old_width = len(before_columns)
    rows_after = await _q("select * from gmb.gmb_audit_fixes order by id")
    assert [tuple(r[:old_width]) for r in rows_after] == [tuple(r) for r in rows_before]  # data + statuses intact
    nulls = await _q("select count(*) from gmb.gmb_audit_fixes where resource_key is null and resource_key_version "
                     "is null and manual_resolution is null and manual_requested_by is null")
    assert nulls[0][0] == len(ids)  # no backfill
    assert sorted(r[0] for r in await _q("select status from gmb.gmb_audit_fixes")) == \
        ["APPLIED", "EXECUTING", "FAILED", "UNKNOWN"]


# =========================================================================================== resource keys
@needs_db
async def test_resource_key_uniqueness_only_binds_executing_fixes():
    await _fresh(_HEAD)
    user, loc1 = await _location()
    _, loc2 = await _location()
    _, loc3 = await _location()
    # Legacy NULL keys: any number, including EXECUTING on different locations.
    await _fix(user, loc1, "EXECUTING")
    await _fix(user, loc2, "EXECUTING")
    await _fix(user, loc3, "UNKNOWN")
    # The same key on different location rows (two accounts, one Google profile): one EXECUTING at most.
    _, a = await _location()
    _, b = await _location()
    await _fix(user, a, "EXECUTING", resource_key=_KEY_A, resource_key_version=1)
    with pytest.raises(IntegrityError):
        await _fix(user, b, "EXECUTING", resource_key=_KEY_A, resource_key_version=2)
    # ... but the same key in any other state, as often as needed.
    for status in ("UNKNOWN", "ACCEPTED_PENDING_GOOGLE", "APPLIED", "APPROVED", "FAILED"):
        await _fix(user, b, status, resource_key=_KEY_A, resource_key_version=1)
    # A different key can execute at the same time.
    _, c = await _location()
    await _fix(user, c, "EXECUTING", resource_key=_KEY_B, resource_key_version=1)
    # Leaving EXECUTING frees the key.
    await _q("update gmb.gmb_audit_fixes set status='APPLIED' where resource_key=:k and status='EXECUTING'", k=_KEY_A)
    await _fix(user, b, "EXECUTING", resource_key=_KEY_A, resource_key_version=1)


@needs_db
@pytest.mark.parametrize("columns", [
    {"resource_key": "A" * 64, "resource_key_version": 1},            # uppercase
    {"resource_key": "a" * 63, "resource_key_version": 1},            # padded by CHAR(64): still refused
    {"resource_key": "g" * 64, "resource_key_version": 1},            # not hex
    {"resource_key": ("a" * 62) + " a", "resource_key_version": 1},   # inner space
    {"resource_key": _KEY_A},                                         # key without a version
    {"resource_key_version": 1},                                      # version without a key
    {"resource_key": _KEY_A, "resource_key_version": 0},
    {"resource_key": _KEY_A, "resource_key_version": 10000},
    {"resource_key": _KEY_A, "resource_key_version": -1},
])
async def test_malformed_resource_keys_are_refused(columns):
    await _fresh(_HEAD)
    user, loc = await _location()
    with pytest.raises((IntegrityError, DBAPIError)):
        await _fix(user, loc, "PROPOSED", **columns)


@needs_db
async def test_the_indexes_and_checks_are_exactly_those_declared():
    await _fresh(_HEAD)
    indexes = await _indexdefs()
    executing = indexes["uq_gmb_audit_fixes_executing_resource"]
    assert executing.startswith("CREATE UNIQUE INDEX uq_gmb_audit_fixes_executing_resource ON gmb.gmb_audit_fixes")
    assert "(resource_key)" in executing
    assert "WHERE (((status)::text = 'EXECUTING'::text) AND (resource_key IS NOT NULL))" in executing
    assert indexes["ix_gmb_audit_fixes_resource"].endswith("USING btree (resource_key, update_mask, status)")
    assert "UNIQUE" not in indexes["ix_gmb_audit_fixes_resource"]
    # The existing per-location backstop is still there, unchanged.
    assert indexes["uq_gmb_audit_fixes_executing_location"].endswith(
        "(gmb_location_id) WHERE ((status)::text = 'EXECUTING'::text)")
    assert await _check_names() == {name for name, _ in _M2_CHECKS}
    assert _migration_module().CHECKS == _M2_CHECKS  # the model declares exactly what the migration creates
    names = {c.name for c in GmbAuditFix.__table__.constraints if c.name and c.name.startswith("ck_")}
    assert names == {name for name, _ in _M2_CHECKS}
    assert {i.name for i in GmbAuditFix.__table__.indexes} >= _NEW_INDEXES


# =========================================================================================== manual resolution
@needs_db
async def test_a_complete_two_person_manual_resolution_is_accepted_and_legacy_rows_need_none():
    await _fresh(_HEAD)
    user, loc = await _location()
    await _fix(user, loc, "FAILED", **_manual())
    await _fix(user, loc, "CANCELLED", **_manual(manual_resolution="applied", manual_evidence_ref="gcase:987.654-A"))
    await _fix(user, loc, "FAILED")  # no manual record at all: valid


@needs_db
@pytest.mark.parametrize("over", [
    {"manual_resolution": "maybe"},
    {"manual_resolution": "APPLIED"},
    {"manual_resolution": ""},
    {"manual_approved_by": "same"},                                    # requester == approver
    {"manual_resolution": None},                                       # partial records
    {"manual_requested_by": None},
    {"manual_approved_by": None},
    {"manual_evidence_ref": None},
    {"manual_observed_at": None},
    {"manual_resolved_at": None},
    {"manual_reason": None},
    {"manual_evidence_ref": "The owner says the description now reads ..."},  # free text / content
    {"manual_evidence_ref": "https://example.com/x"},
    {"manual_evidence_ref": "ab"},
    {"manual_evidence_ref": "-SUP-1"},
    {"manual_reason": "Owner said so"},
    {"manual_reason": "x"},
    {"manual_observed_at": "after"},                                    # observed after the resolution
])
async def test_invalid_manual_resolution_records_are_refused(over):
    await _fresh(_HEAD)
    user, loc = await _location()
    record = _manual()
    if over.get("manual_approved_by") == "same":
        over = {"manual_approved_by": record["manual_requested_by"]}
    if over.get("manual_observed_at") == "after":
        over = {"manual_observed_at": record["manual_resolved_at"] + timedelta(seconds=1)}
    record.update(over)
    with pytest.raises((IntegrityError, DBAPIError)):
        await _fix(user, loc, "FAILED", **record)


# =========================================================================================== downgrade
@needs_db
async def test_the_downgrade_is_refused_unless_explicitly_authorised_and_is_destructive():
    await _fresh(_PREV)
    before_columns, before_indexes = await _columns(), await _indexdefs()
    _ok("upgrade", _HEAD)
    user, loc = await _location()
    await _fix(user, loc, "UNKNOWN", resource_key=_KEY_A, resource_key_version=1)
    await _fix(user, loc, "FAILED", **_manual())

    refused = _alembic("downgrade", _PREV)
    assert refused.returncode != 0 and "Refusing to downgrade 4bb17dfc6184" in refused.stdout + refused.stderr
    assert (await _q("select version_num from gmb.alembic_version"))[0][0] == _HEAD
    assert {c[0] for c in await _columns()} >= _NEW_COLUMNS  # nothing dropped
    assert (await _q("select count(*) from gmb.gmb_audit_fixes where resource_key is not null"))[0][0] == 1

    _ok("downgrade", _PREV, allow_destructive=True)
    assert await _columns() == before_columns and await _indexdefs() == before_indexes  # exact previous schema
    assert await _check_names() == set()
    assert (await _q("select count(*) from gmb.gmb_audit_fixes"))[0][0] == 2  # rows kept, keys and records gone

    _ok("upgrade", _HEAD)  # and it can be re-applied — but the destroyed keys do not come back
    assert (await _q("select count(*) from gmb.gmb_audit_fixes where resource_key is not null "
                     "or manual_resolution is not null"))[0][0] == 0


# =========================================================================================== no API exposure
def test_the_new_fields_never_appear_in_an_api_response(w):
    from tests.fix_test_utils import API, _auth_header, create, seed_action, set_fix

    action = seed_action(w["client"], w["owner"], w["loc"], check_id="PRF_002")
    fix = create(w["client"], w["owner"], action, source="OWNER", text="Skyra Dental is a dentist in Badlapur.")
    fix_id = fix.json()["data"]["fix"]["id"]
    set_fix(w["client"], fix_id, resource_key=_KEY_B, resource_key_version=7)
    for url in (f"{API}/fixes/{fix_id}", f"{API}/locations/{w['loc']}/fixes"):
        body = w["client"].get(url, headers=_auth_header(w["owner"]))
        assert body.status_code == 200, body.text
        assert _KEY_B not in body.text and "resource_key" not in body.text and "manual_" not in body.text


from tests.test_gmb_services_fix_execution import w  # noqa: E402,F401 - the shared P3.6 fixture
