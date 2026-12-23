"""Meta webhook signature verification (`X-Hub-Signature-256`).

Every POST to `/webhook/meta` must be proven to have actually come from
Meta — without this, anyone who finds the URL could submit fake comment
events and trigger arbitrary automations/DMs. Verification must happen
against the *raw* request bytes, before any JSON parsing, since re-serializing
the body (even losslessly) is not guaranteed to reproduce the exact bytes
Meta signed.
"""

import hashlib
import hmac
import re

_SIGNATURE_PATTERN = re.compile(r"sha256=([0-9a-fA-F]{64})")


def verify_meta_signature(*, payload: bytes, signature_header: str | None, app_secret: str) -> bool:
    """Return True iff `signature_header` is a valid HMAC-SHA256 of `payload` using `app_secret`.

    Fails closed on an empty `app_secret` (an HMAC keyed with "" is computable by anyone) and on any header that
    isn't exactly `sha256=<64 hex digits>` — `compare_digest` raises on non-ASCII text, which would otherwise turn
    a malformed header into a 500.
    """
    if not app_secret or not app_secret.strip() or not signature_header:
        return False
    match = _SIGNATURE_PATTERN.fullmatch(signature_header)
    if match is None:
        return False

    provided_digest = match.group(1).lower()
    expected_digest = hmac.new(app_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()

    # Constant-time comparison — a naive `==` would let an attacker recover
    # the correct signature one byte at a time via response-timing analysis.
    return hmac.compare_digest(provided_digest, expected_digest)
