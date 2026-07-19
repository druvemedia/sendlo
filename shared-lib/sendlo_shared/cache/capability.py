"""Cross-service cache contract for the account-level capability facts
`CapabilityService` gates on (email/phone verified, has a usable
credential). auth-service owns `auth.users` and publishes
`CapabilityChangedEvent` whenever one of these facts changes; it never
writes this cache directly. automation-service's `capability_cache_consumer`
worker materializes those events into this Redis key, and any service can
read it directly — no HTTP call, no coupling to auth-service's schema.

Same contract-lives-in-shared-lib reasoning as
`sendlo_shared.cache.instagram_account`.
"""

from pydantic import BaseModel


def capability_cache_key(user_id: str) -> str:
    return f"capability:{user_id}"


class CapabilityCacheEntry(BaseModel):
    """The value stored at `capability_cache_key(user_id)`."""

    email_verified: bool
    phone_verified: bool
    has_credential: bool
