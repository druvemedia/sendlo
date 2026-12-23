"""Unified Notifications Phase 0 — the one place notification links are
decided and checked.

Three kinds of link leave this service:

* in-app `action_url` — read by BOTH clients: the website renders it as a
  link, the mobile app opens it with expo-router when the path is a route
  it knows (anything else is ignored there);
* push `deep_link` — mobile only, `sendlo://<path>`;
* email button `url` — opened in a browser, so it must be absolute.

Templates are admin-authored and variables can carry event data, so a
rendered link is never trusted. Every link is checked here at render time
(dispatch AND admin preview) and an unsafe one is dropped (the in-app row or
push still goes out, just without a link; an email button is rendered as
plain text). Nothing is redirected to an external origin.

`ROUTE_MAP` is the documented destination table
(`docs/notifications/NOTIFICATION_ROUTE_MAP.md` mirrors it). Its paths were
checked against the website's `src/app` and the mobile app's `src/app`
routes on 2026-12-22. One `action_url` serves both clients, so each
destination uses a path that exists on both.
"""

import re
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

DEEP_LINK_SCHEME = "sendlo"


@dataclass(frozen=True)
class NotificationDestination:
    # In-app `action_url` (website + mobile in-app feed); a relative path.
    in_app_path: str
    # Push `deep_link` (mobile only).
    deep_link: str


ROUTE_MAP: dict[str, NotificationDestination] = {
    "billing": NotificationDestination(in_app_path="/billing", deep_link="sendlo://billing"),
    # The website has no usage page; its billing page is the closest. Mobile has `/usage`.
    "usage": NotificationDestination(in_app_path="/billing", deep_link="sendlo://usage"),
    # Reconnecting Instagram: `/instagram` exists on both; mobile manages connections at `/connected-accounts`.
    "instagram_connection": NotificationDestination(
        in_app_path="/instagram", deep_link="sendlo://connected-accounts"
    ),
    # No client has a per-automation page keyed by automation_id; both list automations under Instagram.
    "instagram_automations": NotificationDestination(
        in_app_path="/instagram", deep_link="sendlo://instagram/automations"
    ),
    # Unified Notifications Phase 1. `/gmb` exists on both clients; mobile also opens one review or post
    # (`sendlo://gmb/review/<gmb_review_id>`, `sendlo://gmb/post/<post_id>`, ids from the event).
    "gmb": NotificationDestination(in_app_path="/gmb", deep_link="sendlo://gmb"),
    # Phase 1B, website only: the Review Collector inbox of one business,
    # `/reviews?business={{business_id}}&section=inbox&inboxTab=feedback|reviews`. The website opens it only
    # for a business the signed-in user owns, and its API checks ownership again. The mobile app has no review
    # inbox, so these notifications have no push channel; mobile's Activity feed ignores the in-app link.
    "reviews": NotificationDestination(in_app_path="/reviews", deep_link="sendlo://activity"),
    # No path exists on both clients: the website's account security lives in `/settings`, mobile's in
    # `/security`. The in-app link uses the website path (mobile ignores a route it doesn't know).
    "security": NotificationDestination(in_app_path="/settings", deep_link="sendlo://security"),
    # Fallback when a notification has no specific destination.
    "activity": NotificationDestination(in_app_path="/dashboard", deep_link="sendlo://activity"),
}

_MAX_LINK_LENGTH = 500  # `in_app_notifications.action_url` is String(500)
# Unreserved characters, sub-delims that are safe in a path or query, and percent-escapes.
_SAFE_PATH = re.compile(r"^/[A-Za-z0-9\-._~!$&'()*+,;=:@/%]*$")
_SAFE_QUERY = re.compile(r"^[A-Za-z0-9\-._~!$&'()*+,;=:@/?%]*$")
_PERCENT_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")


def _has_control_characters(url: str) -> bool:
    # urlsplit silently DROPS tab/CR/LF (WHATWG behaviour), so check the raw string first.
    return any(ord(c) < 32 or ord(c) == 127 for c in url)


def _origin(url: str) -> tuple[str, str] | None:
    parts = urlsplit(url)
    if parts.scheme not in ("https", "http") or not parts.netloc:
        return None
    return parts.scheme.lower(), parts.netloc.lower()


def _is_safe_relative(path: str, query: str = "", fragment: str = "") -> bool:
    if not path.startswith("/") or path.startswith("//"):
        return False
    if not _SAFE_PATH.match(path) or _PERCENT_ESCAPE.search(path):
        return False
    decoded = unquote(path)
    if decoded.startswith("//") or "\\" in decoded or any(ord(c) < 32 or ord(c) == 127 for c in decoded):
        return False
    if any(segment in ("..", ".") for segment in decoded.split("/")):
        return False
    if query and (not _SAFE_QUERY.match(query) or _PERCENT_ESCAPE.search(query)):
        return False
    if fragment and not re.match(r"^[A-Za-z0-9\-._~]*$", fragment):
        return False
    return True


def _join(path: str, query: str, fragment: str) -> str:
    return path + (f"?{query}" if query else "") + (f"#{fragment}" if fragment else "")


def _relative_from(url: str, *, allowed_origins: tuple[str, ...]) -> str | None:
    """`url` as a safe relative path: a relative path itself, or an absolute
    URL on one of `allowed_origins` reduced to its path. Else `None`."""
    if not url or len(url) > _MAX_LINK_LENGTH or url != url.strip() or _has_control_characters(url):
        return None
    if url.startswith("/"):
        parts = urlsplit(url)
        if parts.scheme or parts.netloc:
            return None
    else:
        origin = _origin(url)
        allowed = {_origin(o) for o in allowed_origins if o}
        if origin is None or origin not in allowed:
            return None
        parts = urlsplit(url)
        if parts.username or parts.password:
            return None
    path = parts.path or "/"
    if not _is_safe_relative(path, parts.query, parts.fragment):
        return None
    return _join(path, parts.query, parts.fragment)


def safe_action_url(url: str | None, *, app_origin: str) -> str | None:
    """In-app `action_url`: always returned as a relative path (so the mobile
    app can route it too), or `None` when unsafe."""
    if url is None:
        return None
    return _relative_from(url, allowed_origins=(app_origin,))


def safe_deep_link(url: str | None) -> str | None:
    """Push `deep_link`: `sendlo://<safe path>`, or `None` when unsafe.
    A relative path is accepted and turned into the app scheme."""
    if url is None or not url or len(url) > _MAX_LINK_LENGTH or url != url.strip() or _has_control_characters(url):
        return None
    prefix = f"{DEEP_LINK_SCHEME}://"
    if url.startswith(prefix):
        rest = "/" + url[len(prefix):]
    elif url.startswith("/") and not url.startswith("//"):
        rest = url
    else:
        return None
    parts = urlsplit(rest)
    if parts.scheme or parts.netloc:
        return None
    path = parts.path or "/"
    if not _is_safe_relative(path, parts.query, parts.fragment):
        return None
    return prefix + _join(path, parts.query, parts.fragment).lstrip("/")


def safe_email_url(url: str | None, *, app_origin: str, extra_origins: tuple[str, ...] = ()) -> str | None:
    """Email button `url`: an absolute URL on the app origin (or an approved
    extra origin), with a relative path resolved against the app origin.
    `None` when unsafe."""
    if url is None:
        return None
    origins = (app_origin, *extra_origins)
    relative = _relative_from(url, allowed_origins=origins)
    if relative is None:
        return None
    if url.startswith("/"):
        return app_origin.rstrip("/") + relative
    scheme, netloc = _origin(url)  # type: ignore[misc]  # _relative_from already proved it parses
    return f"{scheme}://{netloc}{relative}"
