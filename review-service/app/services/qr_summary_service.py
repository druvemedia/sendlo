"""Task 16: QR and review-link results over all of an owner's businesses, for the Analytics screens.

Everything is Sendlo's own record of what happened on the review page. "Continued to Google" means the customer pressed
the button; whether they posted a review isn't known, and the answer says so.
"""

from __future__ import annotations

import uuid
import zoneinfo
from collections import Counter
from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.repositories.qr_summary_repository import CampaignRow, QrSummaryRepository
from sendlo_shared.comparison import (
    MetricBlock,
    MetricUnit,
    daily_trend,
    live_windows,
    metric_block,
    ratio_percent,
    resolve_comparison,
)
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.period import InvalidPeriodError
from sendlo_shared.utils import utcnow

DEFAULT_TIME_ZONE = "Asia/Kolkata"
#: A campaign is named "best" only from this many opens, and only if no other has as many.
MIN_TOP_OPENS = 10


class QrSummaryService:
    def __init__(self, *, repo: QrSummaryRepository) -> None:
        self._repo = repo

    async def summary(
        self, *, user_id: uuid.UUID, period: str, date_from: date | None, date_to: date | None, compare: str,
        time_zone: str = DEFAULT_TIME_ZONE, gmb_location_id: uuid.UUID | None = None, now: datetime | None = None,
    ) -> dict:
        try:
            zone = ZoneInfo(time_zone)
        except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError) as exc:
            raise ValidationException("time_zone must be a valid IANA timezone name such as 'Asia/Kolkata'") from exc
        now = now or utcnow()
        try:
            comparison = resolve_comparison(period=period, date_from=date_from, date_to=date_to, compare=compare,
                                            today=now.astimezone(zone).date())
        except InvalidPeriodError as exc:
            raise ValidationException(str(exc)) from exc
        current, compared = live_windows(comparison, now=now, zone=zone)
        assert compared is not None  # both kinds of comparison have one
        campaigns = await self._repo.campaigns(user_id=user_id, gmb_location_id=gmb_location_id)
        ids = [c.id for c in campaigns]

        sides = []
        for window in (current, compared):
            rows = await self._repo.sessions(ids, window.start, window.end, time_zone=zone.key)
            opens, rated, days, sources = Counter(), Counter(), Counter(), Counter()
            for row in rows:
                opens[row.campaign_id] += row.opens
                rated[row.campaign_id] += row.rated
                days[row.day] += row.opens
                sources[row.source] += row.opens
            sides.append({
                "opens": opens, "rated": rated, "days": days, "sources": sources,
                "generated": Counter(await self._repo.generated(ids, window.start, window.end)),
                "google": Counter(await self._repo.continued_to_google(ids, window.start, window.end)),
            })
        now_, before = sides
        # Without a campaign there was nothing to count: no history, rather than a history of zeros.
        has_history = any(c.created_at < compared.end for c in campaigns)

        def block(metric: str, value, *, unit: MetricUnit = "count", trend: bool = False) -> MetricBlock:
            return metric_block(
                metric, source="sendlo", unit=unit, state="ok" if campaigns else "not_connected",
                comparison=comparison, current=value(now_), previous=value(before) if has_history else None, synced_at=now,
                trend=daily_trend(comparison.current, now_["days"], missing=0) if trend else None,
                compared_trend=daily_trend(comparison.compared, before["days"], missing=0) if trend and has_history else None)

        return {
            "time_zone": zone.key,
            "metrics": {
                "opens": block("opens", lambda s: s["opens"].total(), trend=True),
                "ratings_given": block("ratings_given", lambda s: s["rated"].total()),
                "reviews_generated": block("reviews_generated", lambda s: s["generated"].total()),
                "continued_to_google": block("continued_to_google", lambda s: s["google"].total()),
                "continue_rate": block(
                    "continue_rate", lambda s: ratio_percent(s["google"].total(), s["opens"].total()), unit="percent"),
            },
            # "not_recorded" includes every QR code printed before the marker existed, so it is not "links".
            "sources": {"qr": now_["sources"]["QR"], "link": now_["sources"]["LINK"],
                        "not_recorded": now_["sources"][None]} if campaigns else None,
            "campaigns": sorted((self._campaign(c, now_, before, compared.end) for c in campaigns), key=lambda c: -c["opens"]),
            "top_campaign": self._top(campaigns, now_["opens"]),
            "google_posting_known": False,
        }

    @staticmethod
    def _campaign(c: CampaignRow, now_: dict, before: dict, compared_end: datetime) -> dict:
        opens, google = now_["opens"][c.id], now_["google"][c.id]
        return {
            "campaign_id": str(c.id), "name": c.name, "type": c.campaign_type, "is_active": c.is_active,
            "location_id": str(c.location_id), "location_name": c.location_name,
            "gmb_location_id": str(c.gmb_location_id) if c.gmb_location_id else None,
            "business_id": str(c.business_id), "business_name": c.business_name,
            "opens": opens,
            "previous_opens": before["opens"][c.id] if c.created_at < compared_end else None,
            "ratings_given": now_["rated"][c.id],
            "continued_to_google": google, "continue_rate": ratio_percent(google, opens),
        }

    @staticmethod
    def _top(campaigns: list[CampaignRow], opens: Counter) -> dict | None:
        ranked = sorted(campaigns, key=lambda c: -opens[c.id])
        if len(ranked) < 2 or opens[ranked[0].id] < MIN_TOP_OPENS or opens[ranked[0].id] == opens[ranked[1].id]:
            return None
        return {"campaign_id": str(ranked[0].id), "name": ranked[0].name, "opens": opens[ranked[0].id]}
