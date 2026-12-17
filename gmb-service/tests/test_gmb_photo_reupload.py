"""Audit PH-02: a FAILED or REMOVED photo must not block uploading the same file again.

Before the fix `(location, content_sha256)` was unique over EVERY row, so a photo that failed permanently (or that was
removed from Google) could never be uploaded again at that location. Now the rule covers active photos only: QUEUED,
UPLOADING, UNKNOWN (Google may have it) and PUBLISHED still refuse the same file; the old row stays as history.

HTTP tests use the rollback `db_session` (`test_gmb_location_photo_api.py`'s `env`); the concurrency test commits on two
real connections, because only the database decides between two requests that both passed the duplicate check.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.gmb_location_photo import GmbLocationPhoto
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_photo_repository import GmbLocationPhotoRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from sendlo_shared.utils import utcnow
from tests.test_gmb_location_photo_api import _auth, _base, _client, _jpeg, _owned, _row, _upload, env  # noqa: F401

pytestmark = pytest.mark.asyncio


async def _set(db, photo_id, **values) -> None:
    row = await _row(db, photo_id)
    for k, v in values.items():
        setattr(row, k, v)
    await db.commit()


async def _count(db, location_id) -> int:
    return await db.scalar(select(func.count()).select_from(GmbLocationPhoto)
                           .where(GmbLocationPhoto.gmb_location_id == location_id))


@pytest.mark.parametrize(
    "terminal",
    [
        dict(status="FAILED", failure_reason="GOOGLE_REJECTED", failure_retryable=False),
        dict(status="FAILED", failure_reason="LOCAL_COPY_MISSING", failure_retryable=False),
        dict(status="REMOVED", google_media_name=None),
    ],
)
async def test_the_same_file_can_be_uploaded_again_after_a_terminal_status(env, terminal):
    owner, loc = await _owned(env)
    f = _jpeg()
    first = (await _upload(owner, loc.id, [f])).json()["data"]["accepted"][0]["id"]
    await _set(env.db, first, **terminal)

    resp = await _upload(owner, loc.id, [f])
    assert resp.status_code == 202, resp.text
    data = resp.json()["data"]
    assert data["rejected"] == [] and len(data["accepted"]) == 1
    second = data["accepted"][0]["id"]
    assert second != first and data["accepted"][0]["status"] == "QUEUED"
    assert (await _row(env.db, first)).status == terminal["status"]  # history kept, not overwritten
    assert await _count(env.db, loc.id) == 2

    again = (await _upload(owner, loc.id, [f])).json()["data"]  # the new active one blocks a third
    assert again["accepted"] == [] and again["rejected"][0]["reason"] == "duplicate"


@pytest.mark.parametrize("status", ["QUEUED", "UPLOADING", "UNKNOWN", "PUBLISHED"])
async def test_an_active_or_possibly_published_photo_still_blocks_the_same_file(env, status):
    owner, loc = await _owned(env)
    f = _jpeg()
    pid = (await _upload(owner, loc.id, [f])).json()["data"]["accepted"][0]["id"]
    await _set(env.db, pid, status=status, published_at=utcnow() if status == "PUBLISHED" else None)
    data = (await _upload(owner, loc.id, [f])).json()["data"]
    assert data["accepted"] == [] and data["rejected"][0]["reason"] == "duplicate"
    assert await _count(env.db, loc.id) == 1


async def test_the_index_refuses_a_second_active_copy_even_when_the_check_is_bypassed(env, monkeypatch):
    """Two requests that both passed the duplicate check: the database keeps exactly one."""
    owner, loc = await _owned(env)
    f = _jpeg()
    first = (await _upload(owner, loc.id, [f])).json()["data"]["accepted"][0]["id"]
    await _set(env.db, first, status="FAILED", failure_reason="GOOGLE_REJECTED", failure_retryable=False)
    assert len((await _upload(owner, loc.id, [f])).json()["data"]["accepted"]) == 1

    async def never_seen(self, **kw):
        return False

    monkeypatch.setattr(GmbLocationPhotoRepository, "active_sha256_exists", never_seen)
    data = (await _upload(owner, loc.id, [f])).json()["data"]
    assert data["accepted"] == [] and data["rejected"][0]["reason"] == "duplicate"
    assert await _count(env.db, loc.id) == 2
    assert len(env.bucket.objects) == 2  # the refused file's stored copy was removed


async def test_retrying_the_old_failed_photo_after_a_reupload_is_a_duplicate(env):
    owner, loc = await _owned(env)
    f = _jpeg()
    old = (await _upload(owner, loc.id, [f])).json()["data"]["accepted"][0]["id"]
    await _set(env.db, old, status="FAILED", failure_reason="GOOGLE_UNAVAILABLE", failure_retryable=True)
    assert len((await _upload(owner, loc.id, [f])).json()["data"]["accepted"]) == 1

    async with _client() as c:
        resp = await c.post(f"{_base(loc.id)}/photos/{old}/retry", headers=_auth(owner))
    assert resp.status_code == 409 and resp.json()["errors"][0]["reason"] == "DUPLICATE"
    row = await _row(env.db, old)
    assert row.status == "FAILED" and row.failure_reason == "GOOGLE_UNAVAILABLE"  # unchanged


# ------------------------------------------------------------------------- two real, concurrent transactions
@pytest_asyncio.fixture
async def committed_location():
    engine = create_async_engine(get_settings().database_url, pool_size=4)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = utcnow()
    async with factory() as s:
        account = await GmbAccountRepository(s).upsert_by_google_user_id(
            user_id=uuid.uuid4(), google_user_id=f"g-ph02-{uuid.uuid4().hex[:8]}", access_token="t",
            refresh_token="r", token_expires_at=None, scope=None, email=None)
        location = await GmbLocationRepository(s).upsert(
            gmb_account_id=account.id, google_account_resource="accounts/1",
            google_location_resource=f"accounts/1/locations/{uuid.uuid4().hex[:8]}", display_name="PH-02",
            address=None, is_verified=True, synced_at=now, content_expires_at=None)
        await s.commit()
    yield factory, account, location
    async with factory() as s:
        await s.execute(delete(GmbLocation).where(GmbLocation.id == location.id))
        await s.execute(delete(GmbAccount).where(GmbAccount.id == account.id))
        await s.commit()
    await engine.dispose()


def _photo(location, owner, sha, status="QUEUED") -> GmbLocationPhoto:
    return GmbLocationPhoto(
        id=uuid.uuid4(), gmb_location_id=location.id, uploaded_by_user_id=owner, category="INTERIOR", status=status,
        object_key=None, content_sha256=sha, width=800, height=600, size_bytes=1, attempt_count=0,
    )


async def test_two_concurrent_reuploads_of_a_failed_file_keep_exactly_one(committed_location):
    factory, account, location = committed_location
    sha = uuid.uuid4().hex * 2
    async with factory() as s:
        s.add(_photo(location, account.user_id, sha, status="FAILED"))
        await s.commit()

    a, b = factory(), factory()
    try:
        a.add(_photo(location, account.user_id, sha))
        await a.flush()  # holds the index entry until it commits
        b.add(_photo(location, account.user_id, sha))
        flushing = asyncio.create_task(b.flush())
        await asyncio.sleep(0.3)
        assert not flushing.done()  # waits for the first transaction
        await a.commit()
        with pytest.raises(IntegrityError, match="uq_gmb_location_photos_active_sha256"):
            await asyncio.wait_for(flushing, 10)
        await b.rollback()
    finally:
        await a.close()
        await b.close()
    async with factory() as s:
        statuses = sorted((await s.scalars(select(GmbLocationPhoto.status)
                                           .where(GmbLocationPhoto.gmb_location_id == location.id))).all())
    assert statuses == ["FAILED", "QUEUED"]
