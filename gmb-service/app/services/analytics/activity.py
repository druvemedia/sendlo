"""Task 16: reviews, replies, posts and automation, from the data gmb-service already keeps.

Reviews come from Google (the synced copies), replies and posts from Sendlo's own records; every block names its
source. Days are the location's own days, and a period in progress is compared up to the same time.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from statistics import median

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.automation_settings import GmbAutomationSettings
from app.models.enums import (
    ACTIVE_SCHEDULE_STATUSES,
    GmbPostApprovedBy,
    GmbPostScheduleStatus,
    GmbPostSeriesStatus,
    GmbPostWorkflowStatus,
    GmbReplyOrigin,
    GmbReplyWorkflowStatus,
)
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_schedule import GmbPostSchedule
from app.models.gmb_post_series import GmbPostSeries
from app.models.gmb_reply_generation_attempt import GmbReplyGenerationAttempt
from app.models.gmb_review import GmbReview
from app.services.analytics.scope import STALE_AFTER, LocationScope
from sendlo_shared.comparison import (
    Comparison,
    Instants,
    MetricBlock,
    MetricState,
    MetricUnit,
    daily_trend,
    live_windows,
    metric_block,
    ratio_percent,
)


@dataclass(frozen=True)
class _Review:
    location_id: uuid.UUID
    rating: int | None
    created_at: datetime
    updated_at: datetime
    replied_at: datetime | None
    replied: bool


@dataclass(frozen=True)
class _Event:
    location_id: uuid.UUID
    at: datetime
    kind: str


class _Windows:
    """The compared instants per location (each in its own time zone)."""

    def __init__(self, locations: Sequence[LocationScope], comparison: Comparison, now: datetime) -> None:
        self.comparison = comparison
        self._by_location = {
            item.id: (item.zone, *live_windows(comparison, now=now, zone=item.zone)) for item in locations}

    def current(self, location_id: uuid.UUID, at: datetime) -> bool:
        return _inside(self._by_location[location_id][1], at)

    def compared(self, location_id: uuid.UUID, at: datetime) -> bool:
        return _inside(self._by_location[location_id][2], at)

    def synced(self, item: LocationScope) -> MetricState:
        """Whether the reviews of the current dates have been read. After access was lost or the sync stopped, nobody
        knows about newer reviews: a count of 0 would be made up."""
        if item.reviews_state != "ok" or item.reviews_synced_at is None:
            return item.reviews_state
        window = self._by_location[item.id][1]
        if item.reviews_synced_at >= window.end - STALE_AFTER:
            return "ok"
        if item.reviews_synced_at > window.start:
            return "partial"
        return "unavailable" if item.connected else "reconnect_required"

    def compared_start(self, location_id: uuid.UUID) -> datetime | None:
        window = self._by_location[location_id][2]
        return window.start if window is not None else None

    def day(self, location_id: uuid.UUID, at: datetime) -> date:
        return at.astimezone(self._by_location[location_id][0]).date()

    def earliest(self) -> datetime | None:
        starts = [w.start for _, current, compared in self._by_location.values() for w in (current, compared) if w]
        return min(starts, default=None)


def _inside(window: Instants | None, at: datetime) -> bool:
    return window is not None and window.start <= at < window.end


class ActivityAnalytics:
    def __init__(self, session: AsyncSession, locations: Sequence[LocationScope], comparison: Comparison,
                 *, now: datetime) -> None:
        self._session = session
        self._locations = {item.id: item for item in locations}
        self._comparison = comparison
        self._windows = _Windows(locations, comparison, now)
        self._now = now

    # ------------------------------------------------------------------------------------------------- reviews
    async def load_reviews(self) -> list[_Review]:
        """Every stored review that still exists as far as we know. When the latest sync read all of a location's
        reviews, one it didn't see was deleted at Google and is left out, although the row is kept for a while."""
        if not self._locations:
            return []
        rows = await self._session.execute(
            select(GmbReview.gmb_location_id, GmbReview.star_rating, GmbReview.google_create_time,
                   GmbReview.google_update_time, GmbReview.google_reply_update_time,
                   func.coalesce(GmbReview.google_reply_comment, "") != "", GmbReview.last_synced_at)
            .where(GmbReview.gmb_location_id.in_(self._locations), GmbReview.content_retention_expires_at > self._now)
        )
        reviews = []
        for location_id, rating, created, updated, replied_at, replied, seen_at in rows:
            location = self._locations[location_id]
            if location.reviews_complete and location.reviews_synced_at and seen_at < location.reviews_synced_at:
                continue
            reviews.append(_Review(location_id, rating, created, updated, replied_at, bool(replied)))
        return reviews

    def reviews(self, reviews: list[_Review], *, trends: bool = True) -> dict:
        windows = self._windows
        # For the chosen dates. A location that isn't read any more is left out of both periods, and one that was read
        # for only a part of them has nothing fair to be compared with: either would look like a loss of reviews.
        states = {item.id: windows.synced(item) for item in self._locations.values()}
        read = {key: value for key, value in states.items() if value in ("ok", "partial")}
        state = _combined_state(list(states.values()))
        current = [r for r in reviews if r.location_id in read and windows.current(r.location_id, r.created_at)]
        previous = [r for r in reviews if r.location_id in read and windows.compared(r.location_id, r.created_at)]
        known = "partial" not in read.values() and self._history_reaches_back(
            reviews, [self._locations[key] for key in read])
        # Whatever the dates: everything stored, as of the last sync.
        ready = [item for item in self._locations.values() if item.reviews_state == "ok"]
        stored_state = _combined_state([item.reviews_state for item in self._locations.values()])

        def oldest_sync(ids: Iterable[uuid.UUID]) -> datetime | None:
            return min((at for key in ids if (at := self._locations[key].reviews_synced_at)), default=None)

        synced = oldest_sync(read)
        counted = {r.location_id for r in reviews}

        def block(metric: str, value: Callable[[list[_Review]], float | None], *, unit: MetricUnit = "count",
                  trend: bool = False) -> MetricBlock:
            return metric_block(
                metric, source="google", unit=unit, state=state, comparison=self._comparison, synced_at=synced,
                current=value(current), previous=value(previous) if known else None,
                trend=self._trend((r.location_id, r.created_at) for r in current) if trend and trends else None,
                compared_trend=self._trend(((r.location_id, r.created_at) for r in previous), compared=True)
                if trend and trends and known else None,
            )

        rated = Counter(r.rating for r in reviews if r.rating is not None)
        totals = [(item.review_total, item.review_average) for item in ready if item.review_total is not None]
        total = sum(count for count, _ in totals) if totals else None
        # From the counts, so a location with more reviews weighs more. A location without reviews has no average.
        weighed = [(count, average) for count, average in totals if count and average is not None]
        return {
            "metrics": {
                "new_reviews": block("new_reviews", len, trend=True),
                "average_rating_new": block(
                    "average_rating_new", lambda rs: _mean([r.rating for r in rs if r.rating is not None]), unit="rating"),
                "response_rate": block(
                    "response_rate", lambda rs: ratio_percent(sum(r.replied for r in rs), len(rs)), unit="percent"),
                "median_response_minutes": block("median_response_minutes", _median_response, unit="minutes"),
            },
            "totals": {
                "source": "google", "state": stored_state, "total_reviews": total,
                "average_rating": round(sum(c * a for c, a in weighed) / sum(c for c, _ in weighed), 2)
                if weighed else None,
                "locations_with_total": len(totals), "synced_at": oldest_sync(item.id for item in ready),
            },
            "distribution": {
                "ratings": {str(star): rated.get(star, 0) for star in range(1, 6)},
                "based_on": sum(rated.values()),
                #: False: there are more reviews at Google than Sendlo reads; the counts are of the latest ones.
                "complete": bool(ready) and all(
                    item.reviews_complete for item in ready if item.id in counted or item.review_total is not None),
            },
            "unanswered": {
                "count": sum(not r.replied for r in reviews) if ready else None,
                "by_location": [
                    {"location_id": item.id, "name": item.name,
                     "count": sum(not r.replied for r in reviews if r.location_id == item.id)}
                    for item in ready
                ],
            },
        }

    def _history_reaches_back(self, reviews: list[_Review], locations: Sequence[LocationScope]) -> bool:
        """Whether every review of the compared period is known. Sendlo reads the most recently changed reviews of a
        location with very many, so older periods can be incomplete there."""
        if self._comparison.compared is None:
            return False
        for item in locations:
            if item.reviews_complete:
                continue
            oldest = min((r.updated_at for r in reviews if r.location_id == item.id), default=None)
            start = self._windows.compared_start(item.id)
            if oldest is None or start is None or start < oldest:
                return False
        return True

    def _trend(self, events: Iterable[tuple[uuid.UUID, datetime]], *, compared: bool = False):
        window = self._comparison.compared if compared else self._comparison.current
        return daily_trend(window, Counter(self._windows.day(*event) for event in events), missing=0)

    # --------------------------------------------------------------------------------- Sendlo's own records
    async def _events(self, model, column, kind, *where) -> list[_Event]:
        start = self._windows.earliest()
        if not self._locations or start is None:
            return []
        rows = await self._session.execute(
            select(model.gmb_location_id, column, kind).where(
                model.gmb_location_id.in_(self._locations), column >= start, column <= self._now, *where)
        )
        return [_Event(location_id, at, str(value)) for location_id, at, value in rows]

    def _count(self, metric: str, events: list[_Event], *, trends: bool = True) -> MetricBlock:
        current = [e for e in events if self._windows.current(e.location_id, e.at)]
        previous = [e for e in events if self._windows.compared(e.location_id, e.at)]
        return metric_block(
            metric, source="sendlo", comparison=self._comparison, state=self._own_state(),
            current=len(current), previous=len(previous), synced_at=self._now,
            trend=self._trend((e.location_id, e.at) for e in current) if trends else None,
            compared_trend=self._trend(((e.location_id, e.at) for e in previous), compared=True) if trends else None,
        )

    def _own_state(self) -> MetricState:
        return "ok" if self._locations else "not_connected"

    async def posts(self, *, trends: bool = True) -> dict:
        post = GmbPostGenerationAttempt
        published = await self._events(post, post.published_at, func.coalesce(post.approved_by, "OWNER"))
        failed = await self._events(
            post, post.publish_attempted_at, post.workflow_status, post.published_at.is_(None),
            post.workflow_status.in_(
                (GmbPostWorkflowStatus.PUBLISH_FAILED.value, GmbPostWorkflowStatus.PUBLISH_UNKNOWN.value)))
        missed = await self._events(
            GmbPostSchedule, GmbPostSchedule.scheduled_for, GmbPostSchedule.status,
            GmbPostSchedule.status == GmbPostScheduleStatus.MISSED.value)
        failures = failed + missed

        def success(inside: Callable[[uuid.UUID, datetime], bool]) -> float | None:
            done = sum(inside(e.location_id, e.at) for e in published)
            return ratio_percent(done, done + sum(inside(e.location_id, e.at) for e in failures))

        upcoming = (await self._session.execute(
            select(func.count(), func.min(GmbPostSchedule.scheduled_for)).where(
                GmbPostSchedule.gmb_location_id.in_(self._locations), GmbPostSchedule.status.in_(ACTIVE_SCHEDULE_STATUSES))
        )).one() if self._locations else (0, None)
        last = await self._session.scalar(
            select(func.max(post.published_at)).where(post.gmb_location_id.in_(self._locations))
        ) if self._locations else None
        return {
            "metrics": {
                "posts_published": self._count("posts_published", published, trends=trends),
                "posts_failed": self._count("posts_failed", failures, trends=False),
                "publish_success_rate": metric_block(
                    "publish_success_rate", source="sendlo", unit="percent", comparison=self._comparison,
                    state=self._own_state(), current=success(self._windows.current),
                    previous=success(self._windows.compared), synced_at=self._now),
            },
            "scheduled": {"count": int(upcoming[0]), "next_at": upcoming[1]},
            "last_published_at": last,
            #: Google has no figures for a single post any more, so there is nothing to show per post.
            "per_post_metrics": "not_reported",
        }

    async def automation(self, *, trends: bool = True) -> dict:
        reply, post = GmbReplyGenerationAttempt, GmbPostGenerationAttempt
        automatic = reply.origin == GmbReplyOrigin.AUTOMATION.value
        replies = await self._events(reply, reply.published_at, reply.origin,
                                     reply.workflow_status == GmbReplyWorkflowStatus.PUBLISHED.value)
        posts = await self._events(post, post.published_at, post.approved_by,
                                   post.approved_by == GmbPostApprovedBy.AUTOMATION_RULE.value)
        failed = await self._events(
            reply, reply.publish_attempted_at, reply.workflow_status, automatic, reply.is_current.is_(True),
            reply.workflow_status == GmbReplyWorkflowStatus.PUBLISH_FAILED.value)
        modes = {}
        series = 0
        if self._locations:
            modes = {row.gmb_location_id: row for row in (await self._session.execute(
                select(GmbAutomationSettings.gmb_location_id, GmbAutomationSettings.reply_mode,
                       GmbAutomationSettings.post_mode, GmbAutomationSettings.status)
                .where(GmbAutomationSettings.gmb_location_id.in_(self._locations))))}
            series = int(await self._session.scalar(
                select(func.count()).select_from(GmbPostSeries).where(
                    GmbPostSeries.gmb_location_id.in_(self._locations),
                    GmbPostSeries.status == GmbPostSeriesStatus.ACTIVE.value)) or 0)
        return {
            "metrics": {
                "auto_replies_published": self._count(
                    "auto_replies_published", [e for e in replies if e.kind == GmbReplyOrigin.AUTOMATION.value],
                    trends=trends),
                "approved_replies_published": self._count(
                    "approved_replies_published", [e for e in replies if e.kind == GmbReplyOrigin.OWNER.value],
                    trends=False),
                "auto_replies_failed": self._count("auto_replies_failed", failed, trends=False),
                "auto_posts_published": self._count("auto_posts_published", posts, trends=False),
            },
            "active_post_series": series,
            "locations": [
                {"location_id": item.id, "name": item.name,
                 "reply_mode": modes[item.id].reply_mode if item.id in modes else None,
                 "post_mode": modes[item.id].post_mode if item.id in modes else None}
                for item in self._locations.values()
            ],
        }


def _combined_state(states: list[MetricState]) -> MetricState:
    if any(state in ("ok", "partial") for state in states):
        return "ok" if all(state == "ok" for state in states) else "partial"
    return states[0] if states else "not_connected"


def _mean(values: list[int]) -> float | None:
    return round(sum(values) / len(values), 2) if values else None


def _median_response(reviews: list[_Review]) -> float | None:
    """Approximate: Google gives the time a reply was last changed, not when it was first written. A review edited
    after the reply can even give a negative time, which says nothing and is left out."""
    minutes = [(r.replied_at - r.created_at).total_seconds() / 60 for r in reviews if r.replied and r.replied_at]
    minutes = [m for m in minutes if m >= 0]
    return round(median(minutes)) if minutes else None
