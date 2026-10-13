"""Strict parsing of boolean-ish identity-token claims.

Identity providers do not agree on how booleans are serialized: some emit a
JSON `true`/`false`, others document claims such as `email_verified` as
either a JSON boolean or the strings `"true"`/`"false"`. Python's
`bool("false")` is `True`, so a naive `bool(claim)` would silently treat an
explicitly-false string as verified — exactly the wrong failure direction
for an ownership claim. Anything other than an unambiguous true value
(`True`, or the string "true" in any case/whitespace) is treated as false,
including a missing claim (fail closed).
"""

from typing import Any


def claim_is_true(value: Any) -> bool:
    if value is True:
        return True
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return False
