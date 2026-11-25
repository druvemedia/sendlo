"""`/gmb/oauth/*` and `/gmb/accounts/*` routes.

`POST /gmb/oauth/connect` is authenticated (a Sendlo user must be logged in
to start connecting a Google account). `GET /gmb/oauth/callback` is
deliberately public — it's Google's browser redirecting back with
`?code=&state=`, which can't carry a Sendlo `Authorization` header; `state`
is what ties the callback back to the user who started the flow. Same
shape as instagram-service's `app/api/v1/oauth.py` — see that file's
docstring for the full reasoning (never renders to the browser directly,
never re-exposes the code/state in the redirect it issues).
"""

import uuid
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query
from fastapi.responses import RedirectResponse

from app.api.deps import get_current_user_id, get_oauth_service
from app.core.account_restriction import AccountRestrictedException
from app.core.config import get_settings
from app.core.redis import redis_client
from app.schemas.oauth import ConnectRequest, ConnectResponse, GmbAccountResponse
from app.services.google_client import GoogleOAuthError
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.account_restrictions import RestrictionUnavailableException
from sendlo_shared.exceptions import ConflictException, ExternalServiceException, UnauthorizedException
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import success_response

logger = get_logger("gmb-service.oauth")
router = APIRouter()
settings = get_settings()

connect_rate_limit = build_rate_limit_dependency(
    redis_client, limit=10, window_seconds=60, scope="gmb-oauth-connect"
)
callback_rate_limit = build_rate_limit_dependency(
    redis_client, limit=20, window_seconds=60, scope="gmb-oauth-callback"
)

_REDIRECT_BASE_URLS = {
    "web": lambda: settings.gmb_connect_web_redirect_url,
    "ios": lambda: settings.gmb_connect_ios_redirect_url,
    "android": lambda: settings.gmb_connect_android_redirect_url,
}


def _client_redirect(platform: str, *, status: str, reason: str | None = None) -> RedirectResponse:
    """`platform` only ever selects among the three fixed, backend-
    configured base URLs above — never used to construct a URL directly, so
    this cannot become an open redirect. Query params are a bare status
    flag (+ a small allowlisted `reason` on failure) — never the OAuth
    code/token.
    """
    base_url = _REDIRECT_BASE_URLS.get(platform, _REDIRECT_BASE_URLS["web"])()
    params = {"gmb": status}
    if reason is not None:
        params["reason"] = reason
    separator = "&" if "?" in base_url else "?"
    return RedirectResponse(url=f"{base_url}{separator}{urlencode(params)}", status_code=302)


@router.post("/gmb/oauth/connect", dependencies=[Depends(connect_rate_limit)])
async def connect(
    payload: ConnectRequest = ConnectRequest(),
    user_id: uuid.UUID = Depends(get_current_user_id),
    oauth_service: GmbOAuthService = Depends(get_oauth_service),
) -> dict:
    """Start the OAuth flow: returns the Google authorization URL to redirect the user to."""
    authorization_url = await oauth_service.create_connect_request(
        user_id=user_id, platform=payload.platform
    )
    return success_response(data=ConnectResponse(authorization_url=authorization_url).model_dump())


@router.get("/gmb/oauth/callback", dependencies=[Depends(callback_rate_limit)])
async def callback(
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    oauth_service: GmbOAuthService = Depends(get_oauth_service),
) -> RedirectResponse:
    """Google redirects the user's browser here after they approve/deny access."""
    platform = await oauth_service.resolve_redirect_platform(state)

    if error is not None:
        logger.info("gmb_oauth.callback_denied_or_errored", extra={"platform": platform, "error": error})
        reason = "denied" if error == "access_denied" else "oauth_error"
        return _client_redirect(platform, status="failed", reason=reason)

    if code is None or state is None:
        logger.info("gmb_oauth.callback_missing_params", extra={"platform": platform})
        return _client_redirect(platform, status="failed", reason="invalid_state")

    try:
        await oauth_service.handle_callback(code=code, state=state)
    except UnauthorizedException:
        logger.info("gmb_oauth.callback_invalid_state", extra={"platform": platform})
        return _client_redirect(platform, status="failed", reason="invalid_state")
    except AccountRestrictedException:
        # H1.3: the account is restricted (deletion requested / admin hard
        # delete in progress). Nothing was exchanged or stored.
        logger.info("gmb_oauth.callback_account_restricted", extra={"platform": platform})
        return _client_redirect(platform, status="failed", reason="account_restricted")
    except RestrictionUnavailableException:
        logger.warning("gmb_oauth.callback_restriction_unknown", extra={"platform": platform})
        return _client_redirect(platform, status="failed", reason="temporarily_unavailable")
    except GoogleOAuthError as exc:
        # Any token-endpoint failure (including `invalid_grant` for an
        # expired/reused authorization code): same redirect as before, but
        # Google's OAuth error code and sanitized description reach the log.
        # Never the code, client secret or any token.
        logger.warning(
            "gmb_oauth.callback_token_exchange_failed", extra={"platform": platform, **exc.log_fields()}
        )
        return _client_redirect(platform, status="failed", reason="token_exchange_failed")
    except ConflictException:
        logger.info("gmb_oauth.callback_account_already_connected", extra={"platform": platform})
        return _client_redirect(platform, status="failed", reason="gmb_already_connected")
    except ExternalServiceException:
        logger.warning("gmb_oauth.callback_token_exchange_failed", extra={"platform": platform})
        return _client_redirect(platform, status="failed", reason="token_exchange_failed")
    except Exception:
        logger.exception("gmb_oauth.callback_unexpected_error", extra={"platform": platform})
        return _client_redirect(platform, status="failed", reason="oauth_error")

    return _client_redirect(platform, status="connected")


@router.get("/gmb/accounts")
async def list_accounts(
    user_id: uuid.UUID = Depends(get_current_user_id),
    oauth_service: GmbOAuthService = Depends(get_oauth_service),
) -> dict:
    """List the authenticated user's connected Google accounts."""
    accounts = await oauth_service.list_accounts(user_id=user_id)
    return success_response(
        data=[GmbAccountResponse.model_validate(a).model_dump(mode="json") for a in accounts]
    )


@router.post("/gmb/accounts/{account_id}/disconnect")
async def disconnect(
    account_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    oauth_service: GmbOAuthService = Depends(get_oauth_service),
) -> dict:
    """Disconnect one of the authenticated user's Google accounts."""
    await oauth_service.disconnect(user_id=user_id, account_id=account_id)
    return success_response(message="Google account disconnected")
