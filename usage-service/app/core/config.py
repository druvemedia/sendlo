"""usage-service configuration.

Usage & Limits Tracking, Phase 4 (scaffold — no traffic yet). Owns
`usage.usage_periods`/`usage.usage_ledger` only: the durable history/audit
trail and billing-period bookkeeping for plan usage. Deliberately NOT on
the hot send path — `SendDMExecutor`/`PublicReplyExecutor` (instagram-
service) and `AutomationService` (automation-service) enforce limits by
calling `sendlo_shared.usage.check_and_consume` directly against the
shared Redis instance (see that module's docstring); this service only
ever receives already-durable domain events over RabbitMQ and answers
creator/admin read queries, never a synchronous call from either producing
service.
"""

from functools import lru_cache

from pydantic import Field
from sendlo_shared.config import BaseServiceSettings


class Settings(BaseServiceSettings):
    service_name: str = Field(default="usage-service", alias="SERVICE_NAME")
    postgres_schema: str = Field(default="usage", alias="POSTGRES_SCHEMA")

    default_page_size: int = Field(default=25, alias="DEFAULT_PAGE_SIZE")
    max_page_size: int = Field(default=100, alias="MAX_PAGE_SIZE")

    # Usage & Limits Tracking, Phase 7: the queue `usage_event_consumer`
    # binds to `automation.matched`/`dm.sent`/`public_reply.sent` on.
    usage_events_queue: str = Field(default="usage_events", alias="USAGE_EVENTS_QUEUE")


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for usage-service."""
    return Settings()
