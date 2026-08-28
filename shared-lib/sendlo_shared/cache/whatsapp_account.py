"""Cross-service cache contract for resolving a Meta WhatsApp webhook's raw
`phone_number_id` to the Sendlo account that owns it.

Same reasoning as `sendlo_shared.cache.instagram_account`: whatsapp-service
is the only service that owns the `whatsapp_accounts` table, but
webhook-service's outbox worker needs this mapping on every incoming
message, and a synchronous HTTP call to whatsapp-service on that hot path
would add a network hop (and a hard runtime dependency) Meta's aggressive
webhook-retry timeouts don't leave much room for. Instead, whatsapp-service
keeps this Redis-backed lookup up to date whenever an account connects/
disconnects, and any service can read it directly — no HTTP call, no
coupling to whatsapp-service's schema.

Both sides of this contract (the writer in whatsapp-service, the reader in
webhook-service) must agree on the exact key format and value shape, so it
lives here rather than being duplicated/re-derived in each service.

Keyed by `phone_number_id`, not `waba_id` — a WABA can hold multiple phone
numbers, and sending/receiving happens per phone number, so that's the
natural resolution key (same reasoning as `WhatsAppAccount.phone_number_id`
being the unique column, not `waba_id`).
"""

from pydantic import BaseModel


def whatsapp_account_cache_key(phone_number_id: str) -> str:
    return f"whatsapp_account:by_phone_number_id:{phone_number_id}"


class WhatsAppAccountCacheEntry(BaseModel):
    """The value stored at `whatsapp_account_cache_key(phone_number_id)`."""

    user_id: str
    whatsapp_account_id: str
    connected: bool
