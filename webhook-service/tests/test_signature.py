"""Tests for `verify_meta_signature`. HMAC math verified independently of
the app — computed by hand with the stdlib, not by calling the function
under test to generate its own expected value.
"""

import hashlib
import hmac

from app.services.signature import verify_meta_signature

APP_SECRET = "test-app-secret"


def _sign(body: bytes) -> str:
    digest = hmac.new(APP_SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def test_valid_signature_is_accepted():
    body = b'{"object":"instagram","entry":[]}'
    assert verify_meta_signature(payload=body, signature_header=_sign(body), app_secret=APP_SECRET) is True


def test_tampered_body_is_rejected():
    body = b'{"object":"instagram","entry":[]}'
    signature = _sign(body)
    tampered_body = b'{"object":"instagram","entry":["injected"]}'

    assert verify_meta_signature(payload=tampered_body, signature_header=signature, app_secret=APP_SECRET) is False


def test_wrong_secret_is_rejected():
    body = b'{"object":"instagram","entry":[]}'
    signature = _sign(body)

    assert verify_meta_signature(payload=body, signature_header=signature, app_secret="wrong-secret") is False


def test_missing_signature_header_is_rejected():
    body = b'{"object":"instagram","entry":[]}'
    assert verify_meta_signature(payload=body, signature_header=None, app_secret=APP_SECRET) is False


def test_signature_without_sha256_prefix_is_rejected():
    body = b'{"object":"instagram","entry":[]}'
    digest = hmac.new(APP_SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()

    assert verify_meta_signature(payload=body, signature_header=digest, app_secret=APP_SECRET) is False
