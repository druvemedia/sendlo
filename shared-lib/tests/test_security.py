"""Tests for the shared JWT helpers."""

import pytest

from sendlo_shared.security.jwt import TokenType, create_access_token, decode_token

SECRET = "test-secret"


def test_access_token_roundtrip() -> None:
    token = create_access_token(subject="user-123", secret_key=SECRET, expires_minutes=5)
    payload = decode_token(token, secret_key=SECRET)

    assert payload.sub == "user-123"
    assert payload.type == TokenType.ACCESS


def test_decode_token_rejects_bad_secret() -> None:
    import jwt as pyjwt

    token = create_access_token(subject="user-123", secret_key=SECRET)
    with pytest.raises(pyjwt.PyJWTError):
        decode_token(token, secret_key="wrong-secret")
