"""Tests for the shared JWT helpers."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from sendlo_shared.security.jwt import TokenType, create_access_token, create_refresh_token, decode_token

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


def test_refresh_token_is_reproducible_from_its_claims() -> None:
    """auth-service rebuilds a lost refresh token this way instead of storing it."""
    who = dict(subject="user-123", secret_key=SECRET, session_id=str(uuid.uuid4()), issuer="sendlo", audience="sendlo-api")
    issued = datetime.now(timezone.utc)
    exact = dict(token_id=str(uuid.uuid4()), issued_at=issued, expires_at=issued + timedelta(days=30))
    token = create_refresh_token(**who, **exact)

    claims = decode_token(token, secret_key=SECRET, issuer="sendlo", audience="sendlo-api")
    again = dict(token_id=claims.jti, issued_at=claims.iat, expires_at=claims.exp)
    assert create_refresh_token(**who, **again) == token
    assert claims.jti == exact["token_id"] and claims.iat == issued.replace(microsecond=0)

    for change in (
        {"token_id": str(uuid.uuid4())},
        {"issued_at": claims.iat + timedelta(seconds=1)},
        {"expires_at": claims.exp + timedelta(seconds=1)},
    ):
        assert create_refresh_token(**who, **{**again, **change}) != token


def test_refresh_token_defaults_are_unchanged() -> None:
    tokens = [create_refresh_token(subject="user-123", secret_key=SECRET, expires_days=7) for _ in range(2)]
    assert tokens[0] != tokens[1]
    payload = decode_token(tokens[0], secret_key=SECRET)
    assert payload.type == TokenType.REFRESH
    assert payload.exp - payload.iat == timedelta(days=7)
