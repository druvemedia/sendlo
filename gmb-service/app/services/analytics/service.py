"""Task 16: what each `/gmb/analytics/*` endpoint answers. Reads the database only; opening the dashboard never calls
Google."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.repositories.gmb_performance_repository import GmbPerformanceRepository
from app.services.analytics.activity import ActivityAnalytics
from app.services.analytics.insights import build_insights
from app.services.analytics.performance import METRICS, PerformanceCalculator, PerformanceView
from app.services.analytics.scope import AnalyticsScope, AnalyticsScopeLoader, LocationScope
from sendlo_shared.comparison import Comparison, resolve_comparison
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.period import InvalidPeriodError
from sendlo_shared.utils import utcnow

#: Shown with a combined total: Google counts one person once per location and day, and Sendlo can't tell them apart.
IMPRESSIONS_NOTE = "One person can be counted at more than one location and on more than one day."


@dataclass(frozen=True)
class RangeParams:
    period: str
    date_from: date | None
    date_to: date | None
    compare: str


class BusinessAnalyticsService:
    def __init__(self, *, session: AsyncSession, settings: Settings) -> None:
        self._session = session
        self._scopes = AnalyticsScopeLoader(session, settings)
        self._performance = GmbPerformanceRepository(session)
        self._settings = settings

    # ------------------------------------------------------------------------------------------------ helpers
    async def _scope(self, user_id: uuid.UUID, location_id: uuid.UUID | None, now: datetime) -> AnalyticsScope:
        return await self._scopes.load(user_id=user_id, location_id=location_id, now=now)

    @staticmethod
    def _live(scope: AnalyticsScope, params: RangeParams, now: datetime) -> Comparison:
        try:
            return resolve_comparison(period=params.period, date_from=params.date_from, date_to=params.date_to,
                                      compare=params.compare, today=now.astimezone(scope.zone).date())
        except InvalidPeriodError as exc:
            raise ValidationException(str(exc)) from exc

    async def _calculator(self, scope: AnalyticsScope, params: RangeParams, now: datetime) -> PerformanceCalculator:
        try:
            calculator = PerformanceCalculator(
                scope.locations, period=params.period, date_from=params.date_from, date_to=params.date_to,
                compare=params.compare, today=now.astimezone(scope.zone).date())
        except InvalidPeriodError as exc:
            raise ValidationException(str(exc)) from exc
        return await calculator.load(self._performance, now=now)

    @staticmethod
    def _coverage(view: PerformanceView, scope: AnalyticsScope) -> dict:
        return {"included": len(view.included), "total": len(scope.locations), "missing": view.missing}

    # ---------------------------------------------------------------------------------------------- endpoints
    async def locations(self, *, user_id: uuid.UUID) -> dict:
        now = utcnow()
        scope = await self._scope(user_id, None, now)
        return {
            "accounts": {"total": scope.accounts_total, "connected": scope.accounts_connected},
            "disabled_locations": scope.disabled_locations,
            "google_performance_enabled": self._settings.gmb_analytics_enabled,
            "locations": [self._location(item) for item in scope.locations],
        }

    @staticmethod
    def _location(item: LocationScope) -> dict:
        return {
            "id": item.id, "name": item.name, "address": item.address, "account_id": item.account_id,
            "time_zone": item.zone.key, "time_zone_is_default": item.time_zone_is_default,
            "connection": "connected" if item.connected else "reconnect_required",
            "performance": {
                "state": item.performance_state, "reason": item.performance_reason, "data_through": item.data_through,
                "synced_at": item.synced_at, "stale": item.stale,
            },
            "reviews": {"state": item.reviews_state, "synced_at": item.reviews_synced_at,
                        "total_reviews": item.review_total, "average_rating": item.review_average},
        }

    async def performance(self, *, user_id: uuid.UUID, location_id: uuid.UUID | None, params: RangeParams) -> dict:
        now = utcnow()
        scope = await self._scope(user_id, location_id, now)
        view = (await self._calculator(scope, params, now)).view()
        return {
            "metrics": view.blocks, "coverage": self._coverage(view, scope), "data_through": view.data_through,
            "notes": [IMPRESSIONS_NOTE] if len(view.included) > 1 else [],
        }

    async def keywords(self, *, user_id: uuid.UUID, location_id: uuid.UUID | None, month: date | None, limit: int) -> dict:
        now = utcnow()
        scope = await self._scope(user_id, location_id, now)
        ids = [item.id for item in scope.locations] if self._settings.gmb_analytics_enabled else []
        months = await self._performance.keyword_months(ids, now=now)
        chosen = month or (months[0] if months else None)
        before = (chosen.replace(year=chosen.year - 1, month=12) if chosen.month == 1
                  else chosen.replace(month=chosen.month - 1)) if chosen else None
        rows = await self._performance.keywords(ids, months=[m for m in (chosen, before) if m], now=now)
        current = _by_term(row for row in rows if row.month == chosen)
        previous = _by_term(row for row in rows if row.month == before)
        known_before = {row.gmb_location_id for row in rows if row.month == before}
        here = {row.gmb_location_id for row in rows if row.month == chosen}
        items = []
        for term, (value, below) in sorted(current.items(), key=lambda kv: (-(kv[1][0] or 0), -(kv[1][1] or 0), kv[0])):
            old = previous.get(term)
            # Two exact numbers for the same locations, or no change at all: "fewer than 15" can't be compared.
            exact = below is None and old is not None and old[1] is None and here <= known_before
            items.append({
                "keyword": term, "impressions": value, "fewer_than": below,
                "previous": old[0] if exact and old else None,
                "difference": value - old[0] if exact and old and value is not None and old[0] is not None else None,
            })
        state = "ok" if items else next((item.performance_state for item in scope.locations
                                         if item.performance_state != "ok"),
                                        "not_reported" if scope.locations else "not_connected")
        return {
            "source": "google", "state": state, "month": chosen, "available_months": months, "total": len(items),
            "keywords": items[:limit], "locations_included": len(here), "locations_total": len(scope.locations),
        }

    async def reviews(self, *, user_id: uuid.UUID, location_id: uuid.UUID | None, params: RangeParams) -> dict:
        now = utcnow()
        scope = await self._scope(user_id, location_id, now)
        activity = ActivityAnalytics(self._session, scope.locations, self._live(scope, params, now), now=now)
        return activity.reviews(await activity.load_reviews())

    async def posts(self, *, user_id: uuid.UUID, location_id: uuid.UUID | None, params: RangeParams) -> dict:
        now = utcnow()
        scope = await self._scope(user_id, location_id, now)
        return await ActivityAnalytics(self._session, scope.locations, self._live(scope, params, now), now=now).posts()

    async def automation(self, *, user_id: uuid.UUID, location_id: uuid.UUID | None, params: RangeParams) -> dict:
        now = utcnow()
        scope = await self._scope(user_id, location_id, now)
        return await ActivityAnalytics(
            self._session, scope.locations, self._live(scope, params, now), now=now).automation()

    async def compare_locations(self, *, user_id: uuid.UUID, params: RangeParams) -> dict:
        now = utcnow()
        scope = await self._scope(user_id, None, now)
        calculator = await self._calculator(scope, params, now)
        live = self._live(scope, params, now)
        combined = ActivityAnalytics(self._session, scope.locations, live, now=now)
        reviews = await combined.load_reviews()
        keys = ("impressions", "customer_actions", "call_clicks", "direction_requests", "website_clicks")
        rows = []
        for item in scope.locations:
            one = ActivityAnalytics(self._session, [item], live, now=now)
            of_reviews = one.reviews([r for r in reviews if r.location_id == item.id], trends=False)
            rows.append({
                "location": self._location(item),
                "metrics": {
                    **calculator.view([item], trends=False, metrics=keys).blocks,
                    "new_reviews": of_reviews["metrics"]["new_reviews"],
                    "response_rate": of_reviews["metrics"]["response_rate"],
                    "posts_published": (await one.posts(trends=False))["metrics"]["posts_published"],
                },
                "unanswered_reviews": of_reviews["unanswered"]["count"],
            })
        return {"locations": rows, "data_through": calculator.data_through,
                "coverage": self._coverage(calculator.view(trends=False, metrics=("impressions",)), scope)}

    async def insights(self, *, user_id: uuid.UUID, location_id: uuid.UUID | None, params: RangeParams) -> dict:
        now = utcnow()
        scope = await self._scope(user_id, location_id, now)
        if not scope.locations:
            return {"insights": []}
        view = (await self._calculator(scope, params, now)).view(trends=False, metrics=tuple(METRICS))
        activity = ActivityAnalytics(self._session, scope.locations, self._live(scope, params, now), now=now)
        return {"insights": build_insights(
            performance=view.blocks, reviews=activity.reviews(await activity.load_reviews(), trends=False),
            posts=await activity.posts(trends=False), locations=scope.locations, now=now)}


def _by_term(rows: Sequence) -> dict[str, tuple[int | None, int | None]]:
    """{term: (known impressions, "fewer than")}. Over several locations the exact numbers are added; as soon as one of
    them is only a limit, the sum is a range: at least the first number, fewer than the second."""
    out: dict[str, tuple[int | None, int | None]] = {}
    for row in rows:
        value, below = out.get(row.keyword, (None, None))
        if row.value is not None:
            out[row.keyword] = ((value or 0) + row.value, below + row.value if below is not None else None)
        elif row.threshold is not None:
            out[row.keyword] = (value, (below if below is not None else value or 0) + row.threshold)
    return out
