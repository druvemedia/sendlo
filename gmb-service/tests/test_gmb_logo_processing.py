"""GMB-12G-2: deterministic local logo analysis + background keying, the derived
cutout asset, its metadata, the upload/replace/remove lifecycle and lazy
derivation of logos stored before 12G-2.

Pillow fixtures + an in-memory private logo bucket only: no AI, no provider, no
network, no real storage.
"""

from __future__ import annotations

import asyncio
import io
import socket
import uuid

import pytest
import pytest_asyncio
from PIL import Image, ImageDraw
from sqlalchemy import select

from app.core.redis import redis_client
from app.db.session import database
from app.models.business_context import GmbBusinessContext
from app.repositories.business_context_repository import BusinessContextRepository
from app.schemas.business_context import BusinessContextResponse
from app.services.gmb_logo_service import ensure_logo_derived
from app.services.image import logo_processing
from app.services.image.image_storage import (
    is_valid_logo_cutout_key,
    is_valid_logo_key,
    logo_cutout_key_for,
)
from app.services.image.logo_normalizer import normalize_logo
from app.services.image.logo_processing import (
    STATUS_BACKGROUND_KEPT,
    STATUS_BACKGROUND_REMOVED,
    STATUS_FAILED,
    STATUS_TRANSPARENT_ORIGINAL,
    process_logo,
)
from tests.conftest import safe_close_redis_client
from tests.image_test_utils import StubImageGenerator, make_image, make_store, settings_with
from tests.series_test_utils import SeededLocation, cleanup as cleanup_locations, seed_location
from tests.test_gmb_logo_service import _service
from tests.test_gmb_post_image_service import _build, _gen, _location

pytestmark = pytest.mark.asyncio

_SETTINGS = settings_with()


# ---------------------------------------------------------------- fixtures
def _encode(img: Image.Image, fmt: str = "PNG", **kw) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format=fmt, **kw)
    return buf.getvalue()


def _normalized(raw: bytes) -> bytes:
    s = _SETTINGS
    return normalize_logo(raw, max_input_dimension=s.gmb_logo_max_input_dimension,
                          max_dimension=s.gmb_logo_max_dimension, min_dimension=s.gmb_logo_min_dimension,
                          max_output_bytes=s.gmb_post_image_logo_max_bytes).data


def transparent_white_logo() -> bytes:
    """Skyra-like: small RGBA, mostly transparent canvas, white content."""
    img = Image.new("RGBA", (233, 164), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rectangle((10, 40, 220, 70), fill=(255, 255, 255, 255))
    d.rectangle((40, 90, 190, 130), fill=(235, 235, 235, 255))
    return _encode(img)


def ring_on_white(bg=(255, 255, 255), size=(300, 300)) -> Image.Image:
    """A dark ring whose INTERIOR is the same colour as the background."""
    img = Image.new("RGB", size, bg)
    d = ImageDraw.Draw(img)
    w, h = size
    d.ellipse((w * 0.2, h * 0.2, w * 0.8, h * 0.8), fill=(20, 40, 160))
    d.ellipse((w * 0.35, h * 0.35, w * 0.65, h * 0.65), fill=bg)
    return img


def gradient(size=(400, 200)) -> Image.Image:
    img = Image.new("RGB", size)
    px = img.load()
    for x in range(size[0]):
        for y in range(size[1]):
            px[x, y] = (x * 255 // size[0], 90, 255 - x * 255 // size[0])
    ImageDraw.Draw(img).rectangle((150, 70, 250, 130), fill=(255, 255, 255))
    return img


def photo_like(size=(300, 200)) -> Image.Image:
    return Image.effect_noise(size, 80).convert("RGB")


def _rgba(png: bytes) -> Image.Image:
    return Image.open(io.BytesIO(png)).convert("RGBA")


# ======================================================================
# TRANSPARENCY
# ======================================================================
def test_transparent_logo_is_kept_exactly_and_never_keyed():
    raw = _normalized(transparent_white_logo())
    r = process_logo(raw)
    assert r.status == STATUS_TRANSPARENT_ORIGINAL
    original, derived = _rgba(raw), _rgba(r.derived_png)
    assert derived.size == original.size
    assert list(derived.getdata()) == list(original.getdata())  # pixel-identical, alpha preserved
    assert r.luminance > 240  # the white CONTENT is bright; the transparent canvas is ignored
    assert r.box.as_dict() == {"left": 10, "top": 40, "right": 221, "bottom": 131, "width": 211, "height": 91,
                               "canvas_width": 233, "canvas_height": 164}


def test_fully_transparent_logo_has_no_content_and_fails():
    assert process_logo(_encode(Image.new("RGBA", (64, 64), (0, 0, 0, 0)))).status == STATUS_FAILED


# ======================================================================
# KEYING
# ======================================================================
@pytest.mark.parametrize("fmt,bg", [("JPEG", (255, 255, 255)), ("JPEG", (246, 247, 244)), ("WEBP", (255, 255, 255)),
                                    ("PNG", (255, 255, 255))])
def test_solid_background_is_removed_from_the_edges_only(fmt, bg):
    raw = _normalized(_encode(ring_on_white(bg), fmt, **({"quality": 90} if fmt != "PNG" else {})))
    r = process_logo(raw)
    assert r.status == STATUS_BACKGROUND_REMOVED
    out = _rgba(r.derived_png)
    w, h = out.size
    assert out.getpixel((2, 2))[3] == 0 and out.getpixel((w - 3, h - 3))[3] == 0  # outer background gone
    assert out.getpixel((w // 2, h // 2))[3] == 255  # same-colour INTERIOR survives (not edge-connected)
    assert out.getpixel((int(w * 0.27), h // 2))[3] == 255  # the ring itself
    assert out.size == _rgba(raw).size  # same canvas: no trim, no rescale


def test_a_colour_is_never_replaced_globally():
    img = ring_on_white()
    ImageDraw.Draw(img).rectangle((5, 5, 60, 30), fill=(20, 40, 160))  # a blue mark touching nothing
    out = _rgba(process_logo(_normalized(_encode(img))).derived_png)
    centre = out.getpixel((150, 150))
    assert centre[:3] == (255, 255, 255) and centre[3] == 255  # white inside the ring is kept, not erased


@pytest.mark.parametrize("img", [gradient(), photo_like()], ids=["gradient", "photo"])
def test_non_uniform_backgrounds_are_kept(img):
    r = process_logo(_normalized(_encode(img)))
    assert (r.status, r.derived_png) == (STATUS_BACKGROUND_KEPT, None)
    assert r.box.as_dict()["width"] == r.box.canvas_width  # the whole opaque logo is the content


def test_a_solid_block_logo_is_kept_not_erased():
    r = process_logo(_normalized(_encode(Image.new("RGB", (300, 150), (220, 0, 0)))))
    assert (r.status, r.derived_png) == (STATUS_BACKGROUND_KEPT, None)


def test_a_white_logo_on_white_keeps_its_disconnected_white_parts():
    img = Image.new("RGB", (200, 200), (255, 255, 255))
    d = ImageDraw.Draw(img)
    d.rectangle((40, 40, 160, 160), fill=(0, 0, 0))
    d.rectangle((80, 80, 120, 120), fill=(255, 255, 255))  # white "letter counter"
    out = _rgba(process_logo(_normalized(_encode(img))).derived_png)
    assert out.getpixel((100, 100)) == (255, 255, 255, 255) and out.getpixel((10, 10))[3] == 0


# ======================================================================
# BOUNDS — the normaliser bounds; processing never rescales
# ======================================================================
@pytest.mark.parametrize("size", [(2048, 256), (256, 1024), (16, 16)], ids=["wide-8to1", "tall-1to4", "tiny"])
def test_extreme_shapes_stay_bounded_and_are_never_upscaled(size):
    img = Image.new("RGB", size, (255, 255, 255))
    w, h = size
    ImageDraw.Draw(img).rectangle((w // 4, h // 4, 3 * w // 4, 3 * h // 4), fill=(10, 10, 10))
    raw = _normalized(_encode(img))
    normalized = _rgba(raw).size
    assert max(normalized) <= _SETTINGS.gmb_logo_max_dimension
    assert normalized[0] <= w and normalized[1] <= h  # never upscaled
    r = process_logo(raw)
    if r.derived_png is not None:
        assert _rgba(r.derived_png).size == normalized
    box = r.box.as_dict()
    assert (box["canvas_width"], box["canvas_height"]) == normalized
    assert 0 <= box["left"] < box["right"] <= normalized[0] and 0 <= box["top"] < box["bottom"] <= normalized[1]


# ======================================================================
# FAILURE
# ======================================================================
@pytest.mark.parametrize("data", [b"", None, b"not an image at all"])
def test_undecodable_input_is_failed_never_raised(data):
    r = process_logo(data)
    assert (r.status, r.derived_png, r.luminance, r.box) == (STATUS_FAILED, None, None, None)


def test_an_internal_error_falls_back_to_failed(monkeypatch):
    def boom(_img):
        raise RuntimeError("bug")

    monkeypatch.setattr(logo_processing, "_key_background", boom)
    assert process_logo(_normalized(_encode(ring_on_white()))).status == STATUS_FAILED


def test_processing_needs_no_network(monkeypatch):
    def no_network(*a, **kw):
        raise AssertionError("network used")

    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    assert process_logo(_normalized(_encode(ring_on_white()))).status == STATUS_BACKGROUND_REMOVED


def test_keying_is_deterministic():
    raw = _normalized(_encode(ring_on_white(), "JPEG", quality=85))
    assert process_logo(raw) == process_logo(raw)


# ======================================================================
# STORAGE KEYS
# ======================================================================
def test_cutout_key_is_derived_from_the_original_and_confined_to_its_shape():
    original = f"{uuid.uuid4()}/{uuid.uuid4()}.png"
    cutout = logo_cutout_key_for(original)
    assert cutout == original[:-4] + ".cutout.png" and is_valid_logo_cutout_key(cutout)
    assert not is_valid_logo_key(cutout) and not is_valid_logo_cutout_key(original)
    with pytest.raises(ValueError):
        logo_cutout_key_for("thumbnails/x.png")
    for bad in (f"../{cutout}", cutout.replace(".cutout.png", ".cutout.jpg"), f"thumbnails/{cutout}"):
        assert not is_valid_logo_cutout_key(bad)


async def test_cutout_reads_writes_deletes_use_the_private_bucket_only():
    store, fake = make_store()
    cutout = logo_cutout_key_for(f"{uuid.uuid4()}/{uuid.uuid4()}.png")
    await store.upload_logo(key=cutout, data=b"x")
    assert cutout in fake.logos.objects and cutout not in fake.objects
    assert await store.download_logo(key=cutout, max_bytes=10) == b"x"
    await store.delete_logo(key=cutout)
    assert fake.logos.deleted == [cutout]


# ======================================================================
# UPLOAD / REPLACE / REMOVE LIFECYCLE
# ======================================================================
async def _ctx(db, loc) -> GmbBusinessContext:
    return await BusinessContextRepository(db).get_by_location_id(loc.id)


async def test_upload_stores_original_and_cutout_and_persists_metadata(db_session):
    owner, loc = await _location(db_session)
    svc, _, fake = _service(db_session)

    ctx = await svc.upload(user_id=owner, location_id=loc.id, raw=_encode(ring_on_white(), "JPEG", quality=90))

    assert is_valid_logo_key(ctx.logo_object_key)
    assert ctx.logo_cutout_object_key == logo_cutout_key_for(ctx.logo_object_key)
    assert ctx.logo_processing_status == STATUS_BACKGROUND_REMOVED
    assert 0 <= ctx.logo_luminance <= 255
    assert set(ctx.logo_content_box) == {"left", "top", "right", "bottom", "width", "height",
                                         "canvas_width", "canvas_height"}
    assert set(fake.logos.objects) == {ctx.logo_object_key, ctx.logo_cutout_object_key}
    assert fake.objects == {}  # nothing in the PUBLIC bucket
    assert _rgba(fake.logos.objects[ctx.logo_cutout_object_key]).getpixel((1, 1))[3] == 0
    assert Image.open(io.BytesIO(fake.logos.objects[ctx.logo_object_key])).mode == "RGB"  # original untouched
    persisted = await _ctx(db_session, loc)
    assert persisted.logo_processing_status == STATUS_BACKGROUND_REMOVED


async def test_transparent_upload_is_marked_and_kept_upload_has_no_cutout(db_session):
    owner, loc = await _location(db_session)
    svc, _, fake = _service(db_session)
    ctx = await svc.upload(user_id=owner, location_id=loc.id, raw=transparent_white_logo())
    assert ctx.logo_processing_status == STATUS_TRANSPARENT_ORIGINAL and ctx.logo_luminance > 240

    ctx = await svc.upload(user_id=owner, location_id=loc.id, raw=_encode(gradient()))
    assert (ctx.logo_processing_status, ctx.logo_cutout_object_key) == (STATUS_BACKGROUND_KEPT, None)
    assert set(fake.logos.objects) == {ctx.logo_object_key}  # previous original AND cutout removed


async def test_replacement_deletes_the_old_pair_only_after_commit(db_session):
    owner, loc = await _location(db_session)
    svc, _, fake = _service(db_session)
    first = await svc.upload(user_id=owner, location_id=loc.id, raw=_encode(ring_on_white()))
    old_pair = {first.logo_object_key, first.logo_cutout_object_key}
    seen = {}
    real_commit = db_session.commit

    async def spy_commit():
        seen["old_pair_still_stored"] = old_pair <= set(fake.logos.objects)
        return await real_commit()

    db_session.commit = spy_commit
    second = await svc.upload(user_id=owner, location_id=loc.id, raw=_encode(ring_on_white((250, 250, 250))))
    db_session.commit = real_commit

    assert seen == {"old_pair_still_stored": True}
    new_pair = {second.logo_object_key, second.logo_cutout_object_key}
    assert new_pair.isdisjoint(old_pair) and set(fake.logos.objects) == new_pair
    assert set(fake.logos.deleted) == old_pair


async def test_failed_commit_keeps_the_old_pair_and_cleans_up_the_new_one(db_session):
    owner, loc = await _location(db_session)
    svc, _, fake = _service(db_session)
    first = await svc.upload(user_id=owner, location_id=loc.id, raw=_encode(ring_on_white()))
    old_pair = {first.logo_object_key, first.logo_cutout_object_key}
    real_commit = db_session.commit

    async def failing_commit():
        raise RuntimeError("db went away")

    db_session.commit = failing_commit
    with pytest.raises(RuntimeError):
        await svc.upload(user_id=owner, location_id=loc.id, raw=_encode(ring_on_white()))
    db_session.commit = real_commit

    assert set(fake.logos.objects) == old_pair  # new original + new cutout not leaked


async def test_remove_clears_every_derived_field_and_both_objects(db_session):
    owner, loc = await _location(db_session)
    svc, _, fake = _service(db_session)
    first = await svc.upload(user_id=owner, location_id=loc.id, raw=_encode(ring_on_white()))
    pair = {first.logo_object_key, first.logo_cutout_object_key}
    fake.objects["thumbnails/existing.jpg"] = b"historic thumbnail"

    ctx = await svc.remove(user_id=owner, location_id=loc.id)

    assert (ctx.logo_object_key, ctx.logo_cutout_object_key, ctx.logo_processing_status, ctx.logo_luminance,
            ctx.logo_content_box) == (None, None, None, None, None)
    assert fake.logos.objects == {} and set(fake.logos.deleted) == pair
    assert fake.objects == {"thumbnails/existing.jpg": b"historic thumbnail"}  # historical thumbnails untouched


async def test_cutout_storage_failure_still_stores_the_logo_and_defers_processing(db_session):
    owner, loc = await _location(db_session)
    svc, store, fake = _service(db_session)
    real = store.upload_logo

    async def fail_cutouts(*, key, data):
        if key.endswith(".cutout.png"):
            raise RuntimeError("minio hiccup")
        await real(key=key, data=data)

    store.upload_logo = fail_cutouts
    ctx = await svc.upload(user_id=owner, location_id=loc.id, raw=_encode(ring_on_white()))

    assert is_valid_logo_key(ctx.logo_object_key) and ctx.logo_cutout_object_key is None
    assert ctx.logo_processing_status is None  # derived again lazily on first image use
    assert set(fake.logos.objects) == {ctx.logo_object_key}


async def test_processing_error_still_stores_a_usable_logo_marked_failed(db_session, monkeypatch):
    owner, loc = await _location(db_session)
    svc, _, fake = _service(db_session)
    monkeypatch.setattr("app.services.gmb_logo_service.process_logo",
                        lambda _png: logo_processing._failed())
    ctx = await svc.upload(user_id=owner, location_id=loc.id, raw=_encode(ring_on_white()))
    assert (ctx.logo_processing_status, ctx.logo_cutout_object_key) == (STATUS_FAILED, None)
    assert set(fake.logos.objects) == {ctx.logo_object_key}


async def test_public_contract_is_unchanged(db_session):
    owner, loc = await _location(db_session)
    svc, *_ = _service(db_session)
    ctx = await svc.upload(user_id=owner, location_id=loc.id, raw=_encode(ring_on_white()))
    data = BusinessContextResponse.model_validate(ctx).model_dump(mode="json")
    assert data["has_logo"] is True
    # GMB-12G-4 exposes ONLY the semantic status; keys and analysis stay internal
    assert data["logo_processing_status"] == "BACKGROUND_REMOVED"
    for hidden in ("logo_object_key", "logo_cutout_object_key", "logo_luminance", "logo_content_box"):
        assert hidden not in data


# ======================================================================
# IMAGE GENERATION: cutout preferred, lazy derivation, fallbacks
# ======================================================================
async def _legacy_logo(db, loc, fake, raw: bytes) -> str:
    """A logo stored BEFORE 12G-2: original only, no processing metadata."""
    key = f"{loc.id}/{uuid.uuid4()}.png"
    fake.logos.objects[key] = _normalized(raw)
    await BusinessContextRepository(db).set_logo_object_key(gmb_location_id=loc.id, key=key)
    await db.flush()
    return key


async def test_existing_logo_is_derived_once_on_first_image_use_and_reused_after(db_session):
    owner, loc = await _location(db_session)
    settings = settings_with(gmb_post_image_mode="remote")
    store, fake = make_store(settings)
    key = await _legacy_logo(db_session, loc, fake, _encode(ring_on_white()))
    svc, *_ = _build(db_session, image_gen=StubImageGenerator(data=make_image()), store=(store, fake))
    reads: list[str] = []
    real_download = fake.logos.download

    async def counting(**kw):
        reads.append(kw["key"])
        return await real_download(**kw)

    fake.logos.download = counting

    row = await _gen(svc, owner, loc)
    ctx = await _ctx(db_session, loc)
    assert ctx.logo_processing_status == STATUS_BACKGROUND_REMOVED
    assert ctx.logo_cutout_object_key == logo_cutout_key_for(key) and row.image_logo_applied is True
    assert reads == [key]  # processed once; the derived bytes were reused, not re-downloaded
    uploads_after_first = fake.logos.uploads

    await _gen(svc, owner, loc)
    assert fake.logos.uploads == uploads_after_first  # no second derivation
    assert reads == [key, ctx.logo_cutout_object_key]  # second use reads only the cached cutout


async def test_cutout_is_what_reaches_the_thumbnail(db_session):
    owner, loc = await _location(db_session)
    settings = settings_with(gmb_post_image_mode="remote")
    store, fake = make_store(settings)
    logo_svc, *_ = _service(db_session, (store, fake))
    ctx = await logo_svc.upload(user_id=owner, location_id=loc.id, raw=_encode(ring_on_white()))
    composed = []
    from app.services import gmb_post_image_service as mod

    real_compose = mod.compose_thumbnail

    def spy(source, *, logo, **kw):
        composed.append(logo)
        return real_compose(source, logo=logo, **kw)

    svc, *_ = _build(db_session, image_gen=StubImageGenerator(data=make_image()), store=(store, fake))
    mod.compose_thumbnail = spy
    try:
        await _gen(svc, owner, loc)
    finally:
        mod.compose_thumbnail = real_compose
    [used] = composed
    assert used.data == fake.logos.objects[ctx.logo_cutout_object_key]
    # GMB-12G-3: the 12G-2 metadata for the cutout travels with it (no re-analysis)
    assert (used.luminance, used.content_box) == (ctx.logo_luminance, ctx.logo_content_box)


async def test_missing_cutout_falls_back_to_the_original_then_to_no_logo(db_session):
    owner, loc = await _location(db_session)
    settings = settings_with(gmb_post_image_mode="remote")
    store, fake = make_store(settings)
    logo_svc, *_ = _service(db_session, (store, fake))
    ctx = await logo_svc.upload(user_id=owner, location_id=loc.id, raw=_encode(ring_on_white()))
    svc, *_ = _build(db_session, image_gen=StubImageGenerator(data=make_image()), store=(store, fake))

    del fake.logos.objects[ctx.logo_cutout_object_key]
    row = await _gen(svc, owner, loc)
    assert row.image_status == "SUCCEEDED" and row.image_logo_applied is True  # the original was used

    fake.logos.objects.clear()
    row2 = await _gen(svc, owner, loc)
    assert row2.image_status == "SUCCEEDED" and row2.image_logo_applied is False


async def test_an_undecodable_legacy_logo_is_marked_failed_and_never_fails_the_image(db_session):
    owner, loc = await _location(db_session)
    settings = settings_with(gmb_post_image_mode="remote")
    store, fake = make_store(settings)
    key = await _legacy_logo(db_session, loc, fake, _encode(ring_on_white()))
    fake.logos.objects[key] = b"corrupted after upload"
    svc, *_ = _build(db_session, image_gen=StubImageGenerator(data=make_image()), store=(store, fake))

    row = await _gen(svc, owner, loc)

    assert row.image_status == "SUCCEEDED" and row.image_logo_applied is False
    assert (await _ctx(db_session, loc)).logo_processing_status == STATUS_FAILED
    uploads = fake.logos.uploads
    await _gen(svc, owner, loc)
    assert fake.logos.uploads == uploads  # FAILED is cached: never re-processed per image


async def test_lazy_derivation_storage_error_never_fails_the_image_and_is_retried(db_session):
    owner, loc = await _location(db_session)
    settings = settings_with(gmb_post_image_mode="remote")
    store, fake = make_store(settings)
    await _legacy_logo(db_session, loc, fake, _encode(ring_on_white()))
    real = store.upload_logo

    async def down(*, key, data):
        raise RuntimeError("minio down")

    store.upload_logo = down
    svc, *_ = _build(db_session, image_gen=StubImageGenerator(data=make_image()), store=(store, fake))
    row = await _gen(svc, owner, loc)
    assert row.image_status == "SUCCEEDED" and row.image_logo_applied is True  # the original still used
    assert (await _ctx(db_session, loc)).logo_processing_status is None  # not cached: retried next time

    store.upload_logo = real
    await _gen(svc, owner, loc)
    assert (await _ctx(db_session, loc)).logo_processing_status == STATUS_BACKGROUND_REMOVED


async def test_no_logo_means_no_processing(db_session):
    owner, loc = await _location(db_session)
    settings = settings_with(gmb_post_image_mode="remote")
    store, fake = make_store(settings)
    svc, *_ = _build(db_session, image_gen=StubImageGenerator(data=make_image()), store=(store, fake))
    row = await _gen(svc, owner, loc)
    assert row.image_logo_applied is False and fake.logos.uploads == 0


# ======================================================================
# CONCURRENCY (real committed Postgres, two sessions)
# ======================================================================
@pytest_asyncio.fixture
async def created():
    rows: list[SeededLocation] = []
    yield rows
    async with database.session_scope() as session:
        await cleanup_locations(session, *rows)
    await database.dispose()
    await safe_close_redis_client(redis_client)


async def test_concurrent_first_uses_derive_the_logo_once(created):
    store, fake = make_store()
    async with database.session_scope() as session:
        loc = await seed_location(session)
        key = f"{loc.location_id}/{uuid.uuid4()}.png"
        fake.logos.objects[key] = _normalized(_encode(ring_on_white()))
        await BusinessContextRepository(session).set_logo_object_key(gmb_location_id=loc.location_id, key=key)
    created.append(loc)
    real_download = fake.logos.download

    async def slow_download(**kw):
        await asyncio.sleep(0.2)  # keep the first derivation in flight while the second arrives
        return await real_download(**kw)

    fake.logos.download = slow_download

    async def first_use():
        async with database.session_scope() as session:
            ctx = await BusinessContextRepository(session).get_by_location_id(loc.location_id)
            ctx, _ = await ensure_logo_derived(db=session, store=store, settings=_SETTINGS, context=ctx)
            return ctx.logo_processing_status

    statuses = await asyncio.gather(first_use(), first_use())

    assert statuses == [STATUS_BACKGROUND_REMOVED, STATUS_BACKGROUND_REMOVED]
    cutouts = [k for k in fake.logos.objects if k.endswith(".cutout.png")]
    assert cutouts == [logo_cutout_key_for(key)] and fake.logos.uploads == 1  # derived exactly once
    async with database.session_scope() as session:
        row = await session.scalar(select(GmbBusinessContext).where(
            GmbBusinessContext.gmb_location_id == loc.location_id))
        assert row.logo_cutout_object_key == logo_cutout_key_for(key)
