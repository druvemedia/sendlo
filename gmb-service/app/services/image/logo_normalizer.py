"""GMB-10D.2: upload-time normalisation of an owner's brand logo.

The stored logo is NEVER the uploaded bytes: every accepted upload is fully
decoded and re-encoded into a fresh, metadata-free PNG, which is what defeats
polyglot files (valid image + appended payload), embedded scripts, EXIF/ICC/
text chunks and animation tricks. No OCR and no "does this look like a logo"
guess — this only guarantees safe, bounded, well-formed pixels.

Pipeline (each step rejects with a stable `LogoValidationError.reason`):
  1. markup sniff — a payload starting with `<` (SVG/HTML/XML) is refused
     outright, before any image library touches it;
  2. header probe — Pillow reads format + size WITHOUT decoding pixels;
     only JPEG/PNG/WEBP pass; dimensions are bounded here (so a tiny file
     declaring a huge canvas never reaches a decode). `Image.MAX_IMAGE_PIXELS`
     is left at Pillow's default, and the decompression-bomb warning is
     escalated to an error for the whole operation;
  3. full decode of ONE frame — animated inputs (GIF-style multi-frame WEBP/
     PNG) deterministically use frame 0 only;
  4. EXIF orientation applied, alpha preserved (palette/LA/RGBA -> RGBA;
     an input with no transparency is stored as RGB), shrink-only resize to
     `max_dimension`;
  5. re-encode into a brand-new image (a fresh canvas, so no `info`/ICC/EXIF/
     text metadata can survive), saved as PNG, and the result must fit the
     stored-logo byte cap the compositor reads under.

Deliberately local to gmb-service (not shared-lib): auth-service and
review-service each carry a similar helper, but theirs flatten alpha onto
white and emit lossy WEBP — the opposite of what a compositing logo needs —
so extracting one function would mean parameterising away most of it. See
the GMB-10D.2 report for the decision.
"""

from __future__ import annotations

import io
import warnings
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError

_ALLOWED_FORMATS = frozenset({"JPEG", "PNG", "WEBP"})
# Anything that even looks like text markup: SVG, HTML, XML, script tags.
_MARKUP_LEAD = (b"<",)
_BOM = b"\xef\xbb\xbf"


class LogoValidationError(Exception):
    """`reason` is a short stable code — never the uploaded content."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class NormalizedLogo:
    data: bytes
    width: int
    height: int
    has_alpha: bool
    content_type: str = "image/png"


def _looks_like_markup(raw: bytes) -> bool:
    head = raw[:512]
    if head.startswith(_BOM):
        head = head[len(_BOM):]
    return head.lstrip(b" \t\r\n\x0b\x0c").startswith(_MARKUP_LEAD)


def normalize_logo(
    raw: bytes,
    *,
    max_input_dimension: int,
    max_dimension: int,
    min_dimension: int,
    max_output_bytes: int,
) -> NormalizedLogo:
    if not raw:
        raise LogoValidationError("empty")
    if _looks_like_markup(raw):
        raise LogoValidationError("markup_not_image")

    try:
        with warnings.catch_warnings():
            # Pillow only WARNS between 1x and 2x MAX_IMAGE_PIXELS; treat that
            # as a rejection too, inside this operation only.
            warnings.simplefilter("error", Image.DecompressionBombWarning)

            try:
                with Image.open(io.BytesIO(raw)) as probe:
                    fmt = (probe.format or "").upper()
                    width, height = probe.size
            except (Image.DecompressionBombError, Image.DecompressionBombWarning):
                raise LogoValidationError("too_many_pixels") from None
            except (UnidentifiedImageError, OSError, ValueError, SyntaxError):
                raise LogoValidationError("not_an_image") from None

            if fmt not in _ALLOWED_FORMATS:
                raise LogoValidationError("unsupported_format")
            if width < 1 or height < 1 or min(width, height) < min_dimension:
                raise LogoValidationError("too_small")
            if max(width, height) > max_input_dimension:
                raise LogoValidationError("too_large_dimensions")

            with Image.open(io.BytesIO(raw)) as img:
                img.seek(0)  # animated input: deterministically the first frame
                img.load()
                frame = ImageOps.exif_transpose(img)
                rgba = frame.convert("RGBA")
    except LogoValidationError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise LogoValidationError("too_many_pixels") from None
    except Exception:  # noqa: BLE001 - truncated/corrupt payload, EOF, etc.
        raise LogoValidationError("corrupt_image") from None

    rgba.thumbnail((max_dimension, max_dimension), Image.LANCZOS)  # shrink-only
    has_alpha = rgba.getchannel("A").getextrema()[0] < 255
    body = rgba if has_alpha else rgba.convert("RGB")

    clean = Image.new(body.mode, body.size)  # fresh canvas: no metadata carries over
    clean.paste(body)
    buf = io.BytesIO()
    clean.save(buf, format="PNG", optimize=True)
    data = buf.getvalue()
    if len(data) > max_output_bytes:
        raise LogoValidationError("too_complex")
    return NormalizedLogo(data=data, width=clean.width, height=clean.height, has_alpha=has_alpha)
