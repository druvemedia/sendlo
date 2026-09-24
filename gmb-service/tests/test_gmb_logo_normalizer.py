"""GMB-10D.2: upload-time logo normalisation — pure, no DB/HTTP. Every
accepted upload must come out as a fresh, metadata-free, bounded PNG; every
unsafe or malformed input must be rejected with a stable reason."""

from __future__ import annotations

import io
import struct
import zlib

import pytest
from PIL import Image, PngImagePlugin

from app.services.image.logo_normalizer import LogoValidationError, normalize_logo

_KW = dict(max_input_dimension=4096, max_dimension=512, min_dimension=16, max_output_bytes=2_097_152)
_DEFAULT_MAX_IMAGE_PIXELS = Image.MAX_IMAGE_PIXELS


def _norm(raw, **over):
    return normalize_logo(raw, **{**_KW, **over})


def _reason(raw, **over) -> str:
    with pytest.raises(LogoValidationError) as e:
        _norm(raw, **over)
    return e.value.reason


def _encode(img: Image.Image, fmt="PNG", **save) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format=fmt, **save)
    return buf.getvalue()


def _solid(w=200, h=100, color=(200, 30, 30), mode="RGB") -> Image.Image:
    return Image.new(mode, (w, h), color)


def _out(raw, **over) -> Image.Image:
    return Image.open(io.BytesIO(_norm(raw, **over).data))


def _png_declaring(w: int, h: int) -> bytes:
    """A tiny valid-looking PNG whose IHDR declares a huge canvas (CRC fixed):
    the classic 'small file, enormous image' decompression-bomb shape."""
    base = _encode(_solid(8, 8))
    ihdr_at = base.index(b"IHDR")
    body = struct.pack(">II", w, h) + base[ihdr_at + 12: ihdr_at + 17]
    crc = struct.pack(">I", zlib.crc32(b"IHDR" + body))
    return base[:ihdr_at + 4] + body + crc + base[ihdr_at + 4 + 13 + 4:]


# ---------------------------------------------------------------- accepted
@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP"])
def test_supported_formats_are_normalised_to_png(fmt):
    result = _norm(_encode(_solid(300, 200), fmt))
    img = Image.open(io.BytesIO(result.data))
    assert img.format == "PNG" and result.content_type == "image/png"
    assert (img.width, img.height) == (result.width, result.height) == (300, 200)


def test_oversized_dimensions_are_shrunk_but_small_ones_are_never_upscaled():
    big = _norm(_encode(_solid(2000, 1000)))
    assert max(big.width, big.height) == 512 and big.width / big.height == 2.0  # aspect kept
    small = _norm(_encode(_solid(100, 50)))
    assert (small.width, small.height) == (100, 50)


def test_normalisation_is_deterministic():
    raw = _encode(_solid(300, 200))
    assert _norm(raw).data == _norm(raw).data


# ---------------------------------------------------------------- rejected
@pytest.mark.parametrize(
    "payload",
    [
        b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><script>alert(1)</script></svg>',
        b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"/>',
        b"<!DOCTYPE html><html><body><script>steal()</script></body></html>",
        b"   \n\t<html><script>x</script></html>",  # leading whitespace
        b"\xef\xbb\xbf<svg/>",  # UTF-8 BOM then markup
        b"<script>alert(1)</script>",
    ],
)
def test_svg_html_and_script_payloads_are_rejected_before_any_image_library(payload):
    assert _reason(payload) == "markup_not_image"


def test_empty_and_random_bytes_are_rejected():
    assert _reason(b"") == "empty"
    assert _reason(b"this is definitely not an image, just text") == "not_an_image"
    assert _reason(bytes(range(256)) * 20) == "not_an_image"


def test_truncated_image_is_rejected_as_corrupt():
    assert _reason(_encode(_solid(300, 200), "PNG")[:-40]) in {"corrupt_image", "not_an_image"}


@pytest.mark.parametrize("fmt", ["GIF", "BMP", "TIFF"])
def test_other_image_formats_are_unsupported(fmt):
    assert _reason(_encode(_solid(64, 64), fmt)) == "unsupported_format"


def test_polyglot_payload_appended_to_a_valid_image_does_not_survive():
    raw = _encode(_solid(64, 64)) + b"<script>alert('pwned')</script><?php system($_GET['c']); ?>"
    out = _norm(raw).data
    assert b"<script" not in out and b"<?php" not in out and b"pwned" not in out
    assert Image.open(io.BytesIO(out)).format == "PNG"


def test_dimensions_below_the_floor_or_above_the_ceiling_are_rejected():
    assert _reason(_encode(_solid(8, 8))) == "too_small"
    assert _reason(_encode(_solid(5000, 40))) == "too_large_dimensions"


def test_output_larger_than_the_stored_logo_cap_is_rejected():
    noisy = _encode(Image.effect_noise((400, 400), 90).convert("RGB"))
    assert _reason(noisy, max_output_bytes=1000) == "too_complex"


# ---------------------------------------------------------------- bomb safety
def test_small_file_declaring_an_enormous_canvas_is_rejected_from_the_header():
    assert _reason(_png_declaring(50000, 50000)) == "too_many_pixels"  # > 2x MAX_IMAGE_PIXELS
    assert _reason(_png_declaring(9000, 9000)) == "too_large_dimensions"  # under Pillow's limit, over ours


def test_oversized_canvas_is_rejected_without_decoding_any_pixels(monkeypatch):
    raw = _png_declaring(9000, 9000)  # build the fixture BEFORE breaking pixel decode

    def boom(self, *a, **k):
        raise AssertionError("pixel decode must not happen for an over-limit header")

    monkeypatch.setattr(Image.Image, "load", boom)
    assert _reason(raw) == "too_large_dimensions"


def test_pillow_pixel_limit_is_left_at_its_default_and_warning_filters_do_not_leak():
    import warnings

    before = list(warnings.filters)
    _norm(_encode(_solid(64, 64)))
    _reason(_png_declaring(50000, 50000))
    assert Image.MAX_IMAGE_PIXELS == _DEFAULT_MAX_IMAGE_PIXELS and Image.MAX_IMAGE_PIXELS is not None
    assert warnings.filters == before  # the bomb-warning escalation was scoped to the call


# ---------------------------------------------------------------- metadata / orientation / alpha / animation
def test_exif_icc_and_text_metadata_are_stripped():
    exif = Image.Exif()
    exif[0x010F] = "SecretCameraMaker"
    exif[0x0131] = "SecretSoftware"
    exif[0x9286] = "secret user comment"
    jpeg = _encode(_solid(120, 80), "JPEG", exif=exif, icc_profile=b"FAKE-ICC-" * 20)
    assert b"SecretCameraMaker" in jpeg  # the fixture really carries metadata

    out_bytes = _norm(jpeg).data
    out = Image.open(io.BytesIO(out_bytes))
    assert not out.getexif() and "exif" not in out.info and "icc_profile" not in out.info
    for secret in (b"SecretCameraMaker", b"SecretSoftware", b"secret user comment", b"FAKE-ICC"):
        assert secret not in out_bytes

    info = PngImagePlugin.PngInfo()
    info.add_text("Comment", "png-secret-comment")
    info.add_text("Author", "someone@example.com")
    png_out = _norm(_encode(_solid(120, 80), "PNG", pnginfo=info)).data
    assert b"png-secret-comment" not in png_out and b"someone@example.com" not in png_out
    assert not Image.open(io.BytesIO(png_out)).text


def test_exif_orientation_is_applied_before_stripping():
    exif = Image.Exif()
    exif[0x0112] = 6  # 90 degrees: a 200x100 file is meant to be displayed 100x200
    raw = _encode(_solid(200, 100), "JPEG", exif=exif)
    assert Image.open(io.BytesIO(raw)).size == (200, 100)
    result = _norm(raw)
    assert (result.width, result.height) == (100, 200)
    assert not Image.open(io.BytesIO(result.data)).getexif()  # and the tag itself is gone


def test_transparency_is_preserved_for_rgba_and_palette_pngs():
    rgba = Image.new("RGBA", (64, 64), (255, 0, 0, 255))
    rgba.paste((0, 0, 0, 0), (0, 0, 32, 64))  # left half fully transparent
    out = _out(_encode(rgba))
    assert out.mode == "RGBA"
    assert out.getpixel((5, 5))[3] == 0 and out.getpixel((60, 5))[3] == 255

    pal = Image.new("P", (64, 64), 0)
    pal.putpalette([255, 0, 0, 0, 255, 0] + [0] * 250)
    pal.paste(1, (0, 0, 32, 64))
    out2 = _out(_encode(pal, "PNG", transparency=1))  # palette index 1 is transparent
    assert out2.mode == "RGBA" and out2.getpixel((5, 5))[3] == 0 and out2.getpixel((60, 5))[3] == 255


def test_fully_opaque_input_is_stored_as_rgb_and_reports_no_alpha():
    result = _norm(_encode(_solid(64, 64, mode="RGB"), "JPEG"))
    assert result.has_alpha is False and Image.open(io.BytesIO(result.data)).mode == "RGB"
    opaque_rgba = _norm(_encode(Image.new("RGBA", (64, 64), (1, 2, 3, 255))))
    assert opaque_rgba.has_alpha is False


def test_animated_input_deterministically_uses_the_first_frame_only():
    frames = [Image.new("RGB", (64, 64), c) for c in ((255, 0, 0), (0, 0, 255), (0, 255, 0))]
    buf = io.BytesIO()
    frames[0].save(buf, format="PNG", save_all=True, append_images=frames[1:], duration=100, loop=0)
    raw = buf.getvalue()
    assert getattr(Image.open(io.BytesIO(raw)), "n_frames", 1) == 3  # really animated (APNG)

    out = Image.open(io.BytesIO(_norm(raw).data))
    assert getattr(out, "n_frames", 1) == 1 and not getattr(out, "is_animated", False)
    r, g, b = out.convert("RGB").getpixel((10, 10))
    assert r > 200 and g < 50 and b < 50  # frame 0 (red), not blue/green
    assert _norm(raw).data == _norm(raw).data
