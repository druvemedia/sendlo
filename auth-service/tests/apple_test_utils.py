"""Shared helpers for Sign in with Apple tests.

No real Apple keys or accounts anywhere: an RSA keypair generated here
stands in for Apple's identity-token signing key (served from a
`respx`-mocked JWKS endpoint), and a P-256 keypair generated here stands in
for the Sign in with Apple private key used to sign client secrets. Every
Apple endpoint (`/auth/keys`, `/auth/token`, `/auth/revoke`) is mocked.
"""

import hashlib
import secrets
import time
import uuid

import httpx
import jwt as pyjwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from jwt.algorithms import RSAAlgorithm

from app.core.config import Settings

APPLE_KID = "test-apple-kid"
CLIENT_ID = "com.druvemedia.mobileapp"
TEAM_ID = "TEAMID1234"
KEY_ID = "KEYID12345"

JWKS_URL = "https://appleid.apple.com/auth/keys"
TOKEN_URL = "https://appleid.apple.com/auth/token"
REVOKE_URL = "https://appleid.apple.com/auth/revoke"

APPLE_SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
CLIENT_SECRET_KEY = ec.generate_private_key(ec.SECP256R1())
CLIENT_SECRET_KEY_PEM = CLIENT_SECRET_KEY.private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
).decode("utf-8")


def apple_settings(**overrides) -> Settings:
    values = {
        "APPLE_SIGN_IN_ENABLED": True,
        "APPLE_TEAM_ID": TEAM_ID,
        "APPLE_KEY_ID": KEY_ID,
        "APPLE_CLIENT_IDS": CLIENT_ID,
        # Single-line form with literal "\n" — how it arrives from an env var.
        "APPLE_PRIVATE_KEY": CLIENT_SECRET_KEY_PEM.replace("\n", "\\n"),
    }
    values.update(overrides)
    return Settings(**values)


def jwks_body(*, kid: str = APPLE_KID, key=APPLE_SIGNING_KEY) -> dict:
    jwk = RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    jwk.update({"kid": kid, "alg": "RS256", "use": "sig"})
    return {"keys": [jwk]}


def new_nonce() -> str:
    return secrets.token_urlsafe(32)


def nonce_hash(raw_nonce: str) -> str:
    return hashlib.sha256(raw_nonce.encode("utf-8")).hexdigest()


def unique_sub() -> str:
    return f"000123.{uuid.uuid4().hex}.0420"


def sign_identity_token(
    *,
    sub: str,
    raw_nonce: str | None = None,
    email: str | None = "apple-user@example.com",
    email_verified="true",
    is_private_email=None,
    kid: str = APPLE_KID,
    key=APPLE_SIGNING_KEY,
    algorithm: str = "RS256",
    **claim_overrides,
) -> str:
    now = int(time.time())
    claims: dict = {
        "iss": "https://appleid.apple.com",
        "aud": CLIENT_ID,
        "sub": sub,
        "iat": now,
        "exp": now + 600,
        "auth_time": now,
        "nonce_supported": True,
    }
    if raw_nonce is not None:
        claims["nonce"] = nonce_hash(raw_nonce)
    if email is not None:
        claims["email"] = email
        claims["email_verified"] = email_verified
    if is_private_email is not None:
        claims["is_private_email"] = is_private_email
    claims.update(claim_overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return pyjwt.encode(claims, key, algorithm=algorithm, headers={"kid": kid})


def mock_apple(respx_mock, *, sub: str | None = None, refresh_token: str = "apple-refresh-token"):
    """Registers the three Apple endpoints. The token endpoint returns an
    id_token for `sub` (the subject the authorization code belongs to)."""
    routes = {
        "jwks": respx_mock.get(JWKS_URL).mock(return_value=httpx.Response(200, json=jwks_body())),
        "revoke": respx_mock.post(REVOKE_URL).mock(return_value=httpx.Response(200)),
    }
    if sub is not None:
        routes["token"] = respx_mock.post(TOKEN_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "access_token": "apple-access-token",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "refresh_token": refresh_token,
                    "id_token": sign_identity_token(sub=sub, email=None),
                },
            )
        )
    return routes
