"""GMB-PHOTOS-1: HTTP contract of the business-photo routes. Async `httpx` against the
real FastAPI app on the SAME event loop as the rollback `db_session` (real JWT auth,
routing, multipart parsing and validation); only the photo bucket is in-memory, Google
is the fake client, and the Redis rate limiters are bypassed."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

import app.api.deps as deps
import app.api.v1.location_photos as photo_router
from app.core.config import get_settings
from app.main import app
from app.models.gmb_location_photo import GmbLocationPhoto
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_photo_repository import GmbLocationPhotoRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.google_client import (
    GoogleAuthExpiredError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
)
from app.services.image.photo_storage import LocationPhotoStore
from app.services.location_photo_service import GmbLocationPhotoService
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.security import create_access_token
from sendlo_shared.utils import utcnow
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.image_test_utils import FakeMinio, make_image, settings_with
from tests.test_gmb_post_publishing_service import _enabled_location

pytestmark = pytest.mark.asyncio

_RATE_LIMITS = (
    photo_router.photo_upload_rate_limit, photo_router.photo_retry_rate_limit, photo_router.photo_delete_rate_limit,
    photo_router.photo_google_delete_rate_limit, photo_router.photo_sync_rate_limit,
)


def _auth(user_id: uuid.UUID) -> dict[str, str]:
    s = get_settings()
    token = create_access_token(
        subject=str(user_id), secret_key=s.jwt_secret_key, algorithm=s.jwt_algorithm,
        session_id=str(uuid.uuid4()), issuer=s.jwt_issuer, audience=s.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def env(db_session):
    google = FakeGoogleBusinessProfileClient()
    bucket = FakeMinio()
    state = SimpleNamespace(settings=settings_with(gmb_location_photos_enabled=True))

    def _service() -> GmbLocationPhotoService:
        return GmbLocationPhotoService(
            db=db_session, settings=state.settings, location_repo=GmbLocationRepository(db_session),
            account_repo=GmbAccountRepository(db_session), photo_repo=GmbLocationPhotoRepository(db_session),
            store=LocationPhotoStore(get_settings(), storage=bucket),
            oauth_service=GmbOAuthService(
                settings=get_settings(), oauth_state_repo=OAuthStateRepository(db_session),
                gmb_account_repo=GmbAccountRepository(db_session), google_client=google,
            ),
            google_client=google,
        )

    app.dependency_overrides[deps.get_location_photo_service] = _service
    for dep in _RATE_LIMITS:
        app.dependency_overrides[dep] = lambda: None
    yield SimpleNamespace(google=google, bucket=bucket, state=state, db=db_session)
    for dep in (deps.get_location_photo_service, *_RATE_LIMITS):
        app.dependency_overrides.pop(dep, None)


async def _owned(env):
    owner = uuid.uuid4()
    location = await _enabled_location(env.db, owner, client=env.google)
    return owner, location


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _base(loc_id) -> str:
    return f"/api/v1/gmb/locations/{loc_id}"


def _jpeg(w=800, h=600) -> tuple[str, bytes, str]:
    return ("photo.jpg", make_image(w, h), "image/jpeg")


async def _upload(owner, loc_id, files, *, category=None, key=None):
    headers = {**_auth(owner), **({"Idempotency-Key": key} if key else {})}
    data = {"category": category} if category else {}
    async with _client() as c:
        return await c.post(f"{_base(loc_id)}/photos", files=[("files", f) for f in files], data=data, headers=headers)


async def _row(db, photo_id) -> GmbLocationPhoto:
    return await db.scalar(
        select(GmbLocationPhoto).where(GmbLocationPhoto.id == uuid.UUID(str(photo_id))).execution_options(populate_existing=True)
    )


async def _publish_row(db, photo_id, location, *, n=1, published_ago=timedelta(hours=1)) -> str:
    row = await _row(db, photo_id)
    name = f"{location.google_location_resource}/media/m{n}"
    row.status, row.google_media_name = "PUBLISHED", name
    row.published_at = utcnow() - published_ago
    await db.commit()
    return name


def _assert_no_internals(resp: httpx.Response, env) -> None:
    text = resp.text
    assert "accounts/" not in text and "/media/" not in text
    for key in env.bucket.objects:
        assert key not in text
    assert "fake-access-token" not in text and "object_key" not in text


# ======================================================================
# upload
# ======================================================================
async def test_upload_requires_authentication(env):
    async with _client() as c:
        resp = await c.post(f"{_base(uuid.uuid4())}/photos", files=[("files", _jpeg())])
    assert resp.status_code == 401


async def test_mixed_batch_gives_a_result_for_every_file(env):
    owner, loc = await _owned(env)
    good_jpeg, good_png = _jpeg(), ("p.png", make_image(700, 700, fmt="PNG"), "image/png")
    files = [
        good_jpeg,
        ("corrupt.jpg", make_image(900, 600)[:3000], "image/jpeg"),  # truncated real JPEG
        ("anim.gif", make_image(600, 600, fmt="GIF"), "image/gif"),
        ("x.svg", b"<svg xmlns='http://www.w3.org/2000/svg'/>", "image/svg+xml"),
        ("tiny.jpg", make_image(100, 100), "image/jpeg"),
        good_png,
        ("again.jpg", good_jpeg[1], "image/jpeg"),  # same bytes as file 0
        ("empty.jpg", b"", "image/jpeg"),
    ]
    resp = await _upload(owner, loc.id, files, category="INTERIOR")
    assert resp.status_code == 202, resp.text
    data = resp.json()["data"]
    assert [(p["batch_index"], p["status"], p["category"]) for p in data["accepted"]] == [
        (0, "QUEUED", "INTERIOR"), (5, "QUEUED", "INTERIOR"),
    ]
    assert [(r["index"], r["reason"]) for r in data["rejected"]] == [
        (1, "corrupt_image"), (2, "unsupported_format"), (3, "markup_not_image"),
        (4, "too_small"), (6, "duplicate"), (7, "empty"),
    ]
    assert all(r["message"] for r in data["rejected"])
    assert data["progress"] == {**data["progress"], "queued": 2, "accepted": 2, "rejected": 6, "done": False}
    assert len(env.bucket.objects) == 2
    stored = list(env.bucket.objects.values())
    assert good_jpeg[1] not in stored  # re-encoded, never the uploaded bytes
    assert env.google.media_call_log == []  # nothing goes to Google from the request
    _assert_no_internals(resp, env)


async def test_a_photo_already_uploaded_for_the_location_is_a_duplicate(env):
    owner, loc = await _owned(env)
    f = _jpeg()
    assert (await _upload(owner, loc.id, [f])).status_code == 202
    data = (await _upload(owner, loc.id, [f])).json()["data"]
    assert data["accepted"] == [] and data["rejected"][0]["reason"] == "duplicate"
    assert len(env.bucket.objects) == 1


async def test_oversized_files_are_rejected_without_being_decoded(env):
    owner, loc = await _owned(env)
    env.state.settings = settings_with(gmb_location_photos_enabled=True, gmb_location_photo_upload_max_bytes=5_000)
    data = (await _upload(owner, loc.id, [_jpeg()])).json()["data"]
    assert data["rejected"][0]["reason"] == "too_large_file" and env.bucket.objects == {}


async def test_request_level_validation(env):
    owner, loc = await _owned(env)
    assert (await _upload(owner, loc.id, [_jpeg()], category="COVER")).status_code == 422
    env.state.settings = settings_with(gmb_location_photos_enabled=True, gmb_location_photo_max_files_per_batch=2)
    assert (await _upload(owner, loc.id, [_jpeg(), _jpeg(), _jpeg()])).status_code == 422
    assert (await _upload(owner, loc.id, [_jpeg()], key="short")).status_code == 422  # invalid Idempotency-Key
    assert env.bucket.objects == {}


async def test_feature_flag_and_location_readiness(env):
    owner, loc = await _owned(env)
    env.state.settings = settings_with(gmb_location_photos_enabled=False)
    resp = await _upload(owner, loc.id, [_jpeg()])
    assert resp.status_code == 409 and resp.json()["errors"][0]["reason"] == "FEATURE_DISABLED"
    async with _client() as c:  # reading stays available
        assert (await c.get(f"{_base(loc.id)}/photos", headers=_auth(owner))).status_code == 200

    env.state.settings = settings_with(gmb_location_photos_enabled=True)
    loc.enabled = False
    await env.db.commit()
    resp = await _upload(owner, loc.id, [_jpeg()])
    assert resp.status_code == 409 and resp.json()["errors"][0]["reason"] == "LOCATION_NOT_READY"


async def test_storage_failure_rejects_the_file_and_leaves_nothing_behind(env):
    owner, loc = await _owned(env)
    env.bucket.fail_upload = True
    resp = await _upload(owner, loc.id, [_jpeg()])
    data = resp.json()["data"]
    assert data["accepted"] == [] and data["rejected"][0]["reason"] == "storage_unavailable"
    assert "secret-credential" not in resp.text
    assert (await env.db.scalar(select(GmbLocationPhoto.id).where(GmbLocationPhoto.gmb_location_id == loc.id))) is None


async def test_a_concurrent_duplicate_only_rejects_that_file(env, monkeypatch):
    """The unique (location, sha256) index is the final guarantee: if another request
    queued the same file between the check and the insert, this file becomes a
    duplicate, its stored object is deleted, and the rest of the batch still commits."""
    owner, loc = await _owned(env)
    f = _jpeg()
    assert (await _upload(owner, loc.id, [f])).status_code == 202

    async def never_seen(self, **kw):
        return False

    monkeypatch.setattr(GmbLocationPhotoRepository, "active_sha256_exists", never_seen)
    data = (await _upload(owner, loc.id, [f, _jpeg()])).json()["data"]
    assert [p["batch_index"] for p in data["accepted"]] == [1]
    assert [(r["index"], r["reason"]) for r in data["rejected"]] == [(0, "duplicate")]
    assert len(env.bucket.objects) == 2  # the first upload's photo + the new one; the duplicate's object was deleted


# ======================================================================
# idempotency
# ======================================================================
async def test_same_key_and_files_replays_the_original_batch(env):
    owner, loc = await _owned(env)
    files = [_jpeg(), ("bad.jpg", b"nope", "image/jpeg")]
    first = await _upload(owner, loc.id, files, key="photo-batch-key-0001")
    again = await _upload(owner, loc.id, files, key="photo-batch-key-0001")
    assert again.status_code == 202 and again.headers.get("Idempotent-Replayed") == "true"
    a, b = first.json()["data"], again.json()["data"]
    assert b["batch_id"] == a["batch_id"] and b["replayed"] is True
    assert [p["id"] for p in b["accepted"]] == [p["id"] for p in a["accepted"]]
    assert b["rejected"] == a["rejected"]
    assert len(env.bucket.objects) == 1  # the replay stored nothing


async def test_same_key_with_other_files_is_a_conflict(env):
    owner, loc = await _owned(env)
    await _upload(owner, loc.id, [_jpeg()], key="photo-batch-key-0002")
    resp = await _upload(owner, loc.id, [_jpeg()], key="photo-batch-key-0002")
    assert resp.status_code == 409 and resp.json()["errors"][0]["code"] == "IDEMPOTENCY_KEY_MISMATCH"
    assert len(env.bucket.objects) == 1


async def test_a_concurrent_request_with_the_same_key_replays_instead_of_duplicating(env, monkeypatch):
    owner, loc = await _owned(env)
    files = [_jpeg()]
    first = (await _upload(owner, loc.id, files, key="photo-batch-key-0003")).json()["data"]
    real = GmbLocationPhotoRepository.find_batch_by_key
    calls = {"n": 0}

    async def miss_once(self, **kw):  # the second request checks before the first one committed
        calls["n"] += 1
        return None if calls["n"] == 1 else await real(self, **kw)

    async def never_seen(self, **kw):
        return False

    monkeypatch.setattr(GmbLocationPhotoRepository, "find_batch_by_key", miss_once)
    monkeypatch.setattr(GmbLocationPhotoRepository, "active_sha256_exists", never_seen)
    resp = await _upload(owner, loc.id, files, key="photo-batch-key-0003")
    assert resp.status_code == 202 and resp.json()["data"]["batch_id"] == first["batch_id"]
    assert len(env.bucket.objects) == 1  # the losing request's stored object was cleaned up


# ======================================================================
# reads + ownership
# ======================================================================
async def test_batch_progress_list_filter_and_preview(env):
    owner, loc = await _owned(env)
    data = (await _upload(owner, loc.id, [_jpeg(), _jpeg()])).json()["data"]
    first, second = data["accepted"]
    await _publish_row(env.db, first["id"], loc)

    async with _client() as c:
        batch = (await c.get(f"{_base(loc.id)}/photo-batches/{data['batch_id']}", headers=_auth(owner))).json()["data"]
        listed = (await c.get(f"{_base(loc.id)}/photos", headers=_auth(owner))).json()
        published = (await c.get(f"{_base(loc.id)}/photos?status=PUBLISHED", headers=_auth(owner))).json()
        bad_filter = await c.get(f"{_base(loc.id)}/photos?status=NOPE", headers=_auth(owner))
        image = await c.get(f"{_base(loc.id)}/photos/{second['id']}/image", headers=_auth(owner))
    assert batch["progress"]["published"] == 1 and batch["progress"]["queued"] == 1 and batch["progress"]["done"] is False
    assert listed["metadata"]["total"] == 2
    assert [p["id"] for p in published["data"]] == [first["id"]]
    assert published["data"][0]["can_delete_from_google"] is True and published["data"][0]["may_be_on_google"] is True
    assert bad_filter.status_code == 422
    assert image.status_code == 200 and image.headers["content-type"] == "image/jpeg"
    assert image.headers["cache-control"] == "private, no-store"
    assert image.content in env.bucket.objects.values()
    for resp in (listed, published):
        assert "accounts/" not in str(resp)


async def test_another_owner_gets_404_everywhere(env):
    owner, loc = await _owned(env)
    data = (await _upload(owner, loc.id, [_jpeg()])).json()["data"]
    pid = data["accepted"][0]["id"]
    stranger = _auth(uuid.uuid4())
    base = _base(loc.id)
    async with _client() as c:
        responses = [
            await c.post(f"{base}/photos", files=[("files", _jpeg())], headers=stranger),
            await c.get(f"{base}/photos", headers=stranger),
            await c.get(f"{base}/photo-batches/{data['batch_id']}", headers=stranger),
            await c.get(f"{base}/photos/{pid}/image", headers=stranger),
            await c.post(f"{base}/photos/{pid}/retry", headers=stranger),
            await c.delete(f"{base}/photos/{pid}", headers=stranger),
            await c.request("DELETE", f"{base}/photos/{pid}/google", json={"confirm": True}, headers=stranger),
            await c.post(f"{base}/photos/sync", headers=stranger),
        ]
    assert [r.status_code for r in responses] == [404] * len(responses)
    assert (await _row(env.db, pid)) is not None


async def test_a_photo_of_another_location_of_the_same_owner_is_404(env):
    owner, loc = await _owned(env)
    pid = (await _upload(owner, loc.id, [_jpeg()])).json()["data"]["accepted"][0]["id"]
    async with _client() as c:
        resp = await c.get(f"{_base(uuid.uuid4())}/photos/{pid}/image", headers=_auth(owner))
    assert resp.status_code == 404


# ======================================================================
# retry
# ======================================================================
async def test_retry_rules(env):
    owner, loc = await _owned(env)
    pid = (await _upload(owner, loc.id, [_jpeg()])).json()["data"]["accepted"][0]["id"]
    url = f"{_base(loc.id)}/photos/{pid}/retry"

    async def set_state(**values):
        row = await _row(env.db, pid)
        for k, v in values.items():
            setattr(row, k, v)
        await env.db.commit()

    async with _client() as c:
        assert (await c.post(url, headers=_auth(owner))).json()["errors"][0]["reason"] == "NOT_RETRYABLE"  # QUEUED

        await set_state(status="FAILED", failure_reason="GOOGLE_REJECTED", failure_retryable=False)
        assert (await c.post(url, headers=_auth(owner))).status_code == 409

        await set_state(status="FAILED", failure_reason="GOOGLE_UNAVAILABLE", failure_retryable=True, attempt_count=3)
        ok = await c.post(url, headers=_auth(owner))
        assert ok.status_code == 200 and ok.json()["data"]["status"] == "QUEUED"
        assert ok.json()["data"]["attempt_count"] == 0 and ok.json()["data"]["failure_reason"] is None

        await set_state(status="UNKNOWN", failure_reason="CREATE_OUTCOME_UNKNOWN", failure_retryable=True)
        refused = await c.post(url, headers=_auth(owner))
        assert refused.status_code == 409 and refused.json()["errors"][0]["reason"] == "DUPLICATE_RISK_NOT_ACCEPTED"
        accepted = await c.post(url, json={"accept_duplicate_risk": True}, headers=_auth(owner))
        assert accepted.status_code == 200 and accepted.json()["data"]["status"] == "QUEUED"

        await set_state(status="FAILED", failure_retryable=True, object_key=None)
        assert (await c.post(url, headers=_auth(owner))).json()["errors"][0]["reason"] == "LOCAL_COPY_MISSING"
    assert env.google.media_call_log == []


# ======================================================================
# delete (local) / delete from Google
# ======================================================================
async def test_local_delete_rules(env):
    owner, loc = await _owned(env)
    queued, live = (p["id"] for p in (await _upload(owner, loc.id, [_jpeg(), _jpeg()])).json()["data"]["accepted"])
    await _publish_row(env.db, live, loc)
    async with _client() as c:
        gone = await c.delete(f"{_base(loc.id)}/photos/{queued}", headers=_auth(owner))
        refused = await c.delete(f"{_base(loc.id)}/photos/{live}", headers=_auth(owner))
        kept = await c.delete(f"{_base(loc.id)}/photos/{live}?keep_on_google=true", headers=_auth(owner))
    assert gone.status_code == 200 and (await _row(env.db, queued)) is None
    assert refused.status_code == 409 and refused.json()["errors"][0]["reason"] == "PHOTO_ON_GOOGLE"
    assert kept.status_code == 200 and (await _row(env.db, live)) is None
    assert env.bucket.objects == {}  # both private copies deleted
    assert env.google.media_call_log == []  # a local delete never touches Google


async def test_local_delete_refused_while_uploading(env):
    owner, loc = await _owned(env)
    pid = (await _upload(owner, loc.id, [_jpeg()])).json()["data"]["accepted"][0]["id"]
    row = await _row(env.db, pid)
    row.status = "UPLOADING"
    await env.db.commit()
    async with _client() as c:
        resp = await c.delete(f"{_base(loc.id)}/photos/{pid}", headers=_auth(owner))
    assert resp.status_code == 409 and resp.json()["errors"][0]["reason"] == "PHOTO_UPLOADING"


async def test_delete_from_google(env):
    owner, loc = await _owned(env)
    pid = (await _upload(owner, loc.id, [_jpeg()])).json()["data"]["accepted"][0]["id"]
    url = f"{_base(loc.id)}/photos/{pid}/google"
    async with _client() as c:
        not_yet = await c.request("DELETE", url, json={"confirm": True}, headers=_auth(owner))
        name = await _publish_row(env.db, pid, loc)
        unconfirmed = await c.request("DELETE", url, json={"confirm": False}, headers=_auth(owner))
        done = await c.request("DELETE", url, json={"confirm": True}, headers=_auth(owner))
        repeat = await c.request("DELETE", url, json={"confirm": True}, headers=_auth(owner))
    assert not_yet.status_code == 409 and not_yet.json()["errors"][0]["reason"] == "NOT_ON_GOOGLE"
    assert unconfirmed.status_code == 422 and unconfirmed.json()["errors"][0]["reason"] == "CONFIRMATION_REQUIRED"
    assert done.status_code == 200 and done.json()["data"]["status"] == "REMOVED"
    assert done.json()["data"]["removal_source"] == "OWNER" and done.json()["data"]["has_local_copy"] is True
    assert repeat.status_code == 200
    assert env.google.media_call_log == [("delete_location_media", name)]  # exactly once
    _assert_no_internals(done, env)
    row = await _row(env.db, pid)
    assert row.google_media_name is None and row.google_content_expires_at is None


async def test_delete_from_google_404_counts_as_gone_and_errors_change_nothing(env):
    owner, loc = await _owned(env)
    a, b = (p["id"] for p in (await _upload(owner, loc.id, [_jpeg(), _jpeg()])).json()["data"]["accepted"])
    await _publish_row(env.db, a, loc, n=1)
    await _publish_row(env.db, b, loc, n=2)
    env.google.delete_location_media_queue = [GoogleResourceNotFoundError("gone"), GooglePermissionDeniedError("no")]
    async with _client() as c:
        gone = await c.request("DELETE", f"{_base(loc.id)}/photos/{a}/google", json={"confirm": True}, headers=_auth(owner))
        denied = await c.request("DELETE", f"{_base(loc.id)}/photos/{b}/google", json={"confirm": True}, headers=_auth(owner))
    assert gone.status_code == 200 and gone.json()["data"]["status"] == "REMOVED"
    assert denied.status_code == 502 and denied.json()["errors"][0]["reason"] == "GOOGLE_PERMISSION_DENIED"
    assert (await _row(env.db, b)).status == "PUBLISHED"


async def test_delete_from_google_after_the_reference_expired_is_refused(env):
    owner, loc = await _owned(env)
    pid = (await _upload(owner, loc.id, [_jpeg()])).json()["data"]["accepted"][0]["id"]
    row = await _row(env.db, pid)
    row.status = "PUBLISHED"  # on Google, but the 30-day reference was already cleared
    await env.db.commit()
    async with _client() as c:
        resp = await c.request("DELETE", f"{_base(loc.id)}/photos/{pid}/google", json={"confirm": True}, headers=_auth(owner))
    assert resp.status_code == 409 and resp.json()["errors"][0]["reason"] == "GOOGLE_REFERENCE_EXPIRED"
    assert env.google.media_call_log == []


# ======================================================================
# sync — a photo is REMOVED only on a per-item media.get 404
# ======================================================================
async def _sync(owner, loc):
    async with _client() as c:
        return await c.post(f"{_base(loc.id)}/photos/sync", headers=_auth(owner))


async def _two_published(env, *, ages=(timedelta(hours=1), timedelta(hours=1))):
    owner, loc = await _owned(env)
    ids = [p["id"] for p in (await _upload(owner, loc.id, [_jpeg(), _jpeg()])).json()["data"]["accepted"]]
    names = [
        await _publish_row(env.db, pid, loc, n=i + 1, published_ago=age) for i, (pid, age) in enumerate(zip(ids, ages))
    ]
    return owner, loc, ids, names


async def _states(env, ids):
    out = []
    for pid in ids:
        row = await _row(env.db, pid)
        out.append((row.status, row.google_media_name))
    return out


async def test_sync_removes_a_photo_only_after_google_confirms_404(env):
    owner, loc, (a, b), (name_a, name_b) = await _two_published(env)
    env.google.location_media_pages = [([{"name": name_a}, {"name": "other"}], "p2"), ([{"name": "x"}], None)]
    env.google.get_location_media_queue[name_b] = [GoogleResourceNotFoundError("404")]
    resp = await _sync(owner, loc)
    assert resp.status_code == 200
    assert resp.json()["data"] == {
        "checked": 2, "still_on_google": 1, "removed": 1, "not_checked": 0, "google_media_total": 3,
    }
    assert (await _row(env.db, a)).status == "PUBLISHED"
    row_b = await _row(env.db, b)
    assert row_b.status == "REMOVED" and row_b.removal_source == "SYNC" and row_b.google_media_name is None
    assert [m for m, _ in env.google.media_call_log] == ["list_location_media_page"] * 2 + ["get_location_media"]
    assert env.google.media_call_log[-1] == ("get_location_media", name_b)  # only the missing one is looked up


async def test_missing_from_the_list_but_present_on_lookup_stays_published(env):
    owner, loc, ids, names = await _two_published(env)
    env.google.location_media_pages = [([], None)]  # a stale/partial list: neither photo listed
    resp = await _sync(owner, loc)  # the fake's media.get answers 200 with the same name
    assert resp.status_code == 200 and resp.json()["data"]["removed"] == 0
    assert resp.json()["data"]["still_on_google"] == 2
    assert await _states(env, ids) == [("PUBLISHED", names[0]), ("PUBLISHED", names[1])]


async def test_a_recently_published_photo_is_never_judged(env):
    owner, loc, ids, names = await _two_published(env, ages=(timedelta(minutes=2), timedelta(hours=1)))
    env.google.location_media_pages = [([{"name": names[1]}], None)]
    env.google.get_location_media_queue[names[0]] = [GoogleResourceNotFoundError("404")]  # must not even be asked
    resp = await _sync(owner, loc)
    assert resp.status_code == 200
    assert resp.json()["data"]["not_checked"] == 1 and resp.json()["data"]["removed"] == 0
    assert await _states(env, ids) == [("PUBLISHED", names[0]), ("PUBLISHED", names[1])]
    assert ("get_location_media", names[0]) not in env.google.media_call_log


@pytest.mark.parametrize(
    "failure, reason",
    [
        (ExternalServiceException("Google API request failed: read timeout"), "GOOGLE_UNAVAILABLE"),
        (ExternalServiceException("Google API request failed (status=503)"), "GOOGLE_UNAVAILABLE"),
        (GooglePermissionDeniedError("403"), "GOOGLE_PERMISSION_DENIED"),
        (GoogleRateLimitedError("429"), "GOOGLE_RATE_LIMITED"),
        ({"name": "accounts/9/locations/9/media/someone-else"}, "GOOGLE_UNAVAILABLE"),  # a different item
        ({}, "GOOGLE_UNAVAILABLE"),  # malformed / empty item
    ],
)
async def test_an_inconclusive_lookup_aborts_with_nothing_changed(env, failure, reason):
    owner, loc, ids, names = await _two_published(env)
    env.google.location_media_pages = [([], None)]
    env.google.get_location_media_queue[names[0]] = [GoogleResourceNotFoundError("404")]  # confirmed first...
    env.google.get_location_media_queue[names[1]] = [failure]  # ...then the second lookup is inconclusive
    resp = await _sync(owner, loc)
    assert resp.status_code == 502 and resp.json()["errors"][0]["reason"] == reason
    # no partial update: the confirmed 404 of the FIRST photo is not applied either
    assert await _states(env, ids) == [("PUBLISHED", names[0]), ("PUBLISHED", names[1])]


async def test_an_auth_error_that_survives_the_refresh_aborts_with_nothing_changed(env):
    owner, loc, ids, names = await _two_published(env)
    env.google.location_media_pages = [([], None)]
    env.google.get_location_media_queue[names[0]] = [GoogleAuthExpiredError("401"), GoogleAuthExpiredError("401")]
    resp = await _sync(owner, loc)
    assert resp.status_code == 502 and resp.json()["errors"][0]["reason"] == "GOOGLE_AUTH_FAILED"
    assert await _states(env, ids) == [("PUBLISHED", names[0]), ("PUBLISHED", names[1])]


async def test_a_photo_published_while_the_sync_runs_is_not_falsely_removed(env, monkeypatch):
    """The candidates are read BEFORE Google is listed: a photo the worker publishes
    during the list call is not in the snapshot, so it is never judged against a list
    that could not contain it — even if its published_at is old enough to be checked."""
    owner, loc = await _owned(env)
    pid = (await _upload(owner, loc.id, [_jpeg()])).json()["data"]["accepted"][0]["id"]
    late_name = f"{loc.google_location_resource}/media/late"
    real_list = env.google.list_location_media_page

    async def list_while_worker_publishes(**kw):
        row = await _row(env.db, pid)  # the worker publishes between the snapshot and the list result
        row.status, row.google_media_name = "PUBLISHED", late_name
        row.published_at = utcnow() - timedelta(hours=1)
        await env.db.commit()
        return await real_list(**kw)

    monkeypatch.setattr(env.google, "list_location_media_page", list_while_worker_publishes)
    env.google.get_location_media_queue[late_name] = [GoogleResourceNotFoundError("404")]  # would wrongly remove it
    resp = await _sync(owner, loc)
    assert resp.status_code == 200 and resp.json()["data"]["checked"] == 0
    assert await _states(env, [pid]) == [("PUBLISHED", late_name)]
    assert ("get_location_media", late_name) not in env.google.media_call_log


async def test_a_photo_changed_between_lookup_and_apply_is_left_alone(env, monkeypatch):
    owner, loc, (a, b), (name_a, name_b) = await _two_published(env)
    env.google.location_media_pages = [([{"name": name_a}], None)]
    env.google.get_location_media_queue[name_b] = [GoogleResourceNotFoundError("404")]
    real_get = env.google.get_location_media

    async def get_then_owner_removes(**kw):
        try:
            return await real_get(**kw)
        finally:
            row = await _row(env.db, b)  # the owner removed it through Sendlo in the meantime
            row.status, row.google_media_name, row.removal_source = "REMOVED", None, "OWNER"
            await env.db.commit()

    monkeypatch.setattr(env.google, "get_location_media", get_then_owner_removes)
    resp = await _sync(owner, loc)
    assert resp.status_code == 200 and resp.json()["data"]["removed"] == 0
    assert (await _row(env.db, b)).removal_source == "OWNER"  # not overwritten by SYNC


async def test_a_name_outside_this_location_is_never_looked_up(env):
    owner, loc, (a, b), (name_a, _) = await _two_published(env)
    row = await _row(env.db, b)
    row.google_media_name = "accounts/9/locations/9/media/foreign"
    await env.db.commit()
    env.google.location_media_pages = [([{"name": name_a}], None)]
    resp = await _sync(owner, loc)
    assert resp.status_code == 200
    assert resp.json()["data"]["not_checked"] == 1 and resp.json()["data"]["removed"] == 0
    assert not any(m == "get_location_media" for m, _ in env.google.media_call_log)


async def test_an_incomplete_list_changes_nothing(env):
    owner, loc, ids, names = await _two_published(env)
    env.state.settings = settings_with(gmb_location_photos_enabled=True, gmb_location_photo_sync_max_pages=1)
    env.google.location_media_pages = [([], "more")]
    resp = await _sync(owner, loc)
    assert resp.status_code == 409 and resp.json()["errors"][0]["reason"] == "LIST_INCOMPLETE"
    assert await _states(env, ids) == [("PUBLISHED", names[0]), ("PUBLISHED", names[1])]
    assert not any(m == "get_location_media" for m, _ in env.google.media_call_log)


async def test_a_list_failure_changes_nothing(env):
    owner, loc, ids, names = await _two_published(env)
    env.google.location_media_pages = [ExternalServiceException("Google API request failed: timed out")]
    resp = await _sync(owner, loc)
    assert resp.status_code == 502 and resp.json()["errors"][0]["reason"] == "GOOGLE_UNAVAILABLE"
    assert await _states(env, ids) == [("PUBLISHED", names[0]), ("PUBLISHED", names[1])]


# ======================================================================
# local delete: an unconfirmed private-copy delete is reported, never hidden
# ======================================================================
async def test_local_delete_reports_and_logs_an_orphaned_private_copy(env, caplog):
    import logging

    owner, loc = await _owned(env)
    pid = (await _upload(owner, loc.id, [_jpeg()])).json()["data"]["accepted"][0]["id"]
    env.bucket.delete_is_noop = True  # the delete "succeeds" but the object stays
    with caplog.at_level(logging.WARNING):
        async with _client() as c:
            resp = await c.delete(f"{_base(loc.id)}/photos/{pid}", headers=_auth(owner))
    assert resp.status_code == 200 and resp.json()["data"] == {"private_copy_deleted": False}
    assert (await _row(env.db, pid)) is None  # the record is gone...
    orphan = [r for r in caplog.records if r.getMessage() == "gmb_photo.orphaned_private_copy"]
    assert len(orphan) == 1 and orphan[0].photo_id == pid and orphan[0].operation == "delete_local"
    assert len(env.bucket.objects) == 1  # ...the object is still there, and its key was never logged
    for key in env.bucket.objects:
        assert all(key not in str(vars(r)) for r in caplog.records)


async def test_local_delete_confirms_a_deleted_private_copy(env):
    owner, loc = await _owned(env)
    pid = (await _upload(owner, loc.id, [_jpeg()])).json()["data"]["accepted"][0]["id"]
    async with _client() as c:
        resp = await c.delete(f"{_base(loc.id)}/photos/{pid}", headers=_auth(owner))
    assert resp.json()["data"] == {"private_copy_deleted": True} and env.bucket.objects == {}


async def test_openapi_describes_upload_files_as_binary_so_swagger_shows_a_file_picker():
    schemas = app.openapi()["components"]["schemas"]
    body = next(s for s in schemas.values() if s.get("properties", {}).get("files") and "category" in s["properties"])
    assert body["properties"]["files"]["type"] == "array"
    assert body["properties"]["files"]["items"] == {"type": "string", "format": "binary"}
