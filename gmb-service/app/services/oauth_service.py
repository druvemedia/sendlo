"""Business logic for the Google OAuth connect flow. Routes call this;
`GoogleBusinessProfileClient` supplies raw Google API access, this class
supplies the actual "what does connecting a Google account mean" rules
(state validation, identity resolution, persistence, on-demand token
refresh, disconnect).
"""

import uuid
from datetime import datetime, timedelta, timezone

from app.core.config import Settings
from app.models.gmb_account import GmbAccount
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.google_client import GoogleBusinessProfileClient
from sendlo_shared.exceptions import ExternalServiceException, NotFoundException, UnauthorizedException
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.oauth")


class GmbOAuthService:
    def __init__(
        self,
        *,
        settings: Settings,
        oauth_state_repo: OAuthStateRepository,
        gmb_account_repo: GmbAccountRepository,
        google_client: GoogleBusinessProfileClient,
    ) -> None:
        self._settings = settings
        self._oauth_states = oauth_state_repo
        self._accounts = gmb_account_repo
        self._google = google_client

    async def create_connect_request(self, *, user_id: uuid.UUID, platform: str = "web") -> str:
        """Start the OAuth flow: mint a CSRF state (tagged with which client
        started it, for the callback's post-connect redirect), return
        Google's authorization URL.
        """
        state_record = await self._oauth_states.create(
            user_id=user_id,
            expires_in_minutes=self._settings.oauth_state_expire_minutes,
            platform=platform,
        )
        return self._google.build_authorization_url(state=state_record.state)

    async def resolve_redirect_platform(self, state: str | None) -> str:
        """Which client to send the callback's final redirect to. Same
        deliberately-tolerant lookup as instagram-service's
        `resolve_redirect_platform` — see that method's docstring.
        """
        if state is None:
            return "web"
        platform = await self._oauth_states.get_platform_by_state(state)
        return platform or "web"

    async def handle_callback(self, *, code: str, state: str) -> GmbAccount:
        """Complete the OAuth flow after Google redirects back with `code`/`state`.

        code -> tokens -> resolve the Google identity (userinfo) -> persist.
        """
        state_record = await self._oauth_states.get_valid_by_state(state)
        if state_record is None:
            raise UnauthorizedException("Invalid, expired, or already-used OAuth state")
        # Burn the state immediately — before any Google API call — so a
        # failed exchange can't be retried by replaying this callback URL.
        await self._oauth_states.mark_used(state_record)

        token_response = await self._google.exchange_code_for_tokens(code=code)
        access_token = token_response.get("access_token")
        if not access_token:
            raise ExternalServiceException("Google token exchange did not return an access_token")
        refresh_token = token_response.get("refresh_token")
        expires_in = token_response.get("expires_in")
        scope = token_response.get("scope")

        token_expires_at = None
        if expires_in is not None:
            token_expires_at = datetime.now(timezone.utc) + timedelta(seconds=int(expires_in))

        userinfo = await self._google.get_userinfo(access_token=access_token)
        google_user_id = userinfo.get("sub")
        if not google_user_id:
            raise ExternalServiceException("Google userinfo did not return a stable account id")

        account = await self._accounts.upsert_by_google_user_id(
            user_id=state_record.user_id,
            google_user_id=str(google_user_id),
            access_token=access_token,
            refresh_token=refresh_token,
            token_expires_at=token_expires_at,
            scope=scope,
            email=userinfo.get("email"),
        )
        account.last_refreshed_at = datetime.now(timezone.utc)
        await self._accounts.save(account)

        logger.info(
            "gmb_account.connected",
            extra={"user_id": str(state_record.user_id), "gmb_account_id": str(account.id)},
        )
        return account

    async def list_accounts(self, *, user_id: uuid.UUID) -> list[GmbAccount]:
        return await self._accounts.list_for_user(user_id)

    async def disconnect(self, *, user_id: uuid.UUID, account_id: uuid.UUID) -> None:
        account = await self._accounts.get_by_id(account_id)
        if account is None or account.user_id != user_id:
            raise NotFoundException("Google account not found")

        # Best-effort — a revoke failure (already revoked, transient Google
        # error) must never block the local disconnect from completing.
        try:
            await self._google.revoke_token(token=account.access_token)
        except ExternalServiceException:
            logger.warning(
                "gmb_account.revoke_failed", extra={"gmb_account_id": str(account.id)}
            )

        await self._accounts.disconnect(account)

    async def get_valid_access_token(self, account: GmbAccount) -> str:
        """Returns a usable access token, refreshing it first if it's
        within `token_refresh_before_expiry_seconds` of expiry (or already
        expired). On-demand, not a background worker — see
        `Settings.token_refresh_before_expiry_seconds`'s docstring for why
        that's the right call for this phase.
        """
        now = datetime.now(timezone.utc)
        needs_refresh = (
            account.token_expires_at is not None
            and account.token_expires_at
            <= now + timedelta(seconds=self._settings.token_refresh_before_expiry_seconds)
        )
        if not needs_refresh:
            return account.access_token
        return await self._refresh(account)

    async def force_refresh_access_token(self, account: GmbAccount) -> str:
        """Unconditional refresh, bypassing the expiry check
        `get_valid_access_token` applies. For the case that check can't
        catch: a stored token that still *looks* unexpired but Google has
        actually rejected (revoked externally, e.g. the merchant removed
        Sendlo's access in their Google Account settings) — Phase 2's
        review-sync-service calls this after a live 401 from Google, not
        proactively. Raises the same way `get_valid_access_token` does if
        there's no refresh_token or the refresh call itself fails.
        """
        return await self._refresh(account)

    async def _refresh(self, account: GmbAccount) -> str:
        """Shared refresh mechanics for both `get_valid_access_token`
        (proactive, expiry-gated) and `force_refresh_access_token`
        (reactive, called after a live 401) — identical Google call and
        persistence, different caller-side trigger.
        """
        if not account.refresh_token:
            raise ExternalServiceException(
                "Google access token expired and no refresh_token is stored for this account"
            )

        token_response = await self._google.refresh_access_token(refresh_token=account.refresh_token)
        new_access_token = token_response.get("access_token")
        if not new_access_token:
            raise ExternalServiceException("Google token refresh did not return an access_token")

        now = datetime.now(timezone.utc)
        expires_in = token_response.get("expires_in")
        account.access_token = new_access_token
        if expires_in is not None:
            account.token_expires_at = now + timedelta(seconds=int(expires_in))
        account.last_refreshed_at = now
        await self._accounts.save(account)
        return new_access_token
