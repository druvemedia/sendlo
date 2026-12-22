"""Business logic for the Instagram OAuth connect flow. Routes call this;
`InstagramGraphClient` supplies raw Meta API access, this class supplies the
actual "what does connecting an account mean" rules (state validation,
picking which Page/IG account to use, persistence, webhook subscription,
eventing).
"""

import uuid
from datetime import timedelta

import app.core.account_restriction as account_restriction
from app.core.config import Settings
from app.core.free_tier import FREE_TIER_LIMITS
from app.models.enums import AccountType
from app.models.instagram_account import InstagramAccount
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.account_cache import cache_account_mapping
from app.services.graph_client import InstagramGraphClient
from sendlo_shared.account_restrictions import require_unrestricted
from sendlo_shared.entitlement import get_effective_limits
from sendlo_shared.event_bus import EventPublisher, InstagramAccountConnectedEvent, InstagramStatusChangedEvent
from sendlo_shared.exceptions import NotFoundException, UnauthorizedException
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient
from sendlo_shared.usage import enforce_resource_limit
from sendlo_shared.utils import utcnow

logger = get_logger("instagram-service.oauth")


# --- LEGACY: Facebook Login for Business (commented out, not deleted) ---
# class NoInstagramAccountFoundError(Exception):
#     """Raised when none of the user's Facebook Pages have a connected Instagram business account."""


class UnsupportedAccountTypeError(Exception):
    """Raised when the account that completed Instagram Login isn't a
    professional (Business/Creator) account.

    Under the legacy flow this was never reachable in practice — a
    Facebook Page's `instagram_business_account` field is only ever
    populated for a linked *professional* account, so "not a business
    account" was structurally impossible to observe here. Instagram Login
    authenticates the Instagram account directly with no such structural
    guarantee, so this is now an explicit application-level check.
    """


class InstagramOAuthService:
    def __init__(
        self,
        *,
        settings: Settings,
        oauth_state_repo: OAuthStateRepository,
        instagram_account_repo: InstagramAccountRepository,
        graph_client: InstagramGraphClient,
        redis_client: RedisClient | None = None,
        event_publisher: EventPublisher | None = None,
        restriction_gate=None,
    ) -> None:
        self._settings = settings
        # H1 / H-A: None = the service's module-level gate, looked up at call time.
        self._restriction_gate = restriction_gate
        self._oauth_states = oauth_state_repo
        self._accounts = instagram_account_repo
        self._graph = graph_client
        self._redis = redis_client
        self._events = event_publisher

    async def _require_unrestricted(self, user_id: uuid.UUID) -> None:
        """H1 / H-A (2026-11-24): a restricted account — an open deletion request, a manual admin hard delete that
        locked it, or one deleted within auth-service's tombstone window — can't start, complete or refresh an
        Instagram connection: 403 `ACCOUNT_RESTRICTED`; 503 while restriction state is unknown (fail closed)."""
        await require_unrestricted(self._restriction_gate or account_restriction.restriction_gate, user_id)

    async def _publish(self, event) -> None:
        if self._events is not None:
            await self._events.publish(event)

    async def _cache_account_mapping(self, account: InstagramAccount) -> None:
        """Lets webhook-service's outbox worker (Milestone 6) resolve a raw
        Meta webhook `entry[].id` to this account without a synchronous HTTP
        call to instagram-service on the webhook hot path — see
        `sendlo_shared.cache.instagram_account` for why.

        Under Instagram Login, `entry[].id` IS `instagram_user_id` directly
        (there is no Facebook Page indirection), so the cache key is now
        derived from that column instead of the old `facebook_page_id`.
        """
        if self._redis is None:
            return
        await cache_account_mapping(self._redis, account)

    async def _publish_instagram_status_changed(self, account: InstagramAccount, *, reason: str) -> None:
        """Milestone 10: the only way `instagram_status:{user_id}` in Redis
        ever gets (re)populated — instagram-service never writes that key
        itself, so automation-service's `capability_cache_consumer` (or any
        future consumer) can rebuild it by replaying this event without
        instagram-service needing to know anything about another service's
        Redis cache-key conventions.
        """
        token_expired = account.token_expires_at is not None and account.token_expires_at <= utcnow()
        await self._publish(
            InstagramStatusChangedEvent(
                user_id=str(account.user_id),
                connected=account.connected,
                token_expired=token_expired,
                # Unified Notifications Phase 1: lets notification-service tell a real change from a replay.
                instagram_account_id=str(account.id),
                username=account.username,
                reason=reason,
            )
        )

    async def create_connect_request(self, *, user_id: uuid.UUID, platform: str = "web") -> str:
        """Start the OAuth flow: mint a CSRF state (tagged with which client
        started it, for the callback's post-connect redirect), return Meta's
        authorization URL.

        H1 / H-A: refused for a restricted account before any state is minted."""
        await self._require_unrestricted(user_id)
        state_record = await self._oauth_states.create(
            user_id=user_id,
            expires_in_minutes=self._settings.oauth_state_expire_minutes,
            platform=platform,
        )
        return self._graph.build_authorization_url(state=state_record.state)

    async def resolve_redirect_platform(self, state: str | None) -> str:
        """Which client to send the callback's final redirect to.

        Deliberately tolerant — looked up independently of (and before)
        state *validation*, so even a failure path Meta redirects to (bad
        state, denied consent, etc.) still sends the user back to the
        right app instead of stranding them on a generic page. Falls back
        to "web" when state is missing/unrecognized entirely, since at
        that point there is no way to know who initiated the attempt.
        """
        if state is None:
            return "web"
        platform = await self._oauth_states.get_platform_by_state(state)
        return platform or "web"

    # --- LEGACY: Facebook Login for Business (commented out, not deleted).
    # This is the Page-discovery loop the audit flagged as the single
    # largest block of Facebook-Login-specific logic: enumerate every
    # Facebook Page the user manages, find the first one with a linked
    # Instagram Business Account, and use THAT page's access token. See
    # `handle_callback` below for the Instagram Login replacement — there
    # is no Page, no loop, and no "no page qualifies" failure mode, since
    # the account that authorizes IS the account being connected.
    # ------------------------------------------------------------------
    # async def handle_callback_legacy(self, *, code: str, state: str) -> InstagramAccount:
    #     state_record = await self._oauth_states.get_valid_by_state(state)
    #     if state_record is None:
    #         raise UnauthorizedException("Invalid, expired, or already-used OAuth state")
    #     await self._oauth_states.mark_used(state_record)
    #
    #     short_lived_token = await self._graph.exchange_code_for_short_lived_token(code=code)
    #     long_lived_token, expires_in = await self._graph.exchange_for_long_lived_token(
    #         short_lived_token=short_lived_token
    #     )
    #
    #     pages = await self._graph.get_facebook_pages(user_access_token=long_lived_token)
    #
    #     for page in pages:
    #         page_id = page["id"]
    #         page_access_token = page["access_token"]
    #         instagram_user_id = await self._graph.get_instagram_business_account_id(
    #             page_id=page_id, page_access_token=page_access_token
    #         )
    #         if instagram_user_id is None:
    #             continue
    #
    #         details = await self._graph.get_instagram_account_details_legacy(
    #             instagram_user_id=instagram_user_id, page_access_token=page_access_token
    #         )
    #
    #         token_expires_at = None
    #         if expires_in is not None:
    #             token_expires_at = utcnow() + timedelta(seconds=expires_in)
    #
    #         account = await self._accounts.upsert_by_instagram_user_id(
    #             user_id=state_record.user_id,
    #             instagram_user_id=instagram_user_id,
    #             facebook_page_id=page_id,
    #             access_token=page_access_token,
    #             business_account_id=instagram_user_id,
    #             token_expires_at=token_expires_at,
    #             username=details.get("username"),
    #             account_type=details.get("account_type"),
    #         )
    #         account.last_refreshed_at = utcnow()
    #
    #         await self._graph.subscribe_page_webhooks(
    #             page_id=page_id, page_access_token=page_access_token
    #         )
    #         await self._cache_account_mapping(account)
    #         await self._publish_instagram_status_changed(account)
    #
    #         await self._publish(
    #             InstagramAccountConnectedEvent(
    #                 user_id=str(state_record.user_id),
    #                 instagram_account_id=str(account.id),
    #                 instagram_user_id=instagram_user_id,
    #                 username=account.username,
    #             )
    #         )
    #         return account
    #
    #     raise NoInstagramAccountFoundError(
    #         "None of this user's Facebook Pages have a connected Instagram professional account"
    #     )

    async def handle_callback(self, *, code: str, state: str) -> InstagramAccount:
        """Complete the OAuth flow after Meta redirects back with `code`/`state`.

        Instagram Login flow: code -> short-lived token (already carries the
        account's own scoped `user_id`, no Page lookup) -> long-lived token
        -> account details fetched with the account's OWN token -> persist
        -> subscribe this account's webhooks -> cache -> publish.
        """
        state_record = await self._oauth_states.get_valid_by_state(state)
        if state_record is None:
            raise UnauthorizedException("Invalid, expired, or already-used OAuth state")
        # Burn the state immediately — before any Graph API call — so a
        # failed exchange can't be retried by replaying this callback URL.
        await self._oauth_states.mark_used(state_record)
        # H1 / H-A: the state's owner may have become restricted (or been deleted) after the flow started. Checked
        # AFTER the state is burned (no replay) and BEFORE the code is exchanged, so for a restricted owner Meta is
        # never called: no token, no account row created/refreshed/reassigned, no webhook subscription, no event.
        await self._require_unrestricted(state_record.user_id)

        short_lived_token, instagram_user_id = await self._graph.exchange_code_for_short_lived_token(
            code=code
        )
        long_lived_token, expires_in = await self._graph.exchange_for_long_lived_token(
            short_lived_token=short_lived_token
        )

        details = await self._graph.get_instagram_account_details(access_token=long_lived_token)
        # `/me` echoes the account's own id back — prefer it over the code
        # exchange's `user_id` as the source of truth (same value in
        # practice, but this is the more authoritative of the two calls).
        instagram_user_id = str(details.get("user_id", instagram_user_id))

        account_type = details.get("account_type")
        if account_type == AccountType.PERSONAL.value:
            raise UnsupportedAccountTypeError(
                "This Instagram account is a personal account. Connect a "
                "Business or Creator account to use Sendlo."
            )

        token_expires_at = None
        if expires_in is not None:
            token_expires_at = utcnow() + timedelta(seconds=expires_in)

        # Usage & Limits Tracking, Phase 5: the `accounts` resource-count
        # limit - only applies to a genuinely NEW connection for this user.
        # Re-authenticating/refreshing an account this same user already
        # has connected must stay a no-op against the limit (it consumes
        # no new slot); reclaiming a disconnected row, or connecting one
        # never seen before, does. Redis unavailable fails OPEN (same
        # policy as `get_watermark_config`'s missing-cache-entry default) -
        # a plan-limit check must never be why a real OAuth connect fails.
        if self._redis is not None:
            existing = await self._accounts.get_by_instagram_user_id(instagram_user_id)
            is_reconnect_of_own_account = existing is not None and existing.user_id == state_record.user_id and existing.connected
            if not is_reconnect_of_own_account:
                limits = await get_effective_limits(
                    self._redis, str(state_record.user_id), free_tier_default=FREE_TIER_LIMITS
                )
                current_count = await self._accounts.count_connected_for_user(state_record.user_id)
                enforce_resource_limit(metric="accounts", current_count=current_count, limit=limits.get("accounts", 0))

        account = await self._accounts.upsert_by_instagram_user_id(
            user_id=state_record.user_id,
            instagram_user_id=instagram_user_id,
            access_token=long_lived_token,
            token_expires_at=token_expires_at,
            username=details.get("username"),
            account_type=account_type,
            name=details.get("name"),
            profile_picture_url=details.get("profile_picture_url"),
            followers_count=details.get("followers_count"),
            media_count=details.get("media_count"),
            biography=details.get("biography"),
            website=details.get("website"),
            profile_refreshed_at=utcnow(),
        )
        account.last_refreshed_at = utcnow()

        await self._graph.subscribe_account_webhooks(access_token=long_lived_token)
        await self._cache_account_mapping(account)
        await self._publish_instagram_status_changed(account, reason="oauth_connected")

        await self._publish(
            InstagramAccountConnectedEvent(
                user_id=str(state_record.user_id),
                instagram_account_id=str(account.id),
                instagram_user_id=instagram_user_id,
                username=account.username,
            )
        )
        logger.info(
            "instagram_account.connected",
            extra={"user_id": str(state_record.user_id), "instagram_account_id": str(account.id)},
        )
        return account

    async def list_accounts(self, *, user_id: uuid.UUID) -> list[InstagramAccount]:
        return await self._accounts.list_for_user(user_id)

    async def refresh_profile(self, *, user_id: uuid.UUID, account_id: uuid.UUID) -> InstagramAccount:
        """On-demand profile refresh (`POST /accounts/{id}/refresh-profile`).

        Same Graph call and same fields as connect-time storage — see
        `graph_client.get_instagram_account_details` — just re-run against
        the account's existing stored token instead of a fresh OAuth
        exchange. Does not touch the access token itself; that's
        `token_refresh_worker`'s concern, on its own schedule.
        """
        account = await self._accounts.get_by_id(account_id)
        if account is None or account.user_id != user_id:
            raise NotFoundException("Instagram account not found")
        await self._require_unrestricted(user_id)  # H1 / H-A: a Meta call on the owner's behalf

        details = await self._graph.get_instagram_account_details(access_token=account.access_token)
        account.username = details.get("username")
        account.account_type = details.get("account_type")
        account.name = details.get("name")
        account.profile_picture_url = details.get("profile_picture_url")
        account.followers_count = details.get("followers_count")
        account.media_count = details.get("media_count")
        account.biography = details.get("biography")
        account.website = details.get("website")
        account.profile_refreshed_at = utcnow()

        await self._accounts.save(account)
        return account

    async def disconnect(self, *, user_id: uuid.UUID, account_id: uuid.UUID) -> None:
        account = await self._accounts.get_by_id(account_id)
        if account is None or account.user_id != user_id:
            raise NotFoundException("Instagram account not found")

        # --- LEGACY: Facebook Login for Business (commented out) ---
        # await self._graph.unsubscribe_page_webhooks(
        #     page_id=account.facebook_page_id, page_access_token=account.access_token
        # )
        await self._graph.unsubscribe_account_webhooks(access_token=account.access_token)
        await self._accounts.disconnect(account)
        await self._cache_account_mapping(account)
        await self._publish_instagram_status_changed(account, reason="user_disconnected")
