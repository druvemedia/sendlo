"""Migrations `a4c9e1f7b2d6` (audit PH-02: re-upload after FAILED/REMOVED) and `b8d3f6a1c5e9` (audit XS-03: pending
Google revocations) against existing data: upgrade, the new rules, the guarded downgrade and re-upgrade. Alembic runs
in a subprocess against a DISPOSABLE database (the `gmb` schema in it is DROPPED and recreated), so it is skipped unless
one is provided — same posture as `test_gmb_location_photos_migration.py`. Never point it at a shared database.
"""

from __future__ import annotations

import uuid

import pytest

from tests.test_gmb_location_photos_migration import _URL, _alembic, _q

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not _URL, reason="set SENDLO_TEST_MIGRATION_DB_URL to a DISPOSABLE database to run"),
]
_BEFORE, _PHOTOS, _ACCOUNTS = "f2b7d9e4c3a8", "a4c9e1f7b2d6", "b8d3f6a1c5e9"


async def _photo(location_id, user_id, sha, status="QUEUED") -> str:
    pid = str(uuid.uuid4())
    await _q(
        "insert into gmb.gmb_location_photos (id, gmb_location_id, uploaded_by_user_id, category, status, "
        "content_sha256, width, height, size_bytes) values (:i, :l, :u, 'ADDITIONAL', :st, :s, 800, 600, 20000)",
        i=pid, l=location_id, u=user_id, st=status, s=sha,
    )
    return pid


async def _indexes() -> set[str]:
    rows = await _q("select indexname from pg_indexes where schemaname='gmb' and tablename='gmb_location_photos'")
    return {r[0] for r in rows}


async def _columns() -> set[str]:
    rows = await _q("select column_name from information_schema.columns where table_schema='gmb' "
                    "and table_name='gmb_accounts'")
    return {r[0] for r in rows}


async def test_photo_uniqueness_and_revocation_columns_upgrade_downgrade_and_reupgrade():
    await _q("drop schema if exists gmb cascade")
    await _q("create schema gmb")
    _alembic("upgrade", _BEFORE)

    account_id, location_id, user_id = (str(uuid.uuid4()) for _ in range(3))
    await _q("insert into gmb.gmb_accounts (id, user_id, google_user_id, access_token, refresh_token, connected) "
             "values (:i, :u, :g, 'x', 'r', false)", i=account_id, u=user_id, g=f"g-{account_id}")
    await _q("insert into gmb.gmb_locations (id, gmb_account_id, enabled) values (:i, :a, true)", i=location_id, a=account_id)
    failed = await _photo(location_id, user_id, "a" * 64, status="FAILED")
    await _photo(location_id, user_id, "b" * 64, status="PUBLISHED")
    with pytest.raises(Exception, match="uq_gmb_location_photos_location_sha256"):  # the old rule
        await _photo(location_id, user_id, "a" * 64)

    _alembic("upgrade", _PHOTOS)
    assert "uq_gmb_location_photos_active_sha256" in await _indexes()
    assert "uq_gmb_location_photos_location_sha256" not in await _indexes()
    again = await _photo(location_id, user_id, "a" * 64)  # FAILED no longer blocks
    with pytest.raises(Exception, match="uq_gmb_location_photos_active_sha256"):
        await _photo(location_id, user_id, "a" * 64)  # ...but one active copy does
    with pytest.raises(Exception, match="uq_gmb_location_photos_active_sha256"):
        await _photo(location_id, user_id, "b" * 64)  # and so does a published one
    assert (await _q("select status from gmb.gmb_location_photos where id=:i", i=failed))[0][0] == "FAILED"

    _alembic("upgrade", _ACCOUNTS)
    added = {"revocation_requested_at", "revocation_next_attempt_at", "revocation_attempts", "credential_generation",
             "revocation_generation", "revocation_last_call_at"}
    assert added <= await _columns()
    row = (await _q("select connected, refresh_token, revocation_requested_at, revocation_attempts, "
                    "credential_generation, revocation_generation, revocation_last_call_at "
                    "from gmb.gmb_accounts where id=:i", i=account_id))[0]
    assert tuple(row) == (False, "r", None, 0, 0, None, None)  # nothing is backfilled: an old disconnect isn't revoked

    _alembic("downgrade", _PHOTOS)
    assert not added & await _columns()

    with pytest.raises(AssertionError):  # a re-uploaded file: the old rule can't come back, and nothing changes
        _alembic("downgrade", _BEFORE)
    assert (await _q("select version_num from gmb.alembic_version"))[0][0] == _PHOTOS
    assert "uq_gmb_location_photos_active_sha256" in await _indexes()
    assert (await _q("select count(*) from gmb.gmb_location_photos"))[0][0] == 3

    await _q("delete from gmb.gmb_location_photos where id=:i", i=again)  # the owner resolves it first
    _alembic("downgrade", _BEFORE)
    assert "uq_gmb_location_photos_location_sha256" in await _indexes()
    assert "uq_gmb_location_photos_active_sha256" not in await _indexes()

    _alembic("upgrade", "head")
    assert "uq_gmb_location_photos_active_sha256" in await _indexes()
    assert (await _q("select version_num from gmb.alembic_version"))[0][0] == _ACCOUNTS
