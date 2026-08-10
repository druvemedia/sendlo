"""Tests for `ingest_client_events` — the allowlist rejection and the
"never business-critical" `product_area` tagging.
"""

import uuid

import pytest

from app.repositories.raw_event_repository import RawEventRepository
from app.schemas.client_event import ClientEventIn
from app.services.client_event_service import ingest_client_events
from sendlo_shared.exceptions import ValidationException

pytestmark = pytest.mark.asyncio


async def test_ingest_accepts_allowlisted_event(db_session):
    workspace_id = str(uuid.uuid4())
    events = [ClientEventIn(event_name="screen_view", platform="web", properties={"screen": "dashboard"})]

    stored = await ingest_client_events(events=events, workspace_id=workspace_id, session=db_session)

    assert stored == 1


async def test_ingest_rejects_unknown_event_name(db_session):
    events = [ClientEventIn(event_name="totally_made_up_event", platform="web")]

    with pytest.raises(ValidationException):
        await ingest_client_events(events=events, workspace_id=str(uuid.uuid4()), session=db_session)


async def test_ingested_client_event_tagged_product_usage_area(db_session):
    workspace_id = str(uuid.uuid4())
    events = [ClientEventIn(event_name="button_clicked", platform="ios", properties={"button": "connect_instagram"})]

    await ingest_client_events(events=events, workspace_id=workspace_id, session=db_session)

    rows = await RawEventRepository(db_session).get_for_day(events[0].occurred_at.date())
    matching = [r for r in rows if r.workspace_id == workspace_id]
    assert matching
    assert matching[0].product_area == "product_usage"
    assert matching[0].source == "client:ios"
