"""`/oauth/*` and `/accounts/*` routes.

`POST /oauth/connect` is authenticated (a Sendlo user must be logged in to
start connecting an account). `GET /oauth/callback` is deliberately public —
it's Meta's browser redirecting back with `?code=&state=`, which can't carry
a Sendlo `Authorization` header; `state` is what ties the callback back to
the user who started the flow (see `OAuthState`).
"""

import uuid

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_current_user_id, get_oauth_service
from app.core.redis import redis_client
from app.schemas.oauth import ConnectResponse, InstagramAccountResponse
from app.services.oauth_service import InstagramOAuthService, UnsupportedAccountTypeError
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import success_response

router = APIRouter()

connect_rate_limit = build_rate_limit_dependency(
    redis_client, limit=10, window_seconds=60, scope="oauth-connect"
)
callback_rate_limit = build_rate_limit_dependency(
    redis_client, limit=20, window_seconds=60, scope="oauth-callback"
)


@router.post("/oauth/connect", dependencies=[Depends(connect_rate_limit)])
async def connect(
    user_id: uuid.UUID = Depends(get_current_user_id),
    oauth_service: InstagramOAuthService = Depends(get_oauth_service),
) -> dict:
    """Start the OAuth flow: returns the Meta authorization URL to redirect the user to."""
    authorization_url = await oauth_service.create_connect_request(user_id=user_id)
    return success_response(data=ConnectResponse(authorization_url=authorization_url).model_dump())


@router.get("/oauth/callback", dependencies=[Depends(callback_rate_limit)])
async def callback(
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    error_description: str | None = Query(default=None),
    oauth_service: InstagramOAuthService = Depends(get_oauth_service),
) -> dict:
    """Meta redirects the user's browser here after they approve/deny access."""
    if error is not None:
        return success_response(
            message="Instagram connection was not completed",
            data={"error": error, "error_description": error_description},
        )

    if code is None or state is None:
        return success_response(message="Missing code or state", data=None)

    try:
        account = await oauth_service.handle_callback(code=code, state=state)
    except UnsupportedAccountTypeError as exc:
        return success_response(message=str(exc), data=None)

    return success_response(
        message="Instagram account connected",
        data=InstagramAccountResponse.model_validate(account).model_dump(mode="json"),
    )


@router.get("/accounts")
async def list_accounts(
    user_id: uuid.UUID = Depends(get_current_user_id),
    oauth_service: InstagramOAuthService = Depends(get_oauth_service),
) -> dict:
    """List the authenticated user's connected Instagram accounts."""
    accounts = await oauth_service.list_accounts(user_id=user_id)
    return success_response(
        data=[InstagramAccountResponse.model_validate(a).model_dump(mode="json") for a in accounts]
    )


@router.post("/accounts/{account_id}/disconnect")
async def disconnect(
    account_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    oauth_service: InstagramOAuthService = Depends(get_oauth_service),
) -> dict:
    """Disconnect one of the authenticated user's Instagram accounts."""
    await oauth_service.disconnect(user_id=user_id, account_id=account_id)
    return success_response(message="Instagram account disconnected")


@router.post("/accounts/{account_id}/refresh-profile")
async def refresh_profile(
    account_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    oauth_service: InstagramOAuthService = Depends(get_oauth_service),
) -> dict:
    """On-demand refresh of profile fields (picture, followers, bio, etc.)
    for one of the authenticated user's connected accounts. Also happens
    automatically on a schedule — see `profile_refresh_worker.py`.
    """
    account = await oauth_service.refresh_profile(user_id=user_id, account_id=account_id)
    return success_response(
        message="Profile refreshed",
        data=InstagramAccountResponse.model_validate(account).model_dump(mode="json"),
    )
