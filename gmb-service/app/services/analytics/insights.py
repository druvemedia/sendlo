"""Task 16: rule-based insights. No AI, no guesses.

Every insight states figures that are on the dashboard anyway, with both values and both periods as evidence. It never
says why something happened: two figures that move together are only named together. Small numbers are left alone (see
the minimums), so 1 -> 2 isn't reported as "+100%".
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from app.services.analytics.scope import LocationScope
from sendlo_shared.comparison import MetricBlock, PeriodOut

Severity = Literal["attention", "positive", "info"]
_ORDER: dict[str, int] = {"attention": 0, "info": 1, "positive": 2}

#: A change in a count is worth naming from this many percent...
MIN_CHANGE_PCT = 10.0
#: ...and when at least one of the two periods had this many.
MIN_IMPRESSIONS = 50
MIN_ACTIONS = 20
MIN_SINGLE_ACTION = 10
#: Response rate, in percentage points, and rating, in stars; both need this many reviews in both periods.
MIN_RATE_POINTS = 5.0
MIN_RATING_CHANGE = 0.5
MIN_REVIEWS = 5
#: Days without a post before it is mentioned (only to owners who have posted before).
QUIET_DAYS = 14


class Insight(BaseModel):
    code: str
    severity: Severity
    title: str
    detail: str
    #: The dashboard section that shows the figures.
    section: Literal["google", "reviews", "posts", "locations"]
    location_id: str | None = None
    metric: str | None = None
    current: float | int | None = None
    previous: float | int | None = None
    change_pct: float | None = None
    period: PeriodOut | None = None
    compared: PeriodOut | None = None


def _from_block(block: MetricBlock, **values) -> Insight:
    return Insight(metric=block.metric, current=block.current, previous=block.previous, change_pct=block.change_pct,
                   period=block.period, compared=block.compared, **values)


def _notable(block: MetricBlock, minimum: int) -> bool:
    return (block.change_pct is not None and abs(block.change_pct) >= MIN_CHANGE_PCT
            and max(block.current or 0, block.previous or 0) >= minimum)


def _name(location: LocationScope | None) -> str:
    return (location.name if location is not None else None) or "this location"


def _plural(count: float | int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


def _change(block: MetricBlock, label: str, code: str) -> Insight:
    up = block.change_state == "up"
    return _from_block(
        block, code=f"{code}_{'up' if up else 'down'}", severity="positive" if up else "attention", section="google",
        title=f"{label} {'rose' if up else 'fell'} {abs(block.change_pct or 0):g}%",
        detail=f"{block.current:,} compared with {block.previous:,} in the period before.",
    )


def build_insights(
    *, performance: dict[str, MetricBlock], reviews: dict, posts: dict, locations: Sequence[LocationScope], now: datetime
) -> list[Insight]:
    found: list[Insight] = []
    by_id = {item.id: item for item in locations}

    for item in locations:
        if not item.connected:
            found.append(Insight(
                code="reconnect_google", severity="attention", section="locations", location_id=str(item.id),
                title=f"Reconnect Google for {_name(item)}",
                detail="Sendlo no longer has access, so its Google figures and reviews aren't updated."))

    # --- Google figures
    if _notable(performance["impressions"], MIN_IMPRESSIONS):
        found.append(_change(performance["impressions"], "Profile impressions", "impressions"))
    calls, website = performance["call_clicks"], performance["website_clicks"]
    if (_notable(calls, MIN_SINGLE_ACTION) and _notable(website, MIN_SINGLE_ACTION)
            and calls.change_state != website.change_state):
        def moved(block: MetricBlock) -> str:
            return f"{'rose' if block.change_state == 'up' else 'fell'} {abs(block.change_pct or 0):g}%"

        found.append(_from_block(
            website, code="calls_and_website_diverge", severity="info", section="google",
            title=f"Website clicks {moved(website)} while calls {moved(calls)}",
            detail=f"Website clicks: {website.current:,}, before {website.previous:,}. "
                   f"Calls: {calls.current:,}, before {calls.previous:,}."))
    elif _notable(performance["customer_actions"], MIN_ACTIONS):
        found.append(_change(performance["customer_actions"], "Calls, directions and website clicks together", "actions"))

    # --- Reviews
    metrics, counts = reviews["metrics"], reviews["metrics"]["new_reviews"]
    enough = min(counts.current or 0, counts.previous or 0) >= MIN_REVIEWS
    rate, rating = metrics["response_rate"], metrics["average_rating_new"]
    if enough and rate.difference is not None and rate.difference <= -MIN_RATE_POINTS:
        found.append(_from_block(
            rate, code="response_rate_down", severity="attention", section="reviews",
            title=f"Response rate fell {abs(rate.difference):g} points",
            detail=f"{rate.current:g}% of new reviews have a reply, {rate.previous:g}% in the period before."))
    if enough and rating.difference is not None and abs(rating.difference) >= MIN_RATING_CHANGE:
        up = rating.difference > 0
        found.append(_from_block(
            rating, code=f"new_rating_{'up' if up else 'down'}", severity="positive" if up else "attention",
            section="reviews", title=f"New reviews are rated {'higher' if up else 'lower'}",
            detail=f"Average of new reviews: {rating.current:g}, before {rating.previous:g}."))
    for row in sorted(reviews["unanswered"]["by_location"], key=lambda r: -r["count"]):
        if row["count"]:
            one = row["count"] == 1
            found.append(Insight(
                code="unanswered_reviews", severity="attention", section="reviews", location_id=str(row["location_id"]),
                metric="unanswered_reviews", current=row["count"],
                title=f"{_plural(row['count'], 'review has', 'reviews have')} no reply",
                detail=f"At {_name(by_id.get(row['location_id']))}. Reply to {'it' if one else 'them'} from Reviews."))

    # --- Posts
    failed = posts["metrics"]["posts_failed"]
    if failed.current:
        found.append(_from_block(
            failed, code="posts_failed", severity="attention", section="posts",
            title=f"{_plural(failed.current, 'post was', 'posts were')} not published",
            detail="Open Posts to see the reason and try again."))
    last = posts["last_published_at"]
    if last is not None and (now - last).days >= QUIET_DAYS and not posts["scheduled"]["count"]:
        found.append(Insight(
            code="no_recent_post", severity="info", section="posts", metric="days_since_last_post", current=(now - last).days,
            title=f"No post for {(now - last).days} days", detail="Nothing is scheduled either."))

    # Stable: within a severity the order above is the order of importance.
    return sorted(found, key=lambda insight: _ORDER[insight.severity])
