"""Milestone 10: gates access to the platform until a user has verified
email, verified phone, a usable credential (verified phone, Google or
Apple), and
(optionally, per-service) a connected Instagram account.

All mutable authorization state lives in Redis, not the JWT — a JWT stays
valid for its full lifetime regardless of what happens to the account
afterward, so embedding these facts as claims would create a stale-token
window after any profile/verification change. Reading live from Redis on
every request avoids that entirely, at the cost of one (or two) cheap
Redis reads per gated request.

Redis here is a *materialized, disposable view*, not a source of truth —
`auth.users`/`instagram.instagram_accounts` are. A cache miss (Redis
flushed, a fresh deploy before any events have landed) fails closed: the
fix is a fast rebuild-by-replay (see each service's `rebuild_*` worker
script), not guessing at missing data.
"""

from collections.abc import Awaitable, Callable
from typing import TypeVar

from fastapi import Depends

from sendlo_shared.cache import (
    CapabilityCacheEntry,
    InstagramStatusCacheEntry,
    capability_cache_key,
    instagram_status_cache_key,
)
from sendlo_shared.exceptions import ForbiddenException
from sendlo_shared.redis import RedisClient

T = TypeVar("T")


class CapabilityDeniedException(ForbiddenException):
    """A 403 with a machine-readable `code` in `errors[0]["code"]` — the
    existing response envelope has no top-level `code` field, so this
    follows the same `errors=[{"code": ..., "message": ...}]` shape
    `AppException` already supports.
    """

    def __init__(self, *, code: str, message: str) -> None:
        super().__init__(message, errors=[{"code": code, "message": message}])


# Reserved for a future "bulk capability summary" endpoint — no concrete
# call site in Milestone 10, listed here so the constant exists rather than
# being invented ad hoc later.
ACCOUNT_INCOMPLETE = "ACCOUNT_INCOMPLETE"


async def check_account_capability(redis_client: RedisClient, user_id: str) -> None:
    """Ordered chain: email verified -> phone verified -> has a credential.
    A missing cache entry defaults to all-`False` (fail closed).
    """
    cached = await redis_client.get_json(capability_cache_key(user_id))
    entry = (
        CapabilityCacheEntry.model_validate(cached)
        if cached is not None
        else CapabilityCacheEntry(email_verified=False, phone_verified=False, has_credential=False)
    )
    if not entry.email_verified:
        raise CapabilityDeniedException(code="EMAIL_NOT_VERIFIED", message="Please verify your email address.")
    if not entry.phone_verified:
        raise CapabilityDeniedException(code="PHONE_NOT_VERIFIED", message="Please verify your phone number.")
    if not entry.has_credential:
        # The code's name predates OTP-only sign-in. It is kept because
        # released clients match on it; it now means "no way to sign in".
        raise CapabilityDeniedException(
            code="PASSWORD_NOT_SET", message="Please add a verified mobile number or link a Google account."
        )


async def check_instagram_capability(redis_client: RedisClient, user_id: str) -> None:
    """Distinguishes "never connected" from "connected but the token has
    expired" — the latter needs a reconnect, not a first-time connect.
    """
    cached = await redis_client.get_json(instagram_status_cache_key(user_id))
    if cached is None or not InstagramStatusCacheEntry.model_validate(cached).connected:
        raise CapabilityDeniedException(
            code="INSTAGRAM_NOT_CONNECTED", message="Please connect your Instagram account first."
        )
    if InstagramStatusCacheEntry.model_validate(cached).token_expired:
        raise CapabilityDeniedException(
            code="INSTAGRAM_RECONNECT_REQUIRED",
            message="Your Instagram connection has expired. Please reconnect.",
        )


def build_capability_dependency(
    *,
    get_current_user_id: Callable[..., Awaitable[T]],
    redis_client: RedisClient,
    require_instagram: bool = True,
) -> Callable[..., Awaitable[T]]:
    """`get_current_user_id` is the caller's own already-built dependency —
    every service already has one. No full-token/claims dependency needed:
    every fact this checks comes from Redis, keyed by user_id, not from the
    JWT itself.
    """

    async def require_capability(user_id: T = Depends(get_current_user_id)) -> T:
        await check_account_capability(redis_client, str(user_id))
        if require_instagram:
            await check_instagram_capability(redis_client, str(user_id))
        return user_id

    return require_capability
