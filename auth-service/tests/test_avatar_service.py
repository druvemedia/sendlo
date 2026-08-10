"""Tests for `AvatarService` — the unified image validation/normalization/
storage pipeline shared by Google-picture sync and direct uploads.

`_normalize_image` is pure (no I/O) and tested directly. `process_and_store`
is tested against a fake, in-memory `MinioAvatarStorage` stand-in so no real
MinIO/network call happens here (that integration is covered separately by
`test_auth_api.py`'s real-MinIO avatar-upload tests).
`fetch_google_picture` is `respx`-mocked, same pattern as
`test_google_oauth_client.py`'s token-exchange mocking.
"""

import io
import uuid

import httpx
import pytest
import respx
from PIL import Image

from app.core.config import Settings
from app.services.avatar_service import AvatarService, _normalize_image
from sendlo_shared.exceptions import ValidationException

# `_normalize_image` tests below are plain sync functions (no I/O), so
# `pytest.mark.asyncio` isn't applied module-wide here (that would warn on
# every sync test) — each async test is marked individually instead.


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
    """In-memory stand-in for `MinioAvatarStorage` — same public shape
    (`upload`/`delete`/`key_from_url`), no MinIO/network involved.
    """

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.deleted_keys: list[str] = []
        self._base_url = "http://localhost/avatars"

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
    defaults = {
        "GOOGLE_CLIENT_ID": "x", "GOOGLE_CLIENT_SECRET": "x", "GOOGLE_REDIRECT_URI": "x",
        "AVATAR_MAX_BYTES": 5 * 1024 * 1024,
    }
    defaults.update(overrides)
    return Settings(**defaults)


# ----------------------------------------------------------------------
# _normalize_image (pure)
# ----------------------------------------------------------------------


def test_normalize_image_accepts_png_and_reencodes_to_webp():
    result = _normalize_image(_png_bytes())
    with Image.open(io.BytesIO(result)) as image:
        assert image.format == "WEBP"


def test_normalize_image_accepts_jpeg():
    result = _normalize_image(_jpeg_bytes())
    with Image.open(io.BytesIO(result)) as image:
        assert image.format == "WEBP"


def test_normalize_image_downscales_oversized_dimensions():
    result = _normalize_image(_png_bytes(size=(2000, 1500)))
    with Image.open(io.BytesIO(result)) as image:
        assert image.size[0] <= 1024
        assert image.size[1] <= 1024


def test_normalize_image_does_not_upscale_small_images():
    result = _normalize_image(_png_bytes(size=(50, 50)))
    with Image.open(io.BytesIO(result)) as image:
        assert image.size == (50, 50)


def test_normalize_image_flattens_transparency_onto_white():
    """An RGBA PNG must not turn into a black square after conversion."""
    result = _normalize_image(_png_bytes(size=(40, 40), color=(255, 0, 0, 0), mode="RGBA"))
    with Image.open(io.BytesIO(result)) as image:
        assert image.mode == "RGB"


def test_normalize_image_rejects_garbage_bytes():
    with pytest.raises(ValidationException):
        _normalize_image(b"not an image, just some random bytes")


def test_normalize_image_rejects_empty_bytes():
    with pytest.raises(ValidationException):
        _normalize_image(b"")


def test_normalize_image_rejects_unsupported_format():
    """BMP decodes fine in Pillow but isn't in the avatar allowlist."""
    with pytest.raises(ValidationException):
        _normalize_image(_bmp_bytes())


# ----------------------------------------------------------------------
# process_and_store
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_process_and_store_uploads_normalized_webp():
    storage = FakeStorage()
    service = AvatarService(_make_settings(), storage=storage)
    user_id = uuid.uuid4()

    url = await service.process_and_store(raw_bytes=_png_bytes(), user_id=user_id)

    assert url.startswith(f"http://localhost/avatars/{user_id}/")
    assert url.endswith(".webp")
    key = storage.key_from_url(url)
    assert storage.objects[key][:4] == b"RIFF"  # WEBP container magic bytes
    await service.close()


@pytest.mark.asyncio
async def test_process_and_store_rejects_oversized_input():
    storage = FakeStorage()
    service = AvatarService(_make_settings(AVATAR_MAX_BYTES=10), storage=storage)

    with pytest.raises(ValidationException):
        await service.process_and_store(raw_bytes=_png_bytes(), user_id=uuid.uuid4())
    await service.close()


@pytest.mark.asyncio
async def test_process_and_store_rejects_invalid_image():
    storage = FakeStorage()
    service = AvatarService(_make_settings(), storage=storage)

    with pytest.raises(ValidationException):
        await service.process_and_store(raw_bytes=b"garbage", user_id=uuid.uuid4())
    await service.close()


@pytest.mark.asyncio
async def test_delete_previous_removes_the_old_object():
    storage = FakeStorage()
    service = AvatarService(_make_settings(), storage=storage)
    old_url = await service.process_and_store(raw_bytes=_png_bytes(), user_id=uuid.uuid4())

    await service.delete_previous(old_url=old_url)

    assert storage.objects == {}
    await service.close()


@pytest.mark.asyncio
async def test_delete_previous_is_a_noop_for_none():
    storage = FakeStorage()
    service = AvatarService(_make_settings(), storage=storage)

    await service.delete_previous(old_url=None)  # must not raise

    assert storage.deleted_keys == []
    await service.close()


@pytest.mark.asyncio
async def test_delete_previous_is_a_noop_for_a_foreign_url():
    """A URL that isn't shaped like one of ours (e.g. a stale Google CDN
    URL from before this feature) must never be treated as a storage key."""
    storage = FakeStorage()
    service = AvatarService(_make_settings(), storage=storage)

    await service.delete_previous(old_url="https://lh3.googleusercontent.com/a/old-photo.jpg")

    assert storage.deleted_keys == []
    await service.close()


# ----------------------------------------------------------------------
# fetch_google_picture
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_fetch_google_picture_returns_bytes():
    picture_url = "https://lh3.googleusercontent.com/a/photo.jpg"
    body = _jpeg_bytes()
    respx.get(picture_url).mock(return_value=httpx.Response(200, content=body))
    service = AvatarService(_make_settings(), storage=FakeStorage())

    result = await service.fetch_google_picture(picture_url)

    assert result == body
    await service.close()


@pytest.mark.asyncio
@respx.mock
async def test_fetch_google_picture_rejects_oversized_response():
    picture_url = "https://lh3.googleusercontent.com/a/huge.jpg"
    respx.get(picture_url).mock(return_value=httpx.Response(200, content=b"x" * 1000))
    service = AvatarService(_make_settings(AVATAR_MAX_BYTES=100), storage=FakeStorage())

    with pytest.raises(ValidationException):
        await service.fetch_google_picture(picture_url)
    await service.close()


@pytest.mark.asyncio
@respx.mock
async def test_fetch_google_picture_propagates_http_errors():
    picture_url = "https://lh3.googleusercontent.com/a/gone.jpg"
    respx.get(picture_url).mock(return_value=httpx.Response(404))
    service = AvatarService(_make_settings(), storage=FakeStorage())

    with pytest.raises(httpx.HTTPStatusError):
        await service.fetch_google_picture(picture_url)
    await service.close()
