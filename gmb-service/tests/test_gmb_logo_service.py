"""GMB-10D.2: `GmbLogoService` (owner logo upload/remove) against the real
migrated schema (rollback `db_session`) with an in-memory private logo bucket.
Also proves the uploaded logo reaches the existing 10D compositor and that the
raw logo never touches the public thumbnail bucket."""

from __future__ import annotations

import io
import uuid

import pytest
from PIL import Image
from sqlalchemy import select

from app.core.config import get_settings
from app.models.business_context import GmbBusinessContext
from app.models.enums import GmbPostType
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.schemas.business_context import BusinessContextResponse
from app.services.gmb_logo_service import GmbLogoService
from app.services.gmb_post_generation_service import GmbPostGenerationService
from app.services.gmb_post_image_service import GmbPostImageService
from app.services.image.image_storage import is_valid_logo_key
from app.services.location_service import LocationService
from sendlo_shared.exceptions import ExternalServiceException, NotFoundException, ValidationException
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.image_test_utils import FakeRedis, StubImageGenerator, make_image, make_logo, make_store, settings_with
from tests.test_gmb_post_image_service import _build, _gen, _haircut_client, _location
from tests.test_location_service import _connected_account, _make_location_service

pytestmark = pytest.mark.asyncio


def _service(db, store=None):
    settings = get_settings()
    store, fake = store or make_store(settings)
    svc = GmbLogoService(
        db=db, settings=settings, location_repo=GmbLocationRepository(db),
        context_repo=BusinessContextRepository(db), store=store,
    )
    return svc, store, fake


async def _context(db, location_id):
    return await BusinessContextRepository(db).get_by_location_id(location_id)


async def _upload(svc, owner, loc, raw=None):
    return await svc.upload(user_id=owner, location_id=loc.id, raw=raw or make_logo(300, 150))


# ---------------------------------------------------------------- upload
async def test_owner_upload_stores_a_normalised_png_privately_and_sets_the_reference(db_session):
    owner, loc = await _location(db_session)
    svc, _, fake = _service(db_session)

    ctx = await _upload(svc, owner, loc)

    key = ctx.logo_object_key
    assert is_valid_logo_key(key) and key.startswith(f"{loc.id}/") and key.endswith(".png")
    stored = fake.logos.objects[key]
    assert Image.open(io.BytesIO(stored)).format == "PNG"
    assert fake.logos.content_types[key] == "image/png"
    assert key not in fake.objects and fake.objects == {}  # nothing in the PUBLIC bucket
    assert (await _context(db_session, loc.id)).logo_object_key == key


async def test_upload_creates_the_context_when_missing_and_leaves_other_fields_empty(db_session):
    owner, loc = await _location(db_session)
    assert await _context(db_session, loc.id) is None
    svc, *_ = _service(db_session)

    ctx = await _upload(svc, owner, loc)

    assert ctx.gmb_location_id == loc.id and ctx.business_name is None and ctx.language == "en"
    assert ctx.created_by_admin_id is None


async def test_upload_leaves_an_existing_contexts_other_fields_untouched(db_session):
    owner, loc = await _location(db_session)
    admin = uuid.uuid4()
    await BusinessContextRepository(db_session).upsert(
        gmb_location_id=loc.id, admin_id=admin, business_name="Skyra", category="Hair Salon",
        description="d", brand_tone="warm", sign_off="- Team",
    )
    svc, *_ = _service(db_session)

    ctx = await _upload(svc, owner, loc)

    assert (ctx.business_name, ctx.category, ctx.description, ctx.brand_tone, ctx.sign_off) == (
        "Skyra", "Hair Salon", "d", "warm", "- Team")
    assert ctx.created_by_admin_id == admin and ctx.logo_object_key


async def test_another_users_location_is_not_found_and_nothing_is_stored(db_session):
    owner, loc = await _location(db_session)
    svc, _, fake = _service(db_session)

    with pytest.raises(NotFoundException):
        await svc.upload(user_id=uuid.uuid4(), location_id=loc.id, raw=make_logo())
    with pytest.raises(NotFoundException):
        await svc.upload(user_id=owner, location_id=uuid.uuid4(), raw=make_logo())
    with pytest.raises(NotFoundException):
        await svc.remove(user_id=uuid.uuid4(), location_id=loc.id)

    assert fake.logos.objects == {} and await _context(db_session, loc.id) is None


@pytest.mark.parametrize(
    "raw",
    [b'<svg xmlns="http://www.w3.org/2000/svg"><script>1</script></svg>', b"<html><script>x</script></html>",
     b"garbage bytes", b"", make_image(64, 64, fmt="GIF")],
)
async def test_invalid_uploads_are_rejected_without_side_effects(db_session, raw):
    owner, loc = await _location(db_session)
    svc, _, fake = _service(db_session)

    with pytest.raises(ValidationException) as e:
        await svc.upload(user_id=owner, location_id=loc.id, raw=raw)

    assert "<script" not in str(e.value) and "svg" not in str(e.value).lower()  # never echoes content
    assert fake.logos.objects == {} and await _context(db_session, loc.id) is None


async def test_storage_failure_is_a_clean_error_with_no_db_change_or_credential_leak(db_session):
    owner, loc = await _location(db_session)
    svc, _, fake = _service(db_session)
    fake.logos.fail_upload = True

    with pytest.raises(ExternalServiceException) as e:
        await _upload(svc, owner, loc)

    assert "secret-credential" not in str(e.value) and "minio" not in str(e.value).lower()
    assert await _context(db_session, loc.id) is None


# ---------------------------------------------------------------- replacement semantics
async def test_replacement_creates_a_new_object_and_deletes_the_old_one_only_after_commit(db_session):
    owner, loc = await _location(db_session)
    svc, _, fake = _service(db_session)
    first = (await _upload(svc, owner, loc)).logo_object_key
    seen_at_commit = {}
    real_commit = db_session.commit

    async def spy_commit():
        seen_at_commit["old_still_stored"] = first in fake.logos.objects
        seen_at_commit["new_already_stored"] = len(fake.logos.objects) == 2
        return await real_commit()

    db_session.commit = spy_commit
    second = (await _upload(svc, owner, loc, make_logo(200, 200, color=(0, 0, 255, 255)))).logo_object_key
    db_session.commit = real_commit

    assert second != first and is_valid_logo_key(second)
    assert seen_at_commit == {"old_still_stored": True, "new_already_stored": True}
    assert list(fake.logos.objects) == [second] and fake.logos.deleted == [first]


async def test_failed_commit_keeps_the_old_logo_and_cleans_up_the_new_object(db_session):
    owner, loc = await _location(db_session)
    svc, _, fake = _service(db_session)
    first = (await _upload(svc, owner, loc)).logo_object_key
    real_commit = db_session.commit

    async def failing_commit():
        raise RuntimeError("db went away")

    db_session.commit = failing_commit
    with pytest.raises(RuntimeError):
        await _upload(svc, owner, loc)
    db_session.commit = real_commit

    assert list(fake.logos.objects) == [first]  # old untouched, new one not leaked
    assert first not in fake.logos.deleted


# ---------------------------------------------------------------- delete
async def test_delete_clears_the_reference_and_removes_the_object_after_commit(db_session):
    owner, loc = await _location(db_session)
    svc, _, fake = _service(db_session)
    key = (await _upload(svc, owner, loc)).logo_object_key
    fake.objects["thumbnails/existing.jpg"] = b"an already generated public thumbnail"

    ctx = await svc.remove(user_id=owner, location_id=loc.id)

    assert ctx.logo_object_key is None and fake.logos.objects == {} and fake.logos.deleted == [key]
    assert fake.objects == {"thumbnails/existing.jpg": b"an already generated public thumbnail"}  # untouched


async def test_repeated_delete_is_safe_and_delete_without_context_creates_nothing(db_session):
    owner, loc = await _location(db_session)
    svc, _, fake = _service(db_session)

    assert await svc.remove(user_id=owner, location_id=loc.id) is None  # no context yet
    assert await _context(db_session, loc.id) is None

    await _upload(svc, owner, loc)
    first = await svc.remove(user_id=owner, location_id=loc.id)
    second = await svc.remove(user_id=owner, location_id=loc.id)

    assert first.logo_object_key is None and second.logo_object_key is None
    assert len(fake.logos.deleted) == 1  # the object is deleted exactly once


# ---------------------------------------------------------------- response
async def test_has_logo_true_after_upload_false_after_delete_and_key_is_never_serialised(db_session):
    owner, loc = await _location(db_session)
    svc, *_ = _service(db_session)

    ctx = await _upload(svc, owner, loc)
    dumped = BusinessContextResponse.model_validate(ctx).model_dump(mode="json")
    assert dumped["has_logo"] is True
    assert "logo_object_key" not in dumped and ctx.logo_object_key not in str(dumped)

    ctx = await svc.remove(user_id=owner, location_id=loc.id)
    assert BusinessContextResponse.model_validate(ctx).model_dump(mode="json")["has_logo"] is False


async def test_existing_context_rows_without_a_logo_serialise_with_has_logo_false(db_session):
    owner, loc = await _location(db_session)
    ctx = await BusinessContextRepository(db_session).upsert(gmb_location_id=loc.id, admin_id=None, business_name="X")
    dumped = BusinessContextResponse.model_validate(ctx).model_dump(mode="json")
    assert dumped["has_logo"] is False and dumped["business_name"] == "X"


# ---------------------------------------------------------------- multi-location
async def test_logos_are_location_scoped_for_one_owner_with_two_locations(db_session):
    client = FakeGoogleBusinessProfileClient(
        locations_by_account={"accounts/12345": [
            {"name": "accounts/12345/locations/aaa", "title": "A", "metadata": {}},
            {"name": "accounts/12345/locations/bbb", "title": "B", "metadata": {}},
        ]},
        profile_by_resource={
            "locations/aaa": {"name": "locations/aaa", "title": "A"},
            "locations/bbb": {"name": "locations/bbb", "title": "B"},
        },
    )
    owner = uuid.uuid4()
    account, oauth = await _connected_account(db_session, client, owner)
    locs = _make_location_service(db_session, client, oauth)
    a, b = await locs.discover_locations(user_id=owner, account_id=account.id)
    svc, _, fake = _service(db_session)

    ctx_a = await svc.upload(user_id=owner, location_id=a.id, raw=make_logo(100, 100, color=(255, 0, 0, 255)))
    assert await _context(db_session, b.id) is None  # B untouched by A's upload
    ctx_b = await svc.upload(user_id=owner, location_id=b.id, raw=make_logo(100, 100, color=(0, 0, 255, 255)))

    assert ctx_a.logo_object_key.startswith(f"{a.id}/") and ctx_b.logo_object_key.startswith(f"{b.id}/")
    await svc.remove(user_id=owner, location_id=a.id)
    assert (await _context(db_session, b.id)).logo_object_key == ctx_b.logo_object_key  # B keeps its logo
    assert ctx_b.logo_object_key in fake.logos.objects


async def test_two_owners_cannot_touch_each_others_locations(db_session):
    owner_a, loc_a = await _location(db_session)
    owner_b, loc_b = await _location(db_session)
    svc, _, fake = _service(db_session)
    await _upload(svc, owner_a, loc_a)

    with pytest.raises(NotFoundException):
        await svc.upload(user_id=owner_b, location_id=loc_a.id, raw=make_logo())
    with pytest.raises(NotFoundException):
        await svc.remove(user_id=owner_b, location_id=loc_a.id)
    assert (await _context(db_session, loc_a.id)).logo_object_key in fake.logos.objects


# ---------------------------------------------------------------- compositor integration
# Grey noise is textured (so it is not rejected as 'blank') and contains no red,
# so red logo pixels in a thumbnail can only have come from the composited logo.
def _logo_pixels(data: bytes, rgb=(200, 30, 30), tol=25) -> int:
    img = Image.open(io.BytesIO(data)).convert("RGB")
    return sum(
        1 for y in range(0, img.height, 4) for x in range(0, img.width, 4)
        if all(abs(c - t) <= tol for c, t in zip(img.getpixel((x, y)), rgb))
    )


async def test_uploaded_logo_reaches_the_compositor_and_the_final_public_thumbnail_carries_it(db_session):
    owner, loc = await _location(db_session)
    settings = settings_with(gmb_post_image_mode="remote")
    store, fake = make_store(settings)
    logo_svc, *_ = _service(db_session, (store, fake))
    await logo_svc.upload(user_id=owner, location_id=loc.id, raw=make_logo(400, 200, color=(200, 30, 30, 255)))
    svc, *_ = _build(db_session, image_gen=StubImageGenerator(data=make_image(1536, 1024)),
                     store=(store, fake))

    row = await _gen(svc, owner, loc)

    assert row.image_status == "SUCCEEDED" and row.image_logo_applied is True
    thumb = fake.objects[row.image_object_key]  # the PUBLIC bucket holds only the final composite
    assert _logo_pixels(thumb) > 200  # logo pixels are really in the thumbnail
    assert all(k.startswith("thumbnails/") for k in fake.objects)  # the raw logo is not in the public bucket
    assert len(fake.logos.objects) == 1


async def test_missing_or_invalid_stored_logo_falls_back_to_no_logo_without_failing_the_post(db_session):
    owner, loc = await _location(db_session)
    settings = settings_with(gmb_post_image_mode="remote")
    store, fake = make_store(settings)
    logo_svc, *_ = _service(db_session, (store, fake))
    ctx = await logo_svc.upload(user_id=owner, location_id=loc.id, raw=make_logo())
    fake.logos.objects[ctx.logo_object_key] = b"<svg/> corrupted after upload"  # bad bytes at a valid key
    svc, *_ = _build(db_session, image_gen=StubImageGenerator(), store=(store, fake))

    row = await _gen(svc, owner, loc)
    assert row.body and row.image_status == "SUCCEEDED" and row.image_logo_applied is False

    fake.logos.objects.clear()  # object gone entirely
    row2 = await _gen(svc, owner, loc)
    assert row2.image_status == "SUCCEEDED" and row2.image_logo_applied is False


async def test_regeneration_never_stacks_the_logo_and_a_removed_logo_is_not_applied(db_session):
    owner, loc = await _location(db_session)
    settings = settings_with(gmb_post_image_mode="remote")
    store, fake = make_store(settings)
    logo_svc, *_ = _service(db_session, (store, fake))
    await logo_svc.upload(user_id=owner, location_id=loc.id, raw=make_logo(400, 200, color=(200, 30, 30, 255)))
    source = make_image(1536, 1024)
    gen = StubImageGenerator(data=source)
    svc, img, *_ = _build(db_session, image_gen=gen, store=(store, fake))
    row = await _gen(svc, owner, loc)
    first_bytes = fake.objects[row.image_object_key]

    row.image_status = "FAILED"  # force an explicit regeneration of the same attempt
    await db_session.flush()
    ctx = await BusinessContextRepository(db_session).get_by_location_id(loc.id)
    await img.generate_for_attempt(row, location=loc, context=ctx)
    assert fake.objects[row.image_object_key] == first_bytes  # identical: composed from the clean source, not stacked

    await logo_svc.remove(user_id=owner, location_id=loc.id)
    unchanged = fake.objects[row.image_object_key]
    assert unchanged == first_bytes  # deleting the logo does not alter an existing thumbnail's pixels
    row2 = await _gen(svc, owner, loc)
    assert row2.image_logo_applied is False and _logo_pixels(fake.objects[row2.image_object_key]) == 0


# ---------------------------------------------------------------- configuration / wiring
def test_configured_logo_bucket_is_private_and_thumbnail_bucket_is_public_by_construction():
    from app.services.image.image_storage import MinioPostImageStore

    s = get_settings()
    store = MinioPostImageStore(s)  # builds clients only; no network
    assert store._logo_storage.public_read is False
    assert store._storage.public_read is True
    assert s.minio_gmb_logos_bucket != s.minio_gmb_post_images_bucket  # never the same bucket
    assert not hasattr(s, "gmb_logo_public_base_url")  # no public URL setting exists for logos


def test_logo_service_is_available_even_while_image_generation_is_off(monkeypatch):
    from app.api import deps

    monkeypatch.setattr(deps, "settings", settings_with(gmb_post_image_mode="off"))
    monkeypatch.setattr(deps, "_post_image_store", None)

    assert isinstance(deps.get_logo_service(db=None), GmbLogoService)
    assert deps._get_post_image_service(db=None) is None  # generation itself still off
    assert deps.get_logo_service(db=None)._store is deps._post_image_store  # one shared storage client


def test_logo_limits_are_bounded_defaults():
    s = get_settings()
    assert s.gmb_logo_upload_max_bytes <= 10 * 1024 * 1024
    assert s.gmb_logo_min_dimension < s.gmb_logo_max_dimension <= s.gmb_logo_max_input_dimension <= 8192
    assert s.gmb_logo_max_dimension <= 1024  # bounded for watermarking (compositor draws <= 22% of 1200px)
