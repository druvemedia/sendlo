"""GMB-12G-4: `GET /gmb/locations/{id}/logo` — the owner-only, authenticated
preview of the logo posts will use — and the additive `logo_processing_status`
on the business-context response. Same harness as `test_gmb_logo_api.py`: the
real app, real JWT auth, real routing; only the private bucket is in-memory."""

from __future__ import annotations

import io
import uuid

import pytest
from PIL import Image, ImageDraw

from app.core.config import get_settings
from app.repositories.business_context_repository import BusinessContextRepository
from tests.image_test_utils import make_logo
from tests.test_gmb_logo_api import _auth, _client, _get_context, _post, wired  # noqa: F401 - fixture
from tests.test_gmb_post_image_service import _location

pytestmark = pytest.mark.asyncio


def _ring_on_white() -> bytes:
    img = Image.new("RGB", (300, 300), (255, 255, 255))
    d = ImageDraw.Draw(img)
    d.ellipse((60, 60, 240, 240), fill=(20, 40, 160))
    d.ellipse((105, 105, 195, 195), fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue()


async def _preview(user, loc_id, *, auth=True):
    async with _client() as c:
        return await c.get(f"/api/v1/gmb/locations/{loc_id}/logo", headers=_auth(user) if auth else {})


async def test_owner_sees_the_processed_cutout_as_a_private_png(db_session, wired):
    owner, loc = await _location(db_session)
    await _post(owner, loc.id, _ring_on_white(), name="logo.jpg", ctype="image/jpeg")
    ctx = await BusinessContextRepository(db_session).get_by_location_id(loc.id)

    resp = await _preview(owner, loc.id)

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert resp.headers["cache-control"] == "private, no-store"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.content == wired.logos.objects[ctx.logo_cutout_object_key]  # the cutout is preferred
    assert Image.open(io.BytesIO(resp.content)).getpixel((2, 2))[3] == 0  # background removed
    for leaked in (ctx.logo_object_key, ctx.logo_cutout_object_key, "gmb-logos", "X-Amz", "http"):
        assert leaked.encode() not in resp.content and leaked not in str(resp.headers)


async def test_the_original_is_served_when_there_is_no_cutout(db_session, wired):
    owner, loc = await _location(db_session)
    await _post(owner, loc.id, make_logo(300, 150))  # a solid block: background kept, no cutout
    ctx = await BusinessContextRepository(db_session).get_by_location_id(loc.id)
    assert ctx.logo_cutout_object_key is None

    resp = await _preview(owner, loc.id)
    assert resp.status_code == 200 and resp.content == wired.logos.objects[ctx.logo_object_key]


async def test_a_missing_cutout_object_falls_back_to_the_original(db_session, wired):
    owner, loc = await _location(db_session)
    await _post(owner, loc.id, _ring_on_white(), name="logo.jpg", ctype="image/jpeg")
    ctx = await BusinessContextRepository(db_session).get_by_location_id(loc.id)
    del wired.logos.objects[ctx.logo_cutout_object_key]

    resp = await _preview(owner, loc.id)
    assert resp.status_code == 200 and resp.content == wired.logos.objects[ctx.logo_object_key]


async def test_no_logo_is_a_plain_404_envelope(db_session, wired):
    owner, loc = await _location(db_session)
    resp = await _preview(owner, loc.id)
    assert resp.status_code == 404 and resp.json()["success"] is False


async def test_another_users_location_is_404_and_serves_nothing(db_session, wired):
    owner, loc = await _location(db_session)
    await _post(owner, loc.id, make_logo())
    resp = await _preview(uuid.uuid4(), loc.id)
    assert resp.status_code == 404 and resp.headers["content-type"].startswith("application/json")
    assert not any(v in resp.content for v in wired.logos.objects.values())


async def test_unauthenticated_request_is_rejected(db_session, wired):
    owner, loc = await _location(db_session)
    await _post(owner, loc.id, make_logo())
    resp = await _preview(owner, loc.id, auth=False)
    assert resp.status_code == 401


async def test_corrupted_stored_bytes_are_never_served(db_session, wired):
    owner, loc = await _location(db_session)
    await _post(owner, loc.id, make_logo())
    ctx = await BusinessContextRepository(db_session).get_by_location_id(loc.id)
    wired.logos.objects[ctx.logo_object_key] = b"<svg onload=alert(1)>"
    assert (await _preview(owner, loc.id)).status_code == 404


async def test_the_route_only_ever_reads_this_locations_own_objects(db_session, wired):
    owner, loc = await _location(db_session)
    other_owner, other = await _location(db_session)
    await _post(other_owner, other.id, make_logo(color=(0, 0, 255, 255)))
    # the owner's location has no logo: they cannot reach the other location's object in any way
    assert (await _preview(owner, loc.id)).status_code == 404
    async with _client() as c:  # no key/path parameter exists to steer the read
        r = await c.get(f"/api/v1/gmb/locations/{loc.id}/logo?key={next(iter(wired.logos.objects))}",
                        headers=_auth(owner))
    assert r.status_code == 404


async def test_context_reports_a_safe_processing_status_and_nothing_internal(db_session, wired):
    owner, loc = await _location(db_session)
    await _post(owner, loc.id, _ring_on_white(), name="logo.jpg", ctype="image/jpeg")

    got = (await _get_context(owner, loc.id)).json()["data"]

    assert got["has_logo"] is True and got["logo_processing_status"] == "BACKGROUND_REMOVED"
    for hidden in ("logo_object_key", "logo_cutout_object_key", "logo_luminance", "logo_content_box",
                   "logo_processing_status_raw"):
        assert hidden not in got

    async with _client() as c:
        removed = (await c.delete(f"/api/v1/gmb/locations/{loc.id}/logo", headers=_auth(owner))).json()["data"]
    assert removed["has_logo"] is False and removed["logo_processing_status"] is None


async def test_a_legacy_unprocessed_logo_reports_null_status(db_session, wired):
    owner, loc = await _location(db_session)
    key = f"{loc.id}/{uuid.uuid4()}.png"
    wired.logos.objects[key] = make_logo()
    await BusinessContextRepository(db_session).set_logo_object_key(gmb_location_id=loc.id, key=key)
    await db_session.flush()

    got = (await _get_context(owner, loc.id)).json()["data"]
    assert got["has_logo"] is True and got["logo_processing_status"] is None
    resp = await _preview(owner, loc.id)
    assert resp.status_code == 200 and resp.content == wired.logos.objects[key]  # preview never processes


def test_the_logo_bucket_name_is_not_in_any_route_definition():
    from app.main import app

    paths = app.openapi()["paths"]
    assert "get" in paths["/api/v1/gmb/locations/{location_id}/logo"]
    assert not any(get_settings().minio_gmb_logos_bucket in p for p in paths)
