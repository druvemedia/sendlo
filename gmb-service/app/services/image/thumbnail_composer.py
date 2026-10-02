"""GMB-10D: deterministic thumbnail composition.

Pipeline: take the CLEAN generated image -> crop/resize to a 3:2 landscape
canvas -> optionally composite the verified brand logo programmatically ->
encode a bounded JPEG. The logo is never asked of the model, never
recreated, and never drawn as text. Composition always starts from the
clean source bytes (never from a previously composed file), so a retry can
never stack a second logo on top of a first. Same inputs produce the same
bytes.

GMB-12G-3 logo rendering (the logo's VISIBLE content, i.e. its trimmed content
box, is what is sized and placed — transparent canvas never counts):
  * bounds: at most `_LOGO_MAX_W` of the canvas width AND `_LOGO_MAX_H` of its
    height, aspect ratio preserved, never upscaled, never clipped;
  * placement: an UPPER corner only, `_PAD_FRACTION` of the width from the
    edges. Both logo-sized candidate regions are measured (luminance standard
    deviation, Pillow `ImageStat`) and the less busy one wins; an exact tie goes
    to upper-right. Deterministic: no randomness, no CV/ML, no AI;
  * contrast: the logo is drawn transparently over the image — there is no
    plate. Only when the logo's content luminance is within
    `_MIN_LUMA_CONTRAST` of the background under it is a soft opposite-tone
    halo (dark for a light logo, light for a dark one) drawn beneath it, shaped
    from the logo's own alpha, so a transparent logo never becomes a rectangle
    and the logo pixels themselves are never recoloured.
Any logo problem skips the logo (`logo_applied=False`); it never fails a
thumbnail.
"""

from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image, ImageFilter, ImageOps, ImageStat

from app.services.image.image_validation import ImageValidationError

_ASPECT_W, _ASPECT_H = 3, 2
_LOGO_MAX_W = 0.18  # of the canvas width
_LOGO_MAX_H = 0.14  # of the canvas height
_PAD_FRACTION = 0.035  # ~42 px on a 1200 px canvas
_CONTENT_ALPHA = 128  # a logo pixel at least this opaque is content
_MIN_LUMA_CONTRAST = 72  # below this |logo - background| luma, add a halo
_HALO_GROW_FRACTION = 0.03  # of the rendered logo's shorter side
_HALO_ALPHA = 150  # ~60% at the core, feathered outwards
_QUALITY_STEPS = (None, 80, 70, 60, 50)

UPPER_LEFT = "upper_left"
UPPER_RIGHT = "upper_right"
TREATMENT_NONE = "none"
TREATMENT_DARK_HALO = "dark_halo"
TREATMENT_LIGHT_HALO = "light_halo"


@dataclass(frozen=True)
class LogoInput:
    """The logo bytes plus, when the caller has it FOR THESE BYTES, the GMB-12G-2
    metadata (content luminance 0-255 and content box), so nothing is re-analysed.
    Missing metadata is measured from the pixels (cheap: logos are <= 512 px)."""

    data: bytes
    luminance: float | None = None
    content_box: dict | None = None


@dataclass(frozen=True)
class ComposedThumbnail:
    data: bytes
    width: int
    height: int
    content_type: str
    logo_applied: bool
    # GMB-12G-3: where/how the logo was drawn (internal logging only).
    logo_corner: str | None = None
    logo_treatment: str | None = None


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


def _content(logo: Image.Image, box: dict | None) -> Image.Image:
    """The visible content of the logo: its persisted content box when it fits
    this image, else the bounds of its opaque pixels. Never mutates the asset."""
    w, h = logo.size
    if box and box.get("canvas_width") == w and box.get("canvas_height") == h:
        bounds = (box["left"], box["top"], box["right"], box["bottom"])
    else:
        bounds = logo.getchannel("A").point(lambda a: 255 if a >= _CONTENT_ALPHA else 0).getbbox()
    if not bounds or bounds[2] <= bounds[0] or bounds[3] <= bounds[1]:
        raise ValueError("logo has no visible content")
    return logo.crop(bounds)


def _luma(img: Image.Image, mask: Image.Image | None = None) -> float:
    if mask is not None and mask.getbbox() is None:  # no fully-opaque pixel: use the whole area
        mask = None
    return ImageStat.Stat(img.convert("L"), mask=mask).mean[0]


def _busyness(canvas: Image.Image, box: tuple[int, int, int, int]) -> float:
    return ImageStat.Stat(canvas.crop(box).convert("L")).stddev[0]


def _halo(logo: Image.Image, colour: tuple[int, int, int]) -> tuple[Image.Image, int]:
    """A soft, feathered shape grown from the logo's own alpha (never a box)."""
    grow = max(2, round(min(logo.size) * _HALO_GROW_FRACTION) + 2)
    pad = grow * 3
    alpha = Image.new("L", (logo.width + 2 * pad, logo.height + 2 * pad), 0)
    alpha.paste(logo.getchannel("A"), (pad, pad))
    alpha = alpha.filter(ImageFilter.MaxFilter(2 * (grow // 2) + 1)).filter(ImageFilter.GaussianBlur(grow))
    alpha = alpha.point(lambda a: a * _HALO_ALPHA // 255)
    halo = Image.new("RGBA", alpha.size, (*colour, 0))
    halo.putalpha(alpha)
    return halo, pad


def _apply_logo(canvas: Image.Image, logo_in: LogoInput) -> tuple[Image.Image, str, str]:
    with Image.open(io.BytesIO(logo_in.data)) as raw:
        logo = ImageOps.exif_transpose(raw).convert("RGBA")
    logo = _content(logo, logo_in.content_box)
    cw, ch = canvas.size
    logo.thumbnail((int(cw * _LOGO_MAX_W), int(ch * _LOGO_MAX_H)), Image.LANCZOS)  # shrink-only
    lw, lh = logo.size
    if lw < 1 or lh < 1:
        raise ValueError("logo too small to render")
    pad = round(cw * _PAD_FRACTION)
    y = pad
    left_box = (pad, y, pad + lw, y + lh)
    right_box = (cw - pad - lw, y, cw - pad, y + lh)
    if _busyness(canvas, left_box) < _busyness(canvas, right_box):
        corner, x = UPPER_LEFT, left_box[0]
    else:  # less busy, or an exact tie
        corner, x = UPPER_RIGHT, right_box[0]

    mask = logo.getchannel("A").point(lambda a: 255 if a >= _CONTENT_ALPHA else 0)
    logo_luma = logo_in.luminance if logo_in.luminance is not None else _luma(logo, mask)
    region = canvas.crop((x, y, x + lw, y + lh))
    background_luma = _luma(region, mask)  # only where the logo's content will sit

    out = canvas.convert("RGBA")
    treatment = TREATMENT_NONE
    if abs(logo_luma - background_luma) < _MIN_LUMA_CONTRAST:
        light_logo = logo_luma >= 128
        treatment = TREATMENT_DARK_HALO if light_logo else TREATMENT_LIGHT_HALO
        halo, hpad = _halo(logo, (0, 0, 0) if light_logo else (255, 255, 255))
        layer = Image.new("RGBA", out.size, (0, 0, 0, 0))
        layer.paste(halo, (x - hpad, y - hpad))  # clipped at the canvas edge; only the soft fringe
        out = Image.alpha_composite(out, layer)
    out.alpha_composite(logo, (x, y))
    return out.convert("RGB"), corner, treatment


def compose_thumbnail(
    source: bytes,
    *,
    logo: bytes | LogoInput | None,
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
    corner = treatment = None
    logo_in = LogoInput(data=logo) if isinstance(logo, bytes) else logo
    if logo_in and logo_in.data:
        try:
            canvas, corner, treatment = _apply_logo(canvas, logo_in)
            logo_applied = True
        except Exception:  # noqa: BLE001 - a bad logo never fabricates or blocks; skip it
            logo_applied, corner, treatment = False, None, None

    for quality in _QUALITY_STEPS:
        buf = io.BytesIO()
        canvas.save(buf, format="JPEG", quality=quality or jpeg_quality, optimize=True)
        if buf.tell() <= max_bytes:
            w, h = canvas.size
            return ComposedThumbnail(buf.getvalue(), w, h, "image/jpeg", logo_applied, corner, treatment)
    raise ImageValidationError("too_large")
