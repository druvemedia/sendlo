"""On-demand QR rendering for a campaign's public review URL.

No image is ever stored (Part 0 #6 of the RC-0 audit): the canonical object
is the URL, and the QR is regenerated from it whenever the console asks for
it. Supports PNG and SVG.
"""

import io

import qrcode
import qrcode.image.svg

from sendlo_shared.exceptions import ValidationException

_SUPPORTED = ("png", "svg")


def render_qr(data: str, *, fmt: str = "png") -> tuple[bytes, str]:
    """Return `(bytes, media_type)` for the QR encoding `data`."""
    fmt = fmt.lower()
    if fmt not in _SUPPORTED:
        raise ValidationException(f"Unsupported QR format {fmt!r}; use one of {_SUPPORTED}")

    buf = io.BytesIO()
    if fmt == "svg":
        qrcode.make(data, image_factory=qrcode.image.svg.SvgImage).save(buf)
        return buf.getvalue(), "image/svg+xml"

    qrcode.make(data).save(buf, format="PNG")
    return buf.getvalue(), "image/png"
