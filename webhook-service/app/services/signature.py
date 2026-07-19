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

_SIGNATURE_PREFIX = "sha256="


def verify_meta_signature(*, payload: bytes, signature_header: str | None, app_secret: str) -> bool:
    """Return True iff `signature_header` is a valid HMAC-SHA256 of `payload` using `app_secret`."""
    if not signature_header or not signature_header.startswith(_SIGNATURE_PREFIX):
        return False

    provided_digest = signature_header[len(_SIGNATURE_PREFIX):]
    expected_digest = hmac.new(app_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()

    # Constant-time comparison — a naive `==` would let an attacker recover
    # the correct signature one byte at a time via response-timing analysis.
    return hmac.compare_digest(provided_digest, expected_digest)
