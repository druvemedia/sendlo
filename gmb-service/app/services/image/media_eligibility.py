"""GMB-10E: may this post's generated thumbnail be sent to Google as
`LocalPost.media[]`? — the ONE place that decision is made.

Google contract (verified against the current official REST reference when
this was written):
  * `LocalPost.media[]`: "`sourceUrl` is the only supported data field for a
    LocalPost MediaItem" — `dataRef` is not supported for local posts;
  * `MediaItem.sourceUrl`: "A publicly accessible URL where the media item can
    be retrieved from";
  * `MediaItem` photos other than PROFILE/COVER: "a minimum of 250px on the
    short edge, with a file size of at least 10240 bytes".
Google's API reference states no maximum for local-post media; the ceiling
used here is Sendlo's own (`GMB_POST_IMAGE_MAX_BYTES`, the same cap 10D
enforces when it composes the file).

Only Sendlo's OWN final generated thumbnail can ever qualify. The source URL is
never user-supplied and never stored: it is derived here from the attempt's
own `image_object_key` through the 10D storage abstraction, and that key must be
exactly the opaque, HMAC-derived key of THIS attempt (`store.key_for(post.id)`),
so a stale image, another attempt's image, a provider's raw output or the
private owner logo (a different bucket with a different key shape) can never
become a `sourceUrl`. The check is a cheap pre-flight — DB metadata plus one
object `stat`; no HTTP fetch of our own public URL on every publish.
"""

from __future__ import annotations

import ipaddress
import logging
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.core.config import Settings
from app.models.enums import GmbPostImageStatus
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.services.image.image_storage import THUMBNAIL_PREFIX, PostImageStore

logger = logging.getLogger("gmb-service.media_eligibility")

# From Google's MediaItem documentation (see module docstring).
GOOGLE_PHOTO_MIN_SHORT_EDGE_PX = 250
GOOGLE_PHOTO_MIN_BYTES = 10240

MEDIA_FORMAT_PHOTO = "PHOTO"

# `GmbPostGenerationAttempt.google_media_status` values that describe a
# text-only publish (the reason is recorded, the post is not failed).
TEXT_ONLY_NO_IMAGE = "TEXT_ONLY_NO_IMAGE"
TEXT_ONLY_OBJECT_MISSING = "TEXT_ONLY_OBJECT_MISSING"
TEXT_ONLY_INELIGIBLE = "TEXT_ONLY_INELIGIBLE"
TEXT_ONLY_MEDIA_REJECTED = "TEXT_ONLY_MEDIA_REJECTED"
MEDIA_ATTACHED = "ATTACHED"
MEDIA_UNCONFIRMED = "UNCONFIRMED"


@dataclass(frozen=True)
class MediaDecision:
    """Either a ready-to-send `media` array (`media` set, `text_only_status`
    None) or the reason to publish text-only (`media` None)."""

    media: list[dict] | None
    text_only_status: str | None = None
    detail: str = ""


def _text_only(status: str, detail: str = "") -> MediaDecision:
    return MediaDecision(media=None, text_only_status=status, detail=detail)


def public_base_is_google_fetchable(url: str) -> bool:
    """A conservative "could Google's fetcher plausibly reach this?" check on
    the configured public base URL: an http(s) URL whose host is a real public
    name — not localhost, not a loopback/private/link-local IP, not a
    single-label or `.local`/`.internal` host. It does not make a request; the
    real fetch is proven by the Nginx integration test."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    host = parts.hostname.lower()
    if host == "localhost" or host.endswith((".local", ".localhost", ".internal", ".lan")):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." in host  # a name must be a dotted, multi-label host
    return not (ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_unspecified)


async def resolve_thumbnail_media(
    post: GmbPostGenerationAttempt, *, store: PostImageStore | None, settings: Settings
) -> MediaDecision:
    """Decide, for `post`, whether to attach its thumbnail. Never raises;
    every "no" is a text-only decision carrying its reason."""
    if store is None or post.image_status != GmbPostImageStatus.SUCCEEDED.value:
        return _text_only(TEXT_ONLY_NO_IMAGE, f"image_status={post.image_status}")

    key = post.image_object_key
    # The key must be exactly THIS attempt's deterministic thumbnail key. That
    # single equality rules out another attempt's image, a hand-edited key, a
    # path-traversal string, and anything outside the public thumbnail prefix
    # (the private logo bucket has a different key shape entirely).
    if not key or not key.startswith(THUMBNAIL_PREFIX) or key != store.key_for(post.id):
        return _text_only(TEXT_ONLY_INELIGIBLE, "image key is not this attempt's thumbnail")

    if post.image_content_type != "image/jpeg":
        return _text_only(TEXT_ONLY_INELIGIBLE, f"content_type={post.image_content_type}")
    width, height, size = post.image_width, post.image_height, post.image_size_bytes
    if not (width and height and size):
        return _text_only(TEXT_ONLY_INELIGIBLE, "image dimensions/size not recorded")
    if min(width, height) < GOOGLE_PHOTO_MIN_SHORT_EDGE_PX:
        return _text_only(TEXT_ONLY_INELIGIBLE, f"short edge {min(width, height)}px < {GOOGLE_PHOTO_MIN_SHORT_EDGE_PX}px")
    if size < GOOGLE_PHOTO_MIN_BYTES:
        return _text_only(TEXT_ONLY_INELIGIBLE, f"{size} bytes < {GOOGLE_PHOTO_MIN_BYTES}")
    if size > settings.gmb_post_image_max_bytes:
        return _text_only(TEXT_ONLY_INELIGIBLE, f"{size} bytes > {settings.gmb_post_image_max_bytes}")

    info = await store.stat_thumbnail(key=key)
    if info is None:
        return _text_only(TEXT_ONLY_OBJECT_MISSING, "stored thumbnail object not found")
    if info.size != size or (info.content_type and info.content_type != "image/jpeg"):
        # The object at the key is not the file we recorded (overwritten,
        # replaced, or wrong type) — never publish something unverified.
        return _text_only(TEXT_ONLY_OBJECT_MISSING, "stored object does not match the recorded thumbnail")

    url = store.public_url(key)
    if not public_base_is_google_fetchable(url):
        logger.warning("gmb_media.public_base_url_not_public")
        return _text_only(TEXT_ONLY_INELIGIBLE, "public thumbnail base URL is not publicly reachable")

    return MediaDecision(media=[{"mediaFormat": MEDIA_FORMAT_PHOTO, "sourceUrl": url}])


def media_confirmed_by_google(response_media) -> bool:
    """Did Google's create/get response carry a PHOTO media item? Deliberately
    does NOT compare `sourceUrl`/`googleUrl` with ours: Google hosts its own
    copy (`googleUrl`, output-only) and may normalise or process media after
    creation, so URL equality would be a false negative."""
    if not isinstance(response_media, list):
        return False
    return any(isinstance(m, dict) and m.get("mediaFormat") == MEDIA_FORMAT_PHOTO for m in response_media)
