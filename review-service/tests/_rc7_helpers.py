"""Shared RC-7 test helpers (rollback `db_session` scope).

Reuses the RC-6 funnel drivers and adds a way to push a whole session
chain past the retention horizon by back-dating its lifecycle anchor
timestamps (and the child rows' timestamps RC-6 filters on).
"""

from datetime import timedelta

from sqlalchemy import update

from app.core.config import get_settings
from app.models.generated_review import GeneratedReview
from app.models.private_feedback import PrivateFeedback
from app.models.review_collection import ReviewCollection
from app.models.review_handoff import ReviewHandoff
from app.models.review_outbox import ReviewOutbox
from app.models.review_session import ReviewSession
from app.repositories.retention_repository import RetentionRepository
from app.services.retention_service import RetentionService
from sendlo_shared.utils import utcnow
from tests._rc6_helpers import analytics_svc, drive_full, seed

__all__ = [
    "analytics_svc",
    "drive_full",
    "seed",
    "retention_service",
    "age_session",
    "age_outbox_row",
    "expire_session",
]


def retention_service(db, *, settings=None) -> RetentionService:
    return RetentionService(
        settings=settings or get_settings(), repo=RetentionRepository(db)
    )


async def age_session(db, session, *, days: int) -> None:
    """Back-date this session's whole chain by `days` so it falls past the
    retention horizon. Only timestamps that are already set are shifted, so
    the retention anchor stays semantically correct (e.g. a STARTED session
    keeps NULL `rated_at`)."""
    when = utcnow() - timedelta(days=days)
    await db.refresh(session)

    vals = {"started_at": when}
    if session.rated_at is not None:
        vals["rated_at"] = when
    if session.questionnaire_completed_at is not None:
        vals["questionnaire_completed_at"] = when
    if session.completed_at is not None:
        vals["completed_at"] = when
    await db.execute(
        update(ReviewSession).where(ReviewSession.id == session.id).values(**vals)
    )

    _child_ts = {
        ReviewCollection: ("submitted_at", "created_at"),
        PrivateFeedback: ("submitted_at", "created_at"),
        GeneratedReview: ("created_at", "succeeded_at", "edited_at"),
        ReviewHandoff: ("created_at", "copied_at", "redirected_at"),
    }
    for model, cols in _child_ts.items():
        for col in cols:
            column = getattr(model, col)
            await db.execute(
                update(model)
                .where(model.session_id == session.id, column.isnot(None))
                .values({col: when})
            )
    await db.flush()


async def expire_session(db, session, *, days_ago: int = 1) -> None:
    """Force `expires_at` into the past so RC-6 counts the session as
    abandoned (expired + non-terminal)."""
    await db.execute(
        update(ReviewSession)
        .where(ReviewSession.id == session.id)
        .values(expires_at=utcnow() - timedelta(days=days_ago))
    )
    await db.flush()


async def age_outbox_row(db, row_id, *, days: int) -> None:
    await db.execute(
        update(ReviewOutbox)
        .where(ReviewOutbox.id == row_id)
        .values(processed_at=utcnow() - timedelta(days=days))
    )
    await db.flush()
