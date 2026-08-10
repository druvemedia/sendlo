"""Client-side (web/mobile) product event ingestion —
`POST /api/v1/analytics/events`. See `app/services/client_event_service.py`
for the allowlist and the "never business-critical" rule.
"""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import client_event_rate_limit, get_current_user_id
from app.core.config import get_settings
from app.db.session import get_db
from app.schemas.client_event import ClientEventBatchIn
from app.services.client_event_service import ingest_client_events
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/analytics")
settings = get_settings()


@router.post("/events", dependencies=[Depends(client_event_rate_limit)])
async def post_events(
    body: ClientEventBatchIn,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    if len(body.events) > settings.client_event_batch_max_size:
        raise ValidationException(
            f"Batch size {len(body.events)} exceeds max of {settings.client_event_batch_max_size}"
        )
    stored = await ingest_client_events(events=body.events, workspace_id=user_id, session=db)
    return success_response(data={"accepted": len(body.events), "stored": stored})
