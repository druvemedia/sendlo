"""Cross-service cache contract for resolving a Meta webhook's raw
`instagram_user_id` to the Sendlo account that owns it.

instagram-service is the only service that owns the `instagram_accounts`
table, but webhook-service's outbox worker (Milestone 6) needs this mapping
on every incoming comment, and a synchronous HTTP call to instagram-service
on that hot path would add a network hop (and a hard runtime dependency)
Meta's aggressive webhook-retry timeouts don't leave much room for.
Instead, instagram-service keeps this Redis-backed lookup up to date
whenever an account connects/disconnects, and any service can read it
directly — no HTTP call, no coupling to instagram-service's schema.

Both sides of this contract (the writer in instagram-service, the reader in
webhook-service) must agree on the exact key format and value shape, so it
lives here rather than being duplicated/re-derived in each service.

Key format changed with the Instagram Login migration: it used to be keyed
by a Facebook Page id (`by_page_id`) because Facebook Login for Business
routed webhook events through a Page. Instagram Login has no Page at all —
Meta's webhook `entry[].id` is the Instagram account's own scoped id
directly — so the key is now derived from that id instead. This is a pure
Redis cache (TTL-bounded, rebuilt on every connect/disconnect, and
self-healing via `rebuild_instagram_status`), so renaming the key format
outright is safe: there is no persisted data to migrate, only a cache that
repopulates itself.
"""

from pydantic import BaseModel


def instagram_account_cache_key(instagram_user_id: str) -> str:
    return f"instagram_account:by_instagram_user_id:{instagram_user_id}"


class InstagramAccountCacheEntry(BaseModel):
    """The value stored at `instagram_account_cache_key(instagram_user_id)`."""

    user_id: str
    instagram_account_id: str
    connected: bool


def instagram_status_cache_key(user_id: str) -> str:
    """Milestone 10: a *user*-id-keyed view of connection status, distinct
    from the page-id-keyed lookup above (different consumer, different key —
    automation-service's capability gate doesn't know a user's
    `facebook_page_id` and has no reason to). Written by
    automation-service's `capability_cache_consumer` worker from
    `InstagramStatusChangedEvent`, published by instagram-service —
    never written directly by instagram-service itself, to keep the two
    services decoupled from each other's cache-key conventions.
    """
    return f"instagram_status:{user_id}"


class InstagramStatusCacheEntry(BaseModel):
    """The value stored at `instagram_status_cache_key(user_id)`.

    `token_expired` is computed once at event-publish time from
    `InstagramAccount.token_expires_at` — it can go stale if a token expires
    from time passing alone with no connect/disconnect event in between.
    Accepted, documented limitation; automatic token refresh is deferred to
    a future milestone.
    """

    connected: bool
    token_expired: bool
