"""JWT creation and verification shared by every service.

auth-service issues tokens; every other service only ever verifies them
(via `decode_token`) to authenticate requests, so the signing secret and
algorithm must be identical across services (see `JWT_SECRET_KEY` in the
shared `.env`).

`sid` (session id) ties a token back to the `auth.sessions` row that issued
it, so a request can be attributed to a specific logged-in device without a
database lookup on every request — only `/auth/refresh` and `/auth/logout`
need to touch the sessions table. `iss`/`aud` let a service reject tokens
that were issued for a different purpose/audience than expected.
"""

import uuid
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Any

import jwt
from pydantic import BaseModel


class TokenType(StrEnum):
    ACCESS = "access"
    REFRESH = "refresh"


class TokenPayload(BaseModel):
    """Decoded JWT claims."""

    sub: str  # user id
    type: TokenType
    exp: datetime
    iat: datetime
    jti: str
    sid: str | None = None  # session id (auth.sessions.id)
    iss: str | None = None
    aud: str | None = None


def _create_token(
    *,
    subject: str,
    token_type: TokenType,
    expires_delta: timedelta,
    secret_key: str,
    algorithm: str,
    session_id: str | None = None,
    issuer: str | None = None,
    audience: str | None = None,
    extra_claims: dict[str, Any] | None = None,
    token_id: str | None = None,
    issued_at: datetime | None = None,
    expires_at: datetime | None = None,
) -> str:
    issued = issued_at if issued_at is not None else datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": subject,
        "type": token_type.value,
        "iat": issued,
        "exp": expires_at if expires_at is not None else issued + expires_delta,
        "jti": token_id if token_id is not None else str(uuid.uuid4()),
    }
    if session_id is not None:
        payload["sid"] = session_id
    if issuer is not None:
        payload["iss"] = issuer
    if audience is not None:
        payload["aud"] = audience
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(payload, secret_key, algorithm=algorithm)


def create_access_token(
    *,
    subject: str,
    secret_key: str,
    algorithm: str = "HS256",
    expires_minutes: int = 15,
    session_id: str | None = None,
    issuer: str | None = None,
    audience: str | None = None,
    extra_claims: dict[str, Any] | None = None,
) -> str:
    """Create a short-lived access token identifying `subject` (user id)."""
    return _create_token(
        subject=subject,
        token_type=TokenType.ACCESS,
        expires_delta=timedelta(minutes=expires_minutes),
        secret_key=secret_key,
        algorithm=algorithm,
        session_id=session_id,
        issuer=issuer,
        audience=audience,
        extra_claims=extra_claims,
    )


def create_refresh_token(
    *,
    subject: str,
    secret_key: str,
    algorithm: str = "HS256",
    expires_days: int = 30,
    session_id: str | None = None,
    issuer: str | None = None,
    audience: str | None = None,
    token_id: str | None = None,
    issued_at: datetime | None = None,
    expires_at: datetime | None = None,
) -> str:
    """Create a long-lived refresh token identifying `subject` (user id).

    `token_id` (`jti`), `issued_at` and `expires_at` are normally left out. The
    same values with the same key always give the same token, byte for byte:
    auth-service uses that to return a rotation's successor again without
    storing it. `expires_at` replaces `expires_days`. JWT times are whole
    seconds; anything finer is cut off.
    """
    return _create_token(
        subject=subject,
        token_type=TokenType.REFRESH,
        expires_delta=timedelta(days=expires_days),
        secret_key=secret_key,
        algorithm=algorithm,
        session_id=session_id,
        issuer=issuer,
        audience=audience,
        token_id=token_id,
        issued_at=issued_at,
        expires_at=expires_at,
    )


def decode_token(
    token: str,
    *,
    secret_key: str,
    algorithm: str = "HS256",
    issuer: str | None = None,
    audience: str | None = None,
) -> TokenPayload:
    """Decode and validate a JWT. Raises `jwt.PyJWTError` subclasses on failure.

    Pass `issuer`/`audience` to also reject tokens not issued by/for them
    (`jwt.InvalidIssuerError`/`jwt.InvalidAudienceError`); omitted by default
    so services that don't care about them aren't forced to specify.

    IMPORTANT: auth-service's tokens always carry `aud`/`iss` claims. PyJWT's
    own behavior is to *reject* any token that has an `aud` claim if the
    caller omits `audience` (it won't silently ignore the claim) — so every
    service that verifies Sendlo access tokens must pass the same
    `issuer`/`audience` (from `BaseServiceSettings.jwt_issuer`/`jwt_audience`)
    it was configured with, or every decode will fail with
    `InvalidAudienceError`. `build_current_user_id_dependency` already does
    this correctly; only bypass it deliberately.
    """
    raw = jwt.decode(
        token,
        secret_key,
        algorithms=[algorithm],
        issuer=issuer,
        audience=audience,
    )
    return TokenPayload.model_validate(raw)
