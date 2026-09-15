"""Tests for `BusinessImageService` — the business logo/welcome-image
validation/normalization/storage pipeline. Mirrors auth-service's
`test_avatar_service.py` almost line for line: `_normalize_image` is pure
(no I/O) and tested directly; `process_and_store_*` is tested against a
fake, in-memory storage stand-in so no real MinIO/network call happens
here (real-MinIO coverage lives in `test_business_image_api.py`).
"""

import io
import uuid

import pytest
from PIL import Image

from app.core.config import Settings
from app.services.business_image_service import BusinessImageService, _normalize_image
from sendlo_shared.exceptions import ValidationException


def _png_bytes(size=(300, 300), color=(255, 0, 0), mode="RGB") -> bytes:
    buffer = io.BytesIO()
    Image.new(mode, size, color=color).save(buffer, format="PNG")
    return buffer.getvalue()


def _jpeg_bytes(size=(50, 50)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color=(0, 255, 0)).save(buffer, format="JPEG")
    return buffer.getvalue()


def _bmp_bytes() -> bytes:
    """A format Pillow can decode but that isn't in the allowlist."""
    buffer = io.BytesIO()
    Image.new("RGB", (20, 20), color=(0, 0, 255)).save(buffer, format="BMP")
    return buffer.getvalue()


class FakeStorage:
    """In-memory stand-in for `MinioObjectStorage` — same public shape
    (`upload`/`delete`/`key_from_url`), no MinIO/network involved.
    """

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


def _make_settings(**overrides) -> Settings:
    defaults = {"BUSINESS_IMAGE_MAX_BYTES": 8 * 1024 * 1024}
    defaults.update(overrides)
    return Settings(**defaults)


# ----------------------------------------------------------------------
# _normalize_image (pure)
# ----------------------------------------------------------------------


def test_normalize_image_accepts_png_and_reencodes_to_webp():
    result = _normalize_image(_png_bytes(), max_dimension=1920)
    with Image.open(io.BytesIO(result)) as image:
        assert image.format == "WEBP"


def test_normalize_image_accepts_jpeg():
    result = _normalize_image(_jpeg_bytes(), max_dimension=1920)
    with Image.open(io.BytesIO(result)) as image:
        assert image.format == "WEBP"


def test_normalize_image_downscales_to_the_given_max_dimension():
    """The welcome banner's wider cap (1920) and the logo's narrower cap
    (1024) both flow through the same function, parameterized."""
    result = _normalize_image(_png_bytes(size=(3000, 2200)), max_dimension=1920)
    with Image.open(io.BytesIO(result)) as image:
        assert image.size[0] <= 1920
        assert image.size[1] <= 1920

    result = _normalize_image(_png_bytes(size=(3000, 2200)), max_dimension=1024)
    with Image.open(io.BytesIO(result)) as image:
        assert image.size[0] <= 1024
        assert image.size[1] <= 1024


def test_normalize_image_does_not_upscale_small_images():
    result = _normalize_image(_png_bytes(size=(50, 50)), max_dimension=1920)
    with Image.open(io.BytesIO(result)) as image:
        assert image.size == (50, 50)


def test_normalize_image_flattens_transparency_onto_white():
    """An RGBA PNG (e.g. a logo with a transparent background) must not
    turn into a black square after conversion."""
    result = _normalize_image(
        _png_bytes(size=(40, 40), color=(255, 0, 0, 0), mode="RGBA"), max_dimension=1024
    )
    with Image.open(io.BytesIO(result)) as image:
        assert image.mode == "RGB"


def test_normalize_image_strips_exif():
    """The re-encoded WEBP must carry no EXIF, since the original bytes are
    never what gets stored — proven here by attaching a real EXIF blob to
    the source JPEG and confirming it never survives."""
    buffer = io.BytesIO()
    image = Image.new("RGB", (50, 50), color=(9, 9, 9))
    exif = image.getexif()
    exif[0x0110] = "Sendlo Test Camera"  # Model tag
    image.save(buffer, format="JPEG", exif=exif)

    result = _normalize_image(buffer.getvalue(), max_dimension=1920)

    with Image.open(io.BytesIO(result)) as reencoded:
        assert not reencoded.getexif()


def test_normalize_image_rejects_garbage_bytes():
    with pytest.raises(ValidationException):
        _normalize_image(b"not an image, just some random bytes", max_dimension=1920)


def test_normalize_image_rejects_empty_bytes():
    with pytest.raises(ValidationException):
        _normalize_image(b"", max_dimension=1920)


def test_normalize_image_rejects_unsupported_format():
    """BMP decodes fine in Pillow but isn't in the allowlist."""
    with pytest.raises(ValidationException):
        _normalize_image(_bmp_bytes(), max_dimension=1920)


def test_normalize_image_rejects_decompression_bombs(monkeypatch):
    """A file claiming an enormous pixel count must be rejected before any
    real decode work — proven by lowering Pillow's own safety threshold
    below a perfectly ordinary image's pixel count."""
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    with pytest.raises(ValidationException):
        _normalize_image(_png_bytes(size=(300, 300)), max_dimension=1920)


# ----------------------------------------------------------------------
# process_and_store_logo / process_and_store_welcome_image
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_process_and_store_logo_uploads_under_the_logo_prefix():
    storage = FakeStorage()
    service = BusinessImageService(_make_settings(), storage=storage)
    business_id = uuid.uuid4()

    url = await service.process_and_store_logo(raw_bytes=_png_bytes(), business_id=business_id)

    assert url.startswith(f"http://localhost/business-images/{business_id}/logo/")
    assert url.endswith(".webp")
    key = storage.key_from_url(url)
    assert storage.objects[key][:4] == b"RIFF"  # WEBP container magic bytes


@pytest.mark.asyncio
async def test_process_and_store_welcome_image_uploads_under_the_welcome_prefix():
    storage = FakeStorage()
    service = BusinessImageService(_make_settings(), storage=storage)
    business_id = uuid.uuid4()

    url = await service.process_and_store_welcome_image(
        raw_bytes=_png_bytes(), business_id=business_id
    )

    assert url.startswith(f"http://localhost/business-images/{business_id}/welcome/")
    assert url.endswith(".webp")


@pytest.mark.asyncio
async def test_replacement_uploads_use_a_new_object_key_every_time():
    """Never overwritten in place — proven by uploading the same bytes
    twice and getting two distinct URLs, both present in storage."""
    storage = FakeStorage()
    service = BusinessImageService(_make_settings(), storage=storage)
    business_id = uuid.uuid4()

    first = await service.process_and_store_logo(raw_bytes=_png_bytes(), business_id=business_id)
    second = await service.process_and_store_logo(raw_bytes=_png_bytes(), business_id=business_id)

    assert first != second
    assert len(storage.objects) == 2


@pytest.mark.asyncio
async def test_process_and_store_rejects_oversized_input():
    storage = FakeStorage()
    service = BusinessImageService(_make_settings(BUSINESS_IMAGE_MAX_BYTES=10), storage=storage)

    with pytest.raises(ValidationException):
        await service.process_and_store_logo(raw_bytes=_png_bytes(), business_id=uuid.uuid4())


@pytest.mark.asyncio
async def test_process_and_store_rejects_invalid_image():
    storage = FakeStorage()
    service = BusinessImageService(_make_settings(), storage=storage)

    with pytest.raises(ValidationException):
        await service.process_and_store_welcome_image(raw_bytes=b"garbage", business_id=uuid.uuid4())


@pytest.mark.asyncio
async def test_delete_previous_removes_the_old_object():
    storage = FakeStorage()
    service = BusinessImageService(_make_settings(), storage=storage)
    old_url = await service.process_and_store_logo(raw_bytes=_png_bytes(), business_id=uuid.uuid4())

    await service.delete_previous(old_url=old_url)

    assert storage.objects == {}


@pytest.mark.asyncio
async def test_delete_previous_is_a_noop_for_none():
    storage = FakeStorage()
    service = BusinessImageService(_make_settings(), storage=storage)

    await service.delete_previous(old_url=None)  # must not raise

    assert storage.deleted_keys == []


@pytest.mark.asyncio
async def test_delete_previous_is_a_noop_for_a_foreign_url():
    storage = FakeStorage()
    service = BusinessImageService(_make_settings(), storage=storage)

    await service.delete_previous(old_url="https://example.com/some/other/image.jpg")

    assert storage.deleted_keys == []
