"""RC-7 / PH-1-E: persistence for `review-retention-worker`.

Three DB-only maintenance operations, all idempotent:

  * **Session redaction** — strip customer free-text and weak session
    identifiers from aged sessions. Structural columns RC-6 analytics
    reads (`state`, `rating`, `route`, timestamps, `campaign_id`,
    `*_char_count`, `edited_at`, version/service id arrays, counts) are
    left untouched, so every RC-6 number is identical before and after.
  * **Outbox pruning** — delete `review_outbox` rows that have been
    PUBLISHED longer than the configured window. PENDING and FAILED rows
    are never touched.
  * **Generation-attempt pruning** (PH-1-E) — delete
    `questionnaire_generation_attempts` rows older than the configured
    window. Append-only AI-generation diagnostics, no customer content;
    touches no other table.

`retention_anchor_at` — the session's retention clock start: the *latest
lifecycle timestamp available for the session*, i.e. the SQL
`GREATEST(started_at, rated_at, questionnaire_completed_at, completed_at)`.
Postgres `GREATEST` ignores NULLs and `started_at` is always set, so the
anchor is never NULL. A session is a redaction candidate once its anchor
is older than `now() - REVIEW_RETENTION_REDACT_AFTER_DAYS` and
`redacted_at IS NULL`.

`review_sessions.redacted_at IS NOT NULL` is the single invariant meaning
"this session's customer-content cleanup has completed". There is no
per-child marker — a batch redacts the session row and all of its child
rows in one transaction.

No session row is ever deleted here.
"""

import uuid
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import OutboxStatus
from app.models.generated_review import GeneratedReview
from app.models.private_feedback import PrivateFeedback
from app.models.questionnaire_generation_attempt import QuestionnaireGenerationAttempt
from app.models.review_collection import ReviewCollection
from app.models.review_handoff import ReviewHandoff
from app.models.review_outbox import ReviewOutbox
from app.models.review_session import ReviewSession
from app.models.session_questionnaire import SessionAnswer


def _retention_anchor():
    rs = ReviewSession
    return func.greatest(
        rs.started_at, rs.rated_at, rs.questionnaire_completed_at, rs.completed_at
    )


class RetentionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ------------------------------------------------------------------
    # Session redaction
    # ------------------------------------------------------------------
    async def select_redaction_candidates(
        self, *, older_than: datetime, limit: int
    ) -> list[uuid.UUID]:
        """Ids of un-redacted sessions whose retention anchor is older than
        `older_than`. `FOR UPDATE SKIP LOCKED` so concurrent worker
        instances take disjoint batches."""
        rs = ReviewSession
        stmt = (
            select(rs.id)
            .where(rs.redacted_at.is_(None), _retention_anchor() < older_than)
            .order_by(rs.started_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list(await self._session.scalars(stmt))

    async def redact_sessions(
        self, session_ids: list[uuid.UUID], *, now: datetime
    ) -> int:
        """Clear customer free-text + weak identifiers for `session_ids` and
        stamp `redacted_at`. Returns the number of session rows marked."""
        if not session_ids:
            return 0

        await self._session.execute(
            update(SessionAnswer)
            .where(
                SessionAnswer.session_id.in_(session_ids),
                SessionAnswer.text_value.isnot(None),
            )
            .values(text_value=None)
        )
        await self._session.execute(
            update(ReviewCollection)
            .where(
                ReviewCollection.session_id.in_(session_ids),
                ReviewCollection.customer_words != "",
            )
            .values(customer_words="")
        )
        await self._session.execute(
            update(PrivateFeedback)
            .where(
                PrivateFeedback.session_id.in_(session_ids),
                PrivateFeedback.feedback_text != "",
            )
            .values(feedback_text="")
        )
        await self._session.execute(
            update(GeneratedReview)
            .where(GeneratedReview.session_id.in_(session_ids))
            .values(generated_text=None, edited_text=None, input_snapshot=None)
        )
        await self._session.execute(
            update(ReviewHandoff)
            .where(
                ReviewHandoff.session_id.in_(session_ids),
                ReviewHandoff.google_review_url.isnot(None),
            )
            .values(google_review_url=None)
        )
        result = await self._session.execute(
            update(ReviewSession)
            .where(ReviewSession.id.in_(session_ids))
            .values(
                ip_hash=None,
                device=None,
                referrer=None,
                session_token="",
                redacted_at=now,
            )
        )
        await self._session.flush()
        return result.rowcount or 0

    # ------------------------------------------------------------------
    # Outbox pruning
    # ------------------------------------------------------------------
    async def delete_published_outbox(
        self, *, older_than: datetime, limit: int
    ) -> int:
        """Delete up to `limit` rows that have been PUBLISHED since before
        `older_than`. PENDING and FAILED rows are never selected."""
        ids = list(
            await self._session.scalars(
                select(ReviewOutbox.id)
                .where(
                    ReviewOutbox.processing_status == OutboxStatus.PUBLISHED,
                    ReviewOutbox.processed_at.isnot(None),
                    ReviewOutbox.processed_at < older_than,
                )
                .order_by(ReviewOutbox.processed_at)
                .limit(limit)
            )
        )
        if not ids:
            return 0
        result = await self._session.execute(
            ReviewOutbox.__table__.delete().where(ReviewOutbox.id.in_(ids))
        )
        await self._session.flush()
        return result.rowcount or 0

    # ------------------------------------------------------------------
    # Questionnaire generation-attempt pruning (PH-1-E)
    # ------------------------------------------------------------------
    async def delete_generation_attempts(
        self, *, older_than: datetime, limit: int
    ) -> int:
        """Delete up to `limit` `questionnaire_generation_attempts` rows
        created before `older_than`. Append-only diagnostic log with no
        customer content; deletes are safe and idempotent (a re-run simply
        re-selects whatever is still past the horizon). Touches no other
        table."""
        ids = list(
            await self._session.scalars(
                select(QuestionnaireGenerationAttempt.id)
                .where(QuestionnaireGenerationAttempt.created_at < older_than)
                .order_by(QuestionnaireGenerationAttempt.created_at)
                .limit(limit)
            )
        )
        if not ids:
            return 0
        result = await self._session.execute(
            QuestionnaireGenerationAttempt.__table__.delete().where(
                QuestionnaireGenerationAttempt.id.in_(ids)
            )
        )
        await self._session.flush()
        return result.rowcount or 0
