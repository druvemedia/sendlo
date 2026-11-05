"""The account-lookup + rate-limit check shared by every kind of Meta call
`DeliveryManager.send_dm_now` and `PublicReplyExecutor` both need — the
same account-connected and per-app/page/creator rate-limit requirements
apply regardless of whether the call is a DM or a public reply. Extracted
once a second caller actually needed it (see the "extract abstractions
after the second concrete implementation appears" principle already
applied elsewhere in this codebase), not built speculatively ahead of that.

Eligibility (Meta's private-messaging window) is deliberately NOT part of
this guard — it's a DM-specific concept `send_dm_now` still checks on its
own; public replies have no equivalent restriction.
"""

import uuid

from app.models.instagram_account import InstagramAccount
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.core.account_restriction import restriction_gate
from app.services.exceptions import (
    AccountRestrictedForDeletion,
    AccountUnavailable,
    MetaRateLimited,
    RestrictionStateUnknown,
)
from sendlo_shared.account_restrictions import RestrictionState
from app.services.rate_limiter import MetaRateLimiter


class MetaCallGuard:
    def __init__(self, *, account_repo: InstagramAccountRepository, rate_limiter: MetaRateLimiter) -> None:
        self._accounts = account_repo
        self._rate_limiter = rate_limiter

    async def ensure_can_call(self, *, instagram_account_id: uuid.UUID, user_id: uuid.UUID) -> InstagramAccount:
        """Returns the connected account, or raises
        `AccountUnavailable`/`MetaRateLimited` — including their Sendlo V1.1
        account-restriction subclasses (§5.7): every Meta call made on a
        user's behalf passes here, so this is instagram-service's single
        enforcement point.
        """
        account = await self._accounts.get_by_id(instagram_account_id)
        if account is None or not account.connected:
            raise AccountUnavailable("Instagram account not found or disconnected")
        restriction = await restriction_gate.state(account.user_id)
        if restriction is RestrictionState.RESTRICTED:
            raise AccountRestrictedForDeletion("Account owner has an open account-deletion request")
        if restriction is RestrictionState.UNKNOWN:
            raise RestrictionStateUnknown("Account restriction state unavailable; deferring")

        if await self._rate_limiter.is_rate_limited(instagram_account_id=instagram_account_id, user_id=user_id):
            raise MetaRateLimited("Meta API rate limit reached")

        return account
