"""GMB-10D.2: HTTP contract for `POST/DELETE /gmb/locations/{id}/logo` and the
additive `has_logo` on the business-context response. Async `httpx` against the
real FastAPI app on the SAME event loop as the rollback `db_session` (real JWT
auth, real routing, real validation; only the storage bucket is in-memory and
the Redis rate limiter is bypassed)."""

from __future__ import annotations

import io
import json
import uuid

import httpx
import pytest
from PIL import Image

import app.api.deps as deps
import app.api.v1.business_context as context_router
from app.core.config import get_settings
from app.main import app
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.services.business_context_service import BusinessContextService
from app.services.gmb_logo_service import GmbLogoService
from app.services.image.image_storage import is_valid_logo_key
from sendlo_shared.security import create_access_token
from tests.image_test_utils import make_image, make_logo, make_store, settings_with
from tests.test_gmb_post_image_service import _location

pytestmark = pytest.mark.asyncio


def _auth(user_id: uuid.UUID) -> dict[str, str]:
    s = get_settings()
    token = create_access_token(
        subject=str(user_id), secret_key=s.jwt_secret_key, algorithm=s.jwt_algorithm,
        session_id=str(uuid.uuid4()), issuer=s.jwt_issuer, audience=s.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def wired(db_session):
    """Real app; logo/context services bound to the test session + in-memory buckets."""
    store, fake = make_store()
    logo = GmbLogoService(
        db=db_session, settings=get_settings(), location_repo=GmbLocationRepository(db_session),
        context_repo=BusinessContextRepository(db_session), store=store,
    )
    ctx = BusinessContextService(
        location_repo=GmbLocationRepository(db_session), context_repo=BusinessContextRepository(db_session)
    )
    app.dependency_overrides[deps.get_logo_service] = lambda: logo
    app.dependency_overrides[deps.get_business_context_service] = lambda: ctx
    app.dependency_overrides[context_router.logo_upload_rate_limit] = lambda: None
    yield fake
    for dep in (deps.get_logo_service, deps.get_business_context_service, context_router.logo_upload_rate_limit):
        app.dependency_overrides.pop(dep, None)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _files(data: bytes, name="logo.png", ctype="image/png"):
    return {"file": (name, data, ctype)}


async def _post(owner, loc_id, data, **kw):
    async with _client() as c:
        return await c.post(f"/api/v1/gmb/locations/{loc_id}/logo", files=_files(data, **kw), headers=_auth(owner))


async def _delete(owner, loc_id):
    async with _client() as c:
        return await c.delete(f"/api/v1/gmb/locations/{loc_id}/logo", headers=_auth(owner))


async def _get_context(owner, loc_id):
    async with _client() as c:
        return await c.get(f"/api/v1/gmb/locations/{loc_id}/context", headers=_auth(owner))


# ---------------------------------------------------------------- upload
async def test_owner_upload_returns_has_logo_true_and_never_the_key_or_any_storage_detail(db_session, wired):
    owner, loc = await _location(db_session)

    resp = await _post(owner, loc.id, make_logo(300, 150))

    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True and body["data"]["has_logo"] is True
    assert body["data"]["gmb_location_id"] == str(loc.id)
    raw = resp.text
    key = next(iter(wired.logos.objects))
    for leaked in (key, "logo_object_key", "gmb-logos", get_settings().minio_secret_key, "minio", "http://"):
        assert leaked not in raw


async def test_context_get_reports_has_logo_and_the_context_api_cannot_set_the_key(db_session, wired):
    owner, loc = await _location(db_session)
    assert (await _get_context(owner, loc.id)).json()["data"] is None  # unchanged: no context yet

    await _post(owner, loc.id, make_logo())
    got = (await _get_context(owner, loc.id)).json()["data"]
    assert got["has_logo"] is True and "logo_object_key" not in got

    async with _client() as c:  # the existing PUT still forbids unknown fields, so the key is not writable
        put = await c.put(
            f"/api/v1/gmb/locations/{loc.id}/context",
            json={"business_name": "Skyra", "logo_object_key": f"{uuid.uuid4()}/{uuid.uuid4()}.png"},
            headers=_auth(owner),
        )
        ok = await c.put(f"/api/v1/gmb/locations/{loc.id}/context", json={"business_name": "Skyra"}, headers=_auth(owner))
    assert put.status_code == 422
    assert ok.status_code == 200 and ok.json()["data"]["has_logo"] is True  # a normal PUT keeps the logo


async def test_upload_for_a_location_with_no_context_creates_it(db_session, wired):
    owner, loc = await _location(db_session)
    resp = await _post(owner, loc.id, make_logo())
    assert resp.status_code == 200 and resp.json()["data"]["language"] == "en"
    assert resp.json()["data"]["business_name"] is None


async def test_client_supplied_filename_never_influences_the_object_key(db_session, wired):
    owner, loc = await _location(db_session)

    resp = await _post(owner, loc.id, make_logo(), name="../../../etc/passwd/../../evil.png")

    assert resp.status_code == 200
    (key,) = list(wired.logos.objects)
    assert is_valid_logo_key(key) and key.startswith(f"{loc.id}/") and "evil" not in key and ".." not in key


async def test_stored_object_is_a_clean_normalised_png_not_the_uploaded_bytes(db_session, wired):
    owner, loc = await _location(db_session)
    exif = Image.Exif()
    exif[0x010F] = "SecretCameraMaker"
    buf = io.BytesIO()
    Image.new("RGB", (200, 100), (10, 200, 10)).save(buf, "JPEG", exif=exif)
    upload = buf.getvalue() + b"<script>alert(1)</script>"

    resp = await _post(owner, loc.id, upload, name="photo.jpg", ctype="image/jpeg")

    assert resp.status_code == 200
    (stored,) = wired.logos.objects.values()
    assert stored != upload and Image.open(io.BytesIO(stored)).format == "PNG"
    assert b"SecretCameraMaker" not in stored and b"<script" not in stored


# ---------------------------------------------------------------- rejection
async def test_missing_file_is_a_validation_error(db_session, wired):
    owner, loc = await _location(db_session)
    async with _client() as c:
        resp = await c.post(f"/api/v1/gmb/locations/{loc.id}/logo", headers=_auth(owner))
    assert resp.status_code == 422 and wired.logos.objects == {}


async def test_oversized_upload_is_rejected_while_streaming(db_session, wired, monkeypatch):
    monkeypatch.setattr(context_router, "settings", settings_with(gmb_logo_upload_max_bytes=100_000))
    owner, loc = await _location(db_session)

    resp = await _post(owner, loc.id, b"\x89PNG" + b"0" * 200_000)

    assert resp.status_code == 422 and "size limit" in resp.text
    assert wired.logos.objects == {}


@pytest.mark.parametrize(
    "data,name,ctype",
    [
        (b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', "logo.svg", "image/svg+xml"),
        (b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', "logo.png", "image/png"),  # lies
        (b"<html><body><script>x</script></body></html>", "logo.png", "image/png"),  # HTML masquerading
        (b"this is just text pretending to be a png", "logo.png", "image/png"),
        (make_image(64, 64, fmt="GIF"), "logo.gif", "image/gif"),
        (make_logo(300, 150)[:60], "logo.png", "image/png"),  # truncated
    ],
)
async def test_unsafe_or_malformed_uploads_are_rejected_by_content_not_by_name_or_type(db_session, wired, data, name, ctype):
    owner, loc = await _location(db_session)

    resp = await _post(owner, loc.id, data, name=name, ctype=ctype)

    assert resp.status_code == 422
    assert "<script" not in resp.text and wired.logos.objects == {}
    assert (await _get_context(owner, loc.id)).json()["data"] is None  # no partial state


# ---------------------------------------------------------------- authorisation / isolation
async def test_unauthenticated_requests_are_rejected(db_session, wired):
    owner, loc = await _location(db_session)
    async with _client() as c:
        up = await c.post(f"/api/v1/gmb/locations/{loc.id}/logo", files=_files(make_logo()))
        rm = await c.delete(f"/api/v1/gmb/locations/{loc.id}/logo")
    assert up.status_code in (401, 403) and rm.status_code in (401, 403)
    assert wired.logos.objects == {}


async def test_another_users_location_is_404_for_upload_and_delete_and_nothing_changes(db_session, wired):
    owner, loc = await _location(db_session)
    intruder = uuid.uuid4()
    assert (await _post(owner, loc.id, make_logo())).status_code == 200
    before = dict(wired.logos.objects)

    up = await _post(intruder, loc.id, make_logo(100, 100, color=(0, 0, 255, 255)))
    rm = await _delete(intruder, loc.id)

    assert up.status_code == 404 and rm.status_code == 404
    assert wired.logos.objects == before  # the owner's logo is intact
    assert (await _get_context(owner, loc.id)).json()["data"]["has_logo"] is True


# ---------------------------------------------------------------- delete
async def test_delete_clears_has_logo_removes_the_object_and_is_idempotent(db_session, wired):
    owner, loc = await _location(db_session)
    await _post(owner, loc.id, make_logo())

    first = await _delete(owner, loc.id)
    second = await _delete(owner, loc.id)

    assert first.status_code == second.status_code == 200
    assert first.json()["data"]["has_logo"] is False and second.json()["data"]["has_logo"] is False
    assert wired.logos.objects == {}
    assert (await _get_context(owner, loc.id)).json()["data"]["has_logo"] is False


async def test_delete_on_a_location_with_no_context_is_a_safe_noop(db_session, wired):
    owner, loc = await _location(db_session)
    resp = await _delete(owner, loc.id)
    assert resp.status_code == 200 and resp.json()["data"] is None
    assert (await _get_context(owner, loc.id)).json()["data"] is None  # nothing was created


async def test_existing_context_response_shape_is_only_extended_never_changed(db_session, wired):
    owner, loc = await _location(db_session)
    await BusinessContextRepository(db_session).upsert(gmb_location_id=loc.id, admin_id=None, business_name="Skyra")

    data = (await _get_context(owner, loc.id)).json()["data"]

    assert set(data) == {
        "gmb_location_id", "business_name", "category", "description", "brand_tone", "language",
        "brand_instructions", "forbidden_topics", "preferred_phrases", "sign_off", "escalation_contact",
        "created_by_admin_id", "updated_at", "has_logo",
        "time_zone",  # GMB-10F: one additive, nullable field; no existing field changed or removed
        "logo_processing_status",  # GMB-12G-4: one additive, nullable, read-only field
    }
