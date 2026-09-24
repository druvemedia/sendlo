"""GMB-10D: deterministic thumbnail composition.

Pipeline: take the CLEAN generated image -> crop/resize to a 3:2 landscape
canvas -> optionally composite the verified brand logo programmatically ->
encode a bounded JPEG. The logo is never asked of the model, never
recreated, and never drawn as text. Composition always starts from the
clean source bytes (never from a previously composed file), so a retry can
never stack a second logo on top of a first. Same inputs produce the same
bytes.

Logo bounds: at most `_LOGO_MAX_FRACTION` of the canvas width/height,
aspect ratio preserved, never upscaled, `_PAD_FRACTION` of the width from
the bottom-right corner, on a translucent white plate so any logo colour
stays legible without obscuring the photo.
"""

from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image, ImageOps

from app.services.image.image_validation import ImageValidationError

_ASPECT_W, _ASPECT_H = 3, 2
_LOGO_MAX_FRACTION = 0.22
_PAD_FRACTION = 0.04
_PLATE_MARGIN_FRACTION = 0.012
_PLATE_ALPHA = 217  # ~85% opaque
_QUALITY_STEPS = (None, 80, 70, 60, 50)


@dataclass(frozen=True)
class ComposedThumbnail:
    data: bytes
    width: int
    height: int
    content_type: str
    logo_applied: bool


def _to_rgb(img: Image.Image) -> Image.Image:
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        rgba = img.convert("RGBA")
        base = Image.new("RGB", rgba.size, (255, 255, 255))
        base.paste(rgba, mask=rgba.getchannel("A"))
        return base
    return img.convert("RGB")


def _cover_3_2(img: Image.Image, target_width: int) -> Image.Image:
    w, h = img.size
    want_h = w * _ASPECT_H // _ASPECT_W
    if want_h <= h:  # too tall: crop vertically, centred
        top = (h - want_h) // 2
        img = img.crop((0, top, w, top + want_h))
    else:  # too wide: crop horizontally, centred
        want_w = h * _ASPECT_W // _ASPECT_H
        left = (w - want_w) // 2
        img = img.crop((left, 0, left + want_w, h))
    w, h = img.size
    if w > target_width:  # only ever downscale
        img = img.resize((target_width, target_width * _ASPECT_H // _ASPECT_W), Image.LANCZOS)
    return img


def _apply_logo(canvas: Image.Image, logo_bytes: bytes) -> Image.Image:
    with Image.open(io.BytesIO(logo_bytes)) as raw:
        logo = ImageOps.exif_transpose(raw).convert("RGBA")
    cw, ch = canvas.size
    logo.thumbnail((int(cw * _LOGO_MAX_FRACTION), int(ch * _LOGO_MAX_FRACTION)), Image.LANCZOS)
    lw, lh = logo.size
    if lw < 1 or lh < 1:
        return canvas
    pad = round(cw * _PAD_FRACTION)
    margin = round(cw * _PLATE_MARGIN_FRACTION)
    x, y = cw - pad - lw, ch - pad - lh
    plate = Image.new("RGBA", (lw + 2 * margin, lh + 2 * margin), (255, 255, 255, _PLATE_ALPHA))
    out = canvas.convert("RGBA")
    out.alpha_composite(plate, (x - margin, y - margin))
    out.alpha_composite(logo, (x, y))
    return out.convert("RGB")


def compose_thumbnail(
    source: bytes,
    *,
    logo: bytes | None,
    target_width: int,
    jpeg_quality: int,
    max_bytes: int,
) -> ComposedThumbnail:
    try:
        with Image.open(io.BytesIO(source)) as raw:
            canvas = _cover_3_2(_to_rgb(raw), target_width)
    except Exception:  # noqa: BLE001
        raise ImageValidationError("undecodable") from None

    logo_applied = False
    if logo:
        try:
            canvas = _apply_logo(canvas, logo)
            logo_applied = True
        except Exception:  # noqa: BLE001 - a bad logo never fabricates or blocks; skip it
            logo_applied = False

    for quality in _QUALITY_STEPS:
        buf = io.BytesIO()
        canvas.save(buf, format="JPEG", quality=quality or jpeg_quality, optimize=True)
        if buf.tell() <= max_bytes:
            w, h = canvas.size
            return ComposedThumbnail(buf.getvalue(), w, h, "image/jpeg", logo_applied)
    raise ImageValidationError("too_large")
