"""Small pure helpers shared by the audit rules."""

from __future__ import annotations

import re
from datetime import datetime
from urllib.parse import urlparse

from app.services.audit.registry import Outcome, Result

URL_RE = re.compile(r"(https?://|www\.)\S+|\b[a-z0-9-]+\.(com|in|net|org|co|io|biz|info)\b", re.IGNORECASE)
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
PHONE_RE = re.compile(r"(?<!\d)(\+?\d[\d\s().-]{7,}\d)(?!\d)")
_WORD_RE = re.compile(r"[a-z0-9]+")

SOCIAL_HOSTS = (
    "facebook.com", "instagram.com", "linktr.ee", "wa.me", "whatsapp.com", "twitter.com", "x.com",
    "linkedin.com", "youtube.com", "tiktok.com", "business.site", "sites.google.com", "g.page",
)
PROMO_WORDS = ("best", "#1", "no.1", "number one", "cheapest", "guaranteed", "lowest price", "top rated", "sale")
STUFFING_WORDS = ("best", "near me", "cheap", "cheapest", "#1", "top", "no.1")


def words(text: str | None) -> list[str]:
    return _WORD_RE.findall((text or "").lower())


def norm(text: str | None) -> str:
    return " ".join(words(text))


def contains_phrase(haystack: str | None, needle: str | None) -> bool:
    """Whole-word, case-insensitive phrase match on normalized text."""
    n = norm(needle)
    return bool(n) and f" {n} " in f" {norm(haystack)} "


def has_contact_details(text: str | None) -> bool:
    text = text or ""
    return bool(URL_RE.search(text) or EMAIL_RE.search(text) or PHONE_RE.search(text))


def digits(text: str | None) -> str:
    return re.sub(r"\D", "", text or "")


def host(url: str | None) -> str | None:
    if not url:
        return None
    parsed = urlparse(url if "://" in url else f"https://{url}")
    h = (parsed.hostname or "").lower()
    return h[4:] if h.startswith("www.") else h or None


def same_site(a: str | None, b: str | None) -> bool:
    ha, hb = host(a), host(b)
    if not ha or not hb:
        return False
    return ha == hb or ha.endswith("." + hb) or hb.endswith("." + ha)


def days_between(later: datetime, earlier: datetime | None) -> int | None:
    if earlier is None:
        return None
    return max(0, (later - earlier).days)


def pct(part: int, whole: int) -> int:
    return round(100 * part / whole) if whole else 0


def band(value: float, *, pass_at: float, partial_at: float) -> Outcome:
    if value >= pass_at:
        return Outcome.PASS
    if value >= partial_at:
        return Outcome.PARTIAL
    return Outcome.FAIL


_OPEN_STATUS_WORDS = {"OPEN": "open", "CLOSED_PERMANENTLY": "permanently closed", "CLOSED_TEMPORARILY": "temporarily closed"}


def open_status_words(status: str) -> str:
    """Google's open-status code in words for evidence lines; any other code is shown as Google sent it.
    The code itself stays in the evidence values (`open_status`)."""
    return _OPEN_STATUS_WORDS.get(status, f"{status} (Google's open status)")


def na(detail: str | None = None) -> Result:
    return Result(Outcome.NA, detail)


def observed(detail: str, **values) -> Result:
    return Result(Outcome.OBSERVED, detail, values)
