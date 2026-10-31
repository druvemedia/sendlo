"""GMB-PHOTOS-1: `normalize_photo` — pure, no I/O. Every accepted upload becomes a
fresh, metadata-free JPEG inside Google's limits; every unusable one is refused with a
stable reason code."""

from __future__ import annotations

import io

import pytest
from PIL import Image

from app.services.image.photo_normalizer import PHOTO_REJECTION_MESSAGES, PhotoValidationError, normalize_photo
from tests.image_test_utils import make_image

LIMITS = dict(max_input_dimension=10000, max_dimension=3072, min_dimension=250, min_bytes=10_240, max_bytes=5_242_880)


def _norm(raw: bytes, **over):
    return normalize_photo(raw, **{**LIMITS, **over})


def _reason(raw: bytes, **over) -> str:
    with pytest.raises(PhotoValidationError) as info:
        _norm(raw, **over)
    return info.value.reason


def _open(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    img.load()
    return img


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP"])
def test_supported_formats_become_a_jpeg_within_googles_limits(fmt):
    out = _norm(make_image(900, 600, fmt=fmt))
    img = _open(out.data)
    assert img.format == "JPEG" and out.content_type == "image/jpeg"
    assert (out.width, out.height) == img.size == (900, 600)
    assert 10_240 <= len(out.data) <= 5_242_880


def test_metadata_is_stripped_and_orientation_applied():
    img = Image.effect_noise((800, 400), 60).convert("RGB")
    exif = Image.Exif()
    exif[0x010F] = "SecretCameraMaker"  # Make
    exif[0x0112] = 6  # Orientation: rotate 90 CW
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes())
    out = _norm(buf.getvalue())
    assert b"SecretCameraMaker" not in out.data
    assert len(_open(out.data).getexif()) == 0
    assert (out.width, out.height) == (400, 800)  # the rotation was applied, not carried as metadata


def test_transparency_is_flattened_onto_white():
    rgba = Image.effect_noise((600, 600), 60).convert("RGBA")
    rgba.putalpha(0)  # fully transparent
    buf = io.BytesIO()
    rgba.save(buf, format="PNG")
    raw = buf.getvalue()
    out = _norm(raw, min_bytes=1)  # a uniform white image is tiny; size floor checked separately
    img = _open(out.data)
    assert img.mode == "RGB" and img.getpixel((10, 10)) == (255, 255, 255)


def test_large_images_are_shrunk_to_the_max_dimension_keeping_aspect():
    out = _norm(make_image(4000, 2000))
    assert (out.width, out.height) == (3072, 1536)


@pytest.mark.parametrize(
    "raw, reason",
    [
        (b"", "empty"),
        (b"<svg xmlns='http://www.w3.org/2000/svg'></svg>", "markup_not_image"),
        (b"\xef\xbb\xbf  <html><script>x</script></html>", "markup_not_image"),
        (b"definitely not an image", "not_an_image"),
    ],
)
def test_non_images_are_refused(raw, reason):
    assert _reason(raw) == reason


def test_unsupported_formats_are_refused():
    for fmt in ("GIF", "BMP", "TIFF"):
        assert _reason(make_image(600, 600, fmt=fmt)) == "unsupported_format"


def test_truncated_image_is_corrupt():
    raw = make_image(900, 600)
    assert _reason(raw[: len(raw) // 2]) == "corrupt_image"


def test_googles_minimum_short_edge_is_enforced():
    assert _reason(make_image(249, 800)) == "too_small"
    assert _norm(make_image(250, 800)).width == 250


def test_extreme_aspect_shrunk_below_minimum_is_refused():
    # 9000x300 shrinks to 3072x102 — below Google's 250 px short edge
    assert _reason(make_image(9000, 300), max_input_dimension=10000) == "too_small"


def test_oversized_dimensions_are_refused_before_decoding():
    assert _reason(make_image(3000, 300), max_input_dimension=2000) == "too_large_dimensions"


def test_decompression_bombs_are_refused(monkeypatch):
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100_000)
    assert _reason(make_image(500, 500)) == "too_many_pixels"


def test_flat_images_below_googles_byte_floor_are_refused():
    flat = make_image(300, 300, noise=False)
    assert _reason(flat) == "too_little_detail"


def test_files_that_cannot_fit_the_byte_ceiling_are_refused():
    assert _reason(make_image(2000, 2000), max_bytes=20_000) == "too_complex"


def test_first_frame_of_an_animation_is_used():
    frames = [Image.effect_noise((400, 400), 60).convert("RGB") for _ in range(3)]
    buf = io.BytesIO()
    frames[0].save(buf, format="WEBP", save_all=True, append_images=frames[1:])
    out = _norm(buf.getvalue())
    assert (out.width, out.height) == (400, 400)


def test_every_reason_has_an_owner_facing_message():
    for reason in ("empty", "markup_not_image", "not_an_image", "corrupt_image", "unsupported_format", "too_small",
                   "too_large_dimensions", "too_many_pixels", "too_complex", "too_little_detail"):
        assert PHOTO_REJECTION_MESSAGES[reason]
