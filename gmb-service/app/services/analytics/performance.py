"""Task 16: Google's figures for one or more locations, with comparison and daily trend.

Everything is worked out from the stored daily values when it is asked for; nothing here is saved (Google's storage
policy, decision D1). The rules that keep the numbers honest:

  * a day Google didn't return is unknown. It is a gap in the trend, makes the total "partial", and switches the
    comparison off, because a total over fewer days would look like a fall;
  * a location is in a combined total only with figures of its own; the others are named in `coverage`, not counted as 0;
  * a comparison is made only between the same locations over complete periods.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from app.repositories.gmb_performance_repository import GmbPerformanceRepository
from app.services.analytics.scope import LocationScope
from sendlo_shared.comparison import Comparison, MetricBlock, MetricState, daily_trend, metric_block, resolve_comparison
from sendlo_shared.period import DateRange

_SEARCH = ("BUSINESS_IMPRESSIONS_DESKTOP_SEARCH", "BUSINESS_IMPRESSIONS_MOBILE_SEARCH")
_MAPS = ("BUSINESS_IMPRESSIONS_DESKTOP_MAPS", "BUSINESS_IMPRESSIONS_MOBILE_MAPS")

#: What the API calls a figure -> the Google metrics it adds up. Google figures only: nothing Sendlo measured is ever
#: added to them.
METRICS: dict[str, tuple[str, ...]] = {
    "impressions": (*_SEARCH, *_MAPS),
    "impressions_search": _SEARCH,
    "impressions_maps": _MAPS,
    "impressions_mobile": (_SEARCH[1], _MAPS[1]),
    "impressions_desktop": (_SEARCH[0], _MAPS[0]),
    "customer_actions": ("CALL_CLICKS", "BUSINESS_DIRECTION_REQUESTS", "WEBSITE_CLICKS"),
    "call_clicks": ("CALL_CLICKS",),
    "direction_requests": ("BUSINESS_DIRECTION_REQUESTS",),
    "website_clicks": ("WEBSITE_CLICKS",),
    "bookings": ("BUSINESS_BOOKINGS",),
    "menu_clicks": ("BUSINESS_FOOD_MENU_CLICKS",),
    "message_clicks": ("MESSAGING_CLICKS",),
}
#: Only some businesses have these. Without a single value in the whole history Google isn't reporting them, which is
#: not the same as 0.
OPTIONAL = frozenset({"bookings", "menu_clicks", "message_clicks"})

#: Locations sync at different moments of the day. One this much behind the freshest is left out of a combined total
#: instead of shortening the period for all.
_MAX_LAG = timedelta(days=3)

#: Which reason to show when no location has the figure: the first of these that applies to any of them.
_WORST_FIRST: tuple[MetricState, ...] = (
    "reconnect_required", "not_synced_yet", "unavailable", "not_connected", "not_reported")


def common_data_through(locations: Sequence[LocationScope]) -> date | None:
    """The last day every reasonably fresh location has data for."""
    ends = [item.data_through for item in locations if item.data_through is not None]
    return min(end for end in ends if max(ends) - end <= _MAX_LAG) if ends else None


@dataclass
class PerformanceView:
    comparison: Comparison
    data_through: date | None
    blocks: dict[str, MetricBlock]
    #: Locations whose figures are in the impressions total, and the others with the reason.
    included: list[uuid.UUID]
    missing: list[dict] = field(default_factory=list)


class PerformanceCalculator:
    """Loads the values once; `view` can then be asked for all locations together and for each one."""

    def __init__(self, locations: Sequence[LocationScope], *, period: str, today: date, date_from: date | None,
                 date_to: date | None, compare: str) -> None:
        self.locations = list(locations)
        self.data_through = common_data_through(self.locations)
        self.comparison = resolve_comparison(
            period=period, today=today, date_from=date_from, date_to=date_to, compare=compare,
            # Without any data the range is what was asked for; the blocks say why they are empty.
            data_through=self.data_through)
        self._values: dict[uuid.UUID, dict[str, dict[date, int]]] = {}

    async def load(self, repo: GmbPerformanceRepository, *, now: datetime) -> PerformanceCalculator:
        ids = [item.id for item in self.locations if item.has_performance]
        metrics = sorted({m for parts in METRICS.values() for m in parts})
        for window in (self.comparison.current, self.comparison.compared):
            if window is None:
                continue
            found = await repo.daily_values(
                ids, metrics=metrics, date_from=window.date_from, date_to=window.date_to, now=now)
            for location_id, by_metric in found.items():
                target = self._values.setdefault(location_id, {})
                for metric, days in by_metric.items():
                    target.setdefault(metric, {}).update(days)
        return self

    def view(self, locations: Sequence[LocationScope] | None = None, *, trends: bool = True,
             metrics: Sequence[str] = tuple(METRICS)) -> PerformanceView:
        chosen = self.locations if locations is None else list(locations)
        blocks = {key: self._block(key, chosen, trends=trends) for key in metrics}
        included = [item for item in chosen if self._days(item, "impressions", self.comparison.current)]
        return PerformanceView(
            comparison=self.comparison, data_through=self.data_through, blocks=blocks,
            included=[item.id for item in included],
            missing=[
                {"location_id": item.id, "name": item.name, **dict(zip(("state", "reason"), self._why_missing(item)))}
                for item in chosen if item not in included
            ],
        )

    def _why_missing(self, item: LocationScope) -> tuple[MetricState, str | None]:
        if item.has_performance:  # it has data, but none for these days
            return ("ok" if item.connected else "reconnect_required"), "no_data_for_period"
        return item.performance_state, item.performance_reason

    def _days(self, item: LocationScope, key: str, window: DateRange | None) -> dict[date, int]:
        """The days of `window` for which every part of the figure is known."""
        if window is None:
            return {}
        parts = [self._values.get(item.id, {}).get(metric, {}) for metric in METRICS[key]]
        days = (window.date_from + timedelta(days=i) for i in range(window.days))
        return {day: sum(part[day] for part in parts) for day in days if all(day in part for part in parts)}

    def _location_state(self, item: LocationScope, key: str) -> MetricState:
        if not item.has_performance:
            return item.performance_state
        if key in OPTIONAL and not any(item.history.get(metric, (None, None, False))[2] for metric in METRICS[key]):
            return "not_reported"
        return "ok"

    def _block(self, key: str, locations: list[LocationScope], *, trends: bool) -> MetricBlock:
        window, compared = self.comparison.current, self.comparison.compared
        synced = [item.synced_at for item in locations if item.synced_at is not None]
        common = dict(source="google", comparison=self.comparison, data_through=self.data_through,
                      synced_at=min(synced) if synced else None)
        states = {item.id: self._location_state(item, key) for item in locations}
        current = {item.id: self._days(item, key, window) for item in locations if states[item.id] == "ok"}
        current = {location_id: days for location_id, days in current.items() if days}
        if window is None or not current:
            state = next((s for s in _WORST_FIRST if s in states.values()), "unavailable")
            return metric_block(key, current=None, previous=None, state=state, **common)

        by_id = {item.id: item for item in locations}
        complete = all(len(days) == window.days for days in current.values())
        previous: dict[uuid.UUID, dict[date, int]] = {
            location_id: self._days(by_id[location_id], key, compared) for location_id in current}
        comparable = complete and compared is not None and all(len(d) == compared.days for d in previous.values())
        # A location without this figure at all (say, no bookings) doesn't make the total incomplete.
        missing = any(state not in ("ok", "not_reported") for state in states.values()) or any(
            states[item.id] == "ok" and item.id not in current for item in locations)
        return metric_block(
            key, state="ok" if complete and not missing else "partial",
            current=sum(sum(days.values()) for days in current.values()),
            previous=sum(sum(days.values()) for days in previous.values()) if comparable else None,
            trend=daily_trend(window, _add_up(current), missing=None) if trends else None,
            compared_trend=daily_trend(compared, _add_up(previous), missing=None) if trends and comparable else None,
            **common,
        )


def _add_up(by_location: dict[uuid.UUID, dict[date, int]]) -> dict[date, int]:
    """Per day over all locations; a day one of them doesn't know is unknown for the sum too."""
    days = set.intersection(*(set(values) for values in by_location.values())) if by_location else set()
    return {day: sum(values[day] for values in by_location.values()) for day in days}
