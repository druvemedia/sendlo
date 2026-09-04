"""RC-6: read-only aggregation over the Review Collector operational tables.

Every method is a `SELECT` — this repository never writes, never enqueues
an event, never touches a worker. It reads ONLY counts / categories /
booleans / dates: `state`, `rating`, `route`, `service_id`,
`question_set_version_id`, `generated_reviews.status`/`error_kind`/
`provider`/`model`, `edited_text IS NOT NULL` (a boolean), and timestamps.
It never reads `customer_words`, `feedback_text`, `session_answers`
content, `generated_text`, `edited_text`, `ip_hash`, `device`, `referrer`,
tokens, or `google_review_url`.

Ownership scoping is the caller's job (`AnalyticsService` resolves the set
of campaign ids the authenticated owner may see, then passes it in);
`campaign_ids_in_scope` is the helper it uses.

All time windows are half-open UTC ranges `[f, t)`; the caller builds them
from `sendlo_shared.period.DateRange`.
"""

import uuid
from datetime import datetime

from sqlalchemy import distinct, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.campaign import Campaign
from app.models.enums import GeneratedReviewStatus, ReviewRoute, SessionState
from app.models.generated_review import GeneratedReview
from app.models.location import Location
from app.models.private_feedback import PrivateFeedback
from app.models.review_collection import ReviewCollection
from app.models.review_handoff import ReviewHandoff
from app.models.review_session import ReviewSession
from app.models.service import Service
from app.models.session_questionnaire import SessionSelectedService

_TERMINAL_STATES = [
    SessionState.REVIEW_COLLECTED,
    SessionState.PRIVATE_FEEDBACK_SUBMITTED,
    SessionState.COMPLETED,
]

FUNNEL_KEYS = (
    "sessions_started",
    "rating_selected",
    "rated_positive",
    "rated_negative",
    "service_selected",
    "questionnaire_completed",
    "sessions_abandoned",
)


def _zero_funnel() -> dict[str, int]:
    return {k: 0 for k in FUNNEL_KEYS}


class AnalyticsRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ------------------------------------------------------------------
    # Ownership scope
    # ------------------------------------------------------------------
    async def campaign_ids_in_scope(
        self,
        *,
        business_id: uuid.UUID,
        location_id: uuid.UUID | None = None,
        campaign_id: uuid.UUID | None = None,
    ) -> list[uuid.UUID]:
        """The campaign ids under `business_id` (optionally narrowed to one
        location and/or one campaign). Empty list = nothing in scope; the
        service turns an explicitly-requested id that isn't here into a
        404."""
        stmt = (
            select(Campaign.id)
            .join(Location, Campaign.location_id == Location.id)
            .where(Location.business_id == business_id)
        )
        if location_id is not None:
            stmt = stmt.where(Campaign.location_id == location_id)
        if campaign_id is not None:
            stmt = stmt.where(Campaign.id == campaign_id)
        return list(await self._session.scalars(stmt))

    async def location_belongs_to_business(
        self, *, business_id: uuid.UUID, location_id: uuid.UUID
    ) -> bool:
        return bool(
            await self._session.scalar(
                select(Location.id).where(
                    Location.id == location_id, Location.business_id == business_id
                )
            )
        )

    async def campaign_rows(self, campaign_ids: list[uuid.UUID]) -> list[Campaign]:
        if not campaign_ids:
            return []
        return list(
            await self._session.scalars(
                select(Campaign).where(Campaign.id.in_(campaign_ids)).order_by(Campaign.created_at)
            )
        )

    # ------------------------------------------------------------------
    # Session funnel (anchored on `review_sessions.started_at`)
    # ------------------------------------------------------------------
    def _funnel_cols(self):
        rs = ReviewSession
        has_service = (
            select(1).where(SessionSelectedService.session_id == rs.id).exists()
        )
        return [
            func.count().label("sessions_started"),
            func.count().filter(rs.rated_at.isnot(None)).label("rating_selected"),
            func.count().filter(rs.route == ReviewRoute.GOOGLE).label("rated_positive"),
            func.count().filter(rs.route == ReviewRoute.PRIVATE).label("rated_negative"),
            func.count().filter(has_service).label("service_selected"),
            func.count()
            .filter(rs.questionnaire_completed_at.isnot(None))
            .label("questionnaire_completed"),
            func.count()
            .filter(
                (rs.expires_at < func.now())
                & (rs.state.notin_([s.value for s in _TERMINAL_STATES]))
            )
            .label("sessions_abandoned"),
        ]

    async def session_funnel_counts(
        self, campaign_ids: list[uuid.UUID], f: datetime, t: datetime
    ) -> dict[str, int]:
        if not campaign_ids:
            return _zero_funnel()
        rs = ReviewSession
        stmt = select(*self._funnel_cols()).where(
            rs.campaign_id.in_(campaign_ids), rs.started_at >= f, rs.started_at < t
        )
        row = (await self._session.execute(stmt)).one()
        return {k: int(v or 0) for k, v in row._mapping.items()}

    async def session_funnel_by_campaign(
        self, campaign_ids: list[uuid.UUID], f: datetime, t: datetime
    ) -> dict[uuid.UUID, dict[str, int]]:
        if not campaign_ids:
            return {}
        rs = ReviewSession
        stmt = (
            select(rs.campaign_id, *self._funnel_cols())
            .where(rs.campaign_id.in_(campaign_ids), rs.started_at >= f, rs.started_at < t)
            .group_by(rs.campaign_id)
        )
        out: dict[uuid.UUID, dict[str, int]] = {}
        for row in (await self._session.execute(stmt)).all():
            m = dict(row._mapping)
            cid = m.pop("campaign_id")
            out[cid] = {k: int(v or 0) for k, v in m.items()}
        return out

    # ------------------------------------------------------------------
    # Child-table counts
    # ------------------------------------------------------------------
    async def _count(self, model, ts_col, campaign_ids, f, t) -> int:
        if not campaign_ids:
            return 0
        stmt = select(func.count()).select_from(model).where(
            model.campaign_id.in_(campaign_ids), ts_col >= f, ts_col < t
        )
        return int(await self._session.scalar(stmt) or 0)

    async def _count_by_campaign(self, model, ts_col, campaign_ids, f, t) -> dict[uuid.UUID, int]:
        if not campaign_ids:
            return {}
        stmt = (
            select(model.campaign_id, func.count())
            .where(model.campaign_id.in_(campaign_ids), ts_col >= f, ts_col < t)
            .group_by(model.campaign_id)
        )
        return {cid: int(n or 0) for cid, n in (await self._session.execute(stmt)).all()}

    async def reviews_collected(self, campaign_ids, f, t) -> int:
        return await self._count(ReviewCollection, ReviewCollection.submitted_at, campaign_ids, f, t)

    async def reviews_collected_by_campaign(self, campaign_ids, f, t):
        return await self._count_by_campaign(
            ReviewCollection, ReviewCollection.submitted_at, campaign_ids, f, t
        )

    async def private_feedback_submitted(self, campaign_ids, f, t) -> int:
        return await self._count(PrivateFeedback, PrivateFeedback.submitted_at, campaign_ids, f, t)

    async def copied(self, campaign_ids, f, t) -> int:
        return await self._count(ReviewHandoff, ReviewHandoff.copied_at, campaign_ids, f, t)

    async def redirected(self, campaign_ids, f, t) -> int:
        return await self._count(ReviewHandoff, ReviewHandoff.redirected_at, campaign_ids, f, t)

    async def copied_by_campaign(self, campaign_ids, f, t):
        return await self._count_by_campaign(
            ReviewHandoff, ReviewHandoff.copied_at, campaign_ids, f, t
        )

    async def redirected_by_campaign(self, campaign_ids, f, t):
        return await self._count_by_campaign(
            ReviewHandoff, ReviewHandoff.redirected_at, campaign_ids, f, t
        )

    async def reviews_edited(self, campaign_ids, f, t) -> int:
        if not campaign_ids:
            return 0
        gr = GeneratedReview
        # Anchored on `edited_at` (a content-free timestamp set on first
        # edit) — NOT on `edited_text IS NOT NULL`, so RC-7 retention can
        # redact `edited_text` without changing this count.
        stmt = select(func.count(distinct(gr.session_id))).where(
            gr.campaign_id.in_(campaign_ids),
            gr.edited_at >= f,
            gr.edited_at < t,
            gr.edited_at.isnot(None),
        )
        return int(await self._session.scalar(stmt) or 0)

    # ------------------------------------------------------------------
    # Generation
    # ------------------------------------------------------------------
    async def _distinct_session_ids(self, campaign_ids, f, t, status) -> set[uuid.UUID]:
        if not campaign_ids:
            return set()
        gr = GeneratedReview
        stmt = select(distinct(gr.session_id)).where(
            gr.campaign_id.in_(campaign_ids),
            gr.created_at >= f,
            gr.created_at < t,
            gr.status == status,
        )
        return set(await self._session.scalars(stmt))

    async def generation_session_sets(self, campaign_ids, f, t) -> tuple[set, set]:
        """(sessions_with_a_success, sessions_with_a_failure) in the window."""
        succeeded = await self._distinct_session_ids(
            campaign_ids, f, t, GeneratedReviewStatus.SUCCEEDED
        )
        failed = await self._distinct_session_ids(
            campaign_ids, f, t, GeneratedReviewStatus.FAILED
        )
        return succeeded, failed

    async def generated_success_by_campaign(self, campaign_ids, f, t) -> dict[uuid.UUID, int]:
        if not campaign_ids:
            return {}
        gr = GeneratedReview
        stmt = (
            select(gr.campaign_id, func.count(distinct(gr.session_id)))
            .where(
                gr.campaign_id.in_(campaign_ids),
                gr.created_at >= f,
                gr.created_at < t,
                gr.status == GeneratedReviewStatus.SUCCEEDED,
            )
            .group_by(gr.campaign_id)
        )
        return {cid: int(n or 0) for cid, n in (await self._session.execute(stmt)).all()}

    async def generation_error_kinds(self, campaign_ids, f, t) -> dict[str, int]:
        if not campaign_ids:
            return {}
        gr = GeneratedReview
        stmt = (
            select(gr.error_kind, func.count())
            .where(
                gr.campaign_id.in_(campaign_ids),
                gr.created_at >= f,
                gr.created_at < t,
                gr.status == GeneratedReviewStatus.FAILED,
            )
            .group_by(gr.error_kind)
        )
        return {(k or "UNKNOWN"): int(n or 0) for k, n in (await self._session.execute(stmt)).all()}

    async def generation_providers(self, campaign_ids, f, t) -> dict[str, int]:
        if not campaign_ids:
            return {}
        gr = GeneratedReview
        stmt = (
            select(gr.provider, func.count())
            .where(
                gr.campaign_id.in_(campaign_ids),
                gr.created_at >= f,
                gr.created_at < t,
                gr.status == GeneratedReviewStatus.SUCCEEDED,
            )
            .group_by(gr.provider)
        )
        return {(p or "unknown"): int(n or 0) for p, n in (await self._session.execute(stmt)).all()}

    # ------------------------------------------------------------------
    # Rating distribution (anchored on `rated_at`)
    # ------------------------------------------------------------------
    async def rating_distribution(self, campaign_ids, f, t) -> dict[int, int]:
        out = {n: 0 for n in range(1, 6)}
        if not campaign_ids:
            return out
        rs = ReviewSession
        stmt = (
            select(rs.rating, func.count())
            .where(
                rs.campaign_id.in_(campaign_ids),
                rs.rated_at >= f,
                rs.rated_at < t,
                rs.rating.isnot(None),
            )
            .group_by(rs.rating)
        )
        for rating, n in (await self._session.execute(stmt)).all():
            if rating in out:
                out[int(rating)] = int(n or 0)
        return out

    # ------------------------------------------------------------------
    # Service performance
    # ------------------------------------------------------------------
    async def service_performance(self, campaign_ids, f, t) -> list[dict]:
        if not campaign_ids:
            return []
        rs = ReviewSession
        sss = SessionSelectedService
        gr = GeneratedReview
        rh = ReviewHandoff

        completed = rs.questionnaire_completed_at.isnot(None)
        generated = (
            select(1)
            .where(
                gr.session_id == rs.id,
                gr.status == GeneratedReviewStatus.SUCCEEDED,
            )
            .exists()
        )
        copied = select(1).where(rh.session_id == rs.id, rh.copied_at.isnot(None)).exists()

        stmt = (
            select(
                sss.service_id,
                Service.slug,
                Service.name,
                func.count(distinct(sss.session_id)).label("times_selected"),
                func.count(distinct(sss.session_id)).filter(completed).label("sessions_completed"),
                func.count(distinct(sss.session_id)).filter(generated).label("reviews_generated"),
                func.count(distinct(sss.session_id)).filter(copied).label("reviews_copied"),
            )
            .select_from(sss)
            .join(rs, sss.session_id == rs.id)
            .join(Service, Service.id == sss.service_id)
            .where(rs.campaign_id.in_(campaign_ids), rs.started_at >= f, rs.started_at < t)
            .group_by(sss.service_id, Service.slug, Service.name)
            .order_by(func.count(distinct(sss.session_id)).desc())
        )
        rows = (await self._session.execute(stmt)).all()
        return [
            {
                "service_id": str(r.service_id),
                "service_slug": r.slug,
                "service_name": r.name,
                "times_selected": int(r.times_selected or 0),
                "sessions_completed": int(r.sessions_completed or 0),
                "reviews_generated": int(r.reviews_generated or 0),
                "reviews_copied": int(r.reviews_copied or 0),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Timeseries (one metric, day granularity, UTC)
    # ------------------------------------------------------------------
    _TS_SOURCES = {
        "sessions_started": (ReviewSession, "started_at"),
        "sessions_rated": (ReviewSession, "rated_at"),
        "reviews_collected": (ReviewCollection, "submitted_at"),
        "private_feedback": (PrivateFeedback, "submitted_at"),
        "reviews_copied": (ReviewHandoff, "copied_at"),
        "google_redirects": (ReviewHandoff, "redirected_at"),
    }

    async def timeseries(self, campaign_ids, f: datetime, t: datetime, metric: str) -> list[dict]:
        model, col_name = self._TS_SOURCES[metric]
        col = getattr(model, col_name)
        day = func.date_trunc("day", col)
        counts: dict = {}
        if campaign_ids:
            stmt = (
                select(day.label("d"), func.count())
                .where(model.campaign_id.in_(campaign_ids), col >= f, col < t)
                .group_by(day)
            )
            for d, n in (await self._session.execute(stmt)).all():
                counts[d.date()] = int(n or 0)
        # dense fill
        from datetime import timedelta

        out = []
        cur = f.date()
        end = (t.date())  # t is exclusive midnight of (date_to + 1 day)
        while cur < end:
            out.append({"date": cur.isoformat(), "value": counts.get(cur, 0)})
            cur = cur + timedelta(days=1)
        return out

    async def timeseries_generated(self, campaign_ids, f: datetime, t: datetime) -> list[dict]:
        from datetime import timedelta

        gr = GeneratedReview
        day = func.date_trunc("day", gr.created_at)
        counts: dict = {}
        if campaign_ids:
            stmt = (
                select(day.label("d"), func.count(distinct(gr.session_id)))
                .where(
                    gr.campaign_id.in_(campaign_ids),
                    gr.created_at >= f,
                    gr.created_at < t,
                    gr.status == GeneratedReviewStatus.SUCCEEDED,
                )
                .group_by(day)
            )
            for d, n in (await self._session.execute(stmt)).all():
                counts[d.date()] = int(n or 0)
        out = []
        cur = f.date()
        end = t.date()
        while cur < end:
            out.append({"date": cur.isoformat(), "value": counts.get(cur, 0)})
            cur = cur + timedelta(days=1)
        return out
