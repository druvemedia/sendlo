"""`/oauth/*` and `/accounts/*` routes.

`POST /oauth/connect` is authenticated (a Sendlo user must be logged in to
start connecting an account). `GET /oauth/callback` is deliberately public —
it's Meta's browser redirecting back with `?code=&state=`, which can't carry
a Sendlo `Authorization` header; `state` is what ties the callback back to
the user who started the flow (see `OAuthState`).

The callback never renders anything to the browser itself: it completes the
whole OAuth exchange + account-linking server-side (unchanged from before),
then always issues an HTTP 302 to a backend-configured destination chosen
by which client (web/ios/android) started the flow — never a client-
supplied URL, and never carrying the OAuth code/token. See
`InstagramOAuthService.resolve_redirect_platform` and
`Settings.instagram_connect_{web,ios,android}_redirect_url`.
"""

import uuid
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query
from fastapi.responses import RedirectResponse

from app.api.deps import get_current_user_id, get_oauth_service
from app.core.config import get_settings
from app.core.redis import redis_client
from app.schemas.oauth import ConnectRequest, ConnectResponse, InstagramAccountResponse
from app.services.oauth_service import InstagramOAuthService, UnsupportedAccountTypeError
from sendlo_shared.exceptions import (
    ConflictException,
    ExternalServiceException,
    UnauthorizedException,
    UsageLimitExceededException,
)
from sendlo_shared.account_restrictions import AccountRestrictedException, RestrictionUnavailableException
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import success_response

logger = get_logger("instagram-service.oauth")
router = APIRouter()
settings = get_settings()

connect_rate_limit = build_rate_limit_dependency(
    redis_client, limit=10, window_seconds=60, scope="oauth-connect"
)
callback_rate_limit = build_rate_limit_dependency(
    redis_client, limit=20, window_seconds=60, scope="oauth-callback"
)

_REDIRECT_BASE_URLS = {
    "web": lambda: settings.instagram_connect_web_redirect_url,
    "ios": lambda: settings.instagram_connect_ios_redirect_url,
    "android": lambda: settings.instagram_connect_android_redirect_url,
}


def _client_redirect(platform: str, *, status: str, reason: str | None = None) -> RedirectResponse:
    """Builds the post-connect redirect. `platform` only ever selects among
    the three fixed, backend-configured base URLs above — it is never used
    to construct a URL directly, so this cannot become an open redirect
    regardless of what a caller passes as `platform`/`state`. Query params
    are a bare status flag (+ a small allowlisted `reason` on failure) —
    never the OAuth code, token, or any account identifier.
    """
    base_url = _REDIRECT_BASE_URLS.get(platform, _REDIRECT_BASE_URLS["web"])()
    params = {"instagram": status}
    if reason is not None:
        params["reason"] = reason
    separator = "&" if "?" in base_url else "?"
    return RedirectResponse(url=f"{base_url}{separator}{urlencode(params)}", status_code=302)


@router.post("/oauth/connect", dependencies=[Depends(connect_rate_limit)])
async def connect(
    payload: ConnectRequest = ConnectRequest(),
    user_id: uuid.UUID = Depends(get_current_user_id),
    oauth_service: InstagramOAuthService = Depends(get_oauth_service),
) -> dict:
    """Start the OAuth flow: returns the Meta authorization URL to redirect the user to."""
    authorization_url = await oauth_service.create_connect_request(
        user_id=user_id, platform=payload.platform
    )
    return success_response(data=ConnectResponse(authorization_url=authorization_url).model_dump())


@router.get("/oauth/callback", dependencies=[Depends(callback_rate_limit)])
async def callback(
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    error_description: str | None = Query(default=None),
    oauth_service: InstagramOAuthService = Depends(get_oauth_service),
) -> RedirectResponse:
    """Meta redirects the user's browser here after they approve/deny access.

    Always redirects — never renders JSON/HTML to the browser directly, and
    never re-exposes `code`/`state`/`error_description` in the redirect it
    issues. Server-side logging still captures the real failure detail
    (Meta's `error_description`, the underlying exception) for debugging;
    only a small allowlisted `reason` reaches the client.
    """
    platform = await oauth_service.resolve_redirect_platform(state)

    if error is not None:
        logger.info(
            "instagram_oauth.callback_denied_or_errored",
            extra={"platform": platform, "error": error, "error_description": error_description},
        )
        reason = "denied" if error == "access_denied" else "oauth_error"
        return _client_redirect(platform, status="failed", reason=reason)

    if code is None or state is None:
        logger.info("instagram_oauth.callback_missing_params", extra={"platform": platform})
        return _client_redirect(platform, status="failed", reason="invalid_state")

    try:
        await oauth_service.handle_callback(code=code, state=state)
    except UnauthorizedException:
        logger.info("instagram_oauth.callback_invalid_state", extra={"platform": platform})
        return _client_redirect(platform, status="failed", reason="invalid_state")
    except AccountRestrictedException:
        # H1 / H-A: the state's owner is restricted (deletion requested, locked by a hard delete, or deleted). The
        # state is already burned and Meta was never called.
        logger.info("instagram_oauth.callback_account_restricted", extra={"platform": platform})
        return _client_redirect(platform, status="failed", reason="account_restricted")
    except RestrictionUnavailableException:
        logger.warning("instagram_oauth.callback_restriction_unknown", extra={"platform": platform})
        return _client_redirect(platform, status="failed", reason="temporarily_unavailable")
    except ConflictException:
        # Deliberately no account/user identifiers logged beyond platform —
        # this is an expected, user-actionable outcome, not an error to
        # investigate.
        logger.info("instagram_oauth.callback_account_already_connected", extra={"platform": platform})
        return _client_redirect(platform, status="failed", reason="instagram_already_connected")
    except UnsupportedAccountTypeError:
        logger.info("instagram_oauth.callback_unsupported_account_type", extra={"platform": platform})
        return _client_redirect(platform, status="failed", reason="account_type_not_supported")
    except UsageLimitExceededException:
        logger.info("instagram_oauth.callback_account_limit_reached", extra={"platform": platform})
        return _client_redirect(platform, status="failed", reason="account_limit_reached")
    except ExternalServiceException:
        logger.warning("instagram_oauth.callback_token_exchange_failed", extra={"platform": platform})
        return _client_redirect(platform, status="failed", reason="token_exchange_failed")
    except Exception:
        logger.exception("instagram_oauth.callback_unexpected_error", extra={"platform": platform})
        return _client_redirect(platform, status="failed", reason="oauth_error")

    return _client_redirect(platform, status="connected")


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
