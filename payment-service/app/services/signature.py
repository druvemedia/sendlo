"""Razorpay webhook signature verification. A pure function, no I/O — kept
separate from `RazorpayProvider` (which owns HTTP calls) exactly like
webhook-service's `verify_meta_signature`.
"""

import hashlib
import hmac


def verify_razorpay_signature(*, payload: bytes, signature_header: str | None, webhook_secret: str) -> bool:
    """Return True iff `signature_header` is a valid HMAC-SHA256 of `payload`
    using `webhook_secret`.

    Razorpay signs the raw webhook body with HMAC-SHA256 and sends the
    result as a plain hex digest in `X-Razorpay-Signature` — unlike Meta's
    `sha256=`-prefixed header, there's no prefix to strip here.
    """
    if not signature_header:
        return False

    expected_digest = hmac.new(webhook_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()

    # Constant-time comparison — a naive `==` would let an attacker recover
    # the correct signature one byte at a time via response-timing analysis.
    return hmac.compare_digest(signature_header, expected_digest)
