"""GAP-3: owner reviews / private-feedback inbox.

Read-only. Every call is scoped to a business the authenticated creator
owns (`BusinessRepository.get_owned`); an explicitly-requested
`campaign_id` / `location_id` that isn't under that business is a 404 —
same ownership-safe convention as `AnalyticsService._scope`, whose
`AnalyticsRepository` methods this reuses directly rather than
re-implementing the same join.

No customer PII is exposed beyond what the owner already needs to act on
their own review activity: `generated_text` / `edited_text` (the review
text itself) and `feedback_text` (the customer's own words) are shown
because that IS the feature — an inbox that hid the content would be
useless — but `ip_hash`, `device`, `referrer`, `session_token`,
`public_token` and `customer_words` (the RC-3 source material, distinct
from the customer-facing generated text) never leave this layer.
"""

import uuid
from datetime import date as date_type
from datetime import datetime, time, timedelta, timezone

from app.models.review_collection import ReviewCollection
from app.repositories.analytics_repository import AnalyticsRepository
from app.repositories.business_repository import BusinessRepository
from app.repositories.generated_review_repository import GeneratedReviewRepository
from app.repositories.review_handoff_repository import ReviewHandoffRepository
from app.repositories.review_inbox_repository import ReviewInboxRepository
from app.repositories.session_questionnaire_repository import SessionQuestionnaireRepository
from app.schemas.review_inbox import (
    FeedbackInboxItem,
    InboxHandoffStatus,
    InboxSelectedService,
    ReviewInboxItem,
)
from sendlo_shared.exceptions import NotFoundException, ValidationException


class ReviewInboxService:
    def __init__(
        self,
        *,
        business_repo: BusinessRepository,
        analytics_repo: AnalyticsRepository,
        inbox_repo: ReviewInboxRepository,
        generated_review_repo: GeneratedReviewRepository,
        handoff_repo: ReviewHandoffRepository,
        session_q_repo: SessionQuestionnaireRepository,
    ) -> None:
        self._businesses = business_repo
        self._analytics = analytics_repo
        self._inbox = inbox_repo
        self._generated = generated_review_repo
        self._handoffs = handoff_repo
        self._sq = session_q_repo

    # ------------------------------------------------------------------
    # Scope / validation (reuses AnalyticsRepository's existing ownership
    # joins rather than re-deriving them)
    # ------------------------------------------------------------------
    async def _validate_scope(
        self,
        *,
        user_id: uuid.UUID,
        business_id: uuid.UUID,
        campaign_id: uuid.UUID | None,
        location_id: uuid.UUID | None,
    ) -> None:
        business = await self._businesses.get_owned(user_id=user_id, business_id=business_id)
        if business is None:
            raise NotFoundException("Business not found")
        if location_id is not None and not await self._analytics.location_belongs_to_business(
            business_id=business_id, location_id=location_id
        ):
            raise NotFoundException("Location not found")
        if campaign_id is not None:
            ids = await self._analytics.campaign_ids_in_scope(
                business_id=business_id, campaign_id=campaign_id
            )
            if not ids:
                raise NotFoundException("Campaign not found")

    @staticmethod
    def _bounds(
        date_from: date_type | None, date_to: date_type | None
    ) -> tuple[datetime | None, datetime | None]:
        if date_from is not None and date_to is not None and date_from > date_to:
            raise ValidationException("date_from must be on or before date_to")
        f = datetime.combine(date_from, time.min, tzinfo=timezone.utc) if date_from else None
        # Half-open range: `< (date_to + 1 day)` so the whole `date_to` day is included.
        t = (
            datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=timezone.utc)
            if date_to
            else None
        )
        return f, t

    @staticmethod
    def _page_bounds(page: int, page_size: int) -> int:
        return (page - 1) * page_size

    # ------------------------------------------------------------------
    # Reviews (GOOGLE branch)
    # ------------------------------------------------------------------
    async def list_reviews(
        self,
        *,
        user_id: uuid.UUID,
        business_id: uuid.UUID,
        campaign_id: uuid.UUID | None,
        location_id: uuid.UUID | None,
        rating: int | None,
        date_from: date_type | None,
        date_to: date_type | None,
        page: int,
        page_size: int,
    ) -> tuple[list[ReviewInboxItem], int]:
        await self._validate_scope(
            user_id=user_id, business_id=business_id, campaign_id=campaign_id, location_id=location_id
        )
        f, t = self._bounds(date_from, date_to)
        rows, total = await self._inbox.list_reviews(
            business_id=business_id,
            campaign_id=campaign_id,
            location_id=location_id,
            rating=rating,
            date_from=f,
            date_to=t,
            offset=self._page_bounds(page, page_size),
            limit=page_size,
        )
        items = await self._assemble_review_items(rows)
        return items, total

    async def _assemble_review_items(
        self, rows: list[tuple[ReviewCollection, object]]
    ) -> list[ReviewInboxItem]:
        session_ids = [rc.session_id for rc, _ in rows]

        current_by_session = {
            gr.session_id: gr for gr in await self._generated.list_current_for_sessions(session_ids)
        }
        handoff_by_session = {
            h.session_id: h for h in await self._handoffs.list_for_sessions(session_ids)
        }
        selected_by_session: dict[uuid.UUID, list[InboxSelectedService]] = {}
        for sss, service in await self._sq.list_selected_services_for_sessions(session_ids):
            selected_by_session.setdefault(sss.session_id, []).append(
                InboxSelectedService(
                    service_id=service.id,
                    slug=service.slug,
                    name=service.name,
                    question_set_version_id=sss.question_set_version_id,
                )
            )

        items = []
        for rc, state in rows:
            current = current_by_session.get(rc.session_id)
            handoff = handoff_by_session.get(rc.session_id)
            items.append(
                ReviewInboxItem(
                    id=rc.id,
                    session_id=rc.session_id,
                    campaign_id=rc.campaign_id,
                    location_id=rc.location_id,
                    rating=rc.rating,
                    submission_status=state.value if hasattr(state, "value") else str(state),
                    generation_status=(current.status.value if current else None),
                    generated_text=(current.generated_text if current else None),
                    edited_text=(current.edited_text if current else None),
                    services_selected=selected_by_session.get(rc.session_id, []),
                    google_redirect=InboxHandoffStatus(
                        copied=bool(handoff and handoff.copied_at),
                        copied_at=(handoff.copied_at if handoff else None),
                        redirected=bool(handoff and handoff.redirected_at),
                        redirected_at=(handoff.redirected_at if handoff else None),
                    ),
                    created_at=rc.submitted_at,
                )
            )
        return items

    # ------------------------------------------------------------------
    # Private feedback (PRIVATE branch)
    # ------------------------------------------------------------------
    async def list_feedback(
        self,
        *,
        user_id: uuid.UUID,
        business_id: uuid.UUID,
        campaign_id: uuid.UUID | None,
        location_id: uuid.UUID | None,
        rating: int | None,
        date_from: date_type | None,
        date_to: date_type | None,
        page: int,
        page_size: int,
    ) -> tuple[list[FeedbackInboxItem], int]:
        await self._validate_scope(
            user_id=user_id, business_id=business_id, campaign_id=campaign_id, location_id=location_id
        )
        f, t = self._bounds(date_from, date_to)
        rows, total = await self._inbox.list_feedback(
            business_id=business_id,
            campaign_id=campaign_id,
            location_id=location_id,
            rating=rating,
            date_from=f,
            date_to=t,
            offset=self._page_bounds(page, page_size),
            limit=page_size,
        )
        items = [
            FeedbackInboxItem(
                id=pf.id,
                session_id=pf.session_id,
                campaign_id=pf.campaign_id,
                location_id=pf.location_id,
                rating=pf.rating,
                submission_status=state.value if hasattr(state, "value") else str(state),
                feedback_text=pf.feedback_text,
                created_at=pf.submitted_at,
            )
            for pf, state in rows
        ]
        return items, total
