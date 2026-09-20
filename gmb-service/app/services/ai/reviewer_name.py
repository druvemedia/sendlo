"""GMB-9B: the ONE place a Google reviewer's display name is vetted before
it may be used to address the reviewer in an AI-written reply.

`resolve_reviewer_name` is a pure, deterministic function. It is called
exactly once per generation (in `GmbReplyGenerationService._build_input`);
the value it returns is what `GMBReplyGenerationInput.reviewer_display_name`
then means everywhere downstream — prompt, template provider, validator and
redacted snapshot — "a reviewer name that is safe to address them by, or
`None`".

The display name is untrusted, Google-supplied Content (up to 255 characters
of free text). It is therefore REJECTED rather than repaired whenever it
does not look like a plain personal name — a repaired string ("Priya" out of
"Priya 🌸 http://x") is still a guess about who the person is. It is never
split into first/last names, never translated, never given a nickname, and
never adjusted by any locale assumption: names differ far too much across
cultures for any of that to be safe (e.g. "Li Wei", "Mary Ann Smith").

`reviewer_anonymous` semantics: `True` -> never used. `False` and `None`
(Google's JSON omits default-valued fields, so a non-anonymous reviewer's
`isAnonymous` is normally ABSENT, not an explicit `false`) -> the name may
be considered. An anonymous reviewer always carries an explicit `true`.
"""

from __future__ import annotations

import re
import unicodedata

MAX_REVIEWER_NAME_CHARS = 60
_MAX_NAME_TOKENS = 5

# Punctuation a personal name may legitimately contain, besides letters,
# combining marks and spaces: apostrophes (straight/curly), hyphens
# (ASCII/Unicode) and periods (initials, "Jr.").
_ALLOWED_PUNCTUATION = frozenset("'’-‐‑.")

# A dot BETWEEN two multi-letter runs ("example.com", "evil.example") is a
# domain, not an initial ("J. Smith", "St. John", "J.R.R.").
_DOMAIN_LIKE = re.compile(r"[^\W\d_]{2,}\.[^\W\d_]{2,}")

# Whole words that make a "name" read as an instruction or a placeholder
# rather than a person. Deliberately tiny: this is a backstop, the character
# allow-list above already removes almost every injection payload. "google"
# guards against Google's own anonymous-reviewer placeholder ("A Google
# User") should the anonymity flag ever be missing.
_SUSPICIOUS_WORDS = frozenset(
    {
        "ignore", "disregard", "override", "forget", "instruction", "instructions", "previous",
        "prompt", "system", "assistant", "respond", "reply", "google",
    }
)


def _normalize(value: str) -> str:
    text = unicodedata.normalize("NFC", value)
    # Whitespace first (so "Jane\\nDoe" stays two words), then drop control
    # (Cc) and format (Cf: zero-width, bidi override/isolate, BOM) characters.
    text = "".join(" " if ch.isspace() else ch for ch in text)
    text = "".join(ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cf"))
    return re.sub(r" {2,}", " ", text).strip()


def resolve_reviewer_name(display_name: str | None, anonymous: bool | None) -> str | None:
    """The sanitized name safe to address the reviewer by, else `None`."""
    if anonymous is True:
        return None
    if not isinstance(display_name, str):
        return None

    name = _normalize(display_name)
    if not name or len(name) > MAX_REVIEWER_NAME_CHARS:
        return None

    has_letter = False
    for ch in name:
        category = unicodedata.category(ch)
        if category.startswith("L"):
            has_letter = True
        elif category.startswith("M") or ch == " " or ch in _ALLOWED_PUNCTUATION:
            continue
        else:
            # Digits, "@", ":", "/", emoji, symbols, "_", other punctuation…
            return None
    if not has_letter:
        return None

    if _DOMAIN_LIKE.search(name):
        return None
    tokens = name.split(" ")
    if len(tokens) > _MAX_NAME_TOKENS:
        return None
    if any(token.strip(".'’-‐‑").casefold() in _SUSPICIOUS_WORDS for token in tokens):
        return None
    return name
