"""whatsapp-service configuration.

Extends the shared `BaseServiceSettings` with WhatsApp Cloud API credentials.
All values are sourced from environment variables / `.env` — never hardcode
secrets.

Phase 1A scope only: manual connection (System User access token pasted in
directly, per Meta Business Manager) — no Embedded Signup, no OAuth
redirect. See docs/architecture/06-channel-architecture.md's placement note
and the explicit Phase 1A approval: Embedded Signup is deferred, not
forgotten.
"""

from functools import lru_cache

from pydantic import Field
from sendlo_shared.config import BaseServiceSettings


class Settings(BaseServiceSettings):
    service_name: str = Field(default="whatsapp-service", alias="SERVICE_NAME")
    postgres_schema: str = Field(default="whatsapp", alias="POSTGRES_SCHEMA")

    # --- WhatsApp Cloud API (Meta Graph API) ---
    # The Cloud API is Meta's Graph API under the WhatsApp product — same
    # host/versioning scheme as instagram-service's Graph API calls, just a
    # different set of edges (`/{phone_number_id}`, `/{phone_number_id}/messages`).
    whatsapp_graph_api_base_url: str = Field(
        default="https://graph.facebook.com/v21.0", alias="WHATSAPP_GRAPH_API_BASE_URL"
    )

    # Fernet key encrypting `whatsapp_accounts.access_token` at rest. The
    # default below is a valid but PUBLIC dev-only key — generate a real one
    # per environment with:
    #   python -c "from sendlo_shared.security import generate_encryption_key as g; print(g())"
    token_encryption_key: str = Field(
        default="zG7fngzMLBI65kNF5tXLVNHZtJBABdzeoGJc_SiLax0=",
        alias="TOKEN_ENCRYPTION_KEY",
    )

    # --- Inbound message consumer (Phase 1B) ---
    # Durable queue name `whatsapp_inbound_consumer.py` binds to
    # `whatsapp_message.received` on, declared at startup (bound to the
    # shared events exchange) so no event published before the worker
    # starts is ever lost.
    whatsapp_inbound_queue: str = Field(
        default="whatsapp_inbound_events", alias="WHATSAPP_INBOUND_QUEUE"
    )


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for whatsapp-service."""
    return Settings()
