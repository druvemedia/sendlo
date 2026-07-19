"""Shared FastAPI dependencies for authenticating a request from a JWT.

Only `auth-service` issues tokens, but every other service needs to
authenticate incoming requests, so this lives here. Most services only need
`build_current_user_id_dependency` (just the user id). auth-service itself
needs the session id too (to know which `auth.sessions` row a
`/auth/logout` request is acting on), so `build_current_token_dependency`
exposes the full decoded `TokenPayload`.
"""

import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from sendlo_shared.exceptions import UnauthorizedException
from sendlo_shared.security.jwt import TokenPayload, TokenType, decode_token

_bearer_scheme = HTTPBearer(auto_error=False)


def build_current_token_dependency(
    *, secret_key: str, algorithm: str = "HS256", issuer: str | None = None, audience: str | None = None
):
    """Return a FastAPI dependency that resolves the full decoded access-token payload."""

    async def get_current_token(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    ) -> TokenPayload:
        if credentials is None:
            raise UnauthorizedException("Missing bearer token")

        try:
            payload = decode_token(
                credentials.credentials,
                secret_key=secret_key,
                algorithm=algorithm,
                issuer=issuer,
                audience=audience,
            )
        except jwt.ExpiredSignatureError as exc:
            raise UnauthorizedException("Token has expired") from exc
        except jwt.PyJWTError as exc:
            raise UnauthorizedException("Invalid authentication token") from exc

        if payload.type != TokenType.ACCESS:
            raise UnauthorizedException("Access token required")

        return payload

    return get_current_token


def build_current_user_id_dependency(
    *, secret_key: str, algorithm: str = "HS256", issuer: str | None = None, audience: str | None = None
):
    """Return a FastAPI dependency that resolves just the authenticated user id."""
    get_current_token = build_current_token_dependency(
        secret_key=secret_key, algorithm=algorithm, issuer=issuer, audience=audience
    )

    async def get_current_user_id(token: TokenPayload = Depends(get_current_token)) -> str:
        return token.sub

    return get_current_user_id
