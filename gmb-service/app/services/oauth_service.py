"""Business logic for the Google OAuth connect flow. Routes call this;
`GoogleBusinessProfileClient` supplies raw Google API access, this class
supplies the actual "what does connecting a Google account mean" rules
(state validation, identity resolution, persistence, on-demand token
refresh, disconnect).
"""

import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.core.account_restriction import require_unrestricted
from app.core.config import Settings
from app.models.gmb_account import GmbAccount
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.google_client import (
    GoogleBusinessProfileClient,
    GoogleOAuthGrantInvalidError,
    GoogleOAuthMalformedResponseError,
    GoogleRefreshTokenMissingError,
)
from sendlo_shared.event_bus import EventPublisher, GmbStatusChangedEvent
from sendlo_shared.exceptions import ExternalServiceException, NotFoundException, UnauthorizedException
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.oauth")

IndependentSessionScope = Callable[[], AbstractAsyncContextManager[AsyncSession]]

# Upper bound on how long grant retirement waits for the account row. The
# caller's own transaction may already hold that row's lock (e.g. a worker
# that flushed an earlier refresh in the same transaction); waiting on it
# would self-deadlock, so the independent transaction gives up quickly and
# the caller's transaction carries the change instead (see
# `_retire_dead_grant`).
_RETIREMENT_LOCK_TIMEOUT = "2s"


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


class GmbOAuthService:
    def __init__(
        self,
        *,
        settings: Settings,
        oauth_state_repo: OAuthStateRepository,
        gmb_account_repo: GmbAccountRepository,
        google_client: GoogleBusinessProfileClient,
        event_publisher: EventPublisher | None = None,
        independent_session_scope: IndependentSessionScope | None = None,
        restriction_gate=None,
    ) -> None:
        """`event_publisher`: only processes that already own a RabbitMQ
        publisher pass one (today: the review-sync worker). The API process has
        no broker connection by design, so a grant it retires publishes no
        `gmb.status.changed` — `gmb_accounts.connected` stays the durable
        source of truth every reader uses (the event has no consumer).

        `independent_session_scope`: how `_retire_dead_grant` opens its own
        short transaction. Defaults to a new session on the caller's bind (a
        fresh pooled connection when bound to an engine)."""
        self._settings = settings
        self._oauth_states = oauth_state_repo
        self._accounts = gmb_account_repo
        self._google = google_client
        self._events = event_publisher
        self._independent_session_scope = independent_session_scope
        # H1.3: account-restriction gate for connect/callback (None -> the service-wide gate).
        self._restriction_gate = restriction_gate

    async def create_connect_request(self, *, user_id: uuid.UUID, platform: str = "web") -> str:
        """Start the OAuth flow: mint a CSRF state (tagged with which client
        started it, for the callback's post-connect redirect), return
        Google's authorization URL.

        H1.3: refused (403 `ACCOUNT_RESTRICTED`, or 503 while restriction
        state is unknown) for a restricted account — an open deletion request
        or a manual admin hard delete in progress — so no new Google grant can
        be started for an account being deleted.
        """
        await require_unrestricted(user_id, gate=self._restriction_gate)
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
        # H1.3: the state's owner may have become restricted (deletion request,
        # or a manual admin hard delete that locked the account) after the flow
        # started. Checked BEFORE the code is exchanged, so no token is ever
        # obtained and no account row created, refreshed or reassigned for them.
        await require_unrestricted(state_record.user_id, gate=self._restriction_gate)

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

        # Prior state, captured before the upsert mutates the same row (the
        # lock taken here is the one the upsert re-acquires — same
        # transaction), purely for the connect log line below.
        prior = await self._accounts.get_locked_by_google_user_id(str(google_user_id))
        prior_connected = prior.connected if prior is not None else None
        prior_had_refresh_token = bool(prior.refresh_token) if prior is not None else False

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
            extra={
                "user_id": str(state_record.user_id),
                "gmb_account_id": str(account.id),
                "reconnect": prior is not None,
                "was_connected": prior_connected,
                "new_refresh_token_issued": refresh_token is not None,
                "stale_refresh_token_cleared": (
                    prior is not None and prior_connected is False and prior_had_refresh_token and refresh_token is None
                ),
                # Seconds until Google expires this refresh token, when the
                # grant is time-limited (e.g. an OAuth app in Testing status).
                "refresh_token_expires_in": _non_negative_int(token_response.get("refresh_token_expires_in")),
            },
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

        A dead grant (`invalid_grant`, or no refresh token stored) retires the
        account before the 409 propagates — see `_retire_dead_grant`. Every
        other failure (5xx, timeout, `invalid_client`, malformed response)
        propagates as a 502 and leaves the account untouched.
        """
        stale_refresh_token = account.refresh_token or None
        if stale_refresh_token is None:
            missing = GoogleRefreshTokenMissingError()
            await self._retire_dead_grant(account, stale_refresh_token=None, exc=missing)
            raise missing

        try:
            token_response = await self._google.refresh_access_token(refresh_token=stale_refresh_token)
        except GoogleOAuthGrantInvalidError as exc:
            await self._retire_dead_grant(account, stale_refresh_token=stale_refresh_token, exc=exc)
            raise
        new_access_token = token_response.get("access_token")
        if not new_access_token:
            raise GoogleOAuthMalformedResponseError(
                "Google's sign-in service returned an unexpected response. Please try again shortly.",
                grant_type="refresh_token",
                oauth_error="missing_access_token",
            )

        if not await self._accounts.lock_unless_detached(account.id):
            # Account deletion cleared this row while Google was answering. Storing the new token would put a
            # credential back on a deleted account (audit AD-08); its grant is revoked, so it is simply dropped.
            logger.info("gmb_account.refreshed_token_discarded", extra={"gmb_account_id": str(account.id)})
            raise GoogleRefreshTokenMissingError()

        now = datetime.now(timezone.utc)
        expires_in = token_response.get("expires_in")
        account.access_token = new_access_token
        if expires_in is not None:
            account.token_expires_at = now + timedelta(seconds=int(expires_in))
        rotated_refresh_token = token_response.get("refresh_token")
        if isinstance(rotated_refresh_token, str) and rotated_refresh_token and rotated_refresh_token != stale_refresh_token:
            # OAuth 2.0 allows the server to rotate refresh tokens; the old one
            # may stop working, so the new one must be persisted in the same
            # flush as the new access token.
            account.refresh_token = rotated_refresh_token
            logger.info("gmb_account.refresh_token_rotated", extra={"gmb_account_id": str(account.id)})
        account.last_refreshed_at = now
        await self._accounts.save(account)
        return new_access_token

    # ------------------------------------------------------------------
    # Dead-grant retirement
    # ------------------------------------------------------------------
    @asynccontextmanager
    async def _independent_session(self) -> AsyncIterator[AsyncSession]:
        """A short transaction of its own, committed on exit — so the
        retirement survives the caller's transaction rolling back (an API
        request whose session rolls back on the 409 it is about to raise).
        Bound to an engine (production) it is a separate pooled connection;
        bound to a connection (the rollback-scoped test harness) it joins it
        through a savepoint, which is what keeps tests isolated."""
        if self._independent_session_scope is not None:
            async with self._independent_session_scope() as session:
                yield session
            return
        bind = self._accounts.session_bind
        kwargs: dict = {"bind": bind, "expire_on_commit": False, "autoflush": False}
        if not isinstance(bind, AsyncEngine):
            kwargs["join_transaction_mode"] = "create_savepoint"
        session = AsyncSession(**kwargs)
        try:
            async with session.begin():
                yield session
        finally:
            await session.close()

    async def _retire_dead_grant(
        self, account: GmbAccount, *, stale_refresh_token: str | None, exc: GoogleOAuthGrantInvalidError
    ) -> None:
        """Mark `account` disconnected because Google will never accept its
        grant again. Never raises — the caller re-raises `exc`.

        Idempotent and safe under concurrency: the row is re-read under
        `SELECT ... FOR UPDATE`, and only flipped if it is still connected AND
        still holds the exact refresh token that was rejected. So:
          - concurrent failures for one account serialise on the row lock; the
            first retires it and publishes, the rest see `already_disconnected`;
          - a reconnect that committed a NEW refresh token while this request
            was talking to Google is never undone (`superseded`).
        The status event is published only after that transaction commits,
        and only by the call that actually flipped the flag.

        If the independent transaction cannot run (lock timeout because the
        caller's own transaction holds the row, or any DB error), the flag is
        set on the caller's object instead, so a caller that commits (workers)
        still persists it; an API request that rolls back simply retries the
        retirement on its next call.
        """
        outcome = "retired"
        try:
            async with self._independent_session() as session:
                await session.execute(text(f"SET LOCAL lock_timeout = '{_RETIREMENT_LOCK_TIMEOUT}'"))
                fresh = await GmbAccountRepository(session).get_locked_by_id(account.id)
                if fresh is None:
                    outcome = "not_found"
                elif (fresh.refresh_token or None) != stale_refresh_token:
                    outcome = "superseded"
                elif not fresh.connected:
                    outcome = "already_disconnected"
                else:
                    fresh.connected = False
                    await session.flush()
        except Exception as db_exc:  # noqa: BLE001 - must never mask the OAuth error
            outcome = "persist_failed"
            logger.warning(
                "gmb_account.grant_retirement_persist_failed",
                extra={"gmb_account_id": str(account.id), "error_type": type(db_exc).__name__},
            )

        if outcome in ("retired", "already_disconnected", "not_found"):
            # Reflect committed state on the caller's object WITHOUT marking it
            # dirty, so a caller that later commits never re-writes this column
            # (which could otherwise overwrite a reconnect made in between).
            set_committed_value(account, "connected", False)
        elif outcome == "persist_failed":
            account.connected = False

        logger.warning(
            "gmb_account.grant_invalid",
            extra={"gmb_account_id": str(account.id), "retirement_outcome": outcome, **exc.log_fields()},
        )
        if outcome == "retired":
            await self._publish_status_changed(account)

    async def _publish_status_changed(self, account: GmbAccount) -> None:
        if self._events is None:
            return
        try:
            await self._events.publish(
                GmbStatusChangedEvent(
                    user_id=str(account.user_id),
                    gmb_account_id=str(account.id),
                    connected=False,
                    token_expired=True,
                )
            )
        except Exception as publish_exc:  # noqa: BLE001 - best-effort, after commit
            logger.warning(
                "gmb_account.status_event_publish_failed",
                extra={"gmb_account_id": str(account.id), "error_type": type(publish_exc).__name__},
            )
