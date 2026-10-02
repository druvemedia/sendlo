"""GMB-12G-2: deterministic, local analysis + background keying of an owner's
NORMALISED logo (the PNG `logo_normalizer` produced — already bounded to
`GMB_LOGO_MAX_DIMENSION`, metadata-free, EXIF-applied). Pillow only: no AI, no
network, no segmentation model, no NumPy/OpenCV.

Priority (never force a destructive change just to get transparency):

  1. TRANSPARENT_ORIGINAL — the logo already has meaningful alpha: kept exactly
     (re-encoded, alpha preserved), never keyed.
  2. BACKGROUND_REMOVED — an opaque logo whose BORDER is one uniform colour:
     that colour is flood-filled from the image EDGES only (pixels connected to
     the border), so an interior region of the same colour that does not touch
     the outer background (a white letter counter inside a ring) survives.
     A colour is never replaced globally.
  3. BACKGROUND_KEPT — the border is not uniform (gradient, photo, texture), or
     keying would leave (almost) nothing / remove (almost) nothing: the
     normalised original is the usable logo; no derived asset.
  4. FAILED — the bytes cannot be decoded, or the logo has no visible content.

The derived image keeps the original canvas size (no trim, no rescale): the
trimmed content box is METADATA for the compositor (12G-3), so composition is
unchanged by this phase. Luminance is measured on the content pixels only.
"""

from __future__ import annotations

import io
from collections import deque
from dataclasses import dataclass

from PIL import Image

STATUS_TRANSPARENT_ORIGINAL = "TRANSPARENT_ORIGINAL"
STATUS_BACKGROUND_REMOVED = "BACKGROUND_REMOVED"
STATUS_BACKGROUND_KEPT = "BACKGROUND_KEPT"
STATUS_FAILED = "FAILED"

# A pixel this transparent or more is "canvas", not content.
_CONTENT_ALPHA = 128
# Meaningful transparency: at least this share of the canvas is see-through.
_MIN_TRANSPARENT_SHARE = 0.01
# Border uniformity: this share of border pixels within `_BORDER_TOLERANCE` of
# the estimated background colour (max channel difference, 0-255).
_BORDER_TOLERANCE = 24
_MIN_UNIFORM_BORDER_SHARE = 0.97
# Flood fill: a pixel joins the background when within this distance of it.
_FILL_TOLERANCE = 32
# Keying must leave real content and remove a real background.
_MIN_FOREGROUND_SHARE = 0.005
_MIN_REMOVED_SHARE = 0.01


@dataclass(frozen=True)
class LogoBox:
    left: int
    top: int
    right: int  # exclusive
    bottom: int  # exclusive
    canvas_width: int
    canvas_height: int

    def as_dict(self) -> dict:
        return {
            "left": self.left, "top": self.top, "right": self.right, "bottom": self.bottom,
            "width": self.right - self.left, "height": self.bottom - self.top,
            "canvas_width": self.canvas_width, "canvas_height": self.canvas_height,
        }


@dataclass(frozen=True)
class LogoProcessingResult:
    status: str
    derived_png: bytes | None  # the composite-ready RGBA PNG, or None (use the original)
    luminance: float | None  # 0-255, of the content pixels of the usable logo
    box: LogoBox | None  # content bounds of the usable logo

    @property
    def mode(self) -> str:
        return self.status.lower()


def _failed() -> LogoProcessingResult:
    return LogoProcessingResult(status=STATUS_FAILED, derived_png=None, luminance=None, box=None)


def _distance(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]), abs(a[2] - b[2]))


def _border_coords(w: int, h: int) -> list[tuple[int, int]]:
    coords = [(x, 0) for x in range(w)]
    if h > 1:
        coords += [(x, h - 1) for x in range(w)]
    coords += [(0, y) for y in range(1, h - 1)]
    if w > 1:
        coords += [(w - 1, y) for y in range(1, h - 1)]
    return coords


def _median(values: list[int]) -> int:
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


def _content_stats(rgba: Image.Image) -> tuple[float | None, LogoBox | None]:
    """Alpha-weighted luma of the content pixels and their bounding box."""
    w, h = rgba.size
    alpha = rgba.getchannel("A")
    bbox = alpha.point(lambda a: 255 if a >= _CONTENT_ALPHA else 0).getbbox()
    if bbox is None:
        return None, None
    px = rgba.load()
    total = weight = 0.0
    for y in range(bbox[1], bbox[3]):
        for x in range(bbox[0], bbox[2]):
            r, g, b, a = px[x, y]
            if a >= _CONTENT_ALPHA:
                total += (0.299 * r + 0.587 * g + 0.114 * b) * a
                weight += a
    luminance = round(total / weight, 1) if weight else None
    return luminance, LogoBox(bbox[0], bbox[1], bbox[2], bbox[3], w, h)


def _encode(rgba: Image.Image) -> bytes:
    clean = Image.new("RGBA", rgba.size)  # fresh canvas: no metadata
    clean.paste(rgba)
    buf = io.BytesIO()
    clean.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _key_background(rgba: Image.Image) -> Image.Image | None:
    """Edge-connected flood fill of a uniform border colour. Returns the keyed
    RGBA image, or None when keying is not safe."""
    w, h = rgba.size
    px = rgba.load()
    border = _border_coords(w, h)
    colours = [px[x, y] for x, y in border]
    bg = (_median([c[0] for c in colours]), _median([c[1] for c in colours]), _median([c[2] for c in colours]))
    uniform = sum(1 for c in colours if _distance(c, bg) <= _BORDER_TOLERANCE)
    if uniform < _MIN_UNIFORM_BORDER_SHARE * len(colours):
        return None  # gradient / photo / textured or multi-colour border

    removed = bytearray(w * h)  # 1 = background reachable from an edge
    queue: deque[tuple[int, int]] = deque()
    for x, y in border:
        if _distance(px[x, y], bg) <= _FILL_TOLERANCE and not removed[y * w + x]:
            removed[y * w + x] = 1
            queue.append((x, y))
    while queue:
        x, y = queue.popleft()
        for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if 0 <= nx < w and 0 <= ny < h and not removed[ny * w + nx] and _distance(px[nx, ny], bg) <= _FILL_TOLERANCE:
                removed[ny * w + nx] = 1
                queue.append((nx, ny))

    n_removed = sum(removed)
    area = w * h
    if n_removed < _MIN_REMOVED_SHARE * area or (area - n_removed) < _MIN_FOREGROUND_SHARE * area:
        return None  # nothing to remove, or the "logo" is the background itself

    out = rgba.copy()
    opx = out.load()
    for y in range(h):
        row = y * w
        for x in range(w):
            if removed[row + x]:
                opx[x, y] = (0, 0, 0, 0)
            else:
                # minimal feathering: only a foreground pixel touching the removed
                # background, and only as far as it still resembles the background
                touches = (
                    (x > 0 and removed[row + x - 1]) or (x < w - 1 and removed[row + x + 1])
                    or (y > 0 and removed[row - w + x]) or (y < h - 1 and removed[row + w + x])
                )
                if touches:
                    r, g, b, a = opx[x, y]
                    soft = min(255, int(255 * _distance((r, g, b), bg) / (2 * _FILL_TOLERANCE)))
                    opx[x, y] = (r, g, b, min(a, max(soft, _CONTENT_ALPHA)))
    return out


def process_logo(png: bytes | None) -> LogoProcessingResult:
    """Pure, deterministic, bounded by the normaliser's limits. Never raises."""
    if not png:
        return _failed()
    try:
        with Image.open(io.BytesIO(png)) as img:
            img.load()
            rgba = img.convert("RGBA")
    except Exception:  # noqa: BLE001 - undecodable stored object
        return _failed()

    try:
        w, h = rgba.size
        alpha = rgba.getchannel("A")
        transparent = alpha.histogram()[:_CONTENT_ALPHA]
        if sum(transparent) >= _MIN_TRANSPARENT_SHARE * w * h:
            luminance, box = _content_stats(rgba)
            if box is None:
                return _failed()  # fully transparent: nothing to show
            return LogoProcessingResult(STATUS_TRANSPARENT_ORIGINAL, _encode(rgba), luminance, box)

        keyed = _key_background(rgba)
        if keyed is not None:
            luminance, box = _content_stats(keyed)
            if box is not None:
                return LogoProcessingResult(STATUS_BACKGROUND_REMOVED, _encode(keyed), luminance, box)

        luminance, box = _content_stats(rgba)
        return LogoProcessingResult(STATUS_BACKGROUND_KEPT, None, luminance, box)
    except Exception:  # noqa: BLE001 - never let an enhancement break a logo
        return _failed()
