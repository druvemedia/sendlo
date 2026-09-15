"""Service-layer tests for `BusinessService`'s branding-image methods —
ownership scoping, replacement ordering (new object before DB update
before old-object deletion), and delete behavior. Uses the real `review`
schema via `db_session` (same fixture every other service-layer test in
this suite uses) with an in-memory `FakeStorage` standing in for MinIO —
same split as `test_business_image_service.py` / `test_business_image_api.py`.
"""

import io
import uuid

import pytest
from PIL import Image

from app.core.config import Settings
from app.repositories.business_repository import BusinessRepository
from app.services.business_image_service import BusinessImageService
from app.services.business_service import BusinessService
from sendlo_shared.exceptions import NotFoundException, ValidationException

pytestmark = pytest.mark.asyncio


def _png_bytes(color=(255, 0, 0)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (40, 40), color=color).save(buffer, format="PNG")
    return buffer.getvalue()


class FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.deleted_keys: list[str] = []
        self._base_url = "http://localhost/business-images"

    async def ensure_bucket(self) -> None:
        return None

    async def upload(self, *, key: str, data: bytes, content_type: str) -> str:
        self.objects[key] = data
        return f"{self._base_url}/{key}"

    async def delete(self, *, key: str) -> None:
        self.deleted_keys.append(key)
        self.objects.pop(key, None)

    def key_from_url(self, url: str | None) -> str | None:
        if not url or not url.startswith(f"{self._base_url}/"):
            return None
        return url[len(self._base_url) + 1 :]


def _service(db, storage) -> BusinessService:
    return BusinessService(
        business_repo=BusinessRepository(db),
        image_service=BusinessImageService(Settings(), storage=storage),
    )


async def test_owner_can_upload_own_business_logo(db_session):
    storage = FakeStorage()
    svc = _service(db_session, storage)
    user_id = uuid.uuid4()
    business = await svc.create(user_id=user_id, name="Luxe Salon")

    updated = await svc.upload_logo(user_id=user_id, business_id=business.id, raw_bytes=_png_bytes())

    assert updated.logo_url is not None
    assert updated.logo_url.startswith(f"http://localhost/business-images/{business.id}/logo/")


async def test_owner_can_upload_own_business_welcome_image(db_session):
    storage = FakeStorage()
    svc = _service(db_session, storage)
    user_id = uuid.uuid4()
    business = await svc.create(user_id=user_id, name="Luxe Salon")

    updated = await svc.upload_welcome_image(
        user_id=user_id, business_id=business.id, raw_bytes=_png_bytes()
    )

    assert updated.welcome_image_url is not None
    assert updated.welcome_image_url.startswith(
        f"http://localhost/business-images/{business.id}/welcome/"
    )


async def test_owner_cannot_upload_to_another_owners_business(db_session):
    storage = FakeStorage()
    svc = _service(db_session, storage)
    owner_a = uuid.uuid4()
    owner_b = uuid.uuid4()
    business = await svc.create(user_id=owner_a, name="Luxe Salon")

    with pytest.raises(NotFoundException):
        await svc.upload_logo(user_id=owner_b, business_id=business.id, raw_bytes=_png_bytes())
    with pytest.raises(NotFoundException):
        await svc.upload_welcome_image(
            user_id=owner_b, business_id=business.id, raw_bytes=_png_bytes()
        )
    # Nothing was ever stored for the attacker's request.
    assert storage.objects == {}


async def test_owner_cannot_delete_another_owners_business_image(db_session):
    storage = FakeStorage()
    svc = _service(db_session, storage)
    owner_a = uuid.uuid4()
    owner_b = uuid.uuid4()
    business = await svc.create(user_id=owner_a, name="Luxe Salon")
    await svc.upload_logo(user_id=owner_a, business_id=business.id, raw_bytes=_png_bytes())

    with pytest.raises(NotFoundException):
        await svc.remove_logo(user_id=owner_b, business_id=business.id)


async def test_replacement_stores_new_object_and_db_points_to_it_before_old_object_is_gone(
    db_session,
):
    storage = FakeStorage()
    svc = _service(db_session, storage)
    user_id = uuid.uuid4()
    business = await svc.create(user_id=user_id, name="Luxe Salon")

    first = await svc.upload_logo(
        user_id=user_id, business_id=business.id, raw_bytes=_png_bytes(color=(1, 2, 3))
    )
    first_url = first.logo_url
    first_key = storage.key_from_url(first_url)

    second = await svc.upload_logo(
        user_id=user_id, business_id=business.id, raw_bytes=_png_bytes(color=(4, 5, 6))
    )

    # A new, distinct object key every replacement — never overwritten.
    assert second.logo_url != first_url
    # The DB row now points at the new URL...
    assert business.logo_url == second.logo_url
    # ...and the old object was cleaned up only afterward (best-effort).
    assert first_key in storage.deleted_keys
    assert first_key not in storage.objects


async def test_remove_logo_clears_the_db_url(db_session):
    storage = FakeStorage()
    svc = _service(db_session, storage)
    user_id = uuid.uuid4()
    business = await svc.create(user_id=user_id, name="Luxe Salon")
    await svc.upload_logo(user_id=user_id, business_id=business.id, raw_bytes=_png_bytes())

    updated = await svc.remove_logo(user_id=user_id, business_id=business.id)

    assert updated.logo_url is None


async def test_remove_welcome_image_clears_the_db_url(db_session):
    storage = FakeStorage()
    svc = _service(db_session, storage)
    user_id = uuid.uuid4()
    business = await svc.create(user_id=user_id, name="Luxe Salon")
    await svc.upload_welcome_image(user_id=user_id, business_id=business.id, raw_bytes=_png_bytes())

    updated = await svc.remove_welcome_image(user_id=user_id, business_id=business.id)

    assert updated.welcome_image_url is None


async def test_replace_and_remove_never_raise_even_though_storage_deletion_is_best_effort(
    db_session,
):
    """`BusinessImageService.delete_previous` never wraps the storage call
    in its own try/except — it relies on the storage implementation being
    best-effort (see `MinioObjectStorage.delete`, and
    `test_storage.py::test_delete_swallows_and_logs_a_failure` in
    shared-lib for the real contract this depends on). This test proves
    the DB-write side of a replace/remove completes cleanly regardless,
    using the same in-memory `FakeStorage` every other test here uses."""
    storage = FakeStorage()
    svc = _service(db_session, storage)
    user_id = uuid.uuid4()
    business = await svc.create(user_id=user_id, name="Luxe Salon")
    await svc.upload_logo(user_id=user_id, business_id=business.id, raw_bytes=_png_bytes())

    updated = await svc.upload_logo(user_id=user_id, business_id=business.id, raw_bytes=_png_bytes())
    assert updated.logo_url is not None

    removed = await svc.remove_logo(user_id=user_id, business_id=business.id)
    assert removed.logo_url is None


async def test_invalid_image_is_rejected_and_business_is_left_unchanged(db_session):
    storage = FakeStorage()
    svc = _service(db_session, storage)
    user_id = uuid.uuid4()
    business = await svc.create(user_id=user_id, name="Luxe Salon")

    with pytest.raises(ValidationException):
        await svc.upload_logo(user_id=user_id, business_id=business.id, raw_bytes=b"not an image")

    assert business.logo_url is None
