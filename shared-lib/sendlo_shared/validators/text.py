"""Shared text sanitization/normalization used by request schemas across services.

Centralized so, e.g., automation-service's keyword matching and any future
admin tooling normalize comment/keyword text identically.
"""

import re
import unicodedata

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize_text(value: str) -> str:
    """Strip control characters and surrounding whitespace from user-supplied text.

    Applied to any freeform input (automation messages, keywords) before it's
    persisted or rendered, as a defense-in-depth input sanitization step.
    """
    return _CONTROL_CHARS_RE.sub("", value).strip()


def normalize_keyword(keyword: str) -> str:
    """Normalize a keyword for case/diacritic/whitespace-insensitive matching.

    "Link", " link ", and "lınk" (dotless i) should all match the same
    automation, so comment text is normalized the same way before comparison.
    """
    normalized = unicodedata.normalize("NFKD", sanitize_text(keyword))
    return normalized.casefold()


def normalize_email(email: str) -> str:
    """Normalize an email for storage/comparison: trimmed, lowercased.

    "John@Example.COM" and "john@example.com" must resolve to the same
    account. Applied once at the service layer before every insert/lookup,
    so `auth.users.email` is stored pre-normalized rather than relying only
    on a case-insensitive index at query time.
    """
    return sanitize_text(email).lower()
