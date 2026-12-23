"""RC-3: the public completion layer — the two terminal steps of the
server-owned review-session state machine.

    LOW  (1-3 / PRIVATE): RATED --submit feedback--> PRIVATE_FEEDBACK_SUBMITTED
    HIGH (4-5 / GOOGLE):  QUESTIONNAIRE_COMPLETED --submit words--> REVIEW_COLLECTED

This is the SAME machine RC-1 (`CollectorService`) and RC-2
(`QuestionnaireService`) drive — not a second one. Every transition and
every guard is decided here on the server. The public client supplies only
`session_token` + `text`; the rating, route, business/location/campaign
ids, selected services, pinned questionnaire versions, and answer counts
are all derived from the token-authenticated session and its RC-2 pinned
record — never trusted from the request.

The customer's words / private feedback are stored verbatim (`.strip()`
only), never logged, and never placed on the event bus (the events carry
only a length).

Duplicate submissions are idempotent: the first call creates the row +
enqueues exactly one event; any later call returns the existing state with
`already_submitted` / `already_collected` set, creates no second row, and
emits no second event (RC3-B).

RC-8: the pre-write state check above is check-then-act, not itself a lock
— two genuinely concurrent submissions for the same session can both pass
it. The DB `unique(session_id)` constraint on `private_feedback` /
`review_collections` is the real backstop; the loser's `INSERT` raises
`IntegrityError` (same mechanism `GeneratedReviewRepository.set_current`
already relies on for RC-4's concurrent-generation race). That is caught
narrowly around just the write it guards: roll back (required before this
session can be used again — Postgres aborts the transaction on the failed
`INSERT`), `refresh()` the session so its `state` reflects what the winner
actually committed, then return the same idempotent shape the state-check
branch above returns. The event is enqueued only after the guarded write
succeeds, so the loser never enqueues a second one.
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.enums import ReviewRoute, SessionState
from app.models.review_session import ReviewSession
from app.repositories.business_repository import BusinessRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.private_feedback_repository import PrivateFeedbackRepository
from app.repositories.review_collection_repository import ReviewCollectionRepository
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.repositories.session_questionnaire_repository import SessionQuestionnaireRepository
from app.services.campaign_resolver import CampaignContext, load_flow_session
from sendlo_shared.event_bus import ReviewCollectedEvent, ReviewPrivateFeedbackSubmittedEvent
from sendlo_shared.exceptions import ConflictException, ValidationException
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("review-service.completion")


@dataclass
class PrivateFeedbackResult:
    session: ReviewSession
    already_submitted: bool
    submitted_at: datetime | None


@dataclass
class ReviewCollectionResult:
    session: ReviewSession
    already_collected: bool
    google_review_url: str | None
    submitted_at: datetime | None


def _clean_text(raw: str, *, limit: int, label: str) -> str:
    """`.strip()` only — internal whitespace, newlines, and casing are
    preserved exactly. Never rewrites, summarises, or normalises further."""
    text = (raw or "").strip()
    if not text:
        raise ValidationException(f"{label} must not be empty")
    if len(text) > limit:
        raise ValidationException(f"{label} exceeds the {limit}-character limit")
    return text


def _clean_optional_text(raw: str, *, limit: int, label: str) -> str | None:
    """Like `_clean_text`, but empty input is valid: the structured
    questionnaire answers already ground the AI review, so the customer's
    own words are optional. Returns `None` (never `""`) for blank input —
    genuinely absent, not an empty string."""
    text = (raw or "").strip()
    if not text:
        return None
    if len(text) > limit:
        raise ValidationException(f"{label} exceeds the {limit}-character limit")
    return text


class CompletionService:
    def __init__(
        self,
        *,
        settings: Settings,
        session: AsyncSession,
        campaign_repo: CampaignRepository,
        location_repo: LocationRepository,
        business_repo: BusinessRepository,
        session_repo: ReviewSessionRepository,
        outbox_repo: ReviewOutboxRepository,
        session_q_repo: SessionQuestionnaireRepository,
        catalog_repo: CatalogRepository,
        private_feedback_repo: PrivateFeedbackRepository,
        review_collection_repo: ReviewCollectionRepository,
    ) -> None:
        self._settings = settings
        # RC-8: needed to `rollback()` + `refresh()` on the concurrent-loser
        # path below — same `session=` / `self._db` shape as
        # `ReviewGenerationService` (RC-4).
        self._db = session
        self._campaigns = campaign_repo
        self._locations = location_repo
        self._businesses = business_repo
        self._sessions = session_repo
        self._outbox = outbox_repo
        self._sq = session_q_repo
        self._catalog = catalog_repo
        self._pf = private_feedback_repo
        self._rc = review_collection_repo

    async def _load(self, public_token: str, session_token: str) -> tuple[CampaignContext, ReviewSession]:
        return await load_flow_session(
            settings=self._settings,
            campaign_repo=self._campaigns,
            location_repo=self._locations,
            business_repo=self._businesses,
            session_repo=self._sessions,
            public_token=public_token,
            session_token=session_token,
        )

    # ------------------------------------------------------------------
    # LOW-RATING path — private feedback
    # ------------------------------------------------------------------
    async def submit_private_feedback(
        self, public_token: str, *, session_token: str, text: str
    ) -> PrivateFeedbackResult:
        ctx, session = await self._load(public_token, session_token)

        if session.route is None:
            raise ConflictException("Submit a rating before leaving feedback")
        if session.route is not ReviewRoute.PRIVATE:
            raise ConflictException("This review session did not take the private-feedback route")

        if session.state is SessionState.PRIVATE_FEEDBACK_SUBMITTED:
            existing = await self._pf.get_by_session_id(session.id)
            return PrivateFeedbackResult(
                session=session,
                already_submitted=True,
                submitted_at=existing.submitted_at if existing else session.completed_at,
            )
        if session.state is not SessionState.RATED:
            raise ConflictException("Feedback can no longer be submitted for this session")

        clean = _clean_text(
            text, limit=self._settings.private_feedback_text_max_length, label="Feedback"
        )
        try:
            row = await self._pf.create(
                session_id=session.id,
                campaign_id=ctx.campaign.id,
                location_id=ctx.location.id,
                business_id=ctx.business.id,
                rating=int(session.rating),
                feedback_text=clean,
            )
            await self._sessions.mark_private_feedback_submitted(session, at=utcnow())
        except IntegrityError:
            # Lost the race for `uq_review_private_feedback_session` — the
            # winner's row and state transition already stand.
            await self._db.rollback()
            await self._db.refresh(session)
            existing = await self._pf.get_by_session_id(session.id)
            return PrivateFeedbackResult(
                session=session,
                already_submitted=True,
                submitted_at=existing.submitted_at if existing else session.completed_at,
            )
        await self._outbox.enqueue(
            ReviewPrivateFeedbackSubmittedEvent(
                # The business owner — the notification recipient. Taken from
                # the business this campaign resolves to (campaign ->
                # location -> business), never from client input.
                user_id=str(ctx.business.user_id),
                business_id=str(ctx.business.id),
                location_id=str(ctx.location.id),
                campaign_id=str(ctx.campaign.id),
                session_id=str(session.id),
                rating=int(session.rating),
                private_feedback_id=str(row.id),
                text_length=len(clean),
            )
        )
        logger.info(
            "private_feedback.submitted",
            extra={"session_id": str(session.id), "text_length": len(clean)},
        )
        return PrivateFeedbackResult(
            session=session, already_submitted=False, submitted_at=row.submitted_at
        )

    # ------------------------------------------------------------------
    # HIGH-RATING path — review collection (customer's own words)
    # ------------------------------------------------------------------
    async def submit_words(
        self, public_token: str, *, session_token: str, text: str
    ) -> ReviewCollectionResult:
        ctx, session = await self._load(public_token, session_token)

        if session.route is None:
            raise ConflictException("Submit a rating first")
        if session.route is not ReviewRoute.GOOGLE:
            raise ConflictException("This review session did not qualify for a public review")

        if session.state is SessionState.REVIEW_COLLECTED:
            existing = await self._rc.get_by_session_id(session.id)
            return ReviewCollectionResult(
                session=session,
                already_collected=True,
                google_review_url=ctx.effective_google_review_url,
                submitted_at=existing.submitted_at if existing else session.completed_at,
            )
        if session.state is not SessionState.QUESTIONNAIRE_COMPLETED:
            raise ConflictException("Complete the questionnaire before adding your review")

        clean = _clean_optional_text(
            text, limit=self._settings.review_words_max_length, label="Review"
        )

        # Everything below is server-derived from the session's RC-2 pinned
        # record — nothing here comes from the request body.
        selected = await self._sq.list_selected_services(session.id)
        service_ids = [str(s.service_id) for s in selected]
        version_ids = [str(s.question_set_version_id) for s in selected]
        questions = await self._catalog.list_questions_for_versions(
            [s.question_set_version_id for s in selected]
        )
        answers = await self._sq.list_answers(session.id)

        try:
            row = await self._rc.create(
                session_id=session.id,
                campaign_id=ctx.campaign.id,
                location_id=ctx.location.id,
                business_id=ctx.business.id,
                rating=int(session.rating),
                customer_words=clean,
            )
            await self._sessions.mark_review_collected(session, at=utcnow())
        except IntegrityError:
            # Lost the race for `uq_review_review_collections_session` — the
            # winner's row and state transition already stand.
            await self._db.rollback()
            await self._db.refresh(session)
            existing = await self._rc.get_by_session_id(session.id)
            return ReviewCollectionResult(
                session=session,
                already_collected=True,
                google_review_url=ctx.effective_google_review_url,
                submitted_at=existing.submitted_at if existing else session.completed_at,
            )
        await self._outbox.enqueue(
            ReviewCollectedEvent(
                user_id=str(ctx.business.user_id),  # business owner, as above
                business_id=str(ctx.business.id),
                location_id=str(ctx.location.id),
                campaign_id=str(ctx.campaign.id),
                session_id=str(session.id),
                rating=int(session.rating),
                review_collection_id=str(row.id),
                service_ids=service_ids,
                question_set_version_ids=version_ids,
                question_count=len(questions),
                answered_count=len(answers),
                words_length=len(clean or ""),
            )
        )
        logger.info(
            "review_collected",
            extra={"session_id": str(session.id), "words_length": len(clean or "")},
        )
        return ReviewCollectionResult(
            session=session,
            already_collected=False,
            google_review_url=ctx.effective_google_review_url,
            submitted_at=row.submitted_at,
        )
