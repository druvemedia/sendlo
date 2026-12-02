"""GMB-AUTOFIX M2.5 migration `d8a3f5c2e917`: the append-only manual-resolution history and its write-once triggers.

Additive and forward-only: existing tables, columns, indexes, constraints and rows are untouched; one new table, its
CHECKs / indexes and six triggers; a downgrade that is REFUSED unless explicitly authorised (it destroys the history).

Runs Alembic in a subprocess against a DISPOSABLE database whose `gmb` schema it DROPS and recreates — skipped unless
`SENDLO_TEST_MIGRATION_DB_URL` points at one (the existing migration-test convention). Never a shared, persistent or
production database.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.models.gmb_audit_fix_resolution import RESOLUTION_CHECKS, GmbAuditFixResolution
from tests.test_gmb_fix_resource_key_migration import _URL, _columns, _fix, _indexdefs, _location, _manual, _q, needs_db

_ROOT = Path(__file__).resolve().parents[1]
_PREV, _HEAD = "4bb17dfc6184", "d8a3f5c2e917"
_TABLE_INDEXES = {"gmb_audit_fix_resolutions_pkey", "uq_gmb_audit_fix_resolutions_id_fix",
                  "uq_gmb_audit_fix_resolutions_one_approval", "uq_gmb_audit_fix_resolutions_closed_once",
                  "ix_gmb_audit_fix_resolutions_fix"}


def _module():
    path = _ROOT / "alembic" / "versions" / f"{_HEAD}_gmb_audit_fix_manual_resolutions.py"
    spec = importlib.util.spec_from_file_location("m25_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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


async def _triggers() -> set[tuple[str, str]]:
    rows = await _q("select c.relname, t.tgname from pg_trigger t join pg_class c on c.oid = t.tgrelid "
                    "join pg_namespace n on n.oid = c.relnamespace where n.nspname = 'gmb' and not t.tgisinternal")
    return {(r[0], r[1]) for r in rows}


async def _tables() -> set[str]:
    return {r[0] for r in await _q("select table_name from information_schema.tables where table_schema='gmb'")}


async def _request_row(fix_id: str, admin: str, outcome: str = "not_applied") -> str:
    rid = str(uuid.uuid4())
    await _q("insert into gmb.gmb_audit_fix_resolutions (id, fix_id, request_id, action, admin_user_id, outcome, "
             "evidence_method, evidence_ref, observed_at, reason) values (:i, :f, :i, 'requested', :a, :o, "
             "'google_support_case', 'GCASE-1', now() - interval '1 hour', 'support_confirmed')",
             i=rid, f=fix_id, a=admin, o=outcome)
    return rid


async def _tx(*statements) -> None:
    """Several statements in ONE transaction (deferred triggers check at its commit)."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(_URL)
    try:
        async with engine.begin() as conn:
            for sql, params in statements:
                await conn.execute(text(sql), params)
    finally:
        await engine.dispose()


async def _approve_in_one_transaction(fix_id: str, request_id: str, admin: str, outcome: str = "not_applied") -> None:
    await _q("""
        with a as (insert into gmb.gmb_audit_fix_resolutions (id, fix_id, request_id, action, admin_user_id, outcome)
                   values (:n, :f, :r, 'approved', :a, :o) returning created_at)
        select 1""", n=str(uuid.uuid4()), f=fix_id, r=request_id, a=admin, o=outcome)


@needs_db
async def test_the_upgrade_is_additive_and_installs_the_table_and_its_triggers():
    await _fresh(_PREV)
    before_columns, before_indexes, before_tables = await _columns(), await _indexdefs(), await _tables()
    user, loc = await _location()
    kept = [await _fix(user, loc, "FAILED", google_request_started_at=datetime.now(timezone.utc)),
            await _fix(user, loc, "FAILED", **_manual())]  # even a record written before M2.5 survives as it is
    rows_before = await _q("select * from gmb.gmb_audit_fixes order by id")

    _ok("upgrade", _HEAD)

    assert await _tables() == before_tables | {"gmb_audit_fix_resolutions"}
    assert await _columns() == before_columns and await _indexdefs() == before_indexes  # fixes table untouched
    assert await _q("select * from gmb.gmb_audit_fixes order by id") == rows_before and len(kept) == 2
    indexes = {r[0] for r in await _q("select indexname from pg_indexes where schemaname='gmb' "
                                      "and tablename='gmb_audit_fix_resolutions'")}
    assert indexes == _TABLE_INDEXES
    assert await _triggers() == set(_module().TRIGGER_NAMES)
    checks = {r[0] for r in await _q("select conname from pg_constraint c join pg_class t on t.oid = c.conrelid "
                                     "where t.relname='gmb_audit_fix_resolutions' and c.contype='c'")}
    assert checks == {name for name, _ in RESOLUTION_CHECKS}
    assert _module().CHECKS == RESOLUTION_CHECKS  # the model declares exactly what the migration creates
    assert {c.name for c in GmbAuditFixResolution.__table__.constraints
            if c.name and c.name.startswith("ck_")} == {name for name, _ in RESOLUTION_CHECKS}


@needs_db
async def test_the_triggers_enforce_two_people_write_once_and_append_only():
    await _fresh(_HEAD)
    user, loc = await _location()
    fix = await _fix(user, loc, "FAILED", google_request_started_at=datetime.now(timezone.utc) - timedelta(days=2))
    alice, bob = str(uuid.uuid4()), str(uuid.uuid4())
    request_id = await _request_row(fix, alice)
    with pytest.raises((IntegrityError, DBAPIError)):
        await _request_row(fix, bob)  # one open request at a time
    with pytest.raises((IntegrityError, DBAPIError)):
        await _approve_in_one_transaction(fix, request_id, alice)  # requester can't approve
    with pytest.raises((IntegrityError, DBAPIError)):
        await _approve_in_one_transaction(fix, request_id, bob)  # approval without the fix summary: fails at commit
    # The approval and its summary, together in one transaction:
    await _tx(("insert into gmb.gmb_audit_fix_resolutions (id, fix_id, request_id, action, admin_user_id, outcome) "
               "values (:n, :f, :r, 'approved', :b, 'not_applied')",
               dict(n=str(uuid.uuid4()), f=fix, r=request_id, b=bob)),
              ("update gmb.gmb_audit_fixes set manual_resolution='not_applied', manual_resolved_at=now(), "
               "manual_requested_by=:a, manual_approved_by=:b, manual_evidence_ref='GCASE-1', "
               "manual_observed_at=(select observed_at from gmb.gmb_audit_fix_resolutions where id=:r), "
               "manual_reason='support_confirmed' where id=:f", dict(a=alice, b=bob, r=request_id, f=fix)))
    assert (await _q("select manual_resolution from gmb.gmb_audit_fixes where id=:f", f=fix))[0][0] == "not_applied"
    for statement in ("update gmb.gmb_audit_fixes set manual_reason='changed_later' where id=:f",
                      "update gmb.gmb_audit_fixes set manual_resolution=null, manual_resolved_at=null, "
                      "manual_requested_by=null, manual_approved_by=null, manual_evidence_ref=null, "
                      "manual_observed_at=null, manual_reason=null where id=:f",
                      "delete from gmb.gmb_audit_fixes where id=:f",
                      "update gmb.gmb_audit_fix_resolutions set reason='x_x_x' where fix_id=:f",
                      "delete from gmb.gmb_audit_fix_resolutions where fix_id=:f",
                      "truncate gmb.gmb_audit_fix_resolutions"):
        with pytest.raises((IntegrityError, DBAPIError)):
            await _q(statement, f=fix)
    other = await _fix(user, loc, "FAILED")
    with pytest.raises((IntegrityError, DBAPIError)):  # a summary with no approved history row
        await _q("update gmb.gmb_audit_fixes set manual_resolution='applied', manual_resolved_at=now(), "
                 "manual_requested_by=:a, manual_approved_by=:b, manual_evidence_ref='GCASE-2', "
                 "manual_observed_at=now() - interval '1 minute', manual_reason='made_up' where id=:f",
                 a=alice, b=bob, f=other)


@needs_db
async def test_the_downgrade_is_refused_unless_explicitly_authorised():
    await _fresh(_PREV)
    before_tables = await _tables()
    _ok("upgrade", _HEAD)
    user, loc = await _location()
    fix = await _fix(user, loc, "FAILED", google_request_started_at=datetime.now(timezone.utc))
    await _request_row(fix, str(uuid.uuid4()))

    refused = _alembic("downgrade", _PREV)
    assert refused.returncode != 0 and "Refusing to downgrade d8a3f5c2e917" in refused.stdout + refused.stderr
    assert (await _q("select version_num from gmb.alembic_version"))[0][0] == _HEAD
    assert (await _q("select count(*) from gmb.gmb_audit_fix_resolutions"))[0][0] == 1

    _ok("downgrade", _PREV, allow_destructive=True)
    assert await _tables() == before_tables and await _triggers() == set()
    assert not await _q("select 1 from pg_proc p join pg_namespace n on n.oid = p.pronamespace "
                        "where n.nspname = 'gmb' and p.proname like 'gmb_fix_%'")
    assert (await _q("select count(*) from gmb.gmb_audit_fixes"))[0][0] == 1  # fixes kept
    _ok("upgrade", _HEAD)  # re-appliable; the destroyed history does not come back
    assert (await _q("select count(*) from gmb.gmb_audit_fix_resolutions"))[0][0] == 0


# =========================================================================================== L1: no pre-resolved insert
@needs_db
async def test_a_fix_can_never_be_inserted_already_resolved():
    """No INSERT may carry any part of a manual-resolution summary — there is no session setting or other switch."""
    await _fresh(_HEAD)
    user, loc = await _location()
    await _fix(user, loc, "FAILED")  # ordinary creation: every manual column NULL
    record = _manual()
    for column in list(record):
        with pytest.raises((IntegrityError, DBAPIError)):
            await _fix(user, loc, "FAILED", **{column: record[column]} if column != "manual_resolution"
                       else record)  # one column alone, and the complete (CHECK-valid) record
    with pytest.raises((IntegrityError, DBAPIError)):
        await _tx(("SET LOCAL sendlo.allow_manual_insert = 'on'", {}),
                  ("insert into gmb.gmb_audit_fixes (id, user_id, gmb_location_id, check_id, fix_kind, status, "
                   "proposal_source, update_mask, content_expires_at, metadata_expires_at, manual_resolution, "
                   "manual_resolved_at, manual_requested_by, manual_approved_by, manual_evidence_ref, "
                   "manual_observed_at, manual_reason) values (:i, :u, :l, 'PRF_002', 'DESCRIPTION', 'FAILED', "
                   "'OWNER', 'profile.description', now() + interval '30 days', now() + interval '365 days', "
                   "'not_applied', now(), :a, :b, 'FAKE-1', now() - interval '1 minute', 'fabricated')",
                   dict(i=str(uuid.uuid4()), u=user, l=loc, a=str(uuid.uuid4()), b=str(uuid.uuid4()))))
    assert (await _q("select count(*) from gmb.gmb_audit_fixes where manual_resolution is not null"))[0][0] == 0


# =========================================================================================== L2: W5 retention in SQL
async def _event(fix_id: str, from_status: str | None, to_status: str, code: str = "x") -> None:
    await _q("insert into gmb.gmb_audit_fix_events (id, fix_id, from_status, to_status, actor, code) "
             "values (:i, :f, :fr, :to, 'SYSTEM', :c)", i=str(uuid.uuid4()), f=fix_id, fr=from_status, to=to_status,
             c=code)


async def _w5_variants(user: str, loc: str) -> dict[str, str]:
    marker = datetime.now(timezone.utc) - timedelta(days=2)
    fixes = {
        "cancelled_from_unknown": await _fix(user, loc, "CANCELLED", failure_code="ACCOUNT_DELETED",
                                             google_request_started_at=marker),
        "failed_from_pending": await _fix(user, loc, "FAILED", failure_code="account_deleted",
                                          google_request_started_at=marker,
                                          pending_recheck_until=marker + timedelta(days=30)),
        "outcome_unverifiable": await _fix(user, loc, "FAILED", failure_code="outcome_unverifiable_content_expired",
                                           google_request_started_at=marker),
        "pending_review_timeout": await _fix(user, loc, "FAILED", failure_code="pending_review_timeout",
                                             google_request_started_at=marker),
        "failed_no_code_from_unknown": await _fix(user, loc, "FAILED", google_request_started_at=marker),
    }
    await _event(fixes["cancelled_from_unknown"], "UNKNOWN", "CANCELLED", "ACCOUNT_DELETED")
    await _event(fixes["failed_from_pending"], "ACCEPTED_PENDING_GOOGLE", "FAILED", "account_deleted")
    await _event(fixes["failed_no_code_from_unknown"], "UNKNOWN", "FAILED")
    return fixes


async def _ordinary(user: str, loc: str) -> dict[str, str]:
    marker = datetime.now(timezone.utc) - timedelta(days=2)
    fixes = {
        "write_not_applied": await _fix(user, loc, "FAILED", failure_code="write_not_applied",
                                        google_request_started_at=marker),
        "rejected_write": await _fix(user, loc, "FAILED", failure_code="google_rejected",
                                     google_request_started_at=marker),
        "readback_mismatch_from_unknown": await _fix(user, loc, "FAILED", failure_code="readback_mismatch",
                                                     google_request_started_at=marker),
        "applied": await _fix(user, loc, "APPLIED", google_request_started_at=marker),
        "approved": await _fix(user, loc, "APPROVED"),
        "cancelled_never_sent": await _fix(user, loc, "CANCELLED", failure_code="ACCOUNT_DELETED"),
        "cancelled_from_proposed": await _fix(user, loc, "CANCELLED", failure_code="ACCOUNT_DELETED",
                                              google_request_started_at=marker),
    }
    await _event(fixes["write_not_applied"], "UNKNOWN", "FAILED", "write_not_applied")
    await _event(fixes["rejected_write"], "EXECUTING", "FAILED", "google_rejected")
    await _event(fixes["readback_mismatch_from_unknown"], "UNKNOWN", "FAILED", "readback_mismatch")
    await _event(fixes["cancelled_from_proposed"], "PROPOSED", "CANCELLED", "ACCOUNT_DELETED")
    return fixes


async def _count(fix_ids) -> int:
    return (await _q("select count(*) from gmb.gmb_audit_fixes where id = any(cast(:ids as uuid[]))",
                     ids=list(fix_ids)))[0][0]


@needs_db
async def test_the_sql_w5_classifier_equals_the_executors_predicate():
    """`gmb_fix_is_unresolved_w5` is the SQL twin of `executor._unreadable_unresolved`: on every variant, equal."""
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.models.gmb_audit_fix import GmbAuditFix
    from app.services.fix.executor import _unreadable_unresolved

    await _fresh(_HEAD)
    user, loc = await _location()
    w5, ordinary = await _w5_variants(user, loc), await _ordinary(user, loc)
    sql = dict(await _q("select id::text, gmb.gmb_fix_is_unresolved_w5(f) from gmb.gmb_audit_fixes f"))
    engine = create_async_engine(_URL)
    try:
        async with engine.connect() as conn:
            rows = (await conn.execute(select(GmbAuditFix.id, _unreadable_unresolved(GmbAuditFix)))).all()
    finally:
        await engine.dispose()
    python = {str(i): bool(v) for i, v in rows}
    assert {k: bool(v) for k, v in sql.items()} == python
    assert all(python[f] for f in w5.values()) and not any(python[f] for f in ordinary.values())


@needs_db
async def test_an_unresolved_w5_fix_cannot_be_deleted_declassified_or_cascaded_away():
    await _fresh(_HEAD)
    user, loc = await _location()
    w5 = await _w5_variants(user, loc)
    for name, fix in w5.items():
        for statement in ("delete from gmb.gmb_audit_fixes where id = :f",
                          "update gmb.gmb_audit_fixes set status = 'APPLIED' where id = :f",
                          "update gmb.gmb_audit_fixes set google_request_started_at = null where id = :f",
                          "update gmb.gmb_audit_fixes set failure_code = 'write_not_applied' where id = :f",
                          "update gmb.gmb_audit_fixes set update_mask = 'serviceItems' where id = :f",
                          "update gmb.gmb_audit_fixes set resource_key = repeat('a', 64), resource_key_version = 1 "
                          "where id = :f",
                          "delete from gmb.gmb_audit_fix_events where fix_id = :f",
                          "update gmb.gmb_audit_fix_events set from_status = 'PROPOSED' where fix_id = :f"):
            if "events" in statement and not (await _q("select 1 from gmb.gmb_audit_fix_events where fix_id = :f",
                                                       f=fix)):
                continue  # this variant has no event to tamper with
            with pytest.raises((IntegrityError, DBAPIError)):
                await _q(statement, f=fix)
    for statement in ("delete from gmb.gmb_locations where id = :l", "truncate gmb.gmb_audit_fix_events",
                      "truncate gmb.gmb_audit_fixes cascade", "truncate gmb.gmb_locations cascade"):
        with pytest.raises((IntegrityError, DBAPIError)):
            await _q(statement, l=loc)
    assert await _count(w5.values()) == len(w5)
    still = dict(await _q("select id::text, gmb.gmb_fix_is_unresolved_w5(f) from gmb.gmb_audit_fixes f"))
    assert all(still[f] for f in w5.values())  # nothing was declassified either
    # Content columns (retention) and metadata stay writable: only the coordination columns are frozen.
    await _q("update gmb.gmb_audit_fixes set before_value = null, content_cleared_at = now(), "
             "metadata_expires_at = now() where id = any(cast(:ids as uuid[]))", ids=list(w5.values()))


@needs_db
async def test_ordinary_fixes_and_their_locations_are_still_deletable():
    await _fresh(_HEAD)
    user, loc = await _location()
    ordinary = await _ordinary(user, loc)
    first = ordinary.pop("approved")
    await _q("delete from gmb.gmb_audit_fixes where id = :f", f=first)  # direct delete of a non-W5 fix
    await _q("update gmb.gmb_audit_fix_events set code = 'retagged' where fix_id = :f", f=ordinary["rejected_write"])
    await _q("delete from gmb.gmb_locations where id = :l", l=loc)  # the location cascades its non-W5 fixes ...
    assert await _count([first, *ordinary.values()]) == 0
    assert (await _q("select count(*) from gmb.gmb_audit_fix_events"))[0][0] == 0  # ... and their events


@needs_db
async def test_a_refused_delete_rolls_back_the_whole_transaction():
    await _fresh(_HEAD)
    user, loc = await _location()
    w5 = await _w5_variants(user, loc)
    plain = await _fix(user, loc, "APPROVED")
    with pytest.raises((IntegrityError, DBAPIError)):
        await _tx(("delete from gmb.gmb_audit_fixes where id = :f", {"f": plain}),
                  ("delete from gmb.gmb_audit_fixes where id = :f", {"f": w5["outcome_unverifiable"]}))
    assert await _count([plain, w5["outcome_unverifiable"]]) == 2  # the allowed delete went with the rollback


@needs_db
async def test_resolved_fixes_and_fixes_with_history_stay_undeletable_and_frozen():
    await _fresh(_HEAD)
    user, loc = await _location()
    alice, bob = str(uuid.uuid4()), str(uuid.uuid4())
    w5 = await _w5_variants(user, loc)
    resolved, requested = w5["outcome_unverifiable"], w5["pending_review_timeout"]
    request_id = await _request_row(resolved, alice)
    await _tx(("insert into gmb.gmb_audit_fix_resolutions (id, fix_id, request_id, action, admin_user_id, outcome) "
               "values (:n, :f, :r, 'approved', :b, 'not_applied')",
               dict(n=str(uuid.uuid4()), f=resolved, r=request_id, b=bob)),
              ("update gmb.gmb_audit_fixes set manual_resolution='not_applied', manual_resolved_at=now(), "
               "manual_requested_by=:a, manual_approved_by=:b, manual_evidence_ref='GCASE-1', "
               "manual_observed_at=(select observed_at from gmb.gmb_audit_fix_resolutions where id=:r), "
               "manual_reason='support_confirmed' where id=:f", dict(a=alice, b=bob, r=request_id, f=resolved)))
    await _request_row(requested, alice)
    for fix in (resolved, requested):
        for statement in ("delete from gmb.gmb_audit_fixes where id = :f",
                          "update gmb.gmb_audit_fixes set status = 'APPLIED' where id = :f",
                          "delete from gmb.gmb_audit_fix_events where fix_id = :f"):
            if "events" in statement and not (await _q("select 1 from gmb.gmb_audit_fix_events where fix_id = :f",
                                                       f=fix)):
                continue
            with pytest.raises((IntegrityError, DBAPIError)):
                await _q(statement, f=fix)
    with pytest.raises((IntegrityError, DBAPIError)):
        await _q("delete from gmb.gmb_locations where id = :l", l=loc)
    assert await _count([resolved, requested]) == 2


# =========================================================================================== concurrency in SQL alone
def _dsn() -> str:
    return (_URL or "").replace("postgresql+asyncpg://", "postgresql://")


async def _blocked_on_a_lock(conn, pid: int) -> bool:
    for _ in range(200):
        if await conn.fetchval("select wait_event_type = 'Lock' from pg_stat_activity where pid = $1", pid):
            return True
        await asyncio.sleep(0.05)
    return False


@needs_db
@pytest.mark.parametrize("step", ["request", "approve"])
async def test_two_concurrent_sql_transactions_are_serialised_by_the_guard(step):
    """Without any application lock: transaction 1 inserts; transaction 2's insert is OBSERVED blocked inside the
    guard trigger (on the fix row lock) until transaction 1 commits, and is then refused."""
    import asyncpg

    await _fresh(_HEAD)
    user, loc = await _location()
    fix = await _fix(user, loc, "FAILED", google_request_started_at=datetime.now(timezone.utc) - timedelta(days=1))
    requester = str(uuid.uuid4())
    request_id = await _request_row(fix, requester) if step == "approve" else None
    one, two, watch = [await asyncpg.connect(_dsn()) for _ in range(3)]
    try:
        async def insert(conn, admin):
            if step == "request":
                rid = uuid.uuid4()
                await conn.execute(
                    "insert into gmb.gmb_audit_fix_resolutions (id, fix_id, request_id, action, admin_user_id, "
                    "outcome, evidence_method, evidence_ref, observed_at, reason) values ($1, $2, $1, 'requested', "
                    "$3, 'not_applied', 'google_support_case', 'GCASE-1', now() - interval '1 hour', 'confirmed')",
                    rid, uuid.UUID(fix), uuid.UUID(admin))
            else:
                await conn.execute(
                    "insert into gmb.gmb_audit_fix_resolutions (id, fix_id, request_id, action, admin_user_id, "
                    "outcome) values ($1, $2, $3, 'approved', $4, 'not_applied')",
                    uuid.uuid4(), uuid.UUID(fix), uuid.UUID(request_id), uuid.UUID(admin))
                await conn.execute(
                    "update gmb.gmb_audit_fixes set manual_resolution='not_applied', manual_resolved_at=now(), "
                    "manual_requested_by=$2, manual_approved_by=$3, manual_evidence_ref='GCASE-1', "
                    "manual_observed_at=(select observed_at from gmb.gmb_audit_fix_resolutions where id=$4), "
                    "manual_reason='support_confirmed' where id=$1",
                    uuid.UUID(fix), uuid.UUID(requester), uuid.UUID(admin), uuid.UUID(request_id))

        t1, t2 = one.transaction(), two.transaction()
        await t1.start()
        await t2.start()
        await insert(one, str(uuid.uuid4()))  # holds the fix row lock (taken by the guard) until it commits
        pid_two = await two.fetchval("select pg_backend_pid()")
        second = asyncio.create_task(insert(two, str(uuid.uuid4())))
        assert await _blocked_on_a_lock(watch, pid_two), "transaction 2 never queued behind transaction 1"
        await t1.commit()
        with pytest.raises(asyncpg.PostgresError):
            await asyncio.wait_for(second, timeout=10)
        await t2.rollback()
    finally:
        for conn in (one, two, watch):
            await conn.close()
    action = "requested" if step == "request" else "approved"
    stored = await _q("select count(*) from gmb.gmb_audit_fix_resolutions where fix_id = :f and action = :a",
                      f=fix, a=action)
    assert stored[0][0] == 1
