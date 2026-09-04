"""RC-6: Review Collector owner analytics.

Read-only, live queries over review-service's own operational tables
(`review_sessions` + RC-2/RC-3/RC-4/RC-5 children) — never `analytics-service`,
never the event bus, never a worker. Matches the RC-0 lock: "the owner
dashboard must never depend on RabbitMQ having delivered an event".

Every call is scoped to a business the authenticated creator owns
(`BusinessRepository.get_owned`); an explicitly-requested `campaign_id` /
`location_id` that isn't under that business is a 404. Cross-business data
can never be reached.

Content boundary (absolute): responses contain only counts, category
labels, booleans and dates. No customer words / feedback / answer text /
generated or edited review text / tokens / IP / device / referrer /
Google URL / PII ever leaves this layer.

Time: all buckets are UTC calendar days; date ranges via
`sendlo_shared.period`. "Today" is included and its numbers are live
(partial) — there is no rollup and no "day isn't over" exclusion.
"""

import uuid
from datetime import datetime, time, timedelta, timezone

from app.core.config import Settings
from app.repositories.analytics_repository import AnalyticsRepository
from app.repositories.business_repository import BusinessRepository
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.period import DateRange

_CONVERSIONS = [
    ("session_to_rating", "rating_selected", "sessions_started"),
    ("rating_to_positive", "rated_positive", "rating_selected"),
    ("positive_to_service_selected", "service_selected", "rated_positive"),
    ("service_selected_to_questionnaire_completed", "questionnaire_completed", "service_selected"),
    ("questionnaire_completed_to_collected", "reviews_collected", "questionnaire_completed"),
    ("collected_to_generated", "reviews_generated", "reviews_collected"),
    ("generated_to_copied", "reviews_copied", "reviews_generated"),
    ("copied_to_redirected", "google_redirected", "reviews_copied"),
    ("overall", "google_redirected", "sessions_started"),
]

_FUNNEL_ORDER = [
    ("sessions_started", "Sessions started"),
    ("rating_selected", "Rating selected"),
    ("rated_positive", "Rated 4-5 (Google route)"),
    ("service_selected", "Service selected"),
    ("questionnaire_completed", "Questionnaire completed"),
    ("reviews_collected", "Review words submitted"),
    ("reviews_generated", "AI review generated"),
    ("reviews_copied", "Review copied"),
    ("google_redirected", "Continued to Google"),
]

TIMESERIES_METRICS = frozenset(
    {
        "sessions_started",
        "sessions_rated",
        "reviews_collected",
        "private_feedback",
        "reviews_generated",
        "reviews_copied",
        "google_redirects",
    }
)


def _pct(numerator: int, denominator: int) -> float | None:
    return round(100.0 * numerator / denominator, 2) if denominator else None


def _growth(current: int, previous: int) -> float | None:
    if not previous:
        return None
    return round(100.0 * (current - previous) / previous, 2)


class AnalyticsService:
    def __init__(
        self,
        *,
        settings: Settings,
        business_repo: BusinessRepository,
        analytics_repo: AnalyticsRepository,
    ) -> None:
        self.settings = settings
        self._businesses = business_repo
        self._repo = analytics_repo

    # ------------------------------------------------------------------
    # Scope + bounds
    # ------------------------------------------------------------------
    async def _scope(
        self,
        *,
        user_id: uuid.UUID,
        business_id: uuid.UUID,
        campaign_id: uuid.UUID | None,
        location_id: uuid.UUID | None,
    ) -> list[uuid.UUID]:
        business = await self._businesses.get_owned(user_id=user_id, business_id=business_id)
        if business is None:
            raise NotFoundException("Business not found")
        if location_id is not None and not await self._repo.location_belongs_to_business(
            business_id=business_id, location_id=location_id
        ):
            raise NotFoundException("Location not found")
        ids = await self._repo.campaign_ids_in_scope(
            business_id=business_id, location_id=location_id, campaign_id=campaign_id
        )
        if campaign_id is not None and not ids:
            raise NotFoundException("Campaign not found")
        return ids

    @staticmethod
    def _bounds(dr: DateRange) -> tuple[datetime, datetime]:
        f = datetime.combine(dr.date_from, time.min, tzinfo=timezone.utc)
        t = datetime.combine(dr.date_to + timedelta(days=1), time.min, tzinfo=timezone.utc)
        return f, t

    async def _totals(self, campaign_ids: list[uuid.UUID], f: datetime, t: datetime) -> dict[str, int]:
        funnel = await self._repo.session_funnel_counts(campaign_ids, f, t)
        collected = await self._repo.reviews_collected(campaign_ids, f, t)
        private_fb = await self._repo.private_feedback_submitted(campaign_ids, f, t)
        succeeded_sids, failed_sids = await self._repo.generation_session_sets(campaign_ids, f, t)
        edited = await self._repo.reviews_edited(campaign_ids, f, t)
        copied = await self._repo.copied(campaign_ids, f, t)
        redirected = await self._repo.redirected(campaign_ids, f, t)
        return {
            **funnel,
            "reviews_collected": collected,
            "private_feedback_submitted": private_fb,
            "reviews_generated": len(succeeded_sids),
            "reviews_generation_failed_only": len(failed_sids - succeeded_sids),
            "reviews_edited": edited,
            "reviews_copied": copied,
            "google_redirected": redirected,
        }

    def _conversions(self, totals: dict[str, int]) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for key, num_k, den_k in _CONVERSIONS:
            n, d = totals.get(num_k, 0), totals.get(den_k, 0)
            out[key] = {"numerator": n, "denominator": d, "pct": _pct(n, d)}
        return out

    # ------------------------------------------------------------------
    # Endpoints
    # ------------------------------------------------------------------
    async def overview(
        self, *, user_id, business_id, campaign_id, location_id, date_range: DateRange
    ) -> dict:
        ids = await self._scope(
            user_id=user_id, business_id=business_id, campaign_id=campaign_id, location_id=location_id
        )
        f, t = self._bounds(date_range)
        totals = await self._totals(ids, f, t)

        prev = date_range.previous()
        pf, pt = self._bounds(prev)
        prev_totals = await self._totals(ids, pf, pt)
        deltas = {k: _growth(totals.get(k, 0), prev_totals.get(k, 0)) for k in totals}

        return {
            "date_from": date_range.date_from.isoformat(),
            "date_to": date_range.date_to.isoformat(),
            "campaigns_in_scope": len(ids),
            "totals": totals,
            "conversions": self._conversions(totals),
            "deltas_vs_previous_period": deltas,
        }

    async def funnel(
        self, *, user_id, business_id, campaign_id, location_id, date_range: DateRange
    ) -> dict:
        ids = await self._scope(
            user_id=user_id, business_id=business_id, campaign_id=campaign_id, location_id=location_id
        )
        f, t = self._bounds(date_range)
        totals = await self._totals(ids, f, t)

        stages = []
        prev_count: int | None = None
        for key, label in _FUNNEL_ORDER:
            count = totals.get(key, 0)
            stages.append(
                {
                    "key": key,
                    "label": label,
                    "count": count,
                    "step_conversion_pct": _pct(count, prev_count) if prev_count is not None else None,
                }
            )
            prev_count = count
        return {
            "date_from": date_range.date_from.isoformat(),
            "date_to": date_range.date_to.isoformat(),
            "stages": stages,
            "overall_conversion_pct": _pct(
                totals.get("google_redirected", 0), totals.get("sessions_started", 0)
            ),
        }

    async def campaigns(self, *, user_id, business_id, location_id, date_range: DateRange) -> dict:
        ids = await self._scope(
            user_id=user_id, business_id=business_id, campaign_id=None, location_id=location_id
        )
        f, t = self._bounds(date_range)
        rows = await self._repo.campaign_rows(ids)
        by_funnel = await self._repo.session_funnel_by_campaign(ids, f, t)
        by_collected = await self._repo.reviews_collected_by_campaign(ids, f, t)
        by_generated = await self._repo.generated_success_by_campaign(ids, f, t)
        by_copied = await self._repo.copied_by_campaign(ids, f, t)
        by_redirected = await self._repo.redirected_by_campaign(ids, f, t)

        out = []
        for c in rows:
            fn = by_funnel.get(c.id, {})
            started = fn.get("sessions_started", 0)
            redirected = by_redirected.get(c.id, 0)
            out.append(
                {
                    "campaign_id": str(c.id),
                    "campaign_name": c.name,
                    "campaign_type": c.campaign_type.value,
                    "is_active": c.is_active,
                    "sessions_started": started,
                    "questionnaire_completed": fn.get("questionnaire_completed", 0),
                    "reviews_collected": by_collected.get(c.id, 0),
                    "reviews_generated": by_generated.get(c.id, 0),
                    "reviews_copied": by_copied.get(c.id, 0),
                    "google_redirects": redirected,
                    "redirect_conversion_pct": _pct(redirected, started),
                }
            )
        out.sort(key=lambda r: r["sessions_started"], reverse=True)
        return {
            "date_from": date_range.date_from.isoformat(),
            "date_to": date_range.date_to.isoformat(),
            "campaigns": out,
        }

    async def timeseries(
        self, *, user_id, business_id, campaign_id, location_id, metric: str, date_range: DateRange
    ) -> dict:
        ids = await self._scope(
            user_id=user_id, business_id=business_id, campaign_id=campaign_id, location_id=location_id
        )
        f, t = self._bounds(date_range)
        if metric == "reviews_generated":
            points = await self._repo.timeseries_generated(ids, f, t)
        else:
            points = await self._repo.timeseries(ids, f, t, metric)
        return {
            "metric": metric,
            "granularity": "day",
            "date_from": date_range.date_from.isoformat(),
            "date_to": date_range.date_to.isoformat(),
            "points": points,
        }

    async def ratings(
        self, *, user_id, business_id, campaign_id, location_id, date_range: DateRange
    ) -> dict:
        ids = await self._scope(
            user_id=user_id, business_id=business_id, campaign_id=campaign_id, location_id=location_id
        )
        f, t = self._bounds(date_range)
        dist = await self._repo.rating_distribution(ids, f, t)
        total = sum(dist.values())
        positive = dist[4] + dist[5]
        negative = dist[1] + dist[2] + dist[3]
        weighted = sum(n * v for n, v in dist.items())
        return {
            "date_from": date_range.date_from.isoformat(),
            "date_to": date_range.date_to.isoformat(),
            "distribution": {str(k): v for k, v in dist.items()},
            "total": total,
            "positive": positive,
            "negative": negative,
            "positive_pct": _pct(positive, total),
            "average": round(weighted / total, 2) if total else None,
        }

    async def services(
        self, *, user_id, business_id, campaign_id, location_id, date_range: DateRange
    ) -> dict:
        ids = await self._scope(
            user_id=user_id, business_id=business_id, campaign_id=campaign_id, location_id=location_id
        )
        f, t = self._bounds(date_range)
        rows = await self._repo.service_performance(ids, f, t)
        return {
            "date_from": date_range.date_from.isoformat(),
            "date_to": date_range.date_to.isoformat(),
            "services": rows,
        }
