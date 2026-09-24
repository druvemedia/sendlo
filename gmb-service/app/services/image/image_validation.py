"""GMB-10D: deterministic image checks (no OCR — unreliable, so not
pretended). The prompt, provider configuration and programmatic composition
are the text-exclusion controls; this only guarantees what is checkable:
non-empty, bounded size, a supported format that actually decodes, sane
dimensions, and not an obviously blank/flat artifact."""

from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image, ImageStat, UnidentifiedImageError

ALLOWED_FORMATS = frozenset({"JPEG", "PNG", "WEBP"})
_MIN_STDDEV = 2.0  # below this the image is effectively one flat colour


class ImageValidationError(Exception):
    """`reason` is a short stable code (never image content)."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class ImageInfo:
    format: str
    width: int
    height: int


def inspect_image(
    data: bytes | None,
    *,
    max_bytes: int,
    min_dimension: int,
    max_dimension: int,
    check_blank: bool = True,
) -> ImageInfo:
    if not data:
        raise ImageValidationError("empty")
    if len(data) > max_bytes:
        raise ImageValidationError("too_large")
    try:
        with Image.open(io.BytesIO(data)) as probe:
            fmt = (probe.format or "").upper()
            width, height = probe.size
    except Image.DecompressionBombError:
        raise ImageValidationError("too_many_pixels") from None
    except (UnidentifiedImageError, OSError, ValueError):
        raise ImageValidationError("undecodable") from None
    if fmt not in ALLOWED_FORMATS:
        raise ImageValidationError("unsupported_format")
    if min(width, height) < min_dimension:
        raise ImageValidationError("too_small")
    if max(width, height) > max_dimension:
        raise ImageValidationError("too_large_dimensions")
    try:  # a full decode, not just a header parse
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            if check_blank and ImageStat.Stat(im.convert("L")).stddev[0] < _MIN_STDDEV:
                raise ImageValidationError("blank_image")
    except ImageValidationError:
        raise
    except Exception:  # noqa: BLE001 - truncated/corrupt payload
        raise ImageValidationError("undecodable") from None
    return ImageInfo(format=fmt, width=width, height=height)
