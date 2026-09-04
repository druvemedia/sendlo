"""RC-5: Copy + Google Redirect — the customer flow after RC-4 generation.

    generated / edited review  →  copy  →  Google redirect

**Sendlo does NOT submit the review to Google.** `/review/copy` returns the
finished text and records that a copy happened; `/review/redirect` returns
the business's configured Google review URL as JSON and records the
handoff — the client performs the navigation. No Google API, OAuth, SDK,
or automatic submission. No HTTP 302. Response wording never implies
submission.

Both actions are post-terminal operational beacons on an already
`REVIEW_COLLECTED` session. RC-5 adds no `SessionState` and never writes
`review_sessions`.

Guards (copy & redirect): `load_flow_session` (404/410) → `route == GOOGLE`
(409) → `state == REVIEW_COLLECTED` (409) → a current SUCCEEDED
`generated_reviews` row exists (409). Redirect additionally requires an
effective configured Google review URL (409). A FAILED generation never
unlocks copy/redirect (only SUCCEEDED rows are ever `is_current`).

Effective text = the current attempt's `edited_text` if present, else its
`generated_text` — resolved server-side; the copy response is the single
source of truth for what gets copied.

Idempotency: exactly one `review_handoffs` row per session (atomic
`INSERT … ON CONFLICT` upsert); repeats bump `copy_count` / `redirect_count`
and create no duplicate row; `copied_at` / `redirected_at` /
`google_review_url` are set once. An event fires on every successful call
(carrying the count). Events carry ids / counts / lengths / a coarse
`source` flag only — never review or customer text; the same for logs.
"""

from dataclasses import dataclass

from app.core.config import Settings
from app.models.enums import ReviewRoute, SessionState
from app.models.generated_review import GeneratedReview
from app.models.review_handoff import ReviewHandoff
from app.models.review_session import ReviewSession
from app.repositories.business_repository import BusinessRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.generated_review_repository import GeneratedReviewRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.review_collection_repository import ReviewCollectionRepository
from app.repositories.review_handoff_repository import ReviewHandoffRepository
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.services.campaign_resolver import CampaignContext, load_flow_session
from sendlo_shared.event_bus import ReviewCopiedEvent, ReviewGoogleRedirectedEvent
from sendlo_shared.exceptions import ConflictException
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("review-service.handoff")


@dataclass
class CopyResult:
    effective_text: str
    source: str  # "GENERATED" | "EDITED"
    row: ReviewHandoff


@dataclass
class RedirectResult:
    google_review_url: str
    row: ReviewHandoff


@dataclass
class HandoffState:
    row: ReviewHandoff | None
    google_review_url_available: bool


class HandoffService:
    def __init__(
        self,
        *,
        settings: Settings,
        campaign_repo: CampaignRepository,
        location_repo: LocationRepository,
        business_repo: BusinessRepository,
        session_repo: ReviewSessionRepository,
        outbox_repo: ReviewOutboxRepository,
        review_collection_repo: ReviewCollectionRepository,
        generated_review_repo: GeneratedReviewRepository,
        handoff_repo: ReviewHandoffRepository,
    ) -> None:
        self._settings = settings
        self._campaigns = campaign_repo
        self._locations = location_repo
        self._businesses = business_repo
        self._sessions = session_repo
        self._outbox = outbox_repo
        self._rc = review_collection_repo
        self._gr = generated_review_repo
        self._handoffs = handoff_repo

    # ------------------------------------------------------------------
    # Guards
    # ------------------------------------------------------------------
    async def _load_ready(
        self, public_token: str, session_token: str
    ) -> tuple[CampaignContext, ReviewSession]:
        ctx, session = await load_flow_session(
            settings=self._settings,
            campaign_repo=self._campaigns,
            location_repo=self._locations,
            business_repo=self._businesses,
            session_repo=self._sessions,
            public_token=public_token,
            session_token=session_token,
        )
        if session.route is not ReviewRoute.GOOGLE:
            raise ConflictException("This review session did not take the public-review route")
        if session.state is not SessionState.REVIEW_COLLECTED:
            raise ConflictException("Finish your review before continuing")
        return ctx, session

    async def _load_with_current_review(
        self, public_token: str, session_token: str
    ) -> tuple[CampaignContext, ReviewSession, GeneratedReview]:
        ctx, session = await self._load_ready(public_token, session_token)
        current = await self._gr.get_current(session.id)
        if current is None:
            raise ConflictException("Generate a review first")
        return ctx, session, current

    # ------------------------------------------------------------------
    # Copy
    # ------------------------------------------------------------------
    async def mark_copied(self, public_token: str, *, session_token: str) -> CopyResult:
        ctx, session, current = await self._load_with_current_review(public_token, session_token)
        collection = await self._rc.get_by_session_id(session.id)
        if collection is None:
            raise ConflictException("No collected review found for this session")

        if current.edited_text is not None:
            effective, source = current.edited_text, "EDITED"
        else:
            effective, source = (current.generated_text or ""), "GENERATED"

        now = utcnow()
        row = await self._handoffs.record_copy(
            session_id=session.id,
            review_collection_id=collection.id,
            campaign_id=ctx.campaign.id,
            location_id=ctx.location.id,
            business_id=ctx.business.id,
            rating=int(session.rating),
            generated_review_id=current.id,
            at=now,
        )
        await self._outbox.enqueue(
            ReviewCopiedEvent(
                business_id=str(ctx.business.id),
                location_id=str(ctx.location.id),
                campaign_id=str(ctx.campaign.id),
                session_id=str(session.id),
                generated_review_id=str(current.id),
                source=source,
                effective_text_length=len(effective),
                copy_count=row.copy_count,
            )
        )
        logger.info(
            "review.copied",
            extra={
                "session_id": str(session.id),
                "generated_review_id": str(current.id),
                "source": source,
                "effective_text_length": len(effective),
                "copy_count": row.copy_count,
            },
        )
        return CopyResult(effective_text=effective, source=source, row=row)

    # ------------------------------------------------------------------
    # Redirect
    # ------------------------------------------------------------------
    async def mark_redirected(self, public_token: str, *, session_token: str) -> RedirectResult:
        ctx, session, current = await self._load_with_current_review(public_token, session_token)
        if not ctx.effective_google_review_url:
            raise ConflictException("No Google review link is configured for this campaign")
        collection = await self._rc.get_by_session_id(session.id)
        if collection is None:
            raise ConflictException("No collected review found for this session")

        now = utcnow()
        row = await self._handoffs.record_redirect(
            session_id=session.id,
            review_collection_id=collection.id,
            campaign_id=ctx.campaign.id,
            location_id=ctx.location.id,
            business_id=ctx.business.id,
            rating=int(session.rating),
            generated_review_id=current.id,
            google_review_url=ctx.effective_google_review_url,
            at=now,
        )
        await self._outbox.enqueue(
            ReviewGoogleRedirectedEvent(
                business_id=str(ctx.business.id),
                location_id=str(ctx.location.id),
                campaign_id=str(ctx.campaign.id),
                session_id=str(session.id),
                generated_review_id=str(current.id),
                redirect_count=row.redirect_count,
            )
        )
        logger.info(
            "review.google_redirected",
            extra={
                "session_id": str(session.id),
                "generated_review_id": str(current.id),
                "redirect_count": row.redirect_count,
            },
        )
        # The URL the customer navigates to is the immutable first-redirect
        # snapshot on the row.
        return RedirectResult(
            google_review_url=row.google_review_url or ctx.effective_google_review_url,
            row=row,
        )

    # ------------------------------------------------------------------
    # State (read — no current-review guard; a read is always safe)
    # ------------------------------------------------------------------
    async def get_state(self, public_token: str, *, session_token: str) -> HandoffState:
        ctx, session = await self._load_ready(public_token, session_token)
        row = await self._handoffs.get_by_session_id(session.id)
        return HandoffState(
            row=row,
            google_review_url_available=bool(ctx.effective_google_review_url),
        )
