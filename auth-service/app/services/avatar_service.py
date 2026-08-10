"""Unified avatar pipeline — the single place image bytes are validated,
normalized, and stored, regardless of whether they came from a Google
account's own picture or a creator's direct upload.

Deliberately never persists a third-party URL (Google's CDN) as
`User.avatar_url` — Google picture URLs can rotate/expire, so the picture
is downloaded, validated, and re-hosted in Sendlo's own MinIO the same way
an upload would be. `AvatarSource` only tracks *provenance* (so a later
Google login knows whether it's safe to auto-refresh), not where the bytes
live — both sources always end up in the same bucket.

Re-encoding (not just checking magic bytes) is the actual security
control here: `PIL.Image.open(...).verify()` rejects anything that isn't a
genuinely decodable image (defeats a polyglot file with valid JPEG magic
bytes but a malicious payload appended), and the fresh WEBP re-encode never
carries over EXIF/embedded metadata from the original file, since the
original bytes are never what gets stored.
"""

import io
import uuid

import httpx
from PIL import Image, UnidentifiedImageError

from app.core.config import Settings
from app.services.avatar_storage import MinioAvatarStorage
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.logging import get_logger

logger = get_logger("auth-service.avatar_service")

_ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP"}
_MAX_DIMENSION = 1024
_WEBP_QUALITY = 85


def _normalize_image(raw: bytes) -> bytes:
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

        image.thumbnail((_MAX_DIMENSION, _MAX_DIMENSION))  # shrinks only, never upscales

        buffer = io.BytesIO()
        image.save(buffer, format="WEBP", quality=_WEBP_QUALITY)
        return buffer.getvalue()


class AvatarService:
    def __init__(self, settings: Settings, *, storage: MinioAvatarStorage, http_client: httpx.AsyncClient | None = None) -> None:
        self._max_bytes = settings.avatar_max_bytes
        self._storage = storage
        self._http = http_client or httpx.AsyncClient(timeout=10.0)

    async def close(self) -> None:
        await self._http.aclose()

    async def fetch_google_picture(self, url: str) -> bytes:
        """Streams Google's picture URL server-side with a hard byte cap —
        never trusts `Content-Length` alone, since a misbehaving/malicious
        response could omit or lie about it.
        """
        chunks: list[bytes] = []
        total = 0
        async with self._http.stream("GET", url) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > self._max_bytes:
                    raise ValidationException("Google profile image exceeds the size limit")
                chunks.append(chunk)
        return b"".join(chunks)

    async def process_and_store(self, *, raw_bytes: bytes, user_id: uuid.UUID) -> str:
        if len(raw_bytes) > self._max_bytes:
            raise ValidationException("Image exceeds the size limit")

        normalized = _normalize_image(raw_bytes)
        # No `avatars/` prefix here — that's the bucket name, already
        # implied by `MinioAvatarStorage`/the Nginx `/avatars/` location's
        # path-style mapping to it. Prefixing it into the key too would
        # produce a redundant, doubled `/avatars/avatars/...` public URL.
        key = f"{user_id}/{uuid.uuid4()}.webp"
        return await self._storage.upload(key=key, data=normalized, content_type="image/webp")

    async def delete_previous(self, *, old_url: str | None) -> None:
        """Best-effort cleanup of the object a new avatar just replaced —
        never called before the DB commit that points `avatar_url`
        elsewhere, and never allowed to fail the caller's request.
        """
        key = self._storage.key_from_url(old_url)
        if key is not None:
            await self._storage.delete(key=key)
