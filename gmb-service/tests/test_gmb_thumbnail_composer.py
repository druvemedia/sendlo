"""GMB-12G-3: thumbnail composer — upper-corner logo placement by background
busyness, bounded size, no plate by default, opposite-tone halo only when
contrast is insufficient, and the top-edge image-prompt hint.

Deterministic synthetic fixtures: lossless 1200x800 backgrounds (the composer
neither crops nor resizes them) and transparent logos with known geometry, so
every assertion is about exact pixels / boxes. No network, no provider.
"""

from __future__ import annotations

import io

import pytest
from PIL import Image, ImageDraw

from app.services.image.image_prompt import GMBPostImageInput, build_image_prompt
from app.services.image.image_validation import ImageValidationError, inspect_image
from app.services.image.thumbnail_composer import (
    TREATMENT_DARK_HALO,
    TREATMENT_LIGHT_HALO,
    TREATMENT_NONE,
    UPPER_LEFT,
    UPPER_RIGHT,
    LogoInput,
    compose_thumbnail,
)

W, H = 1200, 800
PAD = 42  # 3.5% of 1200
MAX_W, MAX_H = 216, 112  # 18% x 14%
DARK, LIGHT = (20, 20, 20), (235, 235, 235)
WHITE, BLACK = (255, 255, 255), (0, 0, 0)


# ---------------------------------------------------------------- fixtures
def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def background(colour=DARK, *, noisy: str | None = None) -> bytes:
    img = Image.new("RGB", (W, H), colour)
    if noisy:
        noise = Image.effect_noise((W // 2, H // 3), 90).convert("RGB")
        img.paste(noise, (0 if noisy == "left" else W // 2, 0))
    return _png(img)


def logo(content=(300, 100), colour=WHITE, *, margin=30, gap=False) -> bytes:
    """A transparent canvas with one solid content block (optionally split by a
    transparent gap) surrounded by `margin` px of transparency."""
    cw, ch = content
    img = Image.new("RGBA", (cw + 2 * margin, ch + 2 * margin), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rectangle((margin, margin, margin + cw - 1, margin + ch - 1), fill=(*colour, 255))
    if gap:
        d.rectangle((margin + cw // 2 - 10, margin, margin + cw // 2 + 9, margin + ch - 1), fill=(0, 0, 0, 0))
    return _png(img)


def compose(bg: bytes, lg, **kw):
    return compose_thumbnail(bg, logo=lg, target_width=W, jpeg_quality=95, max_bytes=kw.get("max_bytes", 5_000_000))


def pixels(out) -> Image.Image:
    return Image.open(io.BytesIO(out.data)).convert("RGB")


def logo_box(img: Image.Image, colour, tol=40, *, side: str | None = None) -> tuple[int, int, int, int]:
    """Bounds of `colour` pixels in the top half — optionally only in one half
    (`side`), so a deliberately noisy region elsewhere is never mistaken for it."""
    mask = Image.new("L", img.size, 0)
    src, m = img.load(), mask.load()
    xs = range(0, W // 2) if side == "left" else range(W // 2, W) if side == "right" else range(W)
    for y in range(0, H // 2):
        for x in xs:
            if all(abs(a - b) <= tol for a, b in zip(src[x, y], colour)):
                m[x, y] = 255
    return mask.getbbox()


def near(a, b, tol=12) -> bool:
    return all(abs(x - y) <= tol for x, y in zip(a, b))


# ======================================================================
# A. PLACEMENT
# ======================================================================
def test_upper_left_when_upper_left_is_less_busy():
    out = compose(background(noisy="right"), logo())
    assert out.logo_corner == UPPER_LEFT
    l, t, r, b = logo_box(pixels(out), WHITE, side="left")
    assert (l, t) == (PAD, PAD) and r <= W // 2


def test_upper_right_when_upper_right_is_less_busy():
    out = compose(background(noisy="left"), logo())
    assert out.logo_corner == UPPER_RIGHT
    l, t, r, b = logo_box(pixels(out), WHITE, side="right")
    assert (r, t) == (W - PAD, PAD) and l >= W // 2


def test_an_exact_tie_goes_upper_right():
    out = compose(background(DARK), logo())  # flat: identical busyness
    assert out.logo_corner == UPPER_RIGHT


@pytest.mark.parametrize("noisy", [None, "left", "right"])
def test_never_bottom_and_never_centred(noisy):
    out = compose(background(noisy=noisy), logo())
    img = pixels(out)
    l, t, r, b = logo_box(img, WHITE, side="left" if out.logo_corner == UPPER_LEFT else "right")
    assert b <= PAD + MAX_H + 1  # in the top strip only
    assert r <= W // 2 or l >= W // 2  # one side: never straddling the centre (no top-centre)
    lower = Image.new("RGB", (W, H // 2))
    lower.paste(img.crop((0, H // 2, W, H)))
    assert not any(near(p, WHITE, 40) for p in lower.resize((120, 40)).getdata())  # nothing in the lower half


def test_logo_stays_inside_the_padding_and_keeps_its_aspect_ratio():
    l, t, r, b = logo_box(pixels(compose(background(), logo((300, 100)))), WHITE)
    assert l >= PAD and t >= PAD and r <= W - PAD and b <= H - PAD
    assert (r - l, b - t) == (MAX_W, 72)  # 300x100 -> fit 216 wide, 3:1 kept


def test_a_small_logo_is_never_upscaled():
    l, t, r, b = logo_box(pixels(compose(background(), logo((40, 20)))), WHITE)
    assert (r - l, b - t) == (40, 20)


@pytest.mark.parametrize("content,expect", [((800, 100), (MAX_W, 27)), ((100, 400), (28, MAX_H))],
                         ids=["wide-8to1", "tall-1to4"])
def test_extreme_aspect_logos_respect_both_bounds(content, expect):
    l, t, r, b = logo_box(pixels(compose(background(), logo(content))), WHITE)
    assert r - l <= MAX_W and b - t <= MAX_H
    assert abs((r - l) - expect[0]) <= 1 and abs((b - t) - expect[1]) <= 1


def test_the_transparent_margin_is_not_sized_or_placed_as_content():
    # 30 px of transparent margin must not shrink the content or push it inwards
    l, t, _, _ = logo_box(pixels(compose(background(noisy="right"), logo((300, 100), margin=200))), WHITE,
                          side="left")
    assert (l, t) == (PAD, PAD)


def test_persisted_content_box_is_honoured_without_mutating_the_asset():
    raw = logo((300, 100), margin=30)
    box = {"left": 30, "top": 30, "right": 330, "bottom": 130, "width": 300, "height": 100,
           "canvas_width": 360, "canvas_height": 160}
    out = compose(background(noisy="right"), LogoInput(data=raw, content_box=box))
    assert logo_box(pixels(out), WHITE, side="left")[:2] == (PAD, PAD)
    assert raw == logo((300, 100), margin=30)  # the asset bytes are untouched


# ======================================================================
# B. CONTRAST
# ======================================================================
def test_white_logo_on_dark_gets_no_treatment_and_no_rectangle():
    out = compose(background(DARK), logo(gap=True))
    assert out.logo_treatment == TREATMENT_NONE
    img = pixels(out)
    l, t, r, b = logo_box(img, WHITE)
    assert near(img.getpixel(((l + r) // 2, (t + b) // 2)), DARK)  # the transparent gap shows the background
    assert near(img.getpixel((l - 3, t + 5)), DARK) and near(img.getpixel((r + 3, b - 5)), DARK)  # no plate


def test_black_logo_on_light_gets_no_treatment():
    out = compose(background(LIGHT), logo(colour=BLACK))
    assert out.logo_treatment == TREATMENT_NONE
    img = pixels(out)
    l, t, r, b = logo_box(img, BLACK)
    assert near(img.getpixel((l - 3, t + 5)), LIGHT)


def test_white_logo_on_light_gets_a_dark_halo_and_stays_white():
    out = compose(background(LIGHT), logo())
    assert out.logo_treatment == TREATMENT_DARK_HALO
    img = pixels(out)
    l, t, r, b = logo_box(img, WHITE, tol=8)
    assert near(img.getpixel(((l + r) // 2, (t + b) // 2)), WHITE, 6)  # never recoloured
    edge = img.getpixel((l - 2, (t + b) // 2))  # upper-right logo (tie): probe its inner side
    assert sum(edge) < sum(LIGHT) - 60  # a darker fringe right outside the logo
    assert near(img.getpixel((l - 60, (t + b) // 2)), LIGHT)  # ...that fades out: not a sticker/plate


def test_black_logo_on_dark_gets_a_light_halo():
    out = compose(background(DARK), logo(colour=BLACK))
    assert out.logo_treatment == TREATMENT_LIGHT_HALO
    img = pixels(out)
    cx, cy = W - PAD - MAX_W // 2, PAD + 36  # upper-right (tie), 216x72
    assert near(img.getpixel((cx, cy)), BLACK, 10)  # the logo itself is untouched
    assert sum(img.getpixel((W - PAD + 2, cy))) > sum(DARK) + 60  # lighter fringe outside it


def test_the_halo_follows_the_logo_shape_not_a_box():
    img = pixels(compose(background(LIGHT), logo(gap=True)))
    l, t, r, b = logo_box(img, WHITE, tol=8)
    far_corner = img.getpixel((l - 25, b + 25))
    assert near(far_corner, LIGHT, 20)  # beyond the feathered fringe the image is untouched


def test_metadata_luminance_is_used_instead_of_re_measuring():
    raw = logo()  # white pixels, but the caller's 12G-2 metadata says "dark logo"
    out = compose(background(DARK), LogoInput(data=raw, luminance=10.0))
    assert out.logo_treatment == TREATMENT_LIGHT_HALO


def test_a_logo_without_opaque_pixels_after_shrinking_is_still_handled():
    faint = Image.new("RGBA", (400, 200), (255, 255, 255, 0))
    ImageDraw.Draw(faint).rectangle((50, 50, 350, 150), fill=(255, 255, 255, 120))  # all below the content alpha
    out = compose(background(DARK), _png(faint))
    assert out.logo_applied is False  # no visible content: skipped, never fatal
    assert (out.width, out.height) == (W, H)


# ======================================================================
# C/D. SOURCE + TRANSPARENCY + FAILURE (composer level)
# ======================================================================
def test_plain_bytes_still_work_and_undecodable_logo_is_skipped():
    bg = background()
    assert compose(bg, logo()).logo_applied is True
    bad = compose(bg, b"not an image")
    assert bad.logo_applied is False and bad.logo_corner is None and bad.data == compose(bg, None).data


def test_opaque_logo_without_alpha_is_placed_as_a_whole():
    opaque = Image.new("RGB", (300, 100), (200, 30, 30))
    out = compose(background(noisy="right"), _png(opaque))
    l, t, r, b = logo_box(pixels(out), (200, 30, 30))
    assert (l, t, r - l, b - t) == (PAD, PAD, MAX_W, 72)


# ======================================================================
# E. PROMPT
# ======================================================================
def _prompt() -> str:
    return build_image_prompt(GMBPostImageInput.from_grounded(
        topic_kind="MANUAL", topic_label="Hair coloring", google_category="Beauty Parlour", brand_tone=None))


def test_prompt_asks_for_uncluttered_top_edge_space_without_a_fixed_corner():
    p = _prompt().lower()
    assert "top edge" in p and "upper-left" in p and "upper-right" in p
    assert "bottom-right" not in p and "bottom right" not in p


def test_prompt_never_asks_for_a_logo():
    p = _prompt().lower()
    assert "logo" in p  # only inside the existing prohibition ("...watermarks or logos")
    assert "no words, letters, numbers, captions, slogans, labels, hashtags, keyword lists, watermarks or logos" in p
    for bad in ("draw the logo", "include the logo", "business logo", "brand logo", "add a logo"):
        assert bad not in p


# ======================================================================
# F. REGRESSION
# ======================================================================
def test_output_stays_a_1200x800_jpeg_and_the_size_cap_still_applies():
    out = compose(background(noisy="left"), logo())
    info = inspect_image(out.data, max_bytes=5_242_880, min_dimension=400, max_dimension=4096, check_blank=False)
    assert (out.width, out.height, out.content_type, info.format) == (W, H, "image/jpeg", "JPEG")
    with pytest.raises(ImageValidationError) as e:
        compose(background(noisy="left"), logo(), max_bytes=500)
    assert e.value.reason == "too_large"


def test_no_logo_output_is_unchanged_by_this_phase():
    out = compose(background(), None)
    assert (out.logo_applied, out.logo_corner, out.logo_treatment) == (False, None, None)


def test_composition_is_deterministic():
    bg, lg = background(noisy="left"), logo()
    assert compose(bg, lg).data == compose(bg, lg).data
