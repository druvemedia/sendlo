"""Business branding image pipeline (logo + welcome/banner) — mirrors
auth-service's avatar pipeline (`AvatarService`/`MinioAvatarStorage`)
exactly: decode/verify with Pillow, re-encode to a capped-size WEBP, and
store under an immutable UUID object key. The only structural difference
is that a business owns TWO independent images, each with its own
object-key prefix and its own max dimension (a banner is a full-width hero
image; a logo is a small mark), sharing one bucket and one storage client
(`sendlo_shared.storage.MinioObjectStorage`).

Re-encoding (not just checking magic bytes) is the actual security control
here — see `auth-service/app/services/avatar_service.py`'s docstring for
why: `PIL.Image.open(...).verify()` rejects anything that isn't a
genuinely decodable image (defeats a polyglot file with valid magic bytes
but a malicious payload appended), and the fresh WEBP re-encode never
carries over EXIF/embedded metadata, since the original bytes are never
what gets stored.
"""

import io
import uuid
from typing import Literal

from PIL import Image, UnidentifiedImageError

from app.core.config import Settings
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.logging import get_logger
from sendlo_shared.storage import MinioObjectStorage

logger = get_logger("review-service.business_image_service")

_ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP"}
_WEBP_QUALITY = 85

ImageKind = Literal["logo", "welcome"]


def _normalize_image(raw: bytes, *, max_dimension: int) -> bytes:
    """Decodes, validates, and re-encodes `raw` to a capped-size WEBP.
    Raises `ValidationException` for anything that isn't a genuinely
    decodable JPEG/PNG/WEBP image — never returns bytes that weren't put
    through a full decode/re-encode round trip.
    """
    try:
        with Image.open(io.BytesIO(raw)) as probe:
            probe.verify()
    except Image.DecompressionBombError as exc:
        raise ValidationException("Image dimensions are too large") from exc
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValidationException("File is not a valid image") from exc

    # `.verify()` invalidates the file object — must reopen to actually
    # decode pixel data.
    with Image.open(io.BytesIO(raw)) as image:
        if image.format not in _ALLOWED_FORMATS:
            raise ValidationException(f"Unsupported image format: {image.format}")

        if image.mode in ("RGBA", "LA", "P"):
            rgba = image.convert("RGBA")
            flattened = Image.new("RGB", rgba.size, (255, 255, 255))
            flattened.paste(rgba, mask=rgba.split()[-1])
            image = flattened
        else:
            image = image.convert("RGB")

        image.thumbnail((max_dimension, max_dimension))  # shrinks only, never upscales

        buffer = io.BytesIO()
        image.save(buffer, format="WEBP", quality=_WEBP_QUALITY)
        return buffer.getvalue()


class BusinessImageService:
    def __init__(self, settings: Settings, *, storage: MinioObjectStorage) -> None:
        self._max_bytes = settings.business_image_max_bytes
        self._logo_max_dimension = settings.business_logo_max_dimension
        self._welcome_max_dimension = settings.business_welcome_image_max_dimension
        self._storage = storage

    async def process_and_store_logo(self, *, raw_bytes: bytes, business_id: uuid.UUID) -> str:
        return await self._process_and_store(
            raw_bytes=raw_bytes,
            business_id=business_id,
            kind="logo",
            max_dimension=self._logo_max_dimension,
        )

    async def process_and_store_welcome_image(
        self, *, raw_bytes: bytes, business_id: uuid.UUID
    ) -> str:
        return await self._process_and_store(
            raw_bytes=raw_bytes,
            business_id=business_id,
            kind="welcome",
            max_dimension=self._welcome_max_dimension,
        )

    async def _process_and_store(
        self, *, raw_bytes: bytes, business_id: uuid.UUID, kind: ImageKind, max_dimension: int
    ) -> str:
        if len(raw_bytes) > self._max_bytes:
            raise ValidationException("Image exceeds the size limit")

        normalized = _normalize_image(raw_bytes, max_dimension=max_dimension)
        # `{business_id}/{kind}/{uuid}.webp` — a brand-new key every upload,
        # never overwritten, so a long-lived browser/CDN cache on the old
        # URL is never made to show different bytes at the same address.
        key = f"{business_id}/{kind}/{uuid.uuid4()}.webp"
        return await self._storage.upload(key=key, data=normalized, content_type="image/webp")

    async def delete_previous(self, *, old_url: str | None) -> None:
        """Best-effort cleanup of the object a replacement/removal just
        superseded — never called before the DB commit that stops pointing
        at it, and never allowed to fail the caller's request.
        """
        key = self._storage.key_from_url(old_url)
        if key is not None:
            await self._storage.delete(key=key)
