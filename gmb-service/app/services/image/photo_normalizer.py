"""GMB-PHOTOS-1: upload-time normalisation of an owner's business photo.

What is stored (and later sent to Google) is NEVER the uploaded bytes: every
accepted file is fully decoded and re-encoded into a fresh JPEG, which drops all
metadata (EXIF — including GPS location and camera serials —, ICC, XMP, text
chunks) and defeats polyglot files. Same safety pipeline as `logo_normalizer`
(markup sniff -> header probe with bounded dimensions and pixel count ->
ONE frame decoded -> EXIF orientation applied), but the output is
what Google Business Profile accepts for a location photo: a JPEG between
`min_bytes` and `max_bytes` whose short edge is at least `min_dimension`.

Transparency is flattened onto white (JPEG has no alpha). The long edge is
shrunk to `max_dimension` (shrink-only). JPEG quality steps down until the file
fits `max_bytes`; a file that still does not fit is refused as too complex.

Runs in worker threads (`processing_pool`), so it must not touch process-wide state:
the pixel limit is compared here instead of turning Pillow's warning into an error,
because `warnings.catch_warnings` is not thread-safe.
"""

from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError

_ALLOWED_FORMATS = frozenset({"JPEG", "PNG", "WEBP"})
_MARKUP_LEAD = (b"<",)
_BOM = b"\xef\xbb\xbf"
_QUALITIES = (90, 85, 80, 75, 70)

#: Generic, content-free owner-facing messages per stable reason code.
PHOTO_REJECTION_MESSAGES = {
    "empty": "The file is empty",
    "too_large_file": "The file is larger than the upload limit",
    "markup_not_image": "The file is not a valid image",
    "not_an_image": "The file is not a valid image",
    "corrupt_image": "The file is not a valid image",
    "unsupported_format": "Unsupported image format — use JPEG, PNG or WEBP",
    "too_small": "The image is too small — Google needs at least 250 px on the short edge",
    "too_large_dimensions": "The image dimensions are too large",
    "too_many_pixels": "The image dimensions are too large",
    "too_complex": "The image is too detailed to fit Google's 5 MB photo limit",
    "too_little_detail": "The image has too little detail for Google (the photo file must be at least 10 KB)",
    "duplicate": "This photo was already uploaded for this location",
    "storage_unavailable": "The photo could not be stored; try again",
}


class PhotoValidationError(Exception):
    """`reason` is a short stable code — never the uploaded content."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class NormalizedPhoto:
    data: bytes
    width: int
    height: int
    content_type: str = "image/jpeg"


def _looks_like_markup(raw: bytes) -> bool:
    head = raw[:512]
    if head.startswith(_BOM):
        head = head[len(_BOM):]
    return head.lstrip(b" \t\r\n\x0b\x0c").startswith(_MARKUP_LEAD)


def _encode(img: Image.Image, *, quality: int, subsampling: int = 2) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True, subsampling=subsampling)
    return buf.getvalue()


def normalize_photo(
    raw: bytes,
    *,
    max_input_dimension: int,
    max_dimension: int,
    min_dimension: int,
    min_bytes: int,
    max_bytes: int,
) -> NormalizedPhoto:
    if not raw:
        raise PhotoValidationError("empty")
    if _looks_like_markup(raw):
        raise PhotoValidationError("markup_not_image")

    try:
        try:
            with Image.open(io.BytesIO(raw)) as probe:
                fmt = (probe.format or "").upper()
                width, height = probe.size
        except (Image.DecompressionBombError, Image.DecompressionBombWarning):
            raise PhotoValidationError("too_many_pixels") from None
        except (UnidentifiedImageError, OSError, ValueError, SyntaxError):
            raise PhotoValidationError("not_an_image") from None
        # Pillow only WARNS between 1x and 2x MAX_IMAGE_PIXELS; refuse that too.
        if Image.MAX_IMAGE_PIXELS is not None and width * height > Image.MAX_IMAGE_PIXELS:
            raise PhotoValidationError("too_many_pixels")

        if fmt not in _ALLOWED_FORMATS:
            raise PhotoValidationError("unsupported_format")
        if width < 1 or height < 1 or min(width, height) < min_dimension:
            raise PhotoValidationError("too_small")
        if max(width, height) > max_input_dimension:
            raise PhotoValidationError("too_large_dimensions")

        with Image.open(io.BytesIO(raw)) as img:
            img.seek(0)  # animated input: deterministically the first frame
            img.load()
            frame = ImageOps.exif_transpose(img)
            rgba = frame.convert("RGBA")
    except PhotoValidationError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise PhotoValidationError("too_many_pixels") from None
    except Exception:  # noqa: BLE001 - truncated/corrupt payload, EOF, etc.
        raise PhotoValidationError("corrupt_image") from None

    rgba.thumbnail((max_dimension, max_dimension), Image.LANCZOS)  # shrink-only
    if min(rgba.size) < min_dimension:  # an extreme aspect ratio shrunk below Google's minimum
        raise PhotoValidationError("too_small")
    clean = Image.new("RGB", rgba.size, (255, 255, 255))  # fresh canvas: no metadata carries over
    clean.paste(rgba, mask=rgba.getchannel("A"))

    for quality in _QUALITIES:
        data = _encode(clean, quality=quality)
        if len(data) <= max_bytes:
            break
    else:
        raise PhotoValidationError("too_complex")
    if len(data) < min_bytes:
        data = _encode(clean, quality=100, subsampling=0)  # the most bytes JPEG will spend on it
        if len(data) < min_bytes:
            raise PhotoValidationError("too_little_detail")
        if len(data) > max_bytes:  # pragma: no cover - a <10 KB q90 image never exceeds 5 MB at q100
            raise PhotoValidationError("too_complex")
    return NormalizedPhoto(data=data, width=clean.width, height=clean.height)
