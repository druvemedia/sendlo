"""Ingests client-side (web/mobile) product events submitted via
`POST /api/v1/analytics/events`.

Two hard rules from the approved plan, both enforced here:

1. Only an explicit allowlist of known UI/product events is accepted — "we
   need to know how users use Sendlo," not "log every click." An unknown
   `event_name` is rejected (400), not silently stored, so a typo'd client
   integration fails loudly during development rather than polluting
   `raw_events` forever.
2. These events NEVER feed a business-critical metric. They're stored with
   `product_area="product_usage"`, a value the aggregation worker's
   platform/workspace metric builders (`app/workers/aggregation_worker.py`)
   never read — messages/revenue/automation counts come exclusively from
   backend domain events, which can't be lost to an app crash, a closed
   browser tab, or an ad blocker the way a client-side event can.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.raw_event_repository import RawEventRepository
from app.schemas.client_event import ClientEventIn
from sendlo_shared.exceptions import ValidationException

ALLOWED_CLIENT_EVENT_NAMES: frozenset[str] = frozenset(
    {
        "screen_view",
        "feature_opened",
        "button_clicked",
        "onboarding_started",
        "onboarding_completed",
        "settings_changed",
        "checkout_started",
        "analytics_page_opened",
        "filter_used",
    }
)


async def ingest_client_events(
    *, events: list[ClientEventIn], workspace_id: str, session: AsyncSession
) -> int:
    unknown = {e.event_name for e in events} - ALLOWED_CLIENT_EVENT_NAMES
    if unknown:
        raise ValidationException(f"Unknown client event name(s): {sorted(unknown)}")

    repo = RawEventRepository(session)
    stored = 0
    for event in events:
        inserted = await repo.record_client_event(
            event_id=str(uuid.uuid4()),
            event_name=event.event_name,
            occurred_at=event.occurred_at,
            workspace_id=workspace_id,
            actor_id=workspace_id,
            properties=event.properties,
            platform=event.platform,
        )
        stored += int(inserted)
    return stored
