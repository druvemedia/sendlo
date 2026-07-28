"""`verify_razorpay_signature` — a pure function, no I/O."""

import hashlib
import hmac

from app.services.signature import verify_razorpay_signature

SECRET = "test-webhook-secret"


def _sign(payload: bytes, secret: str = SECRET) -> str:
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def test_valid_signature_passes():
    payload = b'{"event":"payment.captured"}'
    assert verify_razorpay_signature(payload=payload, signature_header=_sign(payload), webhook_secret=SECRET)


def test_wrong_secret_fails():
    payload = b'{"event":"payment.captured"}'
    assert not verify_razorpay_signature(
        payload=payload, signature_header=_sign(payload, secret="wrong-secret"), webhook_secret=SECRET
    )


def test_missing_header_fails():
    payload = b'{"event":"payment.captured"}'
    assert not verify_razorpay_signature(payload=payload, signature_header=None, webhook_secret=SECRET)


def test_tampered_payload_fails():
    payload = b'{"event":"payment.captured"}'
    signature = _sign(payload)
    tampered = b'{"event":"payment.failed"}'
    assert not verify_razorpay_signature(payload=tampered, signature_header=signature, webhook_secret=SECRET)


def test_no_prefix_stripping_needed():
    """Unlike Meta's `sha256=`-prefixed header, Razorpay sends the raw hex
    digest directly — a signature that happens to start with something
    that looks like a prefix must still be compared verbatim."""
    payload = b"anything"
    signature = _sign(payload)
    assert not signature.startswith("sha256=")
    assert verify_razorpay_signature(payload=payload, signature_header=signature, webhook_secret=SECRET)
